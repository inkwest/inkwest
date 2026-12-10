"""
Decouple chat orchestration from the WebSocket connection.

Previously the WS route drove the orchestrator inline (`await ws.send_json(event)`
inside `async for event in orchestrate(...)`), so the generator only advanced
while a client stayed connected. A client navigating to another session closes
the socket, which tore the generator down *before* it persisted the assistant
message — losing the in-flight turn entirely (the user message was already
committed, so you'd come back to a question with no answer).

This runner spawns each turn as a background ``asyncio.Task`` with its OWN DB
session, buffers every emitted event, and fans them out to subscribed sockets.
The task runs to natural completion (and persists) regardless of whether any
client is listening; a client that reconnects mid-turn replays the buffer to
see the in-progress work. Only an explicit user ``stop`` (or session deletion)
cancels it, via ``cancel_event``.

Scope: the registry is in-memory, like ``active_connections`` and the connector
pending-state. That assumes a single replica (Inkwest already runs single-replica
for the same reason). A multi-replica deployment would need to pin a session's
sockets to the replica running its turn, or move the buffer to shared storage.
"""

import asyncio
import contextvars
import logging
import os
import shutil
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import exists, select

from app.core import metrics
from app.core.config import get_settings
from app.core.database import async_session_maker
from app.models.message import Message
from app.services import artifacts, sandbox
from app.services.events import ChatEvent, error_event
from app.services.messages import ARTIFACTS_SUBJECT, save_session_event

logger = logging.getLogger(__name__)

# Pushed to each subscriber queue when the turn ends, so a pump loop knows to stop.
TURN_END = object()

# The abort marker is a one-line transcript summary; full error detail lives in the
# logs. A CLI RuntimeError can embed a stderr tail, so cap what gets persisted.
_ABORT_REASON_MAX = 500

# How long a turn waits for the previous turn's tail (rows written after its `done`).
_PREV_TURN_WAIT_S = 5.0

Orchestrator = Callable[..., AsyncIterator[ChatEvent]]

# Per task: each turn runs in its own task, so the waiver cannot leak to the next turn.
_no_abort_marker: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "inkwest_turn_no_abort_marker", default=False
)


def skip_abort_marker() -> None:
    """Waive the abort marker for the running turn: its error left the transcript as it was.

    Called from inside the orchestrator, which the runner drives in its own task context.
    """
    _no_abort_marker.set(True)


@dataclass
class _Turn:
    session_id: str
    cancel_event: asyncio.Event
    task: asyncio.Task[None] | None = None
    # Every event emitted so far (serialized), so a late subscriber sees the whole turn.
    buffer: list[dict[str, Any]] = field(default_factory=list)
    subscribers: set[asyncio.Queue[Any]] = field(default_factory=set)
    done: bool = False


async def _persist_abort_marker(session_id: str, reason: str | None) -> None:
    """Leave a visible trace of WHY a turn ended abnormally.

    An errored or guard-killed turn keeps its partial content (the orchestrators
    persist it on their error paths), but the terminal error event itself was never
    stored — after a reload the turn ends on a dangling tool call with no cause, so
    viewers blame the last tool (a wedged turn gets misreported as an MCP server
    timing out). Persisted as a ``turn aborted`` session event:
    UI-only by construction (never replayed to the model, excluded from message
    counts/search) and best-effort like every session event. Runs here rather than in
    each orchestrator because the runner is the one place every engine's terminal
    error passes through — streamed agent errors included — and only after the
    generator has fully unwound, so the marker row sorts after the partial content.
    """
    reason = (reason or "unknown error").strip()
    if len(reason) > _ABORT_REASON_MAX:
        reason = reason[: _ABORT_REASON_MAX - 1] + "…"
    try:
        async with async_session_maker() as db:
            await save_session_event(db, session_id, "turn", "aborted", [{"reason": reason}])
    except Exception:  # noqa: BLE001 — the marker must never mask the turn's outcome
        logger.warning("abort_marker_persist_failed", extra={"session_id": session_id})


