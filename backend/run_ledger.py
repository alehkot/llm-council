"""Saved external calls for one CLI run, so the council workflow can be replayed.

A CLI run pauses by stopping its workflow and continues by running it again from
the start. Saved replies are returned without calling anyone; a call whose outcome
is unknown stops the run until its user agrees to send it again. Web consultations
have no active ledger, so `call` passes straight through for them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

from .acp_client import AgentError

DIVERGED = (
    "Saved replies no longer match this backend, probably because it was updated "
    "during the run. Nothing was sent again; saved stages are still available."
)
# The workflow has its own fallback for these, so losing one is not worth a question.
_OPTIONAL_STAGES = {"skill_selection", "skill_references", "directions"}


class RunStopped(BaseException):
    """Stop the workflow, for its user or (with an error) for good.

    Not an Exception: the workflow's own fallbacks must never absorb it.
    """

    def __init__(self, error: str | None = None) -> None:
        super().__init__(error)
        self.error = error


class Ledger:
    """One pass over a run's calls. `calls` is shared with `save`, which writes it."""

    def __init__(self, calls: dict[str, dict[str, Any]], save: Callable[[], None]):
        self.calls = calls
        self.save = save
        self.live = False  # False while everything so far came from saved replies.
        self._seen: Counter[str] = Counter()
        self._in_flight = 0
        self._idle = asyncio.Event()
        self._stopping = False

    async def call(
        self,
        stage: str,
        model: str,
        inputs: Any,
        send: Callable[[], Awaitable[Any]],
        billed: bool,
    ) -> Any:
        # A model's calls within one stage are sequential, so position identifies them.
        name = f"{stage}:{model}"
        self._seen[name] += 1
        if self._seen[name] > 1:
            name += f"#{self._seen[name]}"
        digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        saved = self.calls.get(name)
        if saved is not None:
            if saved["digest"] != digest:
                raise RunStopped(DIVERGED)
            if saved["reply"] is not None:
                return _copy(saved["reply"])
            if billed and not saved["consent"]:
                return await self._unavailable(stage)
        if self._stopping:
            raise RunStopped
        record = {
            "digest": digest,
            "attempt": str(uuid4()),
            "ask": billed and stage not in _OPTIONAL_STAGES,
            "consent": False,
            "error": None,
            "reply": None,
        }
        self.calls[name] = record
        self.live = True
        self.save()  # The attempt is durable before anything can be billed.
        self._in_flight += 1
        try:
            record["reply"] = _copy(await send())
            if record["reply"] is None:
                record["error"] = f"{model} returned no usable answer."
        except AgentError as exc:
            record["error"] = str(exc)
        except Exception:
            # Other exception text may carry provider details; never save it.
            record["error"] = f"{model} could not be reached or failed."
        finally:
            self._in_flight -= 1
            if not self._in_flight:
                self._idle.set()
        self.save()
        if record["reply"] is None:
            return await self._unavailable(stage)
        return _copy(record["reply"])

    async def _unavailable(self, stage: str) -> Any:
        if stage in _OPTIONAL_STAGES:
            raise RuntimeError("Optional call did not finish")
        # Let sibling calls start, finish and be saved before stopping the workflow.
        await asyncio.sleep(0)
        while self._in_flight:
            self._idle.clear()
            await self._idle.wait()
        self._stopping = True
        raise RunStopped


active: ContextVar[Ledger | None] = ContextVar("cli_run_ledger", default=None)


async def call(
    stage: str | None,
    model: str,
    inputs: Any,
    send: Callable[[], Awaitable[Any]],
    *,
    billed: bool = True,
) -> Any:
    """Send now, or through the running CLI consultation's ledger if there is one."""
    ledger = active.get()
    if ledger is None:
        return await send()
    return await ledger.call(stage or "call", model, inputs, send, billed)


def _copy(value: Any) -> Any:
    """Give live and replayed replies the same JSON types, detached from the ledger."""
    return json.loads(json.dumps(value))
