"""The alert fixer's state file: round-trip and atomic, crash-safe writes."""
import json
import os
from pathlib import Path

import pytest

from app.alert_fixer.state import (
    AlertRecord,
    HistoryEntry,
    PendingEscalation,
    PendingSilence,
    Run,
    State,
    StateStore,
    from_json,
    to_json,
)


def full_state() -> State:
    return State(
        records={"DiskFull": AlertRecord(
            alertname="DiskFull", state="watching", severity="critical", source="prometheus",
            first_seen=1.5, absent_polls=1, eligible=True, fingerprints=["ab", "cd"],
            instances=[{"alertname": "DiskFull", "instance": "n1"}],
            history=[HistoryEntry(at=2.0, verdict="fixed", summary="s", run_id="r1", commits=["abc1234"])],
            last_attempt=3.0, backoff_until=None, watch_until=9.0, watch_kind="fixed", not_held=1,
            failed_runs=0, escalation_reason=None, escalation_link=None, silence_id="sid")},
        run=Run(run_id="0123456789ab", alertnames=["DiskFull"], created_at=4.0, job_id="j1",
                started_at=5.0, lost_attempts=2),
        off=["Noisy"],
        pending_silences=[PendingSilence(alertname="DiskFull", run_id="r1",
                                         matchers=[("alertname", "DiskFull")], starts_at=1.0,
                                         ends_at=2.0, reason="x", attempts=1)],
        pending_escalations=[PendingEscalation(escalation_id="abcdefabcdef",
                                               reasons={"DiskFull": "stuck"}, created_at=6.0,
                                               final_text="t", attempts=2)],
        last_poll_success=7.0, last_run_start=5.0,
        runs_total={"completed": 3}, escalations_total={"ok": 1, "failed": 2},
        escalations_sent_at=[6.5],
    )


def test_state_round_trips_through_json() -> None:
    state = full_state()
    assert from_json(json.loads(json.dumps(to_json(state)))) == state


def test_a_file_from_before_the_escalation_budget_reads_with_none_sent() -> None:
    raw = to_json(full_state())
    del raw["escalations_sent_at"]
    assert from_json(json.loads(json.dumps(raw))).escalations_sent_at == []


def test_store_round_trips_through_the_file(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path / "nested" / "state.json"))
    store.save(full_state())
    assert store.load() == full_state()


def test_missing_file_is_a_fresh_state(tmp_path: Path) -> None:
    assert StateStore(str(tmp_path / "state.json")).load() == State()


@pytest.mark.parametrize("content", ["{not json", '{"version": 99}', '{"records": {"A": {"state": "odd"}}, "version": 1}'])
def test_unreadable_file_is_moved_aside_and_a_fresh_state_used(tmp_path: Path, content: str) -> None:
    path = tmp_path / "state.json"
    path.write_text(content)
    assert StateStore(str(path)).load() == State()
    assert not path.exists()
    aside = [p for p in tmp_path.iterdir() if p.name.startswith("state.json.corrupt-")]
    assert len(aside) == 1 and aside[0].read_text() == content


def test_save_leaves_no_temporary_files(tmp_path: Path) -> None:
    store = StateStore(str(tmp_path / "state.json"))
    store.save(State())
    store.save(full_state())
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_a_failed_write_keeps_the_old_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = StateStore(str(tmp_path / "state.json"))
    store.save(full_state())

    def broken_replace(src: str, dst: str) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        store.save(State())
    monkeypatch.undo()
    assert store.load() == full_state()
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]