async def _artifacts_row_exists(session_id: str, artifact_id: str) -> bool:
    """Whether the session holds the ``artifacts`` row of ``artifact_id``, read afresh."""
    async with async_session_maker() as db:
        found = await db.scalar(
            select(
                exists().where(
                    Message.session_id == uuid.UUID(session_id),
                    Message.role == "system",
                    Message.content["type"].as_string() == "session_event",
                    Message.content["subject"].as_string() == ARTIFACTS_SUBJECT,
                    Message.content["artifact_id"].as_string() == artifact_id,
                )
            )
        )
        return bool(found)


async def _record_artifacts(session_id: str, captured: dict[str, Any]) -> None:
    """Persist the turn's ``artifacts`` row; drop the snapshot only when it surely has none.

    Never raises. A live card whose row failed answers 404 and is gone on reload: accepted.
    """
    artifact_id = captured["artifact_id"]
    try:
        async with async_session_maker() as db:
            if await save_session_event(
                db, session_id, ARTIFACTS_SUBJECT, "created", payload=captured
            ):
                return
        # The commit can land and its ack be lost: dropping the files would orphan the row.
        if await _artifacts_row_exists(session_id, artifact_id):
            logger.warning(
                "artifacts_row_written_despite_error",
                extra={"session_id": session_id, "artifact_id": artifact_id},
            )
            return
        # Unrecorded, the snapshot is unreachable yet counts toward the session quota.
        snap = os.path.join(sandbox.session_dir(session_id), artifacts.SNAPSHOT_DIR, artifact_id)
        await asyncio.to_thread(shutil.rmtree, snap, ignore_errors=True)
    except Exception:
        # Unknown outcome (the check itself failed): keep the files rather than risk a 404.
        logger.exception("artifacts_record_failed", extra={"session_id": session_id})


