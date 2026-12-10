"""The alert fixer inside the main app (C3, C4): the job adapter, /metrics,
the state endpoint, the startup switch and ``python -m app.alert_fixer show``."""
import asyncio
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app import main as app_main
from app.alert_fixer import __main__ as cli
from app.alert_fixer import loop, metrics
from app.alert_fixer.loop import JobView
from app.alert_fixer.state import AlertRecord, HistoryEntry, PendingEscalation, Run, State, StateStore
from app.main import ExecuteRequest, app

NOW = 1_800_000_000.0


def sample_state() -> State:
    return State(
        records={
            "A": AlertRecord(alertname="A", state="running",
                             history=[HistoryEntry(NOW, "deferred", "s", "aaaaaaaaaaaa")]),
            "B": AlertRecord(alertname="B", state="queued", eligible=True),
            "D": AlertRecord(alertname="D", state="queued", eligible=True, backoff_until=NOW + 60),
            "C": AlertRecord(alertname="C", state="escalated",
                             history=[HistoryEntry(NOW, "stuck", "q", "bbbbbbbbbbbb")]),
        },
        run=Run(run_id="cccccccccccc", alertnames=["A"], created_at=NOW, job_id="j"),
        pending_escalations=[PendingEscalation("bbbbbbbbbbbb", {"C": "stuck"}, NOW)],
        last_poll_success=NOW, last_run_start=NOW - 60,
        runs_total={"completed": 4, "lost": 1}, escalations_total={"ok": 2},
    )


@pytest.fixture
def latest_state() -> Iterator[State]:
    state = sample_state()
    loop._latest.state = state
    yield state
    loop._latest.state = None


