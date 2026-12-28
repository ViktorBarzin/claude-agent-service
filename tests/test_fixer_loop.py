"""The fixer's in-service ticks (``app.fixer.loop``): a tick when a run ends or
infra's apply marker changes, a sweep otherwise, and one tick at a time."""
import asyncio
import json
import threading
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import main as app_main
from app.fixer import loop as fixer_loop
from app.fixer import tick


@dataclass
class Report:
    ok: bool = True
    in_flight: bool = False


class Ticks:
    """A tick that records when it ran and answers with ``report``."""

    def __init__(self, report=None, raises: Exception | None = None):
        self.report = report or Report()
        self.raises = raises
        self.count = 0
        self.running = 0
        self.overlapped = False

    def __call__(self):
        self.running += 1
        self.overlapped |= self.running > 1
        try:
            self.count += 1
            if self.raises:
                raise self.raises
            return self.report
        finally:
            self.running -= 1


async def _until(what, ok, seconds=10.0):
    deadline = asyncio.get_running_loop().time() + seconds
    while not ok():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.005)


async def _running(loop):
    task = asyncio.create_task(loop.run_forever())
    await asyncio.sleep(0)
    return task


@pytest.mark.asyncio
async def test_the_first_tick_comes_at_once_and_picks_up_what_a_restart_left():
    ticks = Ticks()
    task = await _running(fixer_loop.FixerLoop(ticks, settle=0.01, busy_sweep=60, idle_sweep=60))
    try:
        await _until("the first tick", lambda: ticks.count == 1)
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_a_burst_of_pokes_is_one_tick():
    ticks = Ticks()
    loop = fixer_loop.FixerLoop(ticks, settle=0.05, busy_sweep=60, idle_sweep=60)
    task = await _running(loop)
    try:
        await _until("the first tick", lambda: ticks.count == 1)
        for reason in ("run a ended", "run b ended", "apply marker"):
            loop.poke(reason)
        await _until("a tick", lambda: ticks.count == 2)
        await asyncio.sleep(0.15)
        assert ticks.count == 2
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_a_poke_from_another_thread_starts_a_tick():
    """The apply marker watch runs in its own thread."""
    ticks = Ticks()
    loop = fixer_loop.FixerLoop(ticks, settle=0.01, busy_sweep=60, idle_sweep=60)
    task = await _running(loop)
    try:
        await _until("the first tick", lambda: ticks.count == 1)
        thread = threading.Thread(target=loop.poke, args=("apply marker",))
        thread.start()
        thread.join()
        await _until("a tick", lambda: ticks.count == 2)
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_the_sweep_is_short_while_a_run_is_in_flight_and_long_when_idle():
    busy = Ticks(Report(in_flight=True))
    task = await _running(fixer_loop.FixerLoop(busy, settle=0.0, busy_sweep=0.05, idle_sweep=60))
    try:
        await _until("three ticks with a run in flight", lambda: busy.count >= 3)
    finally:
        task.cancel()

    idle = Ticks(Report(in_flight=False))
    task = await _running(fixer_loop.FixerLoop(idle, settle=0.0, busy_sweep=0.05, idle_sweep=60))
    try:
        await _until("the first tick", lambda: idle.count == 1)
        await asyncio.sleep(0.2)
        assert idle.count == 1
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_a_tick_that_raises_is_logged_and_the_loop_goes_on():
    ticks = Ticks(raises=RuntimeError("forgejo down"))
    loop = fixer_loop.FixerLoop(ticks, settle=0.0, busy_sweep=0.02, idle_sweep=60)
    task = await _running(loop)
    try:
        await _until("two ticks", lambda: ticks.count >= 2)
        assert loop.last_ok is False
        assert loop.last_success == 0.0
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_ticks_never_overlap():
    ticks = Ticks(Report(in_flight=True))
    loop = fixer_loop.FixerLoop(ticks, settle=0.0, busy_sweep=0.001, idle_sweep=60)
    task = await _running(loop)
    try:
        for _ in range(20):
            loop.poke("burst")
            await asyncio.sleep(0.001)
        await _until("several ticks", lambda: ticks.count >= 5)
        assert not ticks.overlapped
    finally:
        task.cancel()


def test_the_metrics_name_the_last_good_tick():
    loop = fixer_loop.FixerLoop(Ticks())
    loop.last_success, loop.last_ok = 1798470000.0, True
    text = loop.metrics()
    assert "fixer_loop_last_success_timestamp_seconds 1798470000\n" in text
    assert "fixer_loop_last_tick_ok 1\n" in text


# --------------------------------------------------------------------------- #
# The apply marker watch.
# --------------------------------------------------------------------------- #
def _event(kind, sha, pending=""):
    return json.dumps({"type": kind, "object": {"metadata": {"name": "infra-last-applied"},
                                                "data": {"sha": sha, "pending": pending}}}).encode()


