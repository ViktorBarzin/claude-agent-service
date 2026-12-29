"""The alert fixer's tick against fake clients: dispatch, lost and failed jobs,
silences, escalations, and a loop that survives its own errors."""
import asyncio
import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from app.alert_fixer import loop
from app.alert_fixer.config import AlertFixerConfig
from app.alert_fixer.loop import JobView, Ports, final_text, observe, tick
from app.alert_fixer.state import PendingEscalation, State, StateStore
from app.alert_fixer.transitions import JobFailed, JobFinished, JobLost, JobRunning

CFG = AlertFixerConfig(enabled=True, interval_seconds=1, prometheus_url="http://prom",
                       loki_url="http://loki", alertmanager_url="http://am",
                       notify_url="http://notify")
NOW = 1_800_000_000.0


def labels(name: str, instance: str = "n1") -> dict[str, str]:
    return {"alertname": name, "severity": "critical", "instance": instance}


class FakeHttp:
    """Prometheus, Loki, Alertmanager and the notify adapter, in memory."""

    def __init__(self) -> None:
        self.firing: list[dict[str, str]] = []
        self.off: list[str] = []
        self.down: set[str] = set()
        self.silences: list[Mapping[str, object]] = []
        self.silence_error: Exception | None = None

    def get_json(self, url: str) -> object:
        for host in self.down:
            if url.startswith(host):
                raise OSError(f"{host} down")
        if url.startswith("http://am/api/v2/alerts"):
            return [{"labels": a, "status": {"state": "active", "silencedBy": [], "inhibitedBy": []}}
                    for a in self.firing]
        if url == "http://prom/api/v1/alerts":
            return {"status": "success",
                    "data": {"alerts": [{"state": "firing", "labels": a} for a in self.firing]}}
        if url == "http://loki/prometheus/api/v1/alerts":
            return {"status": "success", "data": {"alerts": []}}
        if url == "http://notify/agent-off":
            return {"off": self.off}
        raise AssertionError(f"unexpected GET {url}")

    def post_json(self, url: str, body: Mapping[str, object]) -> object:
        assert url == "http://am/api/v2/silences"
        if self.silence_error is not None:
            raise self.silence_error
        self.silences.append(body)
        return {"silenceID": f"sil-{len(self.silences)}"}


class FakeJobs:
    def __init__(self) -> None:
        self.started: list[tuple[str, str]] = []
        self.views: dict[str, JobView] = {}
        self.full = False

    def start(self, prompt: str, run_id: str) -> str:
        if self.full:
            raise RuntimeError("queue full")
        job_id = f"job{len(self.started) + 1}"
        self.started.append((prompt, run_id))
        self.views[job_id] = JobView(status="queued")
        return job_id

    def lookup(self, job_id: str) -> JobView | None:
        return self.views.get(job_id)


class Harness:
    def __init__(self) -> None:
        self.http = FakeHttp()
        self.jobs = FakeJobs()
        self.escalations: list[bytes] = []
        self.escalate_calls = 0
        self.escalate_error: Exception | None = None
        self.busy = False
        self.busy_checks = 0
        self.held: list[str] = []
        self.saved: list[State] = []
        self.now = NOW
        self.ids = 0
        self.state = State()

    def escalate(self, payload: bytes) -> str:
        self.escalate_calls += 1
        if self.escalate_error is not None:
            raise self.escalate_error
        self.escalations.append(payload)
        return f"https://t3/thread/{len(self.escalations)}"

    def infra_busy(self) -> bool:
        self.busy_checks += 1
        return self.busy

    def new_id(self) -> str:
        self.ids += 1
        return f"{self.ids:012x}"

    def ports(self) -> Ports:
        return Ports(http=self.http, jobs=self.jobs, escalate=self.escalate,
                     infra_busy=self.infra_busy, held=lambda: list(self.held),
                     save=self.saved.append,
                     clock=lambda: self.now, new_id=self.new_id)

    async def tick(self, advance: float = 120.0) -> State:
        self.state = await tick(self.state, CFG, self.ports())
        self.now += advance
        return self.state

    def finish(self, job_id: str, *verdicts: dict[str, object]) -> None:
        text = "```alert-fixer-verdict\n" + json.dumps({"verdicts": list(verdicts)}) + "\n```"
        line = json.dumps({"type": "result", "result": text})
        self.jobs.views[job_id] = JobView(status="completed", output=[line], exit_code=0)


@pytest.fixture
def h() -> Harness:
    return Harness()


