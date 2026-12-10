"""Tests for the detached turn runner (orchestration decoupled from the socket)."""

import asyncio
import os
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from app.services import sandbox
from app.services.events import done_event, error_event, text_event, tool_start_event
from app.services.turn_runner import TURN_END, TurnRunner


@asynccontextmanager
async def _fake_session():
    # The runner opens its own DB session; tests don't need a real one.
    yield object()


async def _drain(snapshot, queue):
    """Collect a subscriber's full event stream: replayed buffer + live, until END."""
    events = list(snapshot)
    while True:
        item = await asyncio.wait_for(queue.get(), timeout=2)
        if item is TURN_END:
            return events
        events.append(item)


@pytest.fixture
def runner():
    with (
        patch("app.services.turn_runner.async_session_maker", _fake_session),
        # Hermetic: no test of the runner itself reads a real sandbox workdir.
        patch("app.services.turn_runner.artifacts.capture", return_value=None),
    ):
        yield TurnRunner()


async def test_subscriber_sees_full_stream_without_loss_or_dup(runner):
    release = asyncio.Event()

    async def orchestrate(db, cancel_event, **kwargs):
        yield text_event("hello")
        await release.wait()
        yield tool_start_event("kubectl_get", {"resource": "pods"}, "t1")
        yield done_event()

    assert await runner.start("s1", orchestrate, {}) is True
    sub = await runner.subscribe("s1")
    assert sub is not None
    snapshot, queue = sub
    release.set()

    events = await _drain(snapshot, queue)
    assert [e["type"] for e in events] == ["text_delta", "tool_start", "done"]


async def test_turn_survives_with_no_subscriber_then_evicts(runner):
    """Core of the bug fix: the turn runs to completion even if nobody is listening."""
    ran = asyncio.Event()

    async def orchestrate(db, cancel_event, **kwargs):
        ran.set()
        yield done_event()

    assert await runner.start("s1", orchestrate, {}) is True
    await asyncio.wait_for(ran.wait(), timeout=2)
    # Let the task reach its finally (eviction).
    for _ in range(50):
        if not await runner.is_active("s1"):
            break
        await asyncio.sleep(0.01)
    assert await runner.is_active("s1") is False
    # No active turn -> subscribe returns None (client reloads via GET session).
    assert await runner.subscribe("s1") is None


async def test_one_active_turn_per_session(runner):
    release = asyncio.Event()

    async def orchestrate(db, cancel_event, **kwargs):
        await release.wait()
        yield done_event()

    assert await runner.start("s1", orchestrate, {}) is True
    # Second start while the first is active is rejected.
    assert await runner.start("s1", orchestrate, {}) is False
    release.set()


async def test_slot_frees_on_done_before_finally(runner):
    """Regression: a client that starts its next turn the instant it receives `done`
    (e.g. flushing a client-side message queue) must not be rejected. The slot is
    freed when `done` is emitted, not in the deferred finally — so the next turn
    starts even while the previous turn's task is still winding down."""
    hold = asyncio.Event()

    async def orchestrate(db, cancel_event, **kwargs):
        yield done_event()
        # Keep the turn task alive past `done` so its finally (eviction) hasn't run yet.
        await hold.wait()

    assert await runner.start("s1", orchestrate, {}) is True
    sub = await runner.subscribe("s1")
    assert sub is not None
    snapshot, queue = sub
    seen = list(snapshot)
    while not any(e["type"] == "done" for e in seen):
        seen.append(await asyncio.wait_for(queue.get(), timeout=2))

    # Turn task is still alive (hold not set), yet the slot is already free.
    assert await runner.is_active("s1") is False

    async def orchestrate2(db, cancel_event, **kwargs):
        yield done_event()

    assert await runner.start("s1", orchestrate2, {}) is True
    hold.set()  # release the first turn so its task can finish cleanly