class TurnRunner:
    """Per-session registry of background orchestration turns."""

    def __init__(self) -> None:
        self._turns: dict[str, _Turn] = {}
        # Guards _turns and each turn's buffer/subscribers so emit and subscribe
        # can't race (a subscriber must atomically get the buffer snapshot + the
        # live queue, with no event slipping through the gap).
        self._lock = asyncio.Lock()
        # Per-session futures resolved when a turn starts, so sockets that connected
        # before a turn began can wait for the next one and subscribe to it.
        self._turn_waiters: dict[str, list[asyncio.Future[None]]] = {}

    async def is_active(self, session_id: str) -> bool:
        async with self._lock:
            turn = self._turns.get(session_id)
            return turn is not None and not turn.done

    async def wait_for_turn(self, session_id: str) -> None:
        """Block until a turn is active for the session.

        Returns immediately when one is already running — this closes the
        lost-wakeup race against ``subscribe`` (a turn that starts between a
        caller's ``subscribe``→None and this call). Otherwise it resolves when the
        next turn starts. Lets a passive viewer follow turns that begin after it
        connected (see chat._follow_turns).
        """
        async with self._lock:
            existing = self._turns.get(session_id)
            if existing is not None and not existing.done:
                return
            fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._turn_waiters.setdefault(session_id, []).append(fut)
        try:
            await fut
        finally:
            # If the socket closed before any turn started (await cancelled), drop our
            # future so it can't accumulate on a session that never starts another turn
            # (a left-open shared link is the worst case). start() also pops the list.
            async with self._lock:
                waiters = self._turn_waiters.get(session_id)
                if waiters is not None:
                    try:
                        waiters.remove(fut)
                    except ValueError:
                        pass
                    if not waiters:
                        del self._turn_waiters[session_id]

    async def start(
        self,
        session_id: str,
        orchestrate: Orchestrator,
        orchestrate_kwargs: dict[str, Any],
    ) -> bool:
        """Start a turn unless one is already active for the session.

        Returns True if started, False if a turn is already in progress (one
        active turn per session — the UI disables sending while streaming).
        """
        async with self._lock:
            existing = self._turns.get(session_id)
            if existing is not None and not existing.done:
                return False
            # Still registered after `done` while its tail runs; evicted only on its last step.
            prev_task = existing.task if existing is not None else None
            turn = _Turn(session_id=session_id, cancel_event=asyncio.Event())
            self._turns[session_id] = turn
            # Wake sockets waiting for a turn so their follow loop subscribes to it.
            for fut in self._turn_waiters.pop(session_id, []):
                if not fut.done():
                    fut.set_result(None)
        turn.task = asyncio.create_task(self._run(turn, orchestrate, orchestrate_kwargs, prev_task))
        return True

    async def subscribe(
        self, session_id: str
    ) -> tuple[list[dict[str, Any]], asyncio.Queue[Any]] | None:
        """Attach to an active turn: returns (events so far, live queue) or None."""
        async with self._lock:
            turn = self._turns.get(session_id)
            if turn is None or turn.done:
                return None
            # Accepted trade-off: the queue is unbounded (unlike pubsub's maxsize=64).
            # A turn's event count is bounded by the turn itself, and every event is
            # also kept in turn.buffer for replay, so a slow viewer can be dropped and
            # recover on reconnect rather than us dropping events mid-stream (which would
            # corrupt a live render). Revisit if turns ever stream unbounded output.
            queue: asyncio.Queue[Any] = asyncio.Queue()
            turn.subscribers.add(queue)
            return list(turn.buffer), queue

    async def unsubscribe(self, session_id: str, queue: asyncio.Queue[Any]) -> None:
        async with self._lock:
            turn = self._turns.get(session_id)
            if turn is not None:
                turn.subscribers.discard(queue)

    async def cancel(self, session_id: str) -> None:
        """Request cancellation of the session's active turn (explicit stop / delete)."""
        async with self._lock:
            turn = self._turns.get(session_id)
        if turn is not None:
            turn.cancel_event.set()

    async def _run(
        self,
        turn: _Turn,
        orchestrate: Orchestrator,
        kwargs: dict[str, Any],
        prev_task: asyncio.Task[None] | None = None,
    ) -> None:
        if prev_task is not None and not prev_task.done():
            # The slot frees on `done` (or early in the finally), but the engines write their
            # answer (and we the artifacts row) after it: our user row must sort below them.
            # Bounded, never cancels it.
            _, pending = await asyncio.wait({prev_task}, timeout=_PREV_TURN_WAIT_S)
            if pending:
                logger.warning("turn_previous_tail_slow", extra={"session_id": turn.session_id})
        # chat_turns_total is recorded in the dispatcher (labeled engine+model); here we only
        # track in-flight saturation, duration and errors (engine-agnostic).
        metrics.chat_turns_active.inc()
        started_at = time.monotonic()
        started_ns = time.time_ns()
        # Once per turn, on `done` or in the finally (008-AC12); no workdir without the sandbox.
        capture_pending = get_settings().sandbox_enabled
        captured: dict[str, Any] | None = None
        # Count both a raised exception and an emitted terminal error event (provider API
        # error, max-iterations) — the orchestrators surface those as events, not raises.
        # `abort_reason` doubles as the persisted abort marker's text (see the finally).
        errored = False
        completed = False
        abort_reason: str | None = None
        try:
            # Own DB session: must outlive the request/WS that triggered the turn.
            async with async_session_maker() as db:
                async for event in orchestrate(db=db, cancel_event=turn.cancel_event, **kwargs):
                    if event.type == "error":
                        errored = True
                        abort_reason = event.content or abort_reason
                    elif event.type == "done":
                        completed = True
                        if capture_pending:
                            # Before `done`: the client must hold the card when the turn ends.
                            capture_pending = False
                            captured = await self._capture_artifacts(turn, started_ns, held=True)
                    # Free the slot atomically with emitting the terminal `done` event
                    # (see _emit): a client that sends its next turn the instant it
                    # receives `done` — e.g. flushing a client-side message queue — would
                    # otherwise be rejected by the not-yet-run finally below.
                    await self._emit(turn, event.to_dict(), terminal=event.type == "done")
        except Exception:
            errored = True
            abort_reason = "An unexpected server error occurred"
            logger.exception("Turn failed", extra={"session_id": turn.session_id})
            await self._emit(turn, error_event("An unexpected server error occurred").to_dict())
        finally:
            # Freed here when no `done` came, so the artifact copy no longer delays a queued
            # message; the orchestrator's own tail after `error` still does. Still registered,
            # so the next start() waits for this task and its rows sort after ours.
            async with self._lock:
                turn.done = True
            # A cancelled task means loop teardown: the turn is lost anyway (interrupted-turn
            # flow), don't hold shutdown on file copies.
            task = asyncio.current_task()
            if capture_pending and not (task is not None and task.cancelling()):
                captured = await self._capture_artifacts(turn, started_ns, held=False)
            if captured is not None:
                # The engines write their final answer after yielding `done`: recorded once the
                # orchestrator is exhausted, the card sorts below the answer, and before the
                # abort marker, which stays the last row of an aborted turn.
                await _record_artifacts(turn.session_id, captured)
            if errored and not completed and not _no_abort_marker.get():
                # `not completed`: the CLI orchestrator can yield an error AFTER done (its
                # post-stream process.wait() cap) — a cleanup failure on a finished answer,
                # not an aborted turn. Placed BEFORE eviction/TURN_END so a client that
                # reloads on turn end already finds the marker row. The orchestrator has
                # fully unwound by here, so the marker sorts after the partial rows.
                await _persist_abort_marker(turn.session_id, abort_reason)
            # The dispatcher (same task) has set engine+model by now; default 'unknown' if a
            # turn somehow failed before dispatch.
            engine, model = metrics.turn_engine(), metrics.turn_model()
            metrics.chat_turns_active.dec()
            metrics.turn_duration_seconds.labels(engine=engine, model=model).observe(
                time.monotonic() - started_at
            )
            if errored:
                metrics.turn_errors_total.labels(engine=engine, model=model).inc()
            async with self._lock:
                subscribers = list(turn.subscribers)
                # Evict only if still the current turn (don't clobber a newer one).
                if self._turns.get(turn.session_id) is turn:
                    del self._turns[turn.session_id]
            for queue in subscribers:
                queue.put_nowait(TURN_END)

    async def _capture_artifacts(
        self, turn: _Turn, since_ns: int, *, held: bool
    ) -> dict[str, Any] | None:
        """Snapshot the turn's artifacts and push them live; the row is written later.

        ``held`` tells the client a `done` follows, so it holds the card until the answer is
        built; transport only, never persisted. Never raises: artifacts must not change the
        turn's outcome.
        """
        try:
            # A session delete's rmtree must not interleave with the snapshot's mkdir, which
            # would leave the deleted conversation's files on disk.
            async with sandbox.session_lock(turn.session_id):
                captured = await asyncio.to_thread(artifacts.capture, turn.session_id, since_ns)
            if captured is not None:
                event = ChatEvent(type="artifacts", metadata={**captured, "held": held})
                await self._emit(turn, event.to_dict())
            return captured
        except Exception:
            logger.exception("artifacts_turn_capture_failed", extra={"session_id": turn.session_id})
            return None

    async def _emit(self, turn: _Turn, payload: dict[str, Any], *, terminal: bool = False) -> None:
        async with self._lock:
            turn.buffer.append(payload)
            # Mark the turn done in the SAME lock hold that queues the terminal event, so
            # by the time any client receives `done` the slot is already free and its next
            # turn (e.g. a queued-message flush) won't hit "a response is already in
            # progress". The finally still evicts the turn + sends TURN_END; its `is turn`
            # guard won't clobber a newer turn that started in between.
            if terminal:
                turn.done = True
            subscribers = list(turn.subscribers)
        for queue in subscribers:
            queue.put_nowait(payload)


# Module-level singleton shared by all WS connections.
turn_runner = TurnRunner()
