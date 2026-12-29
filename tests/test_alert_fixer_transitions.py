"""Every rule of the alert fixer's state machine (plan table, C3)."""
import copy
import json

from app.alert_fixer import transitions as t
from app.alert_fixer.sources import Poll, build_poll
from app.alert_fixer.state import AlertRecord, HistoryEntry, PendingEscalation, PendingSilence, State
from app.alert_fixer.transitions import (
    ESCALATIONS_PER_DAY,
    JobFailed,
    JobFinished,
    JobLost,
    JobRunning,
    apply_job,
    apply_poll,
    escalation_failed,
    escalation_sent,
    escalations_left,
    mark_started,
    needs_job,
    plan_batch,
    silence_created,
    silence_failed,
    with_off,
)

NOW = 1_800_000_000.0
HOUR = 3600.0
DAY = 86400.0
RUN = "0123456789ab"


def labels(name: str, instance: str, severity: str = "warning") -> dict[str, str]:
    return {"alertname": name, "severity": severity, "instance": instance}


def mkpoll(eligible: dict[str, list[str]] | None = None,
           ineligible: dict[str, list[str]] | None = None,
           sources: frozenset[str] = frozenset({"prometheus", "loki"})) -> Poll:
    prom: list[dict[str, str]] = []
    am: list[dict[str, str]] = []
    for name, instances in (eligible or {}).items():
        for i in instances:
            prom.append(labels(name, i))
            am.append(labels(name, i))
    for name, instances in (ineligible or {}).items():
        prom.extend(labels(name, i) for i in instances)
    built = build_poll(prom, [], am)
    return Poll(groups=built.groups, sources_ok=sources)


def fire(*names: str) -> Poll:
    return mkpoll({n: ["n1"] for n in names})


EMPTY = mkpoll()


def verdicts(*items: dict[str, object]) -> str:
    return "Done.\n```alert-fixer-verdict\n" + json.dumps({"verdicts": list(items)}) + "\n```"


def running(*names: str, now: float = NOW) -> State:
    """A run in flight over ``names``, all firing."""
    s = apply_poll(State(), fire(*names), now, "e0")
    s = plan_batch(s, now, RUN)
    return mark_started(s, "job1", now)


def finish(state: State, *items: dict[str, object], now: float = NOW) -> State:
    return apply_job(state, JobFinished(verdicts(*items)), now)


def watching_fixed(name: str = "A", until: float = NOW + HOUR) -> State:
    from datetime import datetime, timezone
    iso = datetime.fromtimestamp(until, timezone.utc).isoformat()
    return finish(running(name), {"alertname": name, "verdict": "fixed", "expect_clear_by": iso})


# ------------------------------------------------------------------ poll #
def test_an_eligible_alert_is_queued() -> None:
    s = apply_poll(State(), fire("A"), NOW, "e1")
    rec = s.records["A"]
    assert (rec.state, rec.eligible, rec.first_seen, len(rec.fingerprints)) == ("queued", True, NOW, 1)
    assert rec.instances == [labels("A", "n1")]
    assert s.last_poll_success == NOW


def test_a_failed_poll_changes_nothing() -> None:
    s = apply_poll(State(), fire("A"), NOW, "e1")
    assert apply_poll(s, None, NOW + 60, "e2") is s


def test_an_alert_not_yet_in_alertmanager_is_skipped() -> None:
    s = apply_poll(State(), mkpoll(ineligible={"A": ["n1"]}), NOW, "e1")
    assert s.records["A"].state == "idle"
    assert s.records["A"].eligible is False


def test_a_switched_off_alert_is_not_queued() -> None:
    s = with_off(State(), ["A"])
    s = apply_poll(s, fire("A"), NOW, "e1")
    assert s.records["A"].state == "idle"


def test_a_queued_alert_that_is_switched_off_or_silenced_drops_to_idle() -> None:
    s = apply_poll(State(), fire("A", "B"), NOW, "e1")
    s = with_off(s, ["A"])
    s = apply_poll(s, mkpoll({"A": ["n1"]}, ineligible={"B": ["n1"]}), NOW + 120, "e2")
    assert s.records["A"].state == "idle"
    assert s.records["B"].state == "idle"


def test_the_off_list_keeps_its_last_good_copy() -> None:
    s = with_off(State(), ["A"])
    assert with_off(s, None).off == ["A"]
    assert with_off(s, []).off == []