async def test_fan_out_to_multiple_subscribers(runner):
    release = asyncio.Event()

    async def orchestrate(db, cancel_event, **kwargs):
        yield text_event("a")
        await release.wait()
        yield done_event()

    await runner.start("s1", orchestrate, {})
    sub1 = await runner.subscribe("s1")
    sub2 = await runner.subscribe("s1")
    assert sub1 is not None and sub2 is not None
    release.set()

    events1 = await _drain(*sub1)
    events2 = await _drain(*sub2)
    assert [e["type"] for e in events1] == ["text_delta", "done"]
    assert [e["type"] for e in events2] == ["text_delta", "done"]


async def test_cancel_sets_event_and_stops_turn(runner):
    async def orchestrate(db, cancel_event, **kwargs):
        yield text_event("working")
        while not cancel_event.is_set():
            await asyncio.sleep(0.01)
        yield done_event(stopped=True)

    await runner.start("s1", orchestrate, {})
    sub = await runner.subscribe("s1")
    assert sub is not None
    await runner.cancel("s1")

    events = await _drain(*sub)
    assert events[-1]["type"] == "done"
    assert events[-1]["metadata"]["stopped"] is True
    assert await runner.is_active("s1") is False


async def test_orchestrator_error_emits_error_event(runner):
    async def orchestrate(db, cancel_event, **kwargs):
        yield text_event("before boom")
        raise RuntimeError("boom")

    await runner.start("s1", orchestrate, {})
    sub = await runner.subscribe("s1")
    assert sub is not None
    events = await _drain(*sub)
    assert events[-1]["type"] == "error"
    assert events[-1]["is_error"] is True


async def test_error_event_persists_abort_marker(runner):
    """A turn ending on a terminal error event leaves a 'turn aborted' session event
    carrying the error text — otherwise a reloaded/shared view ends on a dangling tool
    call with no cause and viewers blame the last tool."""

    async def orchestrate(db, cancel_event, **kwargs):
        yield text_event("partial")
        yield error_event("Request timed out: agent made no progress for 900s")

    marker = AsyncMock()
    with patch("app.services.turn_runner.save_session_event", marker):
        await runner.start("s1", orchestrate, {})
        sub = await runner.subscribe("s1")
        assert sub is not None
        await _drain(*sub)  # TURN_END arrives after the marker persist in the finally

    marker.assert_awaited_once_with(
        ANY,
        "s1",
        "turn",
        "aborted",
        [{"reason": "Request timed out: agent made no progress for 900s"}],
    )


async def test_orchestrator_crash_persists_abort_marker(runner):
    async def orchestrate(db, cancel_event, **kwargs):
        yield text_event("before boom")
        raise RuntimeError("boom")

    marker = AsyncMock()
    with patch("app.services.turn_runner.save_session_event", marker):
        await runner.start("s1", orchestrate, {})
        sub = await runner.subscribe("s1")
        assert sub is not None
        events = await _drain(*sub)

    assert events[-1]["type"] == "error"
    marker.assert_awaited_once_with(
        ANY, "s1", "turn", "aborted", [{"reason": "An unexpected server error occurred"}]
    )


async def test_done_then_error_persists_no_marker(runner):
    """The CLI orchestrator can yield an error AFTER done (post-stream process.wait()
    cap): a cleanup failure on a finished answer must not stamp the completed turn
    with a durable 'Turn aborted' marker."""

    async def orchestrate(db, cancel_event, **kwargs):
        yield text_event("full answer")
        yield done_event()
        yield error_event("Request timed out: process did not exit")

    marker = AsyncMock()
    with patch("app.services.turn_runner.save_session_event", marker):
        await runner.start("s1", orchestrate, {})
        sub = await runner.subscribe("s1")
        assert sub is not None
        await _drain(*sub)

    marker.assert_not_awaited()


async def test_stopped_done_persists_no_marker(runner):
    """A user Stop is a deliberate, legible end — no abort marker (same for clean done)."""

    async def orchestrate(db, cancel_event, **kwargs):
        yield text_event("fine")
        yield done_event(stopped=True)

    marker = AsyncMock()
    with patch("app.services.turn_runner.save_session_event", marker):
        await runner.start("s1", orchestrate, {})
        sub = await runner.subscribe("s1")
        assert sub is not None
        await _drain(*sub)

    marker.assert_not_awaited()