# ------------------------------------------------------------ job adapter #
def test_the_adapter_starts_an_alert_fixer_job_per_c3(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[ExecuteRequest] = []

    def fake_start(request: ExecuteRequest) -> str:
        seen.append(request)
        return "job9"

    monkeypatch.setattr(app_main, "start_job", fake_start)
    assert app_main.AlertFixerJobs().start("the prompt", "0123456789ab") == "job9"
    assert seen == [ExecuteRequest(prompt="the prompt", agent="alert-fixer", max_budget_usd=None,
                                   timeout_seconds=10800,
                                   metadata={"source": "alert-fixer", "run_id": "0123456789ab"})]


def test_the_adapter_reads_the_runners_job_record() -> None:
    app_main.jobs["j1"] = {"status": "failed", "output": ["a", "b"], "exit_code": 1,
                           "stderr": "oops", "prompt": "p"}
    assert app_main.AlertFixerJobs().lookup("j1") == JobView(
        status="failed", output=["a", "b"], exit_code=1, stderr="oops", error="")
    assert app_main.AlertFixerJobs().lookup("missing") is None


# ---------------------------------------------------------------- metrics #
def test_metrics_render_every_series_c4_names(latest_state: State) -> None:
    text = metrics.render(latest_state, NOW)
    for line in [
        f"alert_fixer_last_poll_success_timestamp_seconds {NOW}",
        f"alert_fixer_last_run_start_timestamp_seconds {NOW - 60}",
        'alert_fixer_alerts{state="queued"} 2',
        "alert_fixer_ready_alerts 1",
        'alert_fixer_alerts{state="running"} 1',
        'alert_fixer_alerts{state="watching"} 0',
        'alert_fixer_alerts{state="escalated"} 1',
        'alert_fixer_runs_total{result="completed"} 4',
        'alert_fixer_runs_total{result="failed"} 0',
        'alert_fixer_runs_total{result="lost"} 1',
        'alert_fixer_escalations_total{result="ok"} 2',
        'alert_fixer_escalations_total{result="failed"} 0',
        "alert_fixer_pending_escalations 1",
    ]:
        assert line in text.splitlines(), line
    assert "# TYPE alert_fixer_runs_total counter" in text


def test_metrics_before_the_first_tick_are_zero() -> None:
    assert "alert_fixer_last_poll_success_timestamp_seconds 0" in metrics.render(None, NOW)


@pytest.mark.asyncio
async def test_metrics_endpoint_is_empty_while_the_fixer_is_off(monkeypatch: pytest.MonkeyPatch,
                                                                latest_state: State) -> None:
    monkeypatch.delenv("ALERT_FIXER_ENABLED", raising=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/metrics")
    assert response.status_code == 200 and response.text == ""


@pytest.mark.asyncio
async def test_metrics_endpoint_needs_no_token_when_on(monkeypatch: pytest.MonkeyPatch,
                                                       latest_state: State) -> None:
    monkeypatch.setenv("ALERT_FIXER_ENABLED", "1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/metrics")
    assert response.status_code == 200
    assert 'alert_fixer_alerts{state="queued"} 2' in response.text
    assert response.headers["content-type"].startswith("text/plain")


# ------------------------------------------------------------ state route #
@pytest.mark.asyncio
async def test_state_endpoint_needs_the_admin_token(latest_state: State) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/v1/alert-fixer/state")).status_code == 401
        response = await client.get("/v1/alert-fixer/state",
                                    headers={"Authorization": "Bearer test-token"})
    assert response.status_code == 200
    assert response.json()["run"]["run_id"] == "cccccccccccc"


@pytest.mark.asyncio
async def test_state_endpoint_reads_the_file_when_the_loop_has_not_run(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    monkeypatch.setenv("ALERT_FIXER_STATE", str(path))
    headers = {"Authorization": "Bearer test-token"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/v1/alert-fixer/state", headers=headers)).status_code == 404
        StateStore(str(path)).save(sample_state())
        response = await client.get("/v1/alert-fixer/state", headers=headers)
    assert response.json()["records"]["B"]["state"] == "queued"


# ---------------------------------------------------------------- startup #
@pytest.mark.asyncio
async def test_the_loop_starts_only_when_enabled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    started: list[str] = []

    async def fake_run_forever(cfg: object, ports: object, store: StateStore) -> None:
        started.append(store.path)
        await asyncio.Event().wait()

    monkeypatch.setattr(loop, "run_forever", fake_run_forever)
    monkeypatch.setenv("ALERT_FIXER_STATE", str(tmp_path / "s.json"))
    monkeypatch.setenv("ALERT_FIXER_ENABLED", "0")
    assert app_main.start_alert_fixer() is None
    monkeypatch.setenv("ALERT_FIXER_ENABLED", "1")
    task = app_main.start_alert_fixer()
    assert task is not None
    await asyncio.sleep(0)
    assert started == [str(tmp_path / "s.json")]
    task.cancel()


# -------------------------------------------------------------------- CLI #
def test_show_prints_the_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                               capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "state.json"
    StateStore(str(path)).save(sample_state())
    monkeypatch.setenv("ALERT_FIXER_STATE", str(path))
    assert cli.main(["show"]) == 0
    assert set(json.loads(capsys.readouterr().out)["records"]) == {"A", "B", "C", "D"}


def test_show_with_a_run_id_narrows_to_that_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "state.json"
    StateStore(str(path)).save(sample_state())
    monkeypatch.setenv("ALERT_FIXER_STATE", str(path))
    assert cli.main(["show", "bbbbbbbbbbbb"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert set(shown["records"]) == {"C"}
    assert shown["run"] is None
    assert [e["escalation_id"] for e in shown["pending_escalations"]] == ["bbbbbbbbbbbb"]
    assert cli.main(["show", "cccccccccccc"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert set(shown["records"]) == {"A"} and shown["run"]["run_id"] == "cccccccccccc"


def test_show_without_a_state_file_says_so(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                           capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("ALERT_FIXER_STATE", str(tmp_path / "none.json"))
    assert cli.main(["show"]) == 1
    assert "no state file" in capsys.readouterr().err


# ---------------------------------------------------------- busy check #
def test_busy_check_reads_open_infra_issues_and_proceeds_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    answers: list[object] = [[{"number": 1}], [], RuntimeError("forgejo down")]
    asked: list[tuple[str, str]] = []

    class FakeForgejo:
        def __init__(self, base: str, token: str, owner: str) -> None:
            assert token == "tok"

        def list_issues(self, repo: str, label: str) -> list[dict[str, int]]:
            asked.append((repo, label))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            assert isinstance(answer, list)
            return answer

    monkeypatch.setattr(loop, "ForgejoClient", FakeForgejo)
    monkeypatch.setenv("FIXER_FORGEJO_TOKEN", "tok")
    check = loop.infra_busy_check()
    assert [check(), check(), check()] == [True, False, False]
    assert asked[0] == ("infra", "agent-in-progress")


def test_busy_check_without_a_token_proceeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIXER_FORGEJO_TOKEN", raising=False)
    assert loop.infra_busy_check()() is False