def test_gone_after_three_absent_polls_not_two() -> None:
    s = apply_poll(State(), fire("A"), NOW, "e1")
    s = apply_poll(s, EMPTY, NOW + 120, "e")
    s = apply_poll(s, EMPTY, NOW + 240, "e")
    assert s.records["A"].state == "queued"
    s = apply_poll(s, EMPTY, NOW + 360, "e")
    assert s.records["A"].state == "idle"
    assert s.records["A"].fingerprints == []


def test_a_present_poll_resets_the_absent_count() -> None:
    s = apply_poll(State(), fire("A"), NOW, "e1")
    s = apply_poll(s, EMPTY, NOW + 120, "e")
    s = apply_poll(s, EMPTY, NOW + 240, "e")
    s = apply_poll(s, fire("A"), NOW + 360, "e")
    s = apply_poll(s, EMPTY, NOW + 480, "e")
    assert s.records["A"].state == "queued"
    assert s.records["A"].absent_polls == 1


def test_present_but_silenced_is_not_absent() -> None:
    s = apply_poll(State(), fire("A"), NOW, "e1")
    s = plan_batch(s, NOW, RUN)
    s = finish(mark_started(s, "j", NOW), {"alertname": "A", "verdict": "stuck", "question": "q"})
    for i in range(1, 5):
        s = apply_poll(s, mkpoll(ineligible={"A": ["n1"]}), NOW + i * 120, "e")
    assert s.records["A"].state == "escalated"


def test_absence_does_not_count_while_its_source_is_down() -> None:
    s = apply_poll(State(), fire("A"), NOW, "e1")
    loki_only = mkpoll(sources=frozenset({"loki"}))
    for i in range(1, 5):
        s = apply_poll(s, loki_only, NOW + i * 120, "e")
    assert s.records["A"].state == "queued"
    assert s.records["A"].absent_polls == 0


def test_a_running_alert_is_not_gone_until_its_run_ends() -> None:
    s = running("A")
    for i in range(1, 5):
        s = apply_poll(s, EMPTY, NOW + i * 120, "e")
    assert s.records["A"].state == "running"
    s = finish(s, {"alertname": "A", "verdict": "cleared"}, now=NOW + 600)
    assert s.records["A"].state == "queued"
    s = apply_poll(s, EMPTY, NOW + 720, "e")
    assert s.records["A"].state == "idle"


def test_no_repeats_for_running_watching_or_escalated() -> None:
    s = running("A", "B", "C")
    s = finish(s, {"alertname": "A", "verdict": "fixed"}, {"alertname": "B", "verdict": "stuck"},
               {"alertname": "C", "verdict": "cleared"})
    s = apply_poll(s, fire("A", "B", "C"), NOW + 60, "e")
    assert [s.records[n].state for n in "ABC"] == ["watching", "escalated", "queued"]
    assert s.run is None
    assert plan_batch(s, NOW + 120, "r2").run is None  # C waits out its backoff


# ----------------------------------------------------------------- batch #
def test_batch_takes_at_most_ten_oldest_attempt_first() -> None:
    names = [f"A{i:02d}" for i in range(12)]
    s = apply_poll(State(), fire(*names), NOW, "e")
    for i, name in enumerate(names):
        s.records[name].last_attempt = None if i >= 10 else NOW - 1000 + i
    s = plan_batch(s, NOW, RUN)
    assert s.run is not None
    assert s.run.alertnames == ["A10", "A11"] + names[:8]
    assert all(s.records[n].state == "running" and s.records[n].last_attempt == NOW
               for n in s.run.alertnames)
    assert s.records["A08"].state == "queued"


def test_batch_skips_backoff_and_ineligible_and_waits_for_the_run_in_flight() -> None:
    s = apply_poll(State(), fire("A", "B", "C"), NOW, "e")
    s.records["A"].backoff_until = NOW + 60
    s.records["B"].eligible = False
    s = plan_batch(s, NOW, RUN)
    assert s.run is not None and s.run.alertnames == ["C"]
    s.records["A"].backoff_until = None
    assert plan_batch(s, NOW, "r2").run == s.run


