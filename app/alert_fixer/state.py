"""The alert fixer's record: what it knows about each alertname, kept on disk.

One JSON file (``ALERT_FIXER_STATE``) holds the whole state. The loop is its
only writer, and each save goes to a temporary file in the same directory,
is fsynced, and replaces the old file with ``os.replace``, so a pod killed
mid-write leaves the previous state whole.

The silences and escalations still to send live here too, not in memory: a
verdict that asked for a silence is honoured after a restart, and an escalation
that failed is retried on later ticks, with a growing wait, until the devvm
takes it.

Times are unix epoch seconds throughout.
"""
import json
import logging
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Literal, cast

log = logging.getLogger("alert_fixer.state")

SCHEMA_VERSION = 1

AlertState = Literal["idle", "queued", "running", "watching", "escalated"]
ALERT_STATES: tuple[AlertState, ...] = ("idle", "queued", "running", "watching", "escalated")

#: A history entry's verdict: the agent's five, plus a run that ended without one.
HISTORY_VERDICTS = ("fixed", "silenced", "cleared", "deferred", "stuck", "run_failed")
WatchKind = Literal["fixed", "silenced"]


@dataclass
class HistoryEntry:
    at: float
    verdict: str
    summary: str
    run_id: str
    commits: list[str] = field(default_factory=list)


@dataclass
class AlertRecord:
    """Everything the fixer keeps about one alertname."""

    alertname: str
    state: AlertState = "idle"
    severity: str = ""
    #: ``prometheus`` or ``loki``: whose answer decides whether it is absent.
    source: str = ""
    #: Start of the current firing episode.
    first_seen: float = 0.0
    #: Successful polls in a row that did not see it.
    absent_polls: int = 0
    #: Whether the last successful poll found it firing, unsilenced,
    #: uninhibited and switched on. Only such alertnames are dispatched.
    eligible: bool = False
    #: Fingerprints of every instance seen in this episode.
    fingerprints: list[str] = field(default_factory=list)
    #: The raw labels of each eligible instance at the last poll. Silences are
    #: checked against these; only sanitized copies reach the agent.
    instances: list[dict[str, str]] = field(default_factory=list)
    history: list[HistoryEntry] = field(default_factory=list)
    #: When a run last took it; the batch takes the oldest first.
    last_attempt: float | None = None
    backoff_until: float | None = None
    watch_until: float | None = None
    watch_kind: WatchKind | None = None
    #: Fixes or silences in a row that did not hold.
    not_held: int = 0
    #: Runs in a row that ended without a verdict for it.
    failed_runs: int = 0
    escalation_reason: str | None = None
    escalation_link: str | None = None
    silence_id: str | None = None
    #: When it last went idle because it stopped firing; ``None`` while it
    #: fires, and for a record saved before this field existed.
    gone_at: float | None = None


@dataclass
class Run:
    """The one run in flight. ``job_id`` is ``None`` until a job holds it: just
    batched, waiting for the issue fixer to free infra, or lost and due again."""

    run_id: str
    alertnames: list[str]
    created_at: float
    job_id: str | None = None
    started_at: float | None = None
    lost_attempts: int = 0


@dataclass
class PendingSilence:
    alertname: str
    run_id: str
    #: Exact matchers, already validated: (label name, value).
    matchers: list[tuple[str, str]]
    starts_at: float
    ends_at: float
    reason: str
    attempts: int = 0


@dataclass
class PendingEscalation:
    #: ``run_id`` on the wire; ``t3-escalate`` opens one thread per id.
    escalation_id: str
    #: alertname -> why it was escalated.
    reasons: dict[str, str]
    created_at: float
    #: The run's final assistant text, when a run produced this escalation.
    final_text: str = ""
    attempts: int = 0


@dataclass
class State:
    records: dict[str, AlertRecord] = field(default_factory=dict)
    run: Run | None = None
    #: The last good copy of the notify page's off list.
    off: list[str] = field(default_factory=list)
    pending_silences: list[PendingSilence] = field(default_factory=list)
    pending_escalations: list[PendingEscalation] = field(default_factory=list)
    last_poll_success: float | None = None
    last_run_start: float | None = None
    runs_total: dict[str, int] = field(default_factory=dict)
    escalations_total: dict[str, int] = field(default_factory=dict)
    #: When each escalation of the last 24 hours went out; the daily budget
    #: counts these.
    escalations_sent_at: list[float] = field(default_factory=list)
    #: Sends in a row that failed; reset by the next send that works.
    escalation_failures: int = 0
    #: After a failed send, no escalation is sent before this time.
    escalation_retry_at: float | None = None
    version: int = SCHEMA_VERSION

    def record(self, alertname: str) -> AlertRecord:
        """The record for ``alertname``, created idle on first use."""
        rec = self.records.get(alertname)
        if rec is None:
            rec = AlertRecord(alertname=alertname)
            self.records[alertname] = rec
        return rec