async def test_abort_marker_reason_truncated(runner):
    """The marker is a one-line summary — a stderr-tail-sized error is capped."""

    async def orchestrate(db, cancel_event, **kwargs):
        yield error_event("x" * 2000)

    marker = AsyncMock()
    with patch("app.services.turn_runner.save_session_event", marker):
        await runner.start("s1", orchestrate, {})
        sub = await runner.subscribe("s1")
        assert sub is not None
        await _drain(*sub)

    reason = marker.await_args.args[4][0]["reason"]
    assert len(reason) == 500
    assert reason.endswith("…")


# --- artifacts capture (spec 008) -------------------------------------------------

CAPTURED = {
    "artifact_id": "a" * 32,
    "files": [{"name": "report.html", "content_type": "text/html; charset=utf-8", "size": 3}],
}


@pytest.fixture
def capture(runner):
    """Sandbox on, capture finds one file; the session-event writer is recorded."""
    mock = MagicMock(return_value=CAPTURED)
    save = AsyncMock(return_value=True)
    with (
        patch(
            "app.services.turn_runner.get_settings",
            return_value=SimpleNamespace(sandbox_enabled=True),
        ),
        patch("app.services.turn_runner.artifacts.capture", mock),
        patch("app.services.turn_runner.save_session_event", save),
    ):
        yield SimpleNamespace(capture=mock, save=save)


async def _run_turn(runner, orchestrate):
    assert await runner.start("s1", orchestrate, {}) is True
    sub = await runner.subscribe("s1")
    assert sub is not None
    return await _drain(*sub)


def _artifact_saves(save):
    return [c for c in save.await_args_list if c.args[2] == "artifacts"]


async def test_done_turn_captures_once_before_done(runner, capture):
    """008-AC11/AC13, 008-AC1 (backend half): one capture from the turn start, one row, the
    live event before `done`; the row is written after the engine's own post-`done` answer
    row, without delaying `done`."""
    writes: list[str] = []
    finish = asyncio.Event()

    async def record(*args, **kwargs):
        writes.append("artifacts")
        return True

    capture.save.side_effect = record

    async def orchestrate(db, cancel_event, **kwargs):
        yield text_event("here is your report")
        yield done_event()
        # Every engine persists its final answer once `done` is out.
        await asyncio.wait_for(finish.wait(), timeout=2)
        writes.append("answer")

    before = time.time_ns()
    assert await runner.start("s1", orchestrate, {}) is True
    sub = await runner.subscribe("s1")
    assert sub is not None
    snapshot, queue = sub
    events = list(snapshot)
    while not any(e["type"] == "done" for e in events):
        events.append(await asyncio.wait_for(queue.get(), timeout=2))
    # `done` reached the subscriber while the engine is still busy: nothing written yet.
    assert writes == []
    finish.set()
    events = await _drain(events, queue)

    capture.capture.assert_called_once()
    session_id, since_ns = capture.capture.call_args.args
    assert session_id == "s1" and before <= since_ns <= time.time_ns()
    capture.save.assert_awaited_once_with(ANY, "s1", "artifacts", "created", payload=CAPTURED)
    assert writes == ["answer", "artifacts"]
    assert [e["type"] for e in events] == ["text_delta", "artifacts", "done"]
    # `held`: a `done` follows; transport only, the row keeps the bare payload.
    assert events[1]["metadata"] == {**CAPTURED, "held": True}


async def _yields_error(db, cancel_event, **kwargs):
    yield text_event("partial")
    yield error_event("provider exploded")


async def _raises(db, cancel_event, **kwargs):
    yield text_event("partial")
    raise RuntimeError("boom")


async def _done_then_error(db, cancel_event, **kwargs):
    yield done_event()
    yield error_event("Request timed out: process did not exit")


async def _error_then_done(db, cancel_event, **kwargs):
    # The CLI closes a stream error with its own `done` (orchestrator_cli).
    yield text_event("partial")
    yield error_event("stream broke")
    yield done_event()