def test_needs_job() -> None:
    assert not needs_job(State(), NOW)
    s = apply_poll(State(), fire("A"), NOW, "e")
    assert needs_job(s, NOW)
    s = plan_batch(s, NOW, RUN)
    assert needs_job(s, NOW)
    s = mark_started(s, "j", NOW)
    assert not needs_job(s, NOW)
    assert s.last_run_start == NOW and s.run is not None and s.run.job_id == "j"


def test_a_record_left_running_without_a_run_is_taken_again() -> None:
    s = apply_poll(State(), fire("A"), NOW, "e")
    s.records["A"].state = "running"
    s = plan_batch(s, NOW, RUN)
    assert s.run is not None and s.run.alertnames == ["A"]


# --------------------------------------------------------------- verdicts #
def test_fixed_watches_until_the_agents_time() -> None:
    s = watching_fixed(until=NOW + 5 * HOUR)
    rec = s.records["A"]
    assert (rec.state, rec.watch_kind, rec.watch_until) == ("watching", "fixed", NOW + 5 * HOUR)
    assert rec.history[-1].verdict == "fixed"


def test_fixed_without_a_time_watches_two_hours_and_never_past_eight_days() -> None:
    s = finish(running("A"), {"alertname": "A", "verdict": "fixed"})
    assert s.records["A"].watch_until == NOW + 2 * HOUR
    assert watching_fixed(until=NOW + 30 * DAY).records["A"].watch_until == NOW + 8 * DAY
    assert watching_fixed(until=NOW - DAY).records["A"].watch_until == NOW


def test_a_fix_still_firing_when_its_watch_ends_is_queued_again() -> None:
    s = watching_fixed(until=NOW + HOUR)
    s = apply_poll(s, fire("A"), NOW + HOUR - 1, "e")
    assert s.records["A"].state == "watching"
    s = apply_poll(s, fire("A"), NOW + HOUR, "e")
    assert s.records["A"].state == "queued"
    assert s.records["A"].not_held == 1


def test_the_second_fix_in_a_row_that_did_not_hold_escalates() -> None:
    s = watching_fixed(until=NOW + HOUR)
    s = apply_poll(s, fire("A"), NOW + HOUR, "e")
    s = plan_batch(s, NOW + HOUR, "r2")
    s = mark_started(s, "j2", NOW + HOUR)
    s = finish(s, {"alertname": "A", "verdict": "fixed"}, now=NOW + HOUR)
    s = apply_poll(s, fire("A"), NOW + 3 * HOUR, "esc2")
    rec = s.records["A"]
    assert rec.state == "escalated"
    assert rec.escalation_reason is not None and "did not hold" in rec.escalation_reason
    assert [e.escalation_id for e in s.pending_escalations] == ["esc2"]


def test_a_new_instance_of_a_watched_alert_queues_it() -> None:
    s = watching_fixed(until=NOW + 5 * HOUR)
    s = apply_poll(s, mkpoll({"A": ["n1", "n2"]}), NOW + 60, "e")
    assert s.records["A"].state == "queued"
    assert len(s.records["A"].fingerprints) == 2


def test_a_fix_that_goes_quiet_then_fires_inside_its_watch_did_not_hold() -> None:
    s = watching_fixed(until=NOW + 5 * HOUR)
    for i in range(1, 4):
        s = apply_poll(s, EMPTY, NOW + i * 120, "e")
    assert s.records["A"].state == "idle"
    s = apply_poll(s, fire("A"), NOW + HOUR, "e")
    assert s.records["A"].state == "queued"
    assert s.records["A"].not_held == 1


def test_a_fix_that_stays_quiet_through_its_watch_held() -> None:
    s = watching_fixed(until=NOW + HOUR)
    s.records["A"].not_held = 1
    for i in range(1, 4):
        s = apply_poll(s, EMPTY, NOW + i * 120, "e")
    s = apply_poll(s, fire("A"), NOW + 2 * DAY, "e")
    assert s.records["A"].state == "queued"
    assert s.records["A"].not_held == 0