# ------------------------------------------------------------------ JSON #
def to_json(state: State) -> dict[str, object]:
    return cast(dict[str, object], asdict(state))


class StateError(ValueError):
    """The state file does not hold a state this code can read."""


def _obj(raw: object, where: str) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise StateError(f"{where}: expected an object")
    return {str(k): v for k, v in raw.items()}


def _list(raw: object, where: str) -> list[object]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StateError(f"{where}: expected a list")
    return list(raw)


def _str(raw: object, where: str, default: str = "") -> str:
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise StateError(f"{where}: expected a string")
    return raw


def _opt_str(raw: object, where: str) -> str | None:
    return None if raw is None else _str(raw, where)


def _num(raw: object, where: str, default: float = 0.0) -> float:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise StateError(f"{where}: expected a number")
    return float(raw)


def _opt_num(raw: object, where: str) -> float | None:
    return None if raw is None else _num(raw, where)


def _int(raw: object, where: str) -> int:
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise StateError(f"{where}: expected an integer")
    return raw


def _counts(raw: object, where: str) -> dict[str, int]:
    return {k: _int(v, f"{where}.{k}") for k, v in _obj(raw or {}, where).items()}


def _labels(raw: object, where: str) -> dict[str, str]:
    return {k: _str(v, f"{where}.{k}") for k, v in _obj(raw, where).items()}


def _history(raw: object, where: str) -> HistoryEntry:
    d = _obj(raw, where)
    return HistoryEntry(
        at=_num(d.get("at"), f"{where}.at"),
        verdict=_str(d.get("verdict"), f"{where}.verdict"),
        summary=_str(d.get("summary"), f"{where}.summary"),
        run_id=_str(d.get("run_id"), f"{where}.run_id"),
        commits=[_str(c, f"{where}.commits") for c in _list(d.get("commits"), where)],
    )


def _record(name: str, raw: object) -> AlertRecord:
    w = f"records.{name}"
    d = _obj(raw, w)
    state = _str(d.get("state"), f"{w}.state", "idle")
    if state not in ALERT_STATES:
        raise StateError(f"{w}.state: unknown {state!r}")
    watch_kind = _opt_str(d.get("watch_kind"), f"{w}.watch_kind")
    if watch_kind not in (None, "fixed", "silenced"):
        raise StateError(f"{w}.watch_kind: unknown {watch_kind!r}")
    return AlertRecord(
        alertname=name,
        state=state,
        severity=_str(d.get("severity"), f"{w}.severity"),
        source=_str(d.get("source"), f"{w}.source"),
        first_seen=_num(d.get("first_seen"), f"{w}.first_seen"),
        absent_polls=_int(d.get("absent_polls"), f"{w}.absent_polls"),
        eligible=bool(d.get("eligible")),
        fingerprints=[_str(f, f"{w}.fingerprints") for f in _list(d.get("fingerprints"), w)],
        instances=[_labels(i, f"{w}.instances") for i in _list(d.get("instances"), w)],
        history=[_history(h, f"{w}.history") for h in _list(d.get("history"), w)],
        last_attempt=_opt_num(d.get("last_attempt"), f"{w}.last_attempt"),
        backoff_until=_opt_num(d.get("backoff_until"), f"{w}.backoff_until"),
        watch_until=_opt_num(d.get("watch_until"), f"{w}.watch_until"),
        watch_kind=cast(WatchKind | None, watch_kind),
        not_held=_int(d.get("not_held"), f"{w}.not_held"),
        failed_runs=_int(d.get("failed_runs"), f"{w}.failed_runs"),
        escalation_reason=_opt_str(d.get("escalation_reason"), f"{w}.escalation_reason"),
        escalation_link=_opt_str(d.get("escalation_link"), f"{w}.escalation_link"),
        silence_id=_opt_str(d.get("silence_id"), f"{w}.silence_id"),
        gone_at=_opt_num(d.get("gone_at"), f"{w}.gone_at"),
    )


def _run(raw: object) -> Run | None:
    if raw is None:
        return None
    d = _obj(raw, "run")
    return Run(
        run_id=_str(d.get("run_id"), "run.run_id"),
        alertnames=[_str(a, "run.alertnames") for a in _list(d.get("alertnames"), "run")],
        created_at=_num(d.get("created_at"), "run.created_at"),
        job_id=_opt_str(d.get("job_id"), "run.job_id"),
        started_at=_opt_num(d.get("started_at"), "run.started_at"),
        lost_attempts=_int(d.get("lost_attempts"), "run.lost_attempts"),
    )


