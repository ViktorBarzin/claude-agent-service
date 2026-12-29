"""The alert fixer's rules, as pure functions of (state, observation, now).

Each function returns a NEW state and never touches the clock, the network or
a global. What the loop must do next is part of that state, not a separate
return value: the run with no job yet is a run to start, ``pending_silences``
are silences to create, ``pending_escalations`` are threads to open. Keeping
that outbox in the saved state means a pod restart between deciding and
doing loses nothing.

The rules, from the plan's table:

  * **Eligible** alertnames (firing, in Alertmanager unsilenced and
    uninhibited, not switched off) that are idle are queued. A queued one that
    stops being eligible while still firing is dropped back to idle.
  * **No repeats.** A queued, running, watching or escalated alertname is not
    queued again. A new instance of a watched one queues it; a new instance of
    an escalated one is only recorded.
  * **Gone** after 3 successful polls in a row without it, from any state but
    running. A failed poll changes nothing; an alert whose source did not
    answer is neither present nor absent.
  * **Batch**: one run at a time, up to 10 alertnames, the oldest attempt first.
  * **Verdicts**: ``fixed`` watches until the agent's time (default 2 h, at most
    8 days); ``silenced`` gets a checked silence and is watched until it ends;
    ``cleared`` waits 6 h and ``deferred`` 30 min before running again;
    ``stuck`` escalates. A missing verdict is ``deferred``.
  * **Expire**: a waiting escalation whose alertnames have all been gone
    (idle) for 6 h is dropped unsent.
  * **Escalate**: ``stuck``; the second fix or silence in a row that did not
    hold; 3 ``cleared`` or ``deferred`` in 24 h; 2 failed runs in a row; a
    refused silence.
  * **Lost job**: the job is gone from the runner (jobs live in memory, so a
    pod restart loses them). It starts again up to 3 times without counting as
    a failure. An error or timeout is a failed run.
"""
import copy
from dataclasses import dataclass

from app.alert_fixer.prompt import FINAL_TEXT_KEEP
from app.alert_fixer.sources import Poll
from app.alert_fixer.state import (
    AlertRecord,
    HistoryEntry,
    PendingEscalation,
    PendingSilence,
    Run,
    State,
)
from app.alert_fixer.verdict import Verdict, parse_verdicts, validate_silence

GONE_AFTER_POLLS = 3
BATCH_MAX = 10
DEFAULT_WATCH_SECONDS = 2 * 3600
MAX_WATCH_SECONDS = 8 * 86400
#: Each escalation opens an Opus thread on the devvm. A budget of 3 (set
#: 2026-12-12, when 8 threads in one day added to a saturated disk) let the
#: queue grow by 10 to 25 a day; Viktor raised it to 20 on 2026-12-29
#: (infra#372). The disk breaker still holds sends while the disk is busy.
ESCALATIONS_PER_DAY = 20
ESCALATION_WINDOW_SECONDS = 86400
#: A waiting escalation whose alertnames have all stopped firing for this
#: long is dropped unsent, counted as ``expired`` (Viktor, 2026-12-29).
ESCALATION_EXPIRY_SECONDS = 6 * 3600
#: After a failed send, the next waits 4 min, doubling up to 1 h. A failure
#: is the devvm or t3, not one payload, so the whole outbox waits.
ESCALATION_RETRY_BASE_SECONDS = 4 * 60
ESCALATION_RETRY_MAX_SECONDS = 3600
DEFERRED_BACKOFF_SECONDS = 30 * 60
CLEARED_BACKOFF_SECONDS = 6 * 3600
REPEAT_WINDOW_SECONDS = 86400
REPEAT_LIMIT = 3
LOST_LIMIT = 3
FAILED_RUN_LIMIT = 2
NOT_HELD_LIMIT = 2
HISTORY_CAP = 10
SILENCE_ATTEMPTS = 3
SUMMARY_MAX = 600