@pytest.mark.parametrize(
    "orchestrate", [_yields_error, _raises, _done_then_error, _error_then_done]
)
async def test_failed_turn_still_captures_once(runner, capture, orchestrate):
    """008-AC12: an errored or crashed turn captures what it wrote, exactly once — also when
    the CLI yields an error after its `done`, or a `done` after its error."""
    events = await _run_turn(runner, orchestrate)
    has_done = orchestrate in (_done_then_error, _error_then_done)

    capture.capture.assert_called_once()
    assert len(_artifact_saves(capture.save)) == 1
    # Key set, not equality: the mock hands back CAPTURED itself, so a leak would mutate it.
    assert set(_artifact_saves(capture.save)[0].kwargs["payload"]) == {"artifact_id", "files"}
    live = [e for e in events if e["type"] == "artifacts"]
    assert len(live) == 1
    # Captured at `done` (held) or in the finally after the error, with no `done` to come.
    assert live[0]["metadata"]["held"] is has_done
    if not has_done:
        # The abort marker stays the last row of an aborted turn.
        assert [c.args[2] for c in capture.save.await_args_list] == ["artifacts", "turn"]


async def test_cancelled_turn_captures_once(runner, capture):
    """008-AC12: a user stop still captures the files written before it."""
    started = asyncio.Event()

    async def orchestrate(db, cancel_event, **kwargs):
        started.set()
        await asyncio.wait_for(cancel_event.wait(), timeout=2)
        yield done_event(stopped=True)

    assert await runner.start("s1", orchestrate, {}) is True
    sub = await runner.subscribe("s1")
    assert sub is not None
    await asyncio.wait_for(started.wait(), timeout=2)
    await runner.cancel("s1")
    events = await _drain(*sub)

    capture.capture.assert_called_once()
    assert [e["type"] for e in events] == ["artifacts", "done"]
    assert events[0]["metadata"]["held"] is True


async def test_cancelled_task_skips_capture(runner, capture):
    """A cancelled turn task is loop teardown: shutdown is not held on a capture."""
    started = asyncio.Event()

    async def orchestrate(db, cancel_event, **kwargs):
        started.set()
        await asyncio.sleep(10)
        yield done_event()

    assert await runner.start("s1", orchestrate, {}) is True
    await asyncio.wait_for(started.wait(), timeout=2)
    task = runner._turns["s1"].task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)

    capture.capture.assert_not_called()


async def test_cancelled_task_still_records_a_captured_snapshot(runner, capture):
    """The live card already went out: its row is written even if the task dies in the tail."""

    async def orchestrate(db, cancel_event, **kwargs):
        yield done_event()
        await asyncio.sleep(10)

    assert await runner.start("s1", orchestrate, {}) is True
    sub = await runner.subscribe("s1")
    assert sub is not None
    snapshot, queue = sub
    events = list(snapshot)
    while not any(e["type"] == "done" for e in events):
        events.append(await asyncio.wait_for(queue.get(), timeout=2))
    task = runner._turns["s1"].task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)

    assert len(_artifact_saves(capture.save)) == 1


async def test_nothing_captured_means_no_row_and_no_event(runner, capture):
    capture.capture.return_value = None

    async def orchestrate(db, cancel_event, **kwargs):
        yield done_event()

    events = await _run_turn(runner, orchestrate)

    capture.capture.assert_called_once()
    capture.save.assert_not_awaited()
    assert [e["type"] for e in events] == ["done"]


async def test_sandbox_off_never_captures(runner, capture):
    """008-AC13: no workdir without the sandbox, so no capture."""

    async def orchestrate(db, cancel_event, **kwargs):
        yield error_event("boom")

    with patch(
        "app.services.turn_runner.get_settings",
        return_value=SimpleNamespace(sandbox_enabled=False),
    ):
        await _run_turn(runner, orchestrate)

    capture.capture.assert_not_called()
    assert _artifact_saves(capture.save) == []


@pytest.mark.parametrize("broken", ["capture", "save"])
async def test_failing_capture_never_breaks_the_turn(runner, capture, broken):
    getattr(capture, broken).side_effect = RuntimeError("disk on fire")

    async def orchestrate(db, cancel_event, **kwargs):
        yield text_event("answer")
        yield done_event()

    events = await _run_turn(runner, orchestrate)

    # The live card goes out before the row is attempted; a failed row only loses the reload.
    assert [e["type"] for e in events] == (
        ["text_delta", "artifacts", "done"] if broken == "save" else ["text_delta", "done"]
    )
    assert [c.args[2] for c in capture.save.await_args_list] == (
        ["artifacts"] if broken == "save" else []
    )