def _watch(streams):
    """Run watch_apply_marker over ``streams`` (one list of lines per connect)."""
    pokes, stop = [], threading.Event()
    left = list(streams)

    def open_watch():
        if not left:
            stop.set()
            return []
        stream = left.pop(0)
        if isinstance(stream, Exception):
            raise stream
        return stream

    fixer_loop.watch_apply_marker(pokes.append, stop, open_watch=open_watch, reconnect=0)
    return pokes


def test_a_new_apply_pokes_and_the_state_at_start_does_not():
    pokes = _watch([[_event("ADDED", "aaa"), _event("MODIFIED", "bbb"),
                     _event("MODIFIED", "bbb")]])
    assert pokes == ["apply marker: bbb"]


def test_a_change_while_no_watch_was_open_is_seen_on_reconnect():
    """A watch without a resourceVersion starts with the current state."""
    pokes = _watch([[_event("ADDED", "aaa")],
                    OSError("connection reset"),
                    [_event("ADDED", "ccc", pending="tripit")]])
    assert pokes == ["apply marker: ccc"]


def test_a_marker_key_the_verdict_does_not_read_pokes_nothing():
    """Observed live: one apply rewrote the ConfigMap five times, mostly its
    job.* keys, and every write poked the loop."""
    def event(kind, sha, job):
        return json.dumps({"type": kind, "object": {"data": {
            "sha": sha, "pending": "", "job.postmortem-todos": job}}}).encode()
    pokes = _watch([[event("ADDED", "aaa", "1"), event("MODIFIED", "aaa", "2"),
                     event("MODIFIED", "bbb", "2")]])
    assert pokes == ["apply marker: bbb"]


def test_a_stack_left_pending_is_a_change_too():
    pokes = _watch([[_event("ADDED", "aaa"), _event("MODIFIED", "aaa", pending="wifi")]])
    assert pokes == ["apply marker: aaa"]


# --------------------------------------------------------------------------- #
# What pokes the loop.
# --------------------------------------------------------------------------- #
def _finished_process():
    proc = AsyncMock()
    proc.stdout = AsyncMock()
    proc.stdout.__aiter__ = MagicMock(return_value=iter([]))
    proc.stderr = AsyncMock()
    proc.stderr.read = AsyncMock(return_value=b"")
    proc.wait = AsyncMock(return_value=0)
    proc.returncode = 0
    return proc


@pytest.mark.asyncio
@pytest.mark.parametrize("source,pokes", [("fixer", 1), ("fixer-tick", 1), ("beadboard", 0)])
async def test_the_end_of_a_fixer_run_pokes_the_loop(monkeypatch, drain, source, pokes):
    poked = []
    monkeypatch.setattr(fixer_loop, "poke", poked.append)
    with patch("app.main.asyncio.create_subprocess_exec", return_value=_finished_process()), \
            patch("app.main.prepare_workspace", new=AsyncMock(return_value="/tmp/ws")), \
            patch("app.main.cleanup_workspace", new=AsyncMock()):
        job_id = app_main.start_job(app_main.ExecuteRequest(
            prompt="p", agent="issue-responder", metadata={"source": source, "issue": "infra#1"}))
        await drain()
    assert poked == [f"run {job_id} ended"] * pokes


def test_a_tick_drives_in_flight_runs_before_it_drains(monkeypatch):
    """A lock the watch releases frees the repo for the drain in the same tick."""
    order = []
    monkeypatch.setenv("AFK_KILL_SWITCH", "false")
    monkeypatch.setenv("AFK_ALLOWLIST", "infra")
    monkeypatch.setenv("FIXER_FORGEJO_TOKEN", "t")
    monkeypatch.setattr(tick, "build", lambda *a, **k: (None, None, None, None))
    monkeypatch.setattr(tick, "watch", lambda *a, **k: order.append("watch") or ["infra#9: close_success"])
    monkeypatch.setattr(tick, "drain", lambda *a, **k: order.append("drain") or 1)
    report = tick.tick_once("http://localhost:8080", "token")
    assert order == ["watch", "drain"]
    assert report.ok and report.in_flight and report.started == 1


def test_an_idle_tick_reports_nothing_in_flight(monkeypatch):
    monkeypatch.setenv("AFK_KILL_SWITCH", "false")
    monkeypatch.setenv("AFK_ALLOWLIST", "infra")
    monkeypatch.setenv("FIXER_FORGEJO_TOKEN", "t")
    monkeypatch.setattr(tick, "build", lambda *a, **k: (None, None, None, None))
    monkeypatch.setattr(tick, "watch", lambda *a, **k: [])
    monkeypatch.setattr(tick, "drain", lambda *a, **k: 0)
    report = tick.tick_once("http://localhost:8080", "token")
    assert report.ok and not report.in_flight