# --------------------------------------------------------------- dispatch #
@pytest.mark.asyncio
async def test_a_firing_alert_starts_a_run_with_its_prompt(h: Harness) -> None:
    h.http.firing = [labels("DiskFull")]
    s = await h.tick()
    assert len(h.jobs.started) == 1
    prompt, run_id = h.jobs.started[0]
    assert "DiskFull" in prompt and run_id in prompt
    assert s.run is not None and s.run.job_id == "job1" and s.run.run_id == run_id
    assert s.records["DiskFull"].state == "running"
    assert h.saved[-1] == s
    assert s.last_run_start == NOW


@pytest.mark.asyncio
async def test_nothing_firing_starts_nothing_and_asks_no_one(h: Harness) -> None:
    await h.tick()
    assert h.jobs.started == [] and h.busy_checks == 0
    assert h.state.last_poll_success == NOW


@pytest.mark.asyncio
async def test_a_full_queue_is_retried_next_tick(h: Harness) -> None:
    h.http.firing = [labels("DiskFull")]
    h.jobs.full = True
    s = await h.tick()
    assert s.run is not None and s.run.job_id is None
    h.jobs.full = False
    s = await h.tick()
    assert s.run is not None and s.run.job_id == "job1"
    assert len(h.jobs.started) == 1


@pytest.mark.asyncio
async def test_a_run_waits_while_the_issue_fixer_holds_infra(h: Harness) -> None:
    h.http.firing = [labels("DiskFull")]
    h.busy = True
    s = await h.tick()
    assert h.jobs.started == [] and s.run is None
    assert s.records["DiskFull"].state == "queued"
    h.busy = False
    await h.tick()
    assert len(h.jobs.started) == 1


@pytest.mark.asyncio
async def test_one_run_at_a_time(h: Harness) -> None:
    h.http.firing = [labels("A")]
    await h.tick()
    h.http.firing = [labels("A"), labels("B")]
    s = await h.tick()
    assert len(h.jobs.started) == 1
    assert s.records["B"].state == "queued"


@pytest.mark.asyncio
async def test_a_failed_poll_changes_no_record(h: Harness) -> None:
    h.http.firing = [labels("A")]
    h.busy = True
    before = await h.tick()
    h.http.down = {"http://am"}
    after = await h.tick()
    assert after.records == before.records
    assert after.last_poll_success == NOW


@pytest.mark.asyncio
async def test_the_off_list_keeps_its_last_good_copy(h: Harness) -> None:
    h.http.off = ["A"]
    h.http.firing = [labels("A")]
    await h.tick()
    h.http.down = {"http://notify"}
    s = await h.tick()
    assert s.off == ["A"]
    assert h.jobs.started == []


# ------------------------------------------------------------- job results #
@pytest.mark.asyncio
async def test_a_lost_job_is_started_again_under_the_same_run(h: Harness) -> None:
    h.http.firing = [labels("A")]
    s = await h.tick()
    assert s.run is not None
    run_id = s.run.run_id
    h.jobs.views.clear()  # the pod restarted
    s = await h.tick()
    assert [r for _, r in h.jobs.started] == [run_id, run_id]
    assert s.run is not None and s.run.job_id == "job2" and s.run.lost_attempts == 1
    assert s.records["A"].failed_runs == 0
    assert s.runs_total == {"lost": 1}


@pytest.mark.asyncio
async def test_a_job_that_errors_counts_as_failed_and_runs_again(h: Harness) -> None:
    h.http.firing = [labels("A")]
    await h.tick()
    h.jobs.views["job1"] = JobView(status="timeout")
    s = await h.tick()
    assert s.records["A"].failed_runs == 1
    assert s.records["A"].history[-1].verdict == "run_failed"
    assert len(h.jobs.started) == 2  # queued again and taken by a new run
    assert s.run is not None and s.run.job_id == "job2"
    assert s.runs_total == {"failed": 1}


@pytest.mark.asyncio
async def test_two_failed_runs_escalate_over_ssh(h: Harness) -> None:
    h.http.firing = [labels("A")]
    await h.tick()
    h.jobs.views["job1"] = JobView(status="error", error="boom")
    await h.tick()
    h.jobs.views["job2"] = JobView(status="failed", exit_code=1, stderr="crash")
    s = await h.tick()
    assert s.records["A"].state == "escalated"
    assert len(h.escalations) == 1
    payload = json.loads(h.escalations[0])
    assert payload["title"] == "Alert fixer: A"
    assert "2 runs in a row failed" in payload["body"]
    assert s.records["A"].escalation_link == "https://t3/thread/1"
    assert s.escalations_total == {"ok": 1}