# ------------------------------------------------------ job observations #
@dataclass(frozen=True)
class JobRunning:
    """Queued for a slot or running."""


@dataclass(frozen=True)
class JobLost:
    """The runner has no record of the job."""


@dataclass(frozen=True)
class JobFinished:
    final_text: str


@dataclass(frozen=True)
class JobFailed:
    reason: str
    final_text: str = ""


JobObservation = JobRunning | JobLost | JobFinished | JobFailed


# --------------------------------------------------------------- helpers #
def _count(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _remember(rec: AlertRecord, entry: HistoryEntry) -> None:
    rec.history.append(entry)
    del rec.history[:-HISTORY_CAP]


def _escalate(s: State, rec: AlertRecord, reason: str, escalation_id: str,
              now: float, final_text: str = "") -> None:
    rec.state = "escalated"
    rec.escalation_reason = reason
    rec.escalation_link = None
    rec.backoff_until = None
    rec.watch_until = None
    rec.watch_kind = None
    esc = next((e for e in s.pending_escalations if e.escalation_id == escalation_id), None)
    if esc is None:
        esc = PendingEscalation(escalation_id=escalation_id, reasons={}, created_at=now)
        s.pending_escalations.append(esc)
    esc.reasons[rec.alertname] = reason
    if final_text and not esc.final_text:
        esc.final_text = final_text[-FINAL_TEXT_KEEP:]


def _queue(rec: AlertRecord, backoff_until: float | None = None) -> None:
    rec.state = "queued"
    rec.backoff_until = backoff_until


def _did_not_hold(s: State, rec: AlertRecord, why: str, escalation_id: str, now: float) -> None:
    rec.not_held += 1
    rec.watch_until = None
    rec.watch_kind = None
    if rec.not_held >= NOT_HELD_LIMIT:
        _escalate(s, rec, f"the second fix or silence in a row did not hold: {why}",
                  escalation_id, now)
    else:
        _queue(rec)


def _fires(s: State, rec: AlertRecord, fingerprints: list[str], escalation_id: str,
           now: float) -> None:
    """An idle alertname fires: a new episode."""
    refired_in_watch = rec.watch_until is not None and now < rec.watch_until
    if rec.watch_until is not None and not refired_in_watch:
        rec.not_held = 0  # it stayed quiet through the whole watch: it held
    rec.watch_until = None
    rec.watch_kind = None
    rec.first_seen = now
    rec.gone_at = None
    rec.fingerprints = list(fingerprints)
    rec.failed_runs = 0
    rec.escalation_reason = None
    rec.escalation_link = None
    if refired_in_watch:
        _did_not_hold(s, rec, "it fired again before its watch ended", escalation_id, now)
    else:
        _queue(rec)


def _gone(rec: AlertRecord, now: float) -> None:
    """Back to idle. A watch in progress is kept: firing again before it ends
    means the fix or silence did not hold."""
    if rec.state != "watching":
        rec.watch_until = None
        rec.watch_kind = None
        rec.not_held = 0
    rec.state = "idle"
    rec.eligible = False
    rec.fingerprints = []
    rec.instances = []
    rec.backoff_until = None
    rec.failed_runs = 0
    rec.escalation_reason = None
    rec.escalation_link = None
    rec.silence_id = None
    rec.gone_at = now


# ------------------------------------------------------------------ poll #
def apply_poll(state: State, poll: Poll | None, now: float, escalation_id: str) -> State:
    """Fold one poll into the state. ``None`` is a failed poll: no change.

    ``escalation_id`` names the thread for any alertname this poll escalates
    (a fix that did not hold).
    """
    if poll is None:
        return state
    s = copy.deepcopy(state)
    s.last_poll_success = now
    off = set(s.off)

    for name, group in poll.groups.items():
        rec = s.record(name)
        rec.absent_polls = 0
        rec.severity = group.severity
        rec.source = group.source
        eligible = [] if name in off else list(group.eligible)
        rec.eligible = bool(eligible)
        if not eligible:
            # Firing, but silenced, inhibited, switched off, or not yet in
            # Alertmanager: present, so not absent, and not to be worked.
            if rec.state == "queued":
                rec.state = "idle"
            continue
        rec.instances = [dict(i.labels) for i in eligible]
        fingerprints = [i.fingerprint for i in eligible]
        if rec.state == "idle":
            _fires(s, rec, fingerprints, escalation_id, now)
            continue
        new = [f for f in fingerprints if f not in rec.fingerprints]
        rec.fingerprints.extend(new)
        if rec.state != "watching":
            continue
        if new:
            _did_not_hold(s, rec, "a new instance fired while it was watched", escalation_id, now)
        elif rec.watch_until is not None and now >= rec.watch_until:
            _did_not_hold(s, rec, "it was still firing when its watch ended", escalation_id, now)

    for name, rec in s.records.items():
        if name in poll.groups or (rec.source and rec.source not in poll.sources_ok):
            continue
        rec.eligible = False
        rec.absent_polls = min(GONE_AFTER_POLLS, rec.absent_polls + 1)
        if rec.absent_polls >= GONE_AFTER_POLLS and rec.state not in ("idle", "running"):
            _gone(rec, now)
    return s


# ------------------------------------------------------------------- run #
def _candidates(state: State, now: float) -> list[AlertRecord]:
    ready = [r for r in state.records.values()
             if r.state == "queued" and r.eligible
             and (r.backoff_until is None or r.backoff_until <= now)]
    ready.sort(key=lambda r: (r.last_attempt is not None, r.last_attempt or 0.0,
                              r.first_seen, r.alertname))
    return ready


def needs_job(state: State, now: float) -> bool:
    """Whether this tick would start a job: a run waits for one, or a batch is ready."""
    if state.run is not None:
        return state.run.job_id is None
    return bool(_candidates(state, now))


def plan_batch(state: State, now: float, run_id: str) -> State:
    """Form the next run when none is in flight: up to ``BATCH_MAX`` queued,
    eligible alertnames past their backoff, the oldest attempt first."""
    if state.run is not None:
        return state
    s = copy.deepcopy(state)
    for rec in s.records.values():
        if rec.state == "running":
            rec.state = "queued"  # a run that was never saved; take it again
    batch = _candidates(s, now)[:BATCH_MAX]
    if not batch:
        return s
    for rec in batch:
        rec.state = "running"
        rec.last_attempt = now
    s.run = Run(run_id=run_id, alertnames=[r.alertname for r in batch], created_at=now)
    return s


def mark_started(state: State, job_id: str, now: float) -> State:
    if state.run is None:
        return state
    s = copy.deepcopy(state)
    assert s.run is not None
    s.run.job_id = job_id
    s.run.started_at = now
    s.last_run_start = now
    return s


def _recent_repeats(rec: AlertRecord, now: float) -> int:
    return sum(1 for h in rec.history
               if h.verdict in ("cleared", "deferred") and now - h.at < REPEAT_WINDOW_SECONDS)


def _apply_verdict(s: State, rec: AlertRecord, v: Verdict, run_id: str, now: float,
                   final_text: str) -> None:
    rec.failed_runs = 0
    entry = HistoryEntry(at=now, verdict=v.verdict, summary=v.summary, run_id=run_id,
                         commits=list(v.commits))
    _remember(rec, entry)
    if v.verdict == "fixed":
        until = v.expect_clear_by if v.expect_clear_by is not None else now + DEFAULT_WATCH_SECONDS
        rec.state = "watching"
        rec.watch_kind = "fixed"
        rec.watch_until = min(max(until, now), now + MAX_WATCH_SECONDS)
        rec.backoff_until = None
    elif v.verdict == "silenced":
        problem = validate_silence(rec.alertname, v.silence, rec.instances)
        if problem is not None or v.silence is None or v.silence.days is None:
            refused = f"silence refused: {problem}"
            entry.verdict = "stuck"
            entry.summary = f"{refused}. {v.summary}"[:SUMMARY_MAX]
            _escalate(s, rec, f"stuck: {refused}", run_id, now, final_text)
            return
        ends = now + v.silence.days * 86400
        s.pending_silences.append(PendingSilence(
            alertname=rec.alertname, run_id=run_id,
            matchers=[(m.name, m.value) for m in v.silence.matchers],
            starts_at=now, ends_at=ends, reason=v.silence.reason))
        rec.state = "watching"
        rec.watch_kind = "silenced"
        rec.watch_until = ends
        rec.backoff_until = None
    elif v.verdict in ("cleared", "deferred"):
        repeats = _recent_repeats(rec, now)
        if repeats >= REPEAT_LIMIT:
            _escalate(s, rec, f"{repeats} cleared or deferred verdicts in 24 hours",
                      run_id, now, final_text)
        else:
            wait = CLEARED_BACKOFF_SECONDS if v.verdict == "cleared" else DEFERRED_BACKOFF_SECONDS
            _queue(rec, now + wait)
    else:
        _escalate(s, rec, f"stuck: {v.question or v.summary or 'no question given'}",
                  run_id, now, final_text)


def _run_failed(s: State, rec: AlertRecord, run_id: str, reason: str, now: float,
                final_text: str) -> None:
    _remember(rec, HistoryEntry(at=now, verdict="run_failed", summary=reason[:SUMMARY_MAX],
                                run_id=run_id))
    rec.failed_runs += 1
    if rec.failed_runs >= FAILED_RUN_LIMIT:
        _escalate(s, rec, f"{rec.failed_runs} runs in a row failed, the last: {reason}",
                  run_id, now, final_text)
    else:
        _queue(rec)


def apply_job(state: State, observation: JobObservation, now: float) -> State:
    """Fold what the runner says about the in-flight job into the state.

    Any escalation it raises is one thread per run: its id is the run id.
    """
    run = state.run
    if run is None or run.job_id is None or isinstance(observation, JobRunning):
        return state
    s = copy.deepcopy(state)
    run = s.run
    assert run is not None
    if isinstance(observation, JobLost):
        if run.lost_attempts < LOST_LIMIT:
            run.lost_attempts += 1
            run.job_id = None
            run.started_at = None
            _count(s.runs_total, "lost")
            return s
        observation = JobFailed(f"the job was lost {LOST_LIMIT + 1} times")
    s.run = None
    if isinstance(observation, JobFailed):
        _count(s.runs_total, "failed")
        for name in run.alertnames:
            _run_failed(s, s.record(name), run.run_id, observation.reason, now,
                        observation.final_text)
        return s
    _count(s.runs_total, "completed")
    parsed = parse_verdicts(observation.final_text, run.alertnames)
    for name in run.alertnames:
        verdict = parsed.by_name.get(name) or Verdict(
            alertname=name, verdict="deferred",
            summary=f"no verdict: {parsed.note or 'none given for this alertname'}")
        _apply_verdict(s, s.record(name), verdict, run.run_id, now, observation.final_text)
    return s


# -------------------------------------------------------------- outbox #
def _find_silence(s: State, alertname: str, run_id: str) -> PendingSilence | None:
    return next((p for p in s.pending_silences
                 if p.alertname == alertname and p.run_id == run_id), None)


def silence_created(state: State, alertname: str, run_id: str, silence_id: str) -> State:
    s = copy.deepcopy(state)
    pending = _find_silence(s, alertname, run_id)
    if pending is not None:
        s.pending_silences.remove(pending)
    rec = s.records.get(alertname)
    if rec is not None and rec.state == "watching":
        rec.silence_id = silence_id
    return s


def silence_failed(state: State, alertname: str, run_id: str, reason: str, now: float,
                   escalation_id: str) -> State:
    """Alertmanager refused or did not answer. Tried again on later ticks; after
    ``SILENCE_ATTEMPTS`` the alert escalates as ``stuck``, in the run's own
    thread when that one is still unsent."""
    s = copy.deepcopy(state)
    pending = _find_silence(s, alertname, run_id)
    if pending is None:
        return s
    pending.attempts += 1
    if pending.attempts < SILENCE_ATTEMPTS:
        return s
    s.pending_silences.remove(pending)
    rec = s.record(alertname)
    if rec.state == "watching" and rec.watch_kind == "silenced":
        unsent = any(e.escalation_id == run_id for e in s.pending_escalations)
        _escalate(s, rec, f"stuck: silence not created: {reason}",
                  run_id if unsent else escalation_id, now)
    return s


def escalations_left(state: State, now: float) -> int:
    """How many more escalation threads may open before 24 hours pass."""
    recent = sum(1 for t in state.escalations_sent_at if now - t < ESCALATION_WINDOW_SECONDS)
    return max(0, ESCALATIONS_PER_DAY - recent)


def escalation_retry_wait(state: State, now: float) -> float:
    """Seconds until the next send may be tried; 0 when it may be tried now."""
    if state.escalation_retry_at is None:
        return 0.0
    return max(0.0, state.escalation_retry_at - now)


def expire_escalations(state: State, now: float) -> State:
    """Drop each waiting escalation whose alertnames have all been gone for
    ``ESCALATION_EXPIRY_SECONDS``.

    A record that went idle before ``gone_at`` existed has no time: it is
    stamped ``now`` here, so its escalation expires 6 h after this first look.
    """
    if not state.pending_escalations:
        return state
    s = copy.deepcopy(state)
    kept = []
    for esc in s.pending_escalations:
        recs = [s.records.get(name) for name in esc.reasons]
        gone = [r for r in recs if r is not None and r.state == "idle"
                and r.absent_polls >= GONE_AFTER_POLLS]
        if not recs or len(gone) < len(recs):
            kept.append(esc)
            continue
        for r in gone:
            if r.gone_at is None:
                r.gone_at = now
        if all(now - (r.gone_at or now) >= ESCALATION_EXPIRY_SECONDS for r in gone):
            _count(s.escalations_total, "expired")
        else:
            kept.append(esc)
    s.pending_escalations = kept
    return s


def escalation_sent(state: State, escalation_id: str, link: str, now: float) -> State:
    s = copy.deepcopy(state)
    s.escalation_failures = 0
    s.escalation_retry_at = None
    esc = next((e for e in s.pending_escalations if e.escalation_id == escalation_id), None)
    if esc is None:
        return s
    s.pending_escalations.remove(esc)
    s.escalations_sent_at = [t for t in s.escalations_sent_at
                             if now - t < ESCALATION_WINDOW_SECONDS] + [now]
    for name in esc.reasons:
        rec = s.records.get(name)
        if rec is not None and rec.state == "escalated":
            rec.escalation_link = link
    _count(s.escalations_total, "ok")
    return s


def escalation_failed(state: State, escalation_id: str, now: float) -> State:
    """A send failed: count it and hold every send for a doubling wait."""
    s = copy.deepcopy(state)
    for esc in s.pending_escalations:
        if esc.escalation_id == escalation_id:
            esc.attempts += 1
    _count(s.escalations_total, "failed")
    wait = min(ESCALATION_RETRY_BASE_SECONDS * 2 ** min(s.escalation_failures, 10),
               ESCALATION_RETRY_MAX_SECONDS)
    s.escalation_failures += 1
    s.escalation_retry_at = now + wait
    return s


def with_off(state: State, off: list[str] | None) -> State:
    """Keep the off list's last good copy: ``None`` (no answer) keeps the old one."""
    if off is None or off == state.off:
        return state
    s = copy.deepcopy(state)
    s.off = list(off)
    return s