def silenced(days: int = 3, matchers: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {"alertname": "A", "verdict": "silenced", "summary": "isp outage", "silence": {
        "matchers": matchers if matchers is not None else [
            {"name": "alertname", "value": "A", "isEqual": True, "isRegex": False},
            {"name": "instance", "value": "n1", "isEqual": True, "isRegex": False}],
        "days": days, "reason": "ISP outage"}}


def test_a_valid_silence_is_queued_for_creation_and_watched_until_it_ends() -> None:
    s = finish(running("A"), silenced(days=3))
    rec = s.records["A"]
    assert (rec.state, rec.watch_kind, rec.watch_until) == ("watching", "silenced", NOW + 3 * DAY)
    assert s.pending_silences == [PendingSilence(
        alertname="A", run_id=RUN, matchers=[("alertname", "A"), ("instance", "n1")],
        starts_at=NOW, ends_at=NOW + 3 * DAY, reason="ISP outage")]


def test_a_silence_that_expires_with_the_alert_still_firing_did_not_hold() -> None:
    s = finish(running("A"), silenced(days=1))
    s = apply_poll(s, mkpoll(ineligible={"A": ["n1"]}), NOW + HOUR, "e")
    assert s.records["A"].state == "watching"
    s = apply_poll(s, fire("A"), NOW + DAY, "e")
    assert s.records["A"].state == "queued"
    assert s.records["A"].not_held == 1


def test_a_refused_silence_is_stuck_and_escalates() -> None:
    s = finish(running("A"), silenced(matchers=[
        {"name": "alertname", "value": "A", "isEqual": True, "isRegex": True}]))
    rec = s.records["A"]
    assert rec.state == "escalated"
    assert rec.escalation_reason is not None and "silence refused" in rec.escalation_reason
    assert rec.history[-1].verdict == "stuck"
    assert s.pending_silences == []
    assert s.pending_escalations[0].escalation_id == RUN


def test_cleared_waits_six_hours_and_deferred_thirty_minutes() -> None:
    s = finish(running("A", "B"), {"alertname": "A", "verdict": "cleared"},
               {"alertname": "B", "verdict": "deferred"})
    assert (s.records["A"].state, s.records["A"].backoff_until) == ("queued", NOW + 6 * HOUR)
    assert (s.records["B"].state, s.records["B"].backoff_until) == ("queued", NOW + 30 * 60)


def test_a_missing_verdict_is_deferred() -> None:
    s = finish(running("A", "B"), {"alertname": "A", "verdict": "cleared"})
    rec = s.records["B"]
    assert (rec.state, rec.backoff_until) == ("queued", NOW + 30 * 60)
    assert rec.history[-1].verdict == "deferred"
    assert rec.history[-1].summary.startswith("no verdict")


def test_no_verdict_block_defers_the_whole_batch() -> None:
    s = apply_job(running("A", "B"), JobFinished("I ran out of ideas."), NOW)
    assert [s.records[n].history[-1].verdict for n in "AB"] == ["deferred", "deferred"]
    assert "no alert-fixer-verdict block" in s.records["A"].history[-1].summary


def test_three_cleared_or_deferred_in_a_day_escalate() -> None:
    s = running("A")
    rec = s.records["A"]
    rec.history = [HistoryEntry(at=NOW - 2 * HOUR, verdict="cleared", summary="", run_id="r"),
                   HistoryEntry(at=NOW - HOUR, verdict="deferred", summary="", run_id="r")]
    s = finish(s, {"alertname": "A", "verdict": "deferred"})
    assert s.records["A"].state == "escalated"
    assert s.records["A"].escalation_reason == "3 cleared or deferred verdicts in 24 hours"


def test_cleared_or_deferred_older_than_a_day_do_not_count() -> None:
    s = running("A")
    s.records["A"].history = [
        HistoryEntry(at=NOW - 25 * HOUR, verdict="cleared", summary="", run_id="r"),
        HistoryEntry(at=NOW - HOUR, verdict="deferred", summary="", run_id="r")]
    s = finish(s, {"alertname": "A", "verdict": "deferred"})
    assert s.records["A"].state == "queued"


def test_stuck_escalates_in_the_runs_own_thread_with_its_final_text() -> None:
    s = running("A", "B")
    text = verdicts({"alertname": "A", "verdict": "stuck", "question": "Raise the quota?"},
                    {"alertname": "B", "verdict": "stuck", "summary": "needs a disk"})
    s = apply_job(s, JobFinished(text), NOW)
    assert s.records["A"].escalation_reason == "stuck: Raise the quota?"
    assert s.records["B"].escalation_reason == "stuck: needs a disk"
    assert len(s.pending_escalations) == 1
    esc = s.pending_escalations[0]
    assert (esc.escalation_id, list(esc.reasons), esc.final_text) == (RUN, ["A", "B"], text)
    assert s.runs_total == {"completed": 1}


def test_history_is_capped_at_ten() -> None:
    s = running("A")
    s.records["A"].history = [HistoryEntry(at=NOW - DAY * 2 - i, verdict="fixed", summary=str(i),
                                           run_id="r") for i in range(10)]
    s = finish(s, {"alertname": "A", "verdict": "cleared"})
    assert len(s.records["A"].history) == 10
    assert s.records["A"].history[-1].verdict == "cleared"
    assert s.records["A"].history[0].summary == "1"


# ------------------------------------------------------------------- jobs #
def test_a_running_job_changes_nothing() -> None:
    s = running("A")
    assert apply_job(s, JobRunning(), NOW + 60) is s


def test_a_lost_job_starts_again_three_times_then_counts_as_failed() -> None:
    s = running("A")
    for attempt in range(1, 4):
        s = apply_job(s, JobLost(), NOW)
        assert s.run is not None and s.run.job_id is None and s.run.lost_attempts == attempt
        assert s.records["A"].state == "running"
        assert s.records["A"].failed_runs == 0
        assert needs_job(s, NOW)
        s = mark_started(s, f"j{attempt}", NOW)
    s = apply_job(s, JobLost(), NOW)
    assert s.run is None
    assert s.records["A"].failed_runs == 1
    assert s.runs_total == {"lost": 3, "failed": 1}


def test_a_failed_run_queues_again_and_a_second_escalates() -> None:
    s = apply_job(running("A"), JobFailed("timeout after 3 h"), NOW)
    rec = s.records["A"]
    assert (rec.state, rec.failed_runs, rec.history[-1].verdict) == ("queued", 1, "run_failed")
    s = plan_batch(s, NOW + 60, "r2")
    s = mark_started(s, "j2", NOW + 60)
    s = apply_job(s, JobFailed("exit 1"), NOW + 120)
    rec = s.records["A"]
    assert rec.state == "escalated"
    assert rec.escalation_reason == "2 runs in a row failed, the last: exit 1"
    assert s.pending_escalations[0].escalation_id == "r2"


def test_a_verdict_resets_the_failed_run_count() -> None:
    s = apply_job(running("A"), JobFailed("exit 1"), NOW)
    s = mark_started(plan_batch(s, NOW, "r2"), "j2", NOW)
    s = finish(s, {"alertname": "A", "verdict": "deferred"})
    assert s.records["A"].failed_runs == 0


def test_a_run_waiting_for_its_job_is_not_judged() -> None:
    s = plan_batch(apply_poll(State(), fire("A"), NOW, "e"), NOW, RUN)
    assert apply_job(s, JobLost(), NOW) is s


# --------------------------------------------------------------- escalated #
def test_a_new_instance_of_an_escalated_alert_is_only_recorded() -> None:
    s = finish(running("A"), {"alertname": "A", "verdict": "stuck", "question": "q"})
    s = apply_poll(s, mkpoll({"A": ["n1", "n2"]}), NOW + 60, "e")
    assert s.records["A"].state == "escalated"
    assert len(s.records["A"].fingerprints) == 2
    assert len(s.pending_escalations) == 1


def test_an_escalated_alert_that_resolves_goes_idle_and_can_fire_again() -> None:
    s = finish(running("A"), {"alertname": "A", "verdict": "stuck", "question": "q"})
    s = escalation_sent(s, RUN, "https://t3/thread/1", NOW)
    assert s.records["A"].escalation_link == "https://t3/thread/1"
    for i in range(1, 4):
        s = apply_poll(s, EMPTY, NOW + i * 120, "e")
    assert (s.records["A"].state, s.records["A"].escalation_link) == ("idle", None)
    s = apply_poll(s, fire("A"), NOW + DAY, "e")
    assert s.records["A"].state == "queued"


# ----------------------------------------------------------------- outbox #
def test_a_created_silence_leaves_the_outbox() -> None:
    s = finish(running("A"), silenced())
    s = silence_created(s, "A", RUN, "sil-1")
    assert s.pending_silences == []
    assert s.records["A"].silence_id == "sil-1"


def test_a_silence_alertmanager_keeps_refusing_escalates_after_three_tries() -> None:
    s = finish(running("A"), silenced())
    for attempt in range(1, 3):
        s = silence_failed(s, "A", RUN, "HTTP 500", NOW, "fresh")
        assert s.pending_silences[0].attempts == attempt
        assert s.records["A"].state == "watching"
    s = silence_failed(s, "A", RUN, "HTTP 500", NOW, "fresh")
    assert s.pending_silences == []
    assert s.records["A"].state == "escalated"
    assert s.records["A"].escalation_reason == "stuck: silence not created: HTTP 500"
    assert [e.escalation_id for e in s.pending_escalations] == ["fresh"]


def test_a_failed_silence_joins_the_runs_unsent_thread() -> None:
    s = running("A", "B")
    s = finish(s, silenced(), {"alertname": "B", "verdict": "stuck", "question": "q"})
    s.pending_silences[0].attempts = 2
    s = silence_failed(s, "A", RUN, "HTTP 500", NOW, "fresh")
    assert [e.escalation_id for e in s.pending_escalations] == [RUN]
    assert set(s.pending_escalations[0].reasons) == {"A", "B"}


def test_a_failed_escalation_stays_for_the_next_tick_and_is_counted() -> None:
    s = State(pending_escalations=[PendingEscalation("abcdefabcdef", {"A": "stuck"}, NOW)],
              records={"A": AlertRecord(alertname="A", state="escalated")})
    s = escalation_failed(s, "abcdefabcdef", NOW)
    assert s.pending_escalations[0].attempts == 1
    assert s.escalations_total == {"failed": 1}
    s = escalation_sent(s, "abcdefabcdef", "link", NOW)
    assert s.pending_escalations == []
    assert s.escalations_total == {"failed": 1, "ok": 1}
    assert s.records["A"].escalation_link == "link"
    assert s.escalations_sent_at == [NOW]


def test_the_escalation_budget_counts_the_last_24_hours() -> None:
    s = State(escalations_sent_at=[NOW - DAY - 1, NOW - 60, NOW - 30])
    assert escalations_left(s, NOW) == ESCALATIONS_PER_DAY - 2
    s = State(escalations_sent_at=[NOW - 1 - i for i in range(ESCALATIONS_PER_DAY)])
    assert escalations_left(s, NOW) == 0


def test_an_escalation_saved_before_gone_at_existed_expires_6h_after_first_look() -> None:
    old = AlertRecord(alertname="A", state="idle", absent_polls=3)  # gone_at unknown
    silenced = AlertRecord(alertname="B", state="idle", absent_polls=0)  # firing, silenced
    s = State(records={"A": old, "B": silenced},
              pending_escalations=[PendingEscalation("aaaaaaaaaaaa", {"A": "stuck"}, NOW),
                                   PendingEscalation("bbbbbbbbbbbb", {"B": "stuck"}, NOW)])
    s = t.expire_escalations(s, NOW)
    assert len(s.pending_escalations) == 2 and s.records["A"].gone_at == NOW
    s = t.expire_escalations(s, NOW + 6 * 3600)
    assert [e.escalation_id for e in s.pending_escalations] == ["bbbbbbbbbbbb"]
    assert s.escalations_total == {"expired": 1}


# ------------------------------------------------------------------ purity #
def test_transitions_never_mutate_their_input() -> None:
    s = running("A", "B")
    before = copy.deepcopy(s)
    apply_poll(s, mkpoll({"A": ["n1", "n2"]}), NOW + 60, "e")
    finish(s, silenced(), {"alertname": "B", "verdict": "stuck"})
    apply_job(s, JobLost(), NOW)
    apply_job(s, JobFailed("x"), NOW)
    plan_batch(s, NOW, "r")
    assert s == before


def test_limits_match_the_plan() -> None:
    assert (t.GONE_AFTER_POLLS, t.BATCH_MAX, t.LOST_LIMIT, t.FAILED_RUN_LIMIT) == (3, 10, 3, 2)
    assert (t.DEFAULT_WATCH_SECONDS, t.MAX_WATCH_SECONDS) == (2 * HOUR, 8 * DAY)
    assert (t.DEFERRED_BACKOFF_SECONDS, t.CLEARED_BACKOFF_SECONDS) == (30 * 60, 6 * HOUR)