@pytest.fixture
def sessions_root(tmp_path):
    with patch(
        "app.services.sandbox.get_settings",
        return_value=SimpleNamespace(sandbox_sessions_root=str(tmp_path)),
    ):
        yield tmp_path


def _snapshot(root, artifact_id=CAPTURED["artifact_id"]):
    return root / "s1" / "artifacts" / artifact_id


def _write_snapshot(root):
    def snapshot(session_id, since_ns):
        _snapshot(root).mkdir(parents=True)
        (_snapshot(root) / "report.html").write_text("<p>")
        return CAPTURED

    return snapshot


@pytest.mark.parametrize("row_exists", [False, True])
async def test_unrecorded_capture_is_dropped(runner, capture, sessions_root, row_exists):
    """A snapshot with no row is unreachable yet eats the session quota: dropped, with no second
    event. A write that raised although its commit landed keeps the files its row serves."""
    capture.capture.side_effect = _write_snapshot(sessions_root)
    capture.save.return_value = False

    async def orchestrate(db, cancel_event, **kwargs):
        yield done_event()

    with patch(
        "app.services.turn_runner._artifacts_row_exists", AsyncMock(return_value=row_exists)
    ) as exists:
        events = await _run_turn(runner, orchestrate)

    exists.assert_awaited_once_with("s1", CAPTURED["artifact_id"])
    assert [e["type"] for e in events] == ["artifacts", "done"]
    assert _snapshot(sessions_root).exists() is row_exists


async def test_unknown_write_outcome_keeps_the_snapshot(runner, capture, sessions_root):
    """The existence check failing leaves the outcome unknown: never delete on a guess."""
    capture.capture.side_effect = _write_snapshot(sessions_root)
    capture.save.return_value = False

    async def orchestrate(db, cancel_event, **kwargs):
        yield done_event()

    with patch(
        "app.services.turn_runner._artifacts_row_exists",
        AsyncMock(side_effect=RuntimeError("db gone")),
    ):
        await _run_turn(runner, orchestrate)

    assert _snapshot(sessions_root).exists()


async def test_delete_during_capture_leaves_no_files(runner, capture, sessions_root):
    """A conversation deleted while its turn captures: the capture and the teardown's rmtree
    run one after the other, so no snapshot outlives the deleted session dir."""
    entered, release = threading.Event(), threading.Event()

    def slow_snapshot(session_id, since_ns):
        entered.set()
        assert release.wait(timeout=5)
        _snapshot(sessions_root).mkdir(parents=True)
        (_snapshot(sessions_root) / "report.html").write_text("<p>")
        return CAPTURED

    capture.capture.side_effect = slow_snapshot
    (sessions_root / "s1" / "workdir").mkdir(parents=True)

    async def orchestrate(db, cancel_event, **kwargs):
        yield done_event()

    with patch("app.services.sandbox._remove_pair", AsyncMock()):
        assert await runner.start("s1", orchestrate, {}) is True
        sub = await runner.subscribe("s1")
        assert sub is not None
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set()
        delete = asyncio.create_task(sandbox.teardown("s1"))
        await asyncio.sleep(0.05)  # an unserialized teardown finishes its rmtree here
        release.set()
        await asyncio.wait_for(delete, timeout=5)
        await _drain(*sub)

    assert not os.path.exists(sandbox.session_dir("s1"))


async def test_capture_does_not_deadlock_on_the_sandbox_lease(runner, capture, sessions_root):
    """Orchestrators lease the sandbox (lock held only inside ensure/release, never across a
    yield): a capture taking the same lock at `done` must not wait on the turn itself."""
    sb = sandbox.Sandbox(
        session_id="s1", conv="c", proxy="p", int_net="i", ext_net="e", last_used=0.0
    )

    async def orchestrate(db, cancel_event, **kwargs):
        await sandbox.ensure("s1")
        try:
            yield done_event()
        finally:
            await sandbox.release("s1")

    with (
        patch("app.services.sandbox.provision", AsyncMock(return_value=sb)),
        patch.dict(sandbox._sandboxes, {}),
    ):
        events = await asyncio.wait_for(_run_turn(runner, orchestrate), timeout=5)

    assert [e["type"] for e in events] == ["artifacts", "done"]
    assert sb.in_use == 0