def _matcher(raw: object, where: str) -> tuple[str, str]:
    pair = _list(raw, where)
    if len(pair) != 2:
        raise StateError(f"{where}: expected [name, value]")
    return _str(pair[0], where), _str(pair[1], where)


def _silence(raw: object, i: int) -> PendingSilence:
    w = f"pending_silences[{i}]"
    d = _obj(raw, w)
    return PendingSilence(
        alertname=_str(d.get("alertname"), f"{w}.alertname"),
        run_id=_str(d.get("run_id"), f"{w}.run_id"),
        matchers=[_matcher(m, f"{w}.matchers") for m in _list(d.get("matchers"), w)],
        starts_at=_num(d.get("starts_at"), f"{w}.starts_at"),
        ends_at=_num(d.get("ends_at"), f"{w}.ends_at"),
        reason=_str(d.get("reason"), f"{w}.reason"),
        attempts=_int(d.get("attempts"), f"{w}.attempts"),
    )


def _escalation(raw: object, i: int) -> PendingEscalation:
    w = f"pending_escalations[{i}]"
    d = _obj(raw, w)
    return PendingEscalation(
        escalation_id=_str(d.get("escalation_id"), f"{w}.escalation_id"),
        reasons=_labels(d.get("reasons") or {}, f"{w}.reasons"),
        created_at=_num(d.get("created_at"), f"{w}.created_at"),
        final_text=_str(d.get("final_text"), f"{w}.final_text"),
        attempts=_int(d.get("attempts"), f"{w}.attempts"),
    )


def from_json(raw: object) -> State:
    d = _obj(raw, "state")
    version = _int(d.get("version"), "version")
    if version != SCHEMA_VERSION:
        raise StateError(f"version {version} is not {SCHEMA_VERSION}")
    records = {str(name): _record(str(name), rec)
               for name, rec in _obj(d.get("records") or {}, "records").items()}
    return State(
        records=records,
        run=_run(d.get("run")),
        off=[_str(o, "off") for o in _list(d.get("off"), "off")],
        pending_silences=[_silence(s, i) for i, s in enumerate(_list(d.get("pending_silences"), "pending_silences"))],
        pending_escalations=[_escalation(e, i) for i, e in
                             enumerate(_list(d.get("pending_escalations"), "pending_escalations"))],
        last_poll_success=_opt_num(d.get("last_poll_success"), "last_poll_success"),
        last_run_start=_opt_num(d.get("last_run_start"), "last_run_start"),
        runs_total=_counts(d.get("runs_total"), "runs_total"),
        escalations_total=_counts(d.get("escalations_total"), "escalations_total"),
        escalations_sent_at=[_num(t, "escalations_sent_at") for t in
                             _list(d.get("escalations_sent_at"), "escalations_sent_at")],
        escalation_failures=_int(d.get("escalation_failures"), "escalation_failures"),
        escalation_retry_at=_opt_num(d.get("escalation_retry_at"), "escalation_retry_at"),
        version=version,
    )


# ------------------------------------------------------------------ file #
class StateStore:
    """The state file. One writer: the loop."""

    def __init__(self, path: str) -> None:
        self.path = path

    def load(self) -> State:
        """The saved state; a fresh one when there is none.

        An unreadable file is moved aside rather than overwritten, so the
        evidence survives, and the fixer starts from an empty record: every
        firing alert is queued again, which is the safe direction.
        """
        try:
            with open(self.path, encoding="utf-8") as handle:
                raw: object = json.load(handle)
        except FileNotFoundError:
            return State()
        except (OSError, ValueError) as exc:
            self._quarantine(f"unreadable: {exc}")
            return State()
        try:
            return from_json(raw)
        except StateError as exc:
            self._quarantine(str(exc))
            return State()

    def read(self) -> State:
        """The saved state, for a reader that is not the loop: it moves nothing
        aside. Raises ``FileNotFoundError``, ``OSError`` or ``ValueError``."""
        with open(self.path, encoding="utf-8") as handle:
            raw: object = json.load(handle)
        return from_json(raw)

    def save(self, state: State) -> None:
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        payload = json.dumps(to_json(state), sort_keys=True, indent=1).encode()
        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            os.close(dir_fd)

    def _quarantine(self, why: str) -> None:
        aside = f"{self.path}.corrupt-{int(time.time())}"
        log.error("alert fixer: state file %s %s; moved to %s, starting empty",
                  self.path, why, aside)
        try:
            os.replace(self.path, aside)
        except OSError:
            pass
