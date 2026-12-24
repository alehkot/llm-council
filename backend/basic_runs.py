"""Durable CLI consultations, run by the ordinary council workflow.

Each drive runs the workflow from the start against the run's saved replies and
answers (see run_ledger). It stops at the first thing only the user can supply: an
answer, or consent to repeat a call that may already have been billed. Reads never
start work. One backend process owns all runs.
"""

from __future__ import annotations

import asyncio
import hashlib
import traceback
from contextlib import suppress
from dataclasses import asdict
from typing import Any
from uuid import uuid4

from . import (
    config,
    run_admission,
    run_cancellation,
    run_interaction,
    run_ledger,
    skills,
    storage,
)
from .consultation_contract import (
    AnswerRequest,
    CreateRunRequest,
    PromptInstance,
    PromptSchema,
    RunSnapshot,
)
from .export_markdown import build_markdown_export
from .interactive import PromptResponse
from .langgraph_flow import (
    FlowCallbacks,
    FlowContext,
    SkillsRuntime,
    run_council_graph,
)
from .trace import TraceCollector

# These settings shape what a run sends. They are saved when it is created, and it
# never continues under different ones.
_SETTINGS = (
    "MODEL_BACKEND",
    "COUNCIL_MODELS",
    "CHAIRMAN_MODEL",
    "SYNTHESIS_BACKEND",
    "SYNTHESIS_MODEL",
    "PROMPT_REFINEMENT_MODEL",
    "NEGATIVE_MODE_ENABLED",
    "DELIBERATION_ENABLED",
    "PAIRWISE_RANKING_ENABLED",
    "SKILLS_ENABLED",
    "SKILLS_AUTO_SELECT_ENABLED",
    "SKILLS_REFERENCE_SELECTION_ENABLED",
    "SYNTHESIS_CONTEXT_MAX_CHARS",
    "OPENROUTER_MAX_TOKENS",
    "OPENROUTER_MAX_CONTEXT_CALLS",
    "OPENROUTER_MAX_CONTINUATIONS",
)
# Web recovery state. A CLI run keeps its own, so its saved message omits these.
_WEB_ONLY_METADATA = {"resume", "interactive_prompt", "stage_progress"}
# run_interaction wants a continuation point; this driver always replays.
_REPLAY = run_interaction.Continuation(point="replay", state={})

_tasks: dict[str, asyncio.Task[None]] = {}
_wakeups: set[str] = set()
_capacity: asyncio.Semaphore | None = None


def _record(run: str) -> dict[str, Any]:
    record = run_admission.get(run)
    if record is None or record["phase"] == "deleted":
        raise LookupError("Run not found")
    run_admission._validate_conversation(record)
    if "basic_run" not in record:
        raise ValueError("Not a basic CLI run")
    return record