async def _await_done(runner, session_id):
    sub = await runner.subscribe(session_id)
    assert sub is not None
    snapshot, queue = sub
    events = list(snapshot)
    while not any(e["type"] == "done" for e in events):
        events.append(await asyncio.wait_for(queue.get(), timeout=2))


async def test_next_turn_writes_after_the_previous_tail(runner, capture):
    """The slot frees on `done`, but the engine's answer and the artifacts row come after it:
    a queued message started on `done` must not write its user row above them."""
    writes: list[str] = []
    release = asyncio.Event()

    async def record(*args, **kwargs):
        writes.append("artifacts")
        return True

    capture.save.side_effect = record

    async def turn1(db, cancel_event, **kwargs):
        yield done_event()
        await asyncio.wait_for(release.wait(), timeout=2)
        writes.append("answer1")

    async def turn2(db, cancel_event, **kwargs):
        writes.append("user2")
        yield done_event()

    assert await runner.start("s1", turn1, {}) is True
    await _await_done(runner, "s1")
    assert await runner.start("s1", turn2, {}) is True
    await asyncio.sleep(0.05)  # an unordered turn 2 writes its user row here
    release.set()
    for _ in range(200):
        if len(writes) == 4:
            break
        await asyncio.sleep(0.01)

    assert writes == ["answer1", "artifacts", "user2", "artifacts"]


async def test_error_frees_the_slot_before_a_slow_capture(runner, capture):
    """A turn ending on `error` captures in its finally: the client's queue flush, sent on
    `error`, must start at once, yet its user row sorts after the artifacts row and the abort
    marker; the old turn's subscriber still gets `error`, `artifacts`, then TURN_END."""
    writes: list[str] = []
    captured = capture.capture.return_value

    def slow_capture(*args):
        time.sleep(0.3)  # runs in a worker thread, like the real copies
        return captured

    capture.capture.side_effect = slow_capture

    async def record(db, session_id, subject, *args, **kwargs):
        writes.append(subject)
        return True

    capture.save.side_effect = record

    async def turn2(db, cancel_event, **kwargs):
        writes.append("user2")
        yield done_event()

    assert await runner.start("s1", _yields_error, {}) is True
    sub = await runner.subscribe("s1")
    assert sub is not None
    snapshot, queue = sub
    events = list(snapshot)
    while not any(e["type"] == "error" for e in events):
        events.append(await asyncio.wait_for(queue.get(), timeout=2))

    assert await runner.start("s1", turn2, {}) is True
    events = await _drain(events, queue)

    assert [e["type"] for e in events] == ["text_delta", "error", "artifacts"]
    assert events[-1]["metadata"]["held"] is False
    for _ in range(200):
        if "user2" in writes:
            break
        await asyncio.sleep(0.01)
    assert writes[:3] == ["artifacts", "turn", "user2"]


async def test_next_turn_does_not_wait_forever_on_a_stuck_tail(runner, capture):
    """The wait is bounded: a wedged tail delays the next turn, never blocks it."""
    stuck = asyncio.Event()

    async def turn1(db, cancel_event, **kwargs):
        yield done_event()
        await asyncio.wait_for(stuck.wait(), timeout=5)

    async def turn2(db, cancel_event, **kwargs):
        yield text_event("second")
        yield done_event()

    with patch("app.services.turn_runner._PREV_TURN_WAIT_S", 0.05):
        assert await runner.start("s1", turn1, {}) is True
        await _await_done(runner, "s1")
        assert await runner.start("s1", turn2, {}) is True
        sub = await runner.subscribe("s1")
        assert sub is not None
        events = await asyncio.wait_for(_drain(*sub), timeout=2)
    stuck.set()

    assert [e["type"] for e in events] == ["text_delta", "artifacts", "done"]