@pytest.mark.asyncio
async def test_a_silenced_verdict_creates_the_silence(h: Harness) -> None:
    h.http.firing = [labels("A")]
    await h.tick()
    h.finish("job1", {"alertname": "A", "verdict": "silenced", "summary": "isp", "silence": {
        "matchers": [{"name": "alertname", "value": "A", "isEqual": True, "isRegex": False}],
        "days": 2, "reason": "ISP outage"}})
    s = await h.tick()
    assert len(h.http.silences) == 1
    body = h.http.silences[0]
    assert body["createdBy"] == "alert-fixer"
    assert s.records["A"].state == "watching"
    assert s.records["A"].silence_id == "sil-1"
    assert s.pending_silences == []


@pytest.mark.asyncio
async def test_a_silence_alertmanager_refuses_is_retried_then_escalated(h: Harness) -> None:
    h.http.firing = [labels("A")]
    await h.tick()
    h.finish("job1", {"alertname": "A", "verdict": "silenced", "silence": {
        "matchers": [{"name": "alertname", "value": "A"}], "days": 2, "reason": "ISP"}})
    h.http.silence_error = OSError("am down")
    await h.tick()
    await h.tick()
    assert h.escalations == []
    s = await h.tick()
    assert s.records["A"].state == "escalated"
    assert "silence not created" in json.loads(h.escalations[0])["body"]


@pytest.mark.asyncio
async def test_stuck_escalates_with_the_runs_own_id_and_final_text(h: Harness) -> None:
    h.http.firing = [labels("A")]
    s = await h.tick()
    assert s.run is not None
    run_id = s.run.run_id
    h.finish("job1", {"alertname": "A", "verdict": "stuck", "question": "Buy a disk?"})
    s = await h.tick()
    payload = json.loads(h.escalations[0])
    assert payload["run_id"] == run_id
    assert "Buy a disk?" in payload["body"]
    assert "alert-fixer-verdict" in payload["body"]


@pytest.mark.asyncio
async def test_a_failed_escalation_is_retried_after_its_wait(h: Harness) -> None:
    h.http.firing = [labels("A")]
    await h.tick()
    h.finish("job1", {"alertname": "A", "verdict": "stuck", "question": "q"})
    h.escalate_error = RuntimeError("ssh: connect refused")
    s = await h.tick()
    assert len(s.pending_escalations) == 1 and s.escalations_total == {"failed": 1}
    h.escalate_error = None
    s = await h.tick()  # 2 min later: inside the 4 min wait
    assert len(s.pending_escalations) == 1
    s = await h.tick()
    assert s.pending_escalations == []
    assert s.records["A"].escalation_link == "https://t3/thread/1"
    assert s.escalations_total == {"failed": 1, "ok": 1}


# ------------------------------------------------------------ disk breaker #
@pytest.mark.asyncio
async def test_an_open_breaker_starts_no_run(h: Harness) -> None:
    h.held = ["DevvmIOStalled"]
    h.http.firing = [labels("DevvmIOStalled")]
    s = await h.tick()
    assert h.jobs.started == []
    assert s.run is None
    assert s.records["DevvmIOStalled"].state == "queued"
    h.held = []
    s = await h.tick()
    assert len(h.jobs.started) == 1


@pytest.mark.asyncio
async def test_an_open_breaker_holds_escalations_until_it_closes(h: Harness) -> None:
    h.http.firing = [labels("A")]
    await h.tick()
    h.finish("job1", {"alertname": "A", "verdict": "stuck", "question": "q"})
    h.held = ["HDDSaturated"]
    s = await h.tick()
    assert h.escalations == []
    assert len(s.pending_escalations) == 1
    h.held = []
    s = await h.tick()
    assert len(h.escalations) == 1
    assert s.pending_escalations == []


async def _escalate(h: Harness, name: str) -> State:
    h.http.firing = [labels(name)]
    s = await h.tick()
    assert s.run is not None and s.run.job_id is not None
    h.finish(s.run.job_id, {"alertname": name, "verdict": "stuck", "question": "q"})
    return await h.tick()


@pytest.mark.asyncio
async def test_at_most_twenty_escalation_threads_a_day(h: Harness) -> None:
    names = [f"A{i}" for i in range(21)]
    for name in names:
        s = await _escalate(h, name)
    assert len(h.escalations) == 20
    assert len(s.pending_escalations) == 1
    h.http.firing = [labels(names[-1])]
    h.now += 86400
    s = await h.tick()
    assert len(h.escalations) == 21
    assert s.pending_escalations == []


