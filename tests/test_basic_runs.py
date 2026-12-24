"""Whole CLI consultations: real storage and workflow, fake counted providers."""

import asyncio
import io
import json
import os
import random
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

# Set before backend.config loads. CI has no .env, and the CLI integration test's
# fixture server imports this module first.
os.environ.setdefault("OPENROUTER_API_KEY", "test-openrouter-key")
os.environ.setdefault("API_AUTH_KEY", "test-api-key")

import httpx

from backend import (
    acp_client,
    agent_synthesis,
    basic_runs,
    brainstorm,
    config,
    council,
    langgraph_flow,
    model_client,
    openrouter,
    run_admission,
    run_interaction,
    run_ledger,
    skills,
    storage,
    typesafe,
)
from backend.consultation_contract import AnswerRequest, CreateRunRequest

SKIP = AnswerRequest(skipped=True)


class FakeCouncil(unittest.IsolatedAsyncioTestCase):
    """Two members and a chairman. Any provider that is not faked raises."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.replace(storage, "DATA_DIR", str(root / "conversations"))
        self.replace(skills, "_SKILLS_DIR", root / "skills")
        # Modules copy settings at import, so this machine's .env must not leak in.
        self.use(
            MODEL_BACKEND="openrouter",
            SYNTHESIS_BACKEND="openrouter",
            COUNCIL_MODELS=["test/a", "test/b"],
            CHAIRMAN_MODEL="test/chair",
            SYNTHESIS_MODEL="test/chair",
            PROMPT_REFINEMENT_MODEL="test/refine",
            NEGATIVE_MODE_ENABLED=False,
            DELIBERATION_ENABLED=False,
            SKILLS_ENABLED=True,
            SKILLS_AUTO_SELECT_ENABLED=False,
            SKILLS_REFERENCE_SELECTION_ENABLED=False,
            SKILLS_TYPESAFE_ENABLED=False,
            SKILLS_AUTO_SELECT_MODEL="test/router",
            SKILLS_REFERENCE_SELECTION_MODEL="test/router",
            SYNTHESIS_AGENT_DIR=str(root / "synthesis"),
            OPENROUTER_API_KEY="synthetic",
        )
        self.calls: list[tuple[str, str]] = []
        self.requests: list[Any] = []
        self.provider_fails = False
        self.hold: asyncio.Event | None = None
        self.replace(openrouter, "_query_model_once", self.provider)
        self.replace(acp_client, "query_model", self.provider)
        self.replace(acp_client, "_run", self.forbidden)
        self.replace(agent_synthesis, "_synthesize_with_cli", self.forbidden)
        self.replace(typesafe, "_score", self.forbidden)
        self.replace(
            openrouter,
            "model_limits",
            AsyncMock(
                return_value={
                    "context_length": 128000,
                    "max_completion_tokens": 8192,
                    "supported_parameters": [],
                }
            ),
        )
        self.run = str(uuid4())
        self.request = self.ask("Question")

    async def asyncTearDown(self) -> None:
        await basic_runs.shutdown()

    def replace(self, target: Any, name: str, value: Any) -> None:
        patcher = patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def use(self, **settings: Any) -> None:
        for name, value in settings.items():
            for module in (
                config,
                council,
                brainstorm,
                langgraph_flow,
                model_client,
                openrouter,
                acp_client,
                agent_synthesis,
                typesafe,
            ):
                if hasattr(module, name):
                    self.replace(module, name, value)

    def use_every_stage(self) -> None:
        """The other extreme: agent backend, all optional stages, skill routing."""
        self.use(
            MODEL_BACKEND="acp",
            SYNTHESIS_BACKEND="acp",
            NEGATIVE_MODE_ENABLED=True,
            DELIBERATION_ENABLED=True,
            PAIRWISE_RANKING_ENABLED=True,
            SKILLS_AUTO_SELECT_ENABLED=True,
            SKILLS_REFERENCE_SELECTION_ENABLED=True,
        )
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as pack:
            pack.writestr(
                "ovens/SKILL.md",
                "---\nname: ovens\ndescription: Decide on bakery ovens.\n---\n"
                "OVEN-SKILL. Read [costs](references/costs.md) or "
                "[sizes](references/sizes.md).\n",
            )
            pack.writestr("ovens/references/costs.md", "# Costs\nLease terms.\n")
            pack.writestr("ovens/references/sizes.md", "# Sizes\nDeck counts.\n")
        skills.install_skill(archive.getvalue(), "ovens.zip")

    @staticmethod
    def ask(content: str, **fields: Any) -> CreateRunRequest:
        return CreateRunRequest(
            content=content,
            interaction_policy="persistent",
            recovery_policy="explicit_retry",
            **fields,
        )

    async def forbidden(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("A provider that is not faked was called")

    async def provider(
        self,
        model: str,
        messages: Any,
        timeout: float = 0,
        trace: Any = None,
        trace_stage: str = "",
        trace_context: Any = None,
        **options: Any,
    ) -> dict[str, Any]:
        assert run_ledger.active.get() is not None, "Call was not recorded"
        self.calls.append((trace_stage, model))
        self.requests.append(messages)
        await asyncio.sleep(random.random() * 0.01)
        if self.hold is not None:
            await self.hold.wait()
        if self.provider_fails and model == "test/a":
            raise RuntimeError("sensitive provider diagnostics")
        return {
            "content": self.reply(trace_stage, model),
            "finish_reason": "stop",
            "usage": {},
            "model": model,
        }

    @staticmethod
    def reply(stage: str, model: str) -> str:
        if stage == "stage3":
            return "Final answer"
        if stage == "prompt_refinement":
            return json.dumps(
                {
                    "intent": "Choose",
                    "clarifying_questions": ["Which budget?"],
                    "refined_prompt": "Suggested question",
                }
            )
        if stage in ("skill_selection", "skill_references"):
            return json.dumps({"selected": [1], "reasons": {"1": "It fits"}})
        if stage == "negative_eval":
            labels = {"Response A": 6, "Response B": 7}
            return json.dumps(
                {
                    "self_score": 5,
                    "self_summary": "Thin on cost.",
                    "peer_scores": labels,
                    "peer_summaries": dict.fromkeys(labels, "Thin on risk."),
                }
            )
        if stage == "stage2":
            return "Reasons\nFINAL RANKING:\n1. Response A\n2. Response B"
        if stage == "directions":
            return json.dumps({"directions": ["Capacity", "Sales"]})
        if stage == "brainstorm":
            return (
                "### 1. Share an oven\nRent idle hours.\n\n"
                "### 2. Sell dough\nCustomers bake it."
            )
        if stage == "grooming":  # Every reply listed the same two ideas.
            return json.dumps(
                {
                    "themes": [
                        {"name": "Capacity", "ideas": [1]},
                        {"name": "Sales", "ideas": [2]},
                    ],
                    "duplicates": [[1, 3, 5, 7], [2, 4, 6, 8]],
                }
            )
        if stage == "shortlist":
            return "Dough needs no oven.\n\nSHORTLIST:\n1. Idea 2\n2. Idea 1"
        return f"{stage} by {model}"

    async def settle(self) -> None:
        while basic_runs._tasks:
            await asyncio.gather(*basic_runs._tasks.values())
            await asyncio.sleep(0)

    async def until(self, condition: Any) -> None:
        for _ in range(300):
            if condition():
                return
            await asyncio.sleep(0.01)
        self.fail("Condition was not reached")

    def assert_waiting(self) -> None:
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "waiting_input", state)

    async def start(self) -> None:
        basic_runs.create(self.run, self.request)
        await self.settle()
        self.assert_waiting()

    async def answer(self, **responses: Any) -> None:
        prompt = basic_runs.snapshot(self.run).pending_prompt
        basic_runs.answer(
            self.run,
            str(prompt.instance_id),
            AnswerRequest(responses=responses) if responses else SKIP,
        )
        await self.settle()

    async def finish(self) -> None:
        """Skip the three questions every run asks."""
        await self.start()
        for _ in range(3):
            self.assert_waiting()
            await self.answer()


class BasicRunsTests(FakeCouncil):
    async def test_complete_reopen_export_and_idempotency(self) -> None:
        await self.finish()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "complete", state)
        self.assertEqual(state.stages["stage3"]["current"]["response"], "Final answer")
        self.assertEqual(len(self.calls), 5)
        self.assertNotIn("brainstorm", json.dumps(self.requests).lower())
        self.assertIn("Final answer", basic_runs.export(self.run))
        basic_runs.create(self.run, self.request)
        basic_runs.schedule(self.run)
        basic_runs.resume(self.run)
        await self.settle()
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(basic_runs.snapshot(self.run), state)
        self.assertEqual(len(basic_runs.history()), 1)

    async def test_uncertain_requires_exact_explicit_consent(self) -> None:
        await self.start()
        self.provider_fails = True
        await self.answer()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "needs_retry", state)
        self.assertNotIn("sensitive", state.model_dump_json())
        self.assertEqual(state.retry.operation, "stage1:test/a")
        basic_runs.schedule(self.run)
        basic_runs.resume(self.run)
        await self.settle()
        self.assertEqual(len(self.calls), 2)
        with self.assertRaises(ValueError):
            basic_runs.retry(self.run, str(uuid4()))
        self.provider_fails = False
        basic_runs.retry(self.run, state.retry.revision)
        await self.settle()
        self.assertEqual(len(self.calls), 3)
        basic_runs.retry(self.run, state.retry.revision)
        await self.settle()
        self.assertEqual(len(self.calls), 3)
        await self.answer()
        await self.answer()
        self.assertEqual(basic_runs.snapshot(self.run).lifecycle.value, "complete")

    async def test_retry_replay_recovers_interrupted_worker_handoff(self) -> None:
        await self.start()
        self.provider_fails = True
        await self.answer()
        revision = basic_runs.snapshot(self.run).retry.revision

        # The consent write succeeds, but the request handler never hands off
        # to a worker. Only the persisted state survives the interruption.
        with patch.object(
            basic_runs, "_start", side_effect=RuntimeError("synthetic interruption")
        ):
            with self.assertRaisesRegex(RuntimeError, "synthetic interruption"):
                basic_runs.retry(self.run, revision)
        await basic_runs.shutdown()
        self.assertEqual(len(self.calls), 2)

        self.provider_fails = False
        basic_runs.retry(self.run, revision)
        basic_runs.retry(self.run, revision)
        await self.settle()
        self.assertEqual(self.calls.count(("stage1", "test/a")), 2)
        self.assertEqual(self.calls.count(("stage1", "test/b")), 1)
        self.assert_waiting()

    async def test_old_retry_replay_does_not_start_a_different_accepted_attempt(
        self,
    ) -> None:
        await self.start()
        self.provider_fails = True
        await self.answer()
        old_revision = basic_runs.snapshot(self.run).retry.revision
        self.provider_fails = False
        basic_runs.retry(self.run, old_revision)
        await self.settle()

        async def fail_reviewer(model: str, *args: Any, **kwargs: Any) -> Any:
            if model == "test/b":
                raise RuntimeError("synthetic reviewer interruption")
            return await self.provider(model, *args, **kwargs)

        with patch.object(openrouter, "_query_model_once", fail_reviewer):
            await self.answer()
        retry = basic_runs.snapshot(self.run).retry
        self.assertEqual(retry.operation, "stage2:test/b")
        with patch.object(basic_runs, "_start", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                basic_runs.retry(self.run, retry.revision)
        await basic_runs.shutdown()

        calls = len(self.calls)
        basic_runs.retry(self.run, old_revision)
        await self.settle()
        self.assertEqual(len(self.calls), calls)
        self.assertEqual(basic_runs.snapshot(self.run).retry, retry)
        basic_runs.retry(self.run, retry.revision)
        await self.settle()
        await self.answer()
        self.assertEqual(len(self.calls), calls + 2)  # Reviewer and chairman.
        self.assertEqual(basic_runs.snapshot(self.run).lifecycle.value, "complete")

    async def test_accepted_retry_does_not_consent_to_new_attempt(self) -> None:
        await self.start()
        self.provider_fails = True
        await self.answer()
        old = basic_runs.snapshot(self.run).retry
        basic_runs.retry(self.run, old.revision)
        await self.settle()
        new = basic_runs.snapshot(self.run).retry
        self.assertEqual(new.operation, old.operation)
        self.assertNotEqual(new.revision, old.revision)

        basic_runs.retry(self.run, old.revision)
        await self.settle()
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(basic_runs.snapshot(self.run).retry, new)

    async def test_restart_wait_and_cancel_retains_no_new_work(self) -> None:
        await self.start()
        waiting = basic_runs.snapshot(self.run)
        await basic_runs.shutdown()
        self.assertEqual(basic_runs.snapshot(self.run), waiting)
        with self.assertRaises(ValueError):
            basic_runs.cancel(self.run, "stale")
        basic_runs.cancel(self.run, waiting.cursor)
        basic_runs.schedule(self.run)
        basic_runs.resume(self.run)
        await self.settle()
        self.assertEqual(basic_runs.snapshot(self.run).lifecycle.value, "cancelled")
        self.assertEqual(self.calls, [])

    async def test_reject_unsupported_before_admission(self) -> None:
        for request, reason in (
            (self.ask("Q", negative_prompt="Check costs"), "Negative mode"),
            (self.ask("Q", skill_ids=["missing-skill"]), "missing-skill"),
        ):
            with self.assertRaisesRegex(ValueError, reason):
                basic_runs.create(self.run, request)
            self.assertIsNone(run_admission.get(self.run))

    async def test_delete_prevents_resurrection(self) -> None:
        await self.start()
        record = run_admission.get(self.run)
        storage.delete_conversation(record["conversation_id"])
        with self.assertRaises(ValueError):
            basic_runs.create(self.run, self.request)
        self.assertEqual(self.calls, [])

    async def test_old_answer_retry_cannot_reopen_complete_run(self) -> None:
        await self.start()
        instance = str(basic_runs.snapshot(self.run).pending_prompt.instance_id)
        for _ in range(3):
            await self.answer()
        before = basic_runs.snapshot(self.run)
        self.assertEqual(before.lifecycle.value, "complete")
        basic_runs.answer(self.run, instance, SKIP)
        await self.settle()
        self.assertEqual(basic_runs.snapshot(self.run), before)
        self.assertEqual(len(self.calls), 5)

    async def test_cancel_active_only_targets_named_run(self) -> None:
        await self.start()
        self.hold = asyncio.Event()
        current = basic_runs.snapshot(self.run)
        basic_runs.answer(self.run, str(current.pending_prompt.instance_id), SKIP)
        await self.until(lambda: len(self.calls) == 2)
        other = str(uuid4())
        basic_runs.create(other, self.request)
        await asyncio.sleep(0.01)
        basic_runs.cancel(self.run, basic_runs.snapshot(self.run).cursor)
        self.hold.set()
        await self.settle()
        self.assertEqual(basic_runs.snapshot(self.run).lifecycle.value, "cancelled")
        self.assertEqual(basic_runs.snapshot(other).lifecycle.value, "waiting_input")
        self.assertNotIn("stage3", basic_runs.snapshot(self.run).stages)

    async def test_restart_in_flight_never_repeats_provider(self) -> None:
        await self.start()
        self.hold = asyncio.Event()
        current = basic_runs.snapshot(self.run)
        basic_runs.answer(self.run, str(current.pending_prompt.instance_id), SKIP)
        await self.until(lambda: len(self.calls) == 2)
        await basic_runs.shutdown()
        basic_runs.schedule(self.run)
        basic_runs.resume(self.run)
        await self.settle()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(basic_runs.snapshot(self.run).lifecycle.value, "needs_retry")

    async def test_synthesis_retry_preserves_completed_stages(self) -> None:
        await self.start()
        await self.answer()
        await self.answer()

        async def fail(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("synthetic uncertain synthesis")

        with patch.object(openrouter, "_query_model_once", fail):
            await self.answer()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.retry.operation, "stage3:test/chair")
        self.assertEqual(set(state.stages), {"stage1", "stage2"})
        self.assertEqual(len(self.calls), 4)
        basic_runs.retry(self.run, state.retry.revision)
        await self.settle()
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(basic_runs.snapshot(self.run).lifecycle.value, "complete")

    async def _complete_with_length_limited_synthesis(self) -> None:
        await self.start()
        await self.answer()
        await self.answer()

        async def cut_short(*args: Any, **kwargs: Any) -> Any:
            return {
                **await self.provider(*args, **kwargs),
                "content": "Unfinished synthesis sentinel",
                "finish_reason": "length",
                "usage": {"completion_tokens": 8192},
            }

        with patch.object(openrouter, "_query_model_once", cut_short):
            await self.answer()
        # Four council calls, then the synthesis and its permitted continuations.
        self.total = 5 + openrouter.OPENROUTER_MAX_CONTINUATIONS
        self.assertEqual(len(self.calls), self.total)

    async def test_synthesis_length_is_saved_without_final_answer_or_retry(
        self,
    ) -> None:
        await self._complete_with_length_limited_synthesis()

        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "failed", state)
        self.assertIn("output limit", state.error)
        self.assertIsNone(state.retry)
        self.assertIsNone(state.result)
        self.assertEqual(set(state.stages), {"stage1", "stage2"})
        self.assertNotIn("Unfinished synthesis sentinel", state.model_dump_json())
        self.assertNotIn("Unfinished synthesis sentinel", basic_runs.export(self.run))
        saved = basic_runs._record(self.run)["basic_run"]["calls"]["stage3:test/chair"]
        self.assertEqual(saved["reply"]["finish_reason"], "length")
        self.assertEqual(saved["reply"]["content"], "Unfinished synthesis sentinel")
        self.assertEqual(saved["reply"]["usage"], {"completion_tokens": 8192})

        with self.assertRaisesRegex(ValueError, "Retry revision is stale"):
            basic_runs.retry(self.run, saved["attempt"])
        basic_runs.create(self.run, self.request)
        basic_runs.schedule(self.run)
        await self.settle()
        basic_runs.resume(self.run)
        await self.settle()
        self.assertEqual(len(self.calls), self.total)
        self.assertEqual(basic_runs.snapshot(self.run), state)

    async def test_restart_after_saving_synthesis_length_does_not_call_provider(
        self,
    ) -> None:
        await self._complete_with_length_limited_synthesis()
        # Simulate an interruption after the saved reply, before the failure status.
        record = run_admission.get(self.run)
        before = json.dumps(record["basic_run"]["calls"])
        record["basic_run"].update(lifecycle="running", error=None)
        run_admission._write(record)
        await basic_runs.shutdown()
        basic_runs.schedule(self.run)
        await self.settle()

        self.assertEqual(len(self.calls), self.total)
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "failed", state)
        self.assertIn("output limit", state.error)
        self.assertIsNone(state.retry)
        self.assertNotIn("stage3", state.stages)
        after = basic_runs._record(self.run)["basic_run"]["calls"]
        self.assertEqual(json.dumps(after), before)

    async def test_answer_before_owner_release_reschedules_once(self) -> None:
        ready, release = asyncio.Event(), asyncio.Event()
        drive = basic_runs._bounded_drive
        first = True

        async def delayed_release(run: str, capacity: asyncio.Semaphore) -> None:
            nonlocal first
            await drive(run, capacity)
            if first:
                first = False
                ready.set()
                await release.wait()

        with patch.object(basic_runs, "_bounded_drive", delayed_release):
            basic_runs.create(self.run, self.request)
            await asyncio.wait_for(ready.wait(), 2)
            owner = basic_runs._tasks[self.run]
            prompt = basic_runs.snapshot(self.run).pending_prompt
            basic_runs.answer(self.run, str(prompt.instance_id), SKIP)
            release.set()
            await owner
            await asyncio.sleep(0)
            await self.settle()
        self.assert_waiting()
        self.assertEqual(len(self.calls), 2)

    async def test_answer_replay_after_interrupted_handoff_resumes(self) -> None:
        await self.start()
        prompt = basic_runs.snapshot(self.run).pending_prompt
        run_interaction.answer(self.run, str(prompt.instance_id), SKIP)
        basic_runs.answer(self.run, str(prompt.instance_id), SKIP)
        await self.settle()
        self.assert_waiting()
        self.assertEqual(len(self.calls), 2)

    async def test_history_limits_basic_runs_not_all_admission_receipts(self) -> None:
        await self.start()
        # The newest 100 admission receipts need not be basic runs.
        other_runs = [str(uuid4()) for _ in range(100)]
        for run in other_runs:
            run_admission.prepare(run, self.request)
        newest = str(uuid4())
        basic_runs.create(newest, self.request)
        await self.settle()

        self.assertNotIn(
            self.run, [item["run_id"] for item in run_admission.list_receipts(100)]
        )
        self.assertEqual(
            [item["run_id"] for item in basic_runs.history()], [newest, self.run]
        )
        self.assertEqual(self.calls, [])

    async def test_history_omits_large_stage_bodies(self) -> None:
        await self.start()
        storage.update_assistant_message(
            f"cli-{self.run}",
            1,
            {"stage1": [{"model": "test/a", "response": "x" * 400_000}]},
        )
        history = basic_runs.history()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["stages"], {})
        self.assertLess(len(json.dumps(history)), 20_000)
        self.assertEqual(
            len(basic_runs.snapshot(self.run).stages["stage1"][0]["response"]), 400_000
        )

    async def test_history_has_bounded_question_excerpt_without_changing_the_run(
        self,
    ) -> None:
        content = "  Подберите\n  пример\t" + "я" * 100 + " tail marker"
        self.request = self.request.model_copy(update={"content": content})
        await self.start()

        from backend import main

        before = basic_runs.snapshot(self.run)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            unauthorized = await client.get("/api/basic-runs")
            self.assertEqual(unauthorized.status_code, 401)
            self.assertNotIn("Подберите", unauthorized.text)
            response = await client.get(
                "/api/basic-runs", headers={"X-API-Key": main.API_AUTH_KEY}
            )
            response.raise_for_status()
            history = response.json()
        self.assertEqual(len(history), 1)
        metadata = history[0]["provenance"]
        excerpt = metadata["question_excerpt"]
        self.assertEqual(excerpt, ("Подберите пример " + "я" * 100)[:79] + "…")
        self.assertEqual(len(excerpt), 80)
        self.assertNotIn("tail marker", json.dumps(history))
        self.assertEqual(history[0]["lifecycle"], "waiting_input")
        self.assertEqual(basic_runs.snapshot(self.run), before)
        self.assertNotIn("question_excerpt", before.provenance)
        self.assertEqual(run_admission.get(self.run)["request"]["content"], content)
        self.assertFalse(self.calls)

    async def test_inspection_uses_the_saved_council_selection_not_current_settings(
        self,
    ) -> None:
        await self.start()
        selected = {
            "models": ["test/a", "test/b"],
            "backend": "openrouter",
            "negative_enabled": False,
            "deliberation_enabled": False,
            "pairwise_ranking_enabled": config.PAIRWISE_RANKING_ENABLED,
        }
        # Settings are fixed at creation, so they are visible before any call.
        with (
            patch.object(config, "COUNCIL_MODELS", ["other/roster"]),
            patch.object(config, "NEGATIVE_MODE_ENABLED", True),
            patch.object(config, "DELIBERATION_ENABLED", True),
            patch.object(
                config,
                "PAIRWISE_RANKING_ENABLED",
                not selected["pairwise_ranking_enabled"],
            ),
        ):
            state = basic_runs.snapshot(self.run)
            self.assertEqual(state.provenance["council_selection"], selected)
            self.assertNotIn("council_selection", basic_runs.history()[0]["provenance"])
        for _ in range(3):
            await self.answer()
        self.assertEqual(
            basic_runs.snapshot(self.run).provenance["council_selection"], selected
        )

    async def test_damaged_settings_neither_leak_nor_hide_saved_stage_evidence(
        self,
    ) -> None:
        await self.start()
        await self.answer()
        record = run_admission.get(self.run)
        record["basic_run"]["settings"] = {"private": "synthetic-private-provenance"}
        run_admission._write(record)
        state = basic_runs.snapshot(self.run)
        self.assertEqual(len(state.stages["stage1"]), 2)
        self.assertNotIn("synthetic-private-provenance", state.model_dump_json())
        with self.assertRaisesRegex(ValueError, "settings changed"):
            basic_runs.resume(self.run)

    async def test_changed_settings_hold_the_run_and_keep_the_answer(self) -> None:
        await self.start()
        prompt = basic_runs.snapshot(self.run).pending_prompt
        with patch.object(config, "COUNCIL_MODELS", ["test/a", "test/other"]):
            # Said before the user types anything, and again if they answer anyway.
            for attempt in (
                lambda: basic_runs.resume(self.run),
                lambda: basic_runs.answer(self.run, str(prompt.instance_id), SKIP),
            ):
                with self.assertRaisesRegex(ValueError, "COUNCIL_MODELS"):
                    attempt()
        self.assertEqual(self.calls, [])
        basic_runs.resume(self.run)
        await self.settle()
        self.assert_waiting()
        self.assertEqual(sorted(m for _, m in self.calls), ["test/a", "test/b"])

    async def test_updated_workflow_never_reuses_or_repeats_a_saved_call(self) -> None:
        await self.start()
        await self.answer()
        record = run_admission.get(self.run)
        call = record["basic_run"]["calls"]["stage1:test/a"]
        original, call["digest"] = call["digest"], "prompt text of another version"
        run_admission._write(record)
        await self.answer()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "failed")
        self.assertEqual(state.error, run_ledger.DIVERGED)
        self.assertEqual(len(state.stages["stage1"]), 2)
        self.assertEqual(len(self.calls), 2)
        # The matching version can pick the run up again without repeating anything.
        record = run_admission.get(self.run)
        record["basic_run"]["calls"]["stage1:test/a"]["digest"] = original
        run_admission._write(record)
        basic_runs.resume(self.run)
        await self.settle()
        self.assert_waiting()
        self.assertEqual(len(self.calls), 4)

    async def test_failure_lets_a_slower_paid_sibling_finish(self) -> None:
        await self.start()
        self.provider_fails = True
        release = asyncio.Event()

        async def slow_sibling(model: str, *args: Any, **kwargs: Any) -> Any:
            if model == "test/b":
                await release.wait()
            return await self.provider(model, *args, **kwargs)

        with patch.object(openrouter, "_query_model_once", slow_sibling):
            prompt = basic_runs.snapshot(self.run).pending_prompt
            basic_runs.answer(self.run, str(prompt.instance_id), SKIP)
            await self.until(
                lambda: (
                    basic_runs._record(self.run)["basic_run"]["calls"]
                    .get("stage1:test/a", {})
                    .get("error")
                )
            )
            state = basic_runs.snapshot(self.run)
            self.assertEqual(state.lifecycle.value, "running")
            release.set()
            await self.settle()
        self.provider_fails = False
        retry = basic_runs.snapshot(self.run).retry
        self.assertEqual(retry.operation, "stage1:test/a")
        basic_runs.retry(self.run, retry.revision)
        await self.settle()
        self.assertEqual(self.calls.count(("stage1", "test/b")), 1)
        self.assert_waiting()

    async def test_one_consent_covers_every_call_it_names(self) -> None:
        await self.start()
        with patch.object(openrouter, "_query_model_once", self.forbidden):
            await self.answer()
        retry = basic_runs.snapshot(self.run).retry
        self.assertEqual(retry.operation, "stage1:test/a, stage1:test/b")
        basic_runs.retry(self.run, retry.revision)
        await self.settle()
        self.assert_waiting()
        self.assertEqual(len(self.calls), 2)

    async def test_excluding_every_answer_is_refused_before_it_ends_the_run(
        self,
    ) -> None:
        await self.start()
        await self.answer()
        with self.assertRaisesRegex(ValueError, "Keep at least one answer"):
            await self.answer(exclude_responses=["test/a", "test/b"])
        await self.answer(exclude_responses=["test/b"])
        await self.answer()
        self.assertEqual(basic_runs.snapshot(self.run).lifecycle.value, "complete")

    async def test_openrouter_request_is_sent_once_per_consent(self) -> None:
        sent = []

        def unavailable(request: httpx.Request) -> httpx.Response:
            sent.append(json.loads(request.content)["model"])
            return httpx.Response(503, json={"error": {"message": "sensitive"}})

        client = httpx.AsyncClient
        await self.start()
        with (
            patch.object(openrouter, "_query_model_once", REAL_OPENROUTER_REQUEST),
            patch.object(
                httpx,
                "AsyncClient",
                lambda **options: client(
                    transport=httpx.MockTransport(unavailable), **options
                ),
            ),
        ):
            await self.answer()
        self.assertGreater(openrouter.OPENROUTER_MAX_RETRIES, 0)
        self.assertEqual(sorted(sent), ["test/a", "test/b"])
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "needs_retry")
        self.assertNotIn("sensitive", state.model_dump_json())


class EveryStageTests(FakeCouncil):
    ANSWERS = (
        {"refinement_action": "refine_again", "clarifying_answer_0": "Small"},
        {"refinement_action": "use_refined", "refined_prompt": "Edited question"},
        {"domain": "business", "style": "concise", "priority": "clarity"},
        {"exclude_responses": ["test/b"], "gap_concerns": "GAP-CONCERN"},
        {"synthesis_mode": "weighted", "focus_areas": "FOCUS-AREA"},
    )
    CALLS = [
        ("deliberation", "test/a"),
        ("negative_eval", "test/a"),
        ("prompt_refinement", "test/refine"),
        ("prompt_refinement", "test/refine"),
        ("skill_references", "test/router"),
        ("skill_selection", "test/router"),
        ("stage1", "test/a"),
        ("stage1", "test/b"),
        ("stage2", "test/a"),
        ("stage2", "test/b"),
        ("stage3", "test/chair"),
    ]

    def setUp(self) -> None:
        super().setUp()
        self.use_every_stage()
        self.request = self.ask("Question", refine=True)

    async def test_restart_at_every_question_repeats_nothing(self) -> None:
        await self.start()
        for number, responses in enumerate(self.ANSWERS):
            await basic_runs.shutdown()
            basic_runs.resume(self.run)
            await self.settle()
            self.assert_waiting()
            if number == 3:
                # Stage 1 has used the skill; removing it must not change Stage 3.
                skills.delete_skill("ovens")
            await self.answer(**responses)
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.lifecycle.value, "complete", state)
        self.assertEqual(sorted(self.calls), self.CALLS)
        self.assertEqual(
            set(state.stages),
            {"stage1", "negative", "stage2", "deliberation", "stage3"},
        )
        self.assertEqual(state.stages["stage3"]["current"]["mode"], "weighted")
        sent = {
            call: json.dumps(messages)
            for call, messages in zip(self.calls, self.requests)
        }
        self.assertIn("Edited question", sent["stage1", "test/a"])
        self.assertIn("OVEN-SKILL", sent["stage1", "test/a"])
        self.assertIn("GAP-CONCERN", sent["negative_eval", "test/a"])
        self.assertNotIn("stage1 by test/b", sent["stage2", "test/a"])
        for text in ("OVEN-SKILL", "FOCUS-AREA", "deliberation by test/a"):
            self.assertIn(text, sent["stage3", "test/chair"])
        report = basic_runs.export(self.run)
        for text in ("Final answer", "GAP-CONCERN", "deliberation by test/a"):
            self.assertIn(text, report)

    async def test_continuing_never_shows_the_run_going_backwards(self) -> None:
        await self.start()
        for responses in self.ANSWERS[:-1]:
            await self.answer(**responses)
        await basic_runs.shutdown()
        seen = []
        write = run_admission._write

        def watch(record: dict[str, Any]) -> None:
            write(record)
            seen.append(record["basic_run"]["stage"])

        with patch.object(run_admission, "_write", watch):
            await self.answer(**self.ANSWERS[-1])
        order = ["deliberation", "stage3", "complete"]
        self.assertEqual(sorted(set(seen), key=seen.index), order)
        self.assertEqual(seen, sorted(seen, key=order.index))

    async def test_lost_skill_routing_falls_back_without_a_question(self) -> None:
        self.request = self.ask("Which bakery ovens?")
        await self.start()
        prompt = basic_runs.snapshot(self.run).pending_prompt
        self.hold = asyncio.Event()
        basic_runs.answer(self.run, str(prompt.instance_id), SKIP)
        await self.until(lambda: self.calls == [("skill_selection", "test/router")])
        await basic_runs.shutdown()  # Interrupted while the router was working.
        self.hold = None
        basic_runs.resume(self.run)
        await self.settle()
        self.assert_waiting()
        self.assertEqual(self.calls.count(("skill_selection", "test/router")), 1)
        self.assertEqual(self.calls.count(("stage1", "test/a")), 1)

    async def test_agent_failure_is_explained_and_only_it_is_retried(self) -> None:
        self.request = self.ask("Question", negative_prompt="Check costs")
        await self.start()
        real = self.provider

        async def expired_login(model: str, *args: Any, **kwargs: Any) -> Any:
            if (model, kwargs["trace_stage"]) == ("test/b", "deliberation"):
                raise acp_client.AgentError("test/b: Agent login is missing")
            return await real(model, *args, **kwargs)

        with patch.object(acp_client, "query_model", expired_login):
            await self.answer()
            await self.answer()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.retry.operation, "deliberation:test/b")
        self.assertIn("Agent login is missing", state.retry.explanation)
        self.assertEqual(set(state.stages), {"stage1", "negative", "stage2"})
        self.assertEqual(state.stages["negative"]["prompt"], "Check costs")
        self.assertEqual(
            state.provenance["progress"]["deliberation"],
            {"total": 2, "completed": 1, "failed": 0},
        )
        self.assertEqual(
            state.provenance["labels"], {"Response A": "test/a", "Response B": "test/b"}
        )
        self.assertEqual(state.provenance["ranking"], ["test/a", "test/b"])
        before = len(self.calls)
        basic_runs.retry(self.run, state.retry.revision)
        await self.settle()
        self.assertEqual(self.calls[before:], [("deliberation", "test/b")])
        await self.answer()
        self.assertEqual(basic_runs.snapshot(self.run).lifecycle.value, "complete")

    async def test_cli_synthesis_is_recorded_like_any_other_call(self) -> None:
        self.use(MODEL_BACKEND="openrouter", SYNTHESIS_BACKEND="codex")
        self.request = self.ask("Question")
        attempts = []

        async def synthesize(backend: str, artifacts: Any) -> dict[str, Any]:
            attempts.append(run_ledger.active.get() is not None)
            if len(attempts) == 1:
                raise acp_client.AgentError("codex synthesis failed; logs: /tmp/x")
            return {"model": "codex-cli/default", "response": "Final", "workspace": ""}

        self.replace(agent_synthesis, "_synthesize_with_cli", synthesize)
        await self.finish()
        retry = basic_runs.snapshot(self.run).retry
        self.assertEqual(retry.operation, "stage3:codex-cli")
        self.assertIn("codex synthesis failed", retry.explanation)
        basic_runs.retry(self.run, retry.revision)
        await self.settle()
        state = basic_runs.snapshot(self.run)
        self.assertEqual(state.stages["stage3"]["current"]["response"], "Final")
        self.assertEqual(attempts, [True, True])


REAL_OPENROUTER_REQUEST = openrouter._query_model_once