def _uncertain(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Calls that were sent without a saved reply and may have been billed."""
    return {
        name: call
        for name, call in state.get("calls", {}).items()
        if call["ask"] and call["reply"] is None
    }


def _retry_notice(state: dict[str, Any]) -> dict[str, str] | None:
    calls = _uncertain(state)
    if not calls:
        return None
    attempts = " ".join(call["attempt"] for call in calls.values())
    causes = " ".join(
        call["error"] or f"The backend stopped before the reply to {name} was saved."
        for name, call in calls.items()
    )
    return {
        "operation": ", ".join(calls),
        # Names these exact attempts, so consent never covers a later one.
        "revision": hashlib.sha256(attempts.encode()).hexdigest()[:16],
        "explanation": f"{causes} It may already have been billed. Retrying sends "
        "it again; every finished reply is kept.",
    }


def snapshot(run: str, *, include_stages: bool = True) -> RunSnapshot:
    with storage._storage_lock:
        record = _record(run)
        state = record["basic_run"]
        pending = next(
            (
                entry.instance
                for entry in run_interaction._validate_record(record).prompts
                if entry.phase == "waiting"
            ),
            None,
        )
        cancellation = run_cancellation.inspect(run)
        lifecycle = state["lifecycle"]
        retry = None
        if cancellation:
            lifecycle = cancellation["phase"]
        elif lifecycle not in ("complete", "failed"):
            if pending:
                lifecycle = "waiting_input"
            elif run not in _tasks:
                retry = _retry_notice(state)
                if retry:
                    lifecycle = "needs_retry"
                elif lifecycle == "running":
                    lifecycle = "queued"
        provenance: dict[str, Any] = {
            "capability": "basic-v1",
            "created_at": record["created_at"],
        }
        stages: dict[str, Any] = {}
        if include_stages:
            settings = state.get("settings", {})
            provenance["council_selection"] = {
                "models": settings.get("COUNCIL_MODELS"),
                "backend": settings.get("MODEL_BACKEND"),
                "negative_enabled": settings.get("NEGATIVE_MODE_ENABLED"),
                "deliberation_enabled": settings.get("DELIBERATION_ENABLED"),
                "pairwise_ranking_enabled": settings.get("PAIRWISE_RANKING_ENABLED"),
            }
            provenance["progress"] = state.get("progress", {})
            conversation = storage.get_conversation(record["conversation_id"])
            message = conversation["messages"][record["assistant_index"]]
            metadata = message.get("metadata") or {}
            # Reviews name answers only by label, so say whose they were and who won.
            provenance["labels"] = metadata.get("label_to_model") or {}
            provenance["ranking"] = [
                row["model"] for row in metadata.get("aggregate_rankings") or []
            ]
            negative = message.get("negative") or {}
            deliberation = metadata.get("deliberation") or {}
            stages = {
                "stage1": message.get("stage1"),
                "negative": negative if negative.get("enabled") else None,
                "stage2": message.get("stage2"),
                "deliberation": deliberation if deliberation.get("enabled") else None,
                "brainstorm": metadata.get("brainstorm"),
                "stage3": message.get("stage3"),
            }
        result = RunSnapshot(
            run_id=run,
            conversation_id=record["conversation_id"],
            assistant_index=1,
            lifecycle=lifecycle,
            cursor="",
            stage=state.get("stage"),
            pending_prompt=pending if lifecycle == "waiting_input" else None,
            retry=retry,
            result={
                "run_id": run,
                "conversation_id": record["conversation_id"],
                "assistant_index": 1,
            }
            if lifecycle == "complete"
            else None,
            stages={name: data for name, data in stages.items() if data is not None},
            provenance=provenance,
            error=state.get("error"),
        )
        result.cursor = hashlib.sha256(result.model_dump_json().encode()).hexdigest()
        return result


def _reject_unsupported(request: CreateRunRequest) -> None:
    """Refuse what the workflow would otherwise silently ignore."""
    if request.negative_prompt is not None and not config.NEGATIVE_MODE_ENABLED:
        raise ValueError("Negative mode is disabled in the backend settings")
    if request.negative_prompt is not None and request.brainstorm_rounds:
        raise ValueError("A brainstorm does not use negative mode")
    if request.skip_shortlist and not request.brainstorm_rounds:
        raise ValueError("Only a brainstorm has a shortlist to skip")
    if not request.skill_ids:
        return
    if not config.SKILLS_ENABLED:
        raise ValueError("Agent skills are disabled in the backend settings")
    found, unusable = skills.load_skills(request.skill_ids)
    unusable += [skill.id for skill in found if not skill.enabled]
    if unusable:
        raise ValueError("Unknown or disabled skill: " + ", ".join(unusable))


def create(run: str, request: CreateRunRequest) -> RunSnapshot:
    with storage._storage_lock:
        if run_admission.get(run) is None:
            _reject_unsupported(request)
        record = run_admission.prepare(run, request)
        if "basic_run" not in record:
            record["basic_run"] = {
                "lifecycle": "queued",
                "stage": "pre_query",
                "error": None,
                "settings": {name: getattr(config, name) for name in _SETTINGS},
                "consents": [],
                "calls": {},
                "skills": None,
                "progress": {},
            }
            run_admission._write(record)
        schedule(run)
        return snapshot(run)


def schedule(run: str, *, failed: bool = False) -> None:
    """Continue a run that can proceed without its user; otherwise do nothing."""
    if run in _tasks:
        _wakeups.add(run)
        return
    current = snapshot(run)
    lifecycle = current.lifecycle.value
    if lifecycle in ("complete", "cancelling", "cancelled") or (
        lifecycle == "failed" and not failed
    ):
        return
    state = _record(run)["basic_run"]
    saved = state.get("settings", {})
    changed = [name for name in _SETTINGS if saved.get(name) != getattr(config, name)]
    if changed:
        raise ValueError(
            f"Backend settings changed after this run started: {', '.join(changed)}. "
            "Restore them and restart the backend to continue, or start a new run."
        )
    if current.pending_prompt is not None or (
        current.retry is not None and current.retry.revision not in state["consents"]
    ):
        return
    _start(run)


def resume(run: str) -> RunSnapshot:
    # Replaying is free, so a failed run may try again, for example after a fix.
    schedule(run, failed=True)
    return snapshot(run)


def _start(run: str) -> None:
    global _capacity
    if not _tasks:
        _capacity = asyncio.Semaphore(config.CONSULTATION_POOL_SIZE)
    assert _capacity is not None
    task = asyncio.create_task(_bounded_drive(run, _capacity))
    _tasks[run] = task
    with storage._storage_lock:
        run_cancellation._register(run, "drive", task)
    task.add_done_callback(lambda done: _finished(run, done))


def _finished(run: str, task: asyncio.Task[None]) -> None:
    if _tasks.get(run) is not task:
        return
    _tasks.pop(run)
    with storage._storage_lock:
        run_cancellation._release(run, "drive")
    if run in _wakeups:
        _wakeups.discard(run)
        # Cancellation, deletion or damaged state must not recreate work.
        with suppress(LookupError, ValueError, RuntimeError):
            schedule(run)


async def _bounded_drive(run: str, capacity: asyncio.Semaphore) -> None:
    async with capacity:
        await _drive(run)


def answer(run: str, instance: str, value: AnswerRequest) -> RunSnapshot:
    pending = snapshot(run).pending_prompt
    if pending is not None and str(pending.instance_id) == instance:
        for field in pending.prompt.fields:
            if field.id == "exclude_responses" and field.options:
                excluded = value.responses.get(field.id)
                if isinstance(excluded, list) and len(excluded) >= len(field.options):
                    raise ValueError("Keep at least one answer for the peer review")
    run_interaction.answer(run, instance, value)
    schedule(run)
    return snapshot(run)


def retry(run: str, revision: str) -> RunSnapshot:
    with storage._storage_lock:
        current = snapshot(run)
        record = _record(run)
        state = record["basic_run"]
        accepted = revision in state["consents"]
        if current.retry is None or current.retry.revision != revision:
            if accepted:
                return current  # A repeated request whose attempt already ran.
            raise ValueError("Retry revision is stale; reload the run")
        if not accepted:
            for call in _uncertain(state).values():
                call["consent"] = True
            state["consents"].append(revision)
            run_admission._write(record)
        schedule(run)
    return snapshot(run)


def cancel(run: str, revision: str) -> RunSnapshot:
    with storage._storage_lock:
        current = snapshot(run)
        if current.lifecycle.value in ("complete", "cancelled", "cancelling"):
            return current
        if revision != current.cursor:
            raise ValueError("Cancellation revision is stale; reload the run")
        run_cancellation.request(run)
    return snapshot(run)


def history() -> list[dict[str, Any]]:
    rows = []
    for record in run_admission.list_receipts(100, basic_only=True):
        row = snapshot(record["run_id"], include_stages=False).model_dump(mode="json")
        # This preview belongs only to history; it does not change the saved
        # question, inspection snapshots, or the run's cancellation cursor.
        question = " ".join(record["request"]["content"].split())
        row["provenance"]["question_excerpt"] = (
            question if len(question) <= 80 else question[:79].rstrip() + "…"
        )
        rows.append(row)
    return rows


def export(run: str) -> str:
    record = _record(run)
    conversation = storage.get_conversation(record["conversation_id"])
    return build_markdown_export(
        conversation=conversation,
        message=conversation["messages"][1],
        user_query=record["request"]["content"],
        message_index=1,
        request_number=1,
    )


def _fail(run: str, error: str) -> None:
    # A run cancelled or deleted meanwhile keeps that state.
    with suppress(LookupError, ValueError, RuntimeError), storage._storage_lock:
        record = run_admission.get_prepared(run)
        record["basic_run"].update(lifecycle="failed", error=error)
        run_admission._write(record)


async def _drive(run: str) -> None:
    try:
        await _consult(run)
    except (
        asyncio.CancelledError,
        run_admission.AdmissionCancelled,
        run_admission.AdmissionDeleted,
    ):
        pass
    except run_ledger.RunStopped as stop:
        if stop.error:
            _fail(run, stop.error)
    except Exception:
        # Exception text may carry provider details; only the backend log gets it.
        traceback.print_exc()
        _fail(
            run,
            "The run stopped unexpectedly; the backend log has the details. "
            "Saved stages are available, and resuming repeats no finished call.",
        )


async def _consult(run: str) -> None:
    """Run the workflow until it finishes or needs its user."""
    record = _record(run)
    request, state = record["request"], record["basic_run"]
    message: dict[str, Any] = {}  # Stage results that are not saved yet.
    answers: asyncio.Queue[PromptResponse] = asyncio.Queue()
    asked = 0

    def save(**values: Any) -> None:
        # ponytail: rewrites the whole receipt each time; split the replies out if
        # receipts ever reach many megabytes.
        state.update(values)
        with storage._storage_lock:
            # Refuses a cancelled or deleted run, so nothing more is sent for it.
            current = run_admission.get_prepared(run)
            current["basic_run"] = state
            run_admission._write(current)
            if message:
                storage.update_assistant_message(
                    current["conversation_id"], current["assistant_index"], message
                )
                message.clear()

    # While earlier steps replay, updates only collect here. The ledger saves them
    # with the first new call, so a client never sees the run go backwards.
    ledger = run_ledger.Ledger(state["calls"], save)

    async def on_update(updates: dict[str, Any]) -> None:
        metadata = {
            key: value
            for key, value in (updates.get("metadata") or {}).items()
            if key not in _WEB_ONLY_METADATA
        }
        message.update({k: v for k, v in updates.items() if k != "metadata"})
        if metadata:
            message["metadata"] = {**message.get("metadata", {}), **metadata}
        if ledger.live and message:
            save()

    async def on_status(stage: str) -> None:
        if stage == "interactive":
            return
        state["stage"] = stage
        if context.skills_runtime is not None:
            # Later edits to the skill library must not change this run's prompts.
            state["skills"] = asdict(context.skills_runtime)
        if ledger.live:
            save()

    async def on_event(event: dict[str, Any]) -> None:
        nonlocal asked
        if event["type"] == "stage_progress":
            state["progress"][event["stage"]] = {
                key: event["progress"][key] for key in ("total", "completed", "failed")
            }
            if ledger.live:
                save()
        elif event["type"] == "interactive_prompt":
            prompt = PromptSchema.model_validate(
                {key: value for key, value in event.items() if key != "session_id"}
            )
            prompts = run_interaction._validate_record(_record(run)).prompts
            asked += 1
            if asked > len(prompts):
                save()
                _ask(run, prompt, prompts)
                raise run_ledger.RunStopped
            entry = prompts[asked - 1]
            if entry.instance.prompt != prompt:
                raise run_ledger.RunStopped(run_ledger.DIVERGED)
            if entry.answer is None:
                raise run_ledger.RunStopped
            answers.put_nowait(
                PromptResponse(
                    prompt.prompt_id, entry.answer.responses, entry.answer.skipped
                )
            )

    context = FlowContext(
        trace=TraceCollector(),
        callbacks=FlowCallbacks(on_event, on_update, on_status),
        negative_enabled=state["settings"]["NEGATIVE_MODE_ENABLED"],
        deliberation_enabled=state["settings"]["DELIBERATION_ENABLED"],
        interactive_enabled=True,
        prompt_refinement_enabled=request["refine"],
        interactive_queue=answers,
        session_id=run,
        skill_ids=request["skill_ids"],
        brainstorm_rounds=request.get("brainstorm_rounds", 0),
        skip_shortlist=request.get("skip_shortlist", False),
        skills_runtime=SkillsRuntime(**state["skills"]) if state["skills"] else None,
    )
    run_ledger.active.set(ledger)  # Visible only to this task and those it starts.
    save(lifecycle="running", error=None)
    try:
        result = await run_council_graph(
            request["content"], request["negative_prompt"], context
        )
    except RuntimeError:
        if state["stage"] != "stage3":
            raise
        # The chairman replied, but the workflow could not use the reply.
        raise run_ledger.RunStopped(
            "Synthesis did not fit the chairman model's context or output limit. "
            "The saved stages are available."
        ) from None
    if result.get("error"):
        raise run_ledger.RunStopped(result["error"])
    save(lifecycle="complete", stage="complete")


def _ask(run: str, prompt: PromptSchema, earlier: list[Any]) -> None:
    """Save the exact question before the worker is released."""
    if earlier and earlier[-1].phase == "answered":
        run_interaction.advance(run, str(earlier[-1].instance.instance_id), _REPLAY)
    run_interaction.put_prompt(
        run,
        PromptInstance(run_id=run, instance_id=uuid4(), prompt=prompt),
        _REPLAY,
        # Every earlier question is consumed, which counts three revisions each.
        expected_revision=3 * len(earlier),
    )


async def shutdown() -> None:
    _wakeups.clear()
    tasks = list(_tasks.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _tasks.clear()