async def _held_escalations(h: Harness, *names: str) -> State:
    """One run escalates every alertname while the breaker holds sends."""
    h.http.firing = [labels(n) for n in names]
    s = await h.tick()
    assert s.run is not None and s.run.job_id is not None
    h.finish(s.run.job_id, *({"alertname": n, "verdict": "stuck", "question": "q"} for n in names))
    h.held = ["HDDSaturated"]
    return await h.tick()


@pytest.mark.asyncio
async def test_a_failing_send_is_tried_once_a_tick_and_then_backs_off(h: Harness) -> None:
    s = await _held_escalations(h, "A", "B", "C", "D", "E")
    assert len(s.pending_escalations) == 1 and len(s.pending_escalations[0].reasons) == 5
    for i in range(4):
        s.pending_escalations.append(PendingEscalation(
            escalation_id=f"{i:012x}", reasons={"A": "stuck"}, created_at=h.now))
    h.state = s
    h.held = []
    h.escalate_error = RuntimeError("t3 thread start failed (1): ServerOwnsDatabaseError")
    s = await h.tick()
    assert h.escalate_calls == 1
    assert s.escalations_total == {"failed": 1}
    for _ in range(10):  # 20 minutes of ticks inside the back-off
        s = await h.tick()
    assert h.escalate_calls <= 3
    calls = h.escalate_calls
    h.escalate_error = None
    h.now += 3600
    s = await h.tick()
    assert h.escalate_calls == calls + 5
    assert s.pending_escalations == []


@pytest.mark.asyncio
async def test_an_escalation_whose_alerts_resolved_over_6h_ago_expires(h: Harness) -> None:
    s = await _held_escalations(h, "A")
    assert len(s.pending_escalations) == 1
    h.http.firing = []
    for _ in range(3):
        s = await h.tick()
    assert s.records["A"].state == "idle"
    h.now += 5 * 3600
    s = await h.tick()
    assert len(s.pending_escalations) == 1  # resolved under 6 h ago: kept
    h.now += 3600
    s = await h.tick()
    assert s.pending_escalations == []
    assert s.escalations_total == {"expired": 1}
    h.held = []
    await h.tick()
    assert h.escalations == []


@pytest.mark.asyncio
async def test_an_escalation_with_one_alert_still_firing_does_not_expire(h: Harness) -> None:
    s = await _held_escalations(h, "A", "B")
    assert len(s.pending_escalations) == 1
    h.http.firing = [labels("B")]
    h.now += 12 * 3600
    for _ in range(4):
        s = await h.tick()
    assert s.records["A"].state == "idle" and s.records["B"].state == "escalated"
    assert len(s.pending_escalations) == 1


# --------------------------------------------------------------- the loop #
@pytest.mark.asyncio
async def test_the_loop_survives_a_tick_that_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def flaky(state: State, cfg: AlertFixerConfig, ports: Ports) -> State:
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("bug")
        if len(calls) == 3:
            raise asyncio.CancelledError
        return state

    monkeypatch.setattr(loop, "tick", flaky)
    h = Harness()
    cfg = AlertFixerConfig(enabled=True, interval_seconds=0)
    with pytest.raises(asyncio.CancelledError):
        await loop.run_forever(cfg, h.ports(), StateStore(str(tmp_path / "s.json")))
    assert len(calls) == 3
    assert loop.latest() == State()


# ------------------------------------------------------------ job reading #
def test_final_text_is_the_result_event() -> None:
    lines = [json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "mid"}]}}),
             "not json", json.dumps({"type": "result", "result": "the end"})]
    assert final_text(lines) == "the end"


def test_final_text_falls_back_to_the_last_assistant_text() -> None:
    lines = [json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash"}, {"type": "text", "text": "last words"}]}})]
    assert final_text(lines) == "last words"
    assert final_text([]) == ""


def test_observe_maps_the_runners_statuses() -> None:
    assert observe(None) == JobLost()
    assert observe(JobView(status="queued")) == JobRunning()
    assert observe(JobView(status="running")) == JobRunning()
    done = observe(JobView(status="completed", output=[json.dumps({"type": "result", "result": "x"})]))
    assert done == JobFinished("x")
    for status in ("failed", "timeout", "error"):
        assert isinstance(observe(JobView(status=status)), JobFailed)
    timeout = observe(JobView(status="timeout"))
    assert isinstance(timeout, JobFailed) and "3 h" in timeout.reason
