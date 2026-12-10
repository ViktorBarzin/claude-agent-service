"""The agent's verdicts (C3) and the silences they ask for.

The run's final message carries one fenced block, info string
``alert-fixer-verdict``, holding ``{"verdicts": [...]}``. The LAST such block
counts: an agent that quotes the contract early and answers at the end is read
by its answer. A batch alertname with no readable verdict is ``deferred``; a
verdict for an alertname outside the batch is ignored.

The fixer, not the agent, creates a silence, and only after checking it: exact
matchers, one of them ``alertname`` equal to the alert, every instance firing
now matched, 1 to 14 days. A refused silence makes the verdict ``stuck``.
"""
import datetime
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from app.alert_fixer.state import PendingSilence

VERDICTS = ("fixed", "silenced", "cleared", "deferred", "stuck")
SUMMARY_MAX = 600
QUESTION_MAX = 600
SILENCE_MAX_DAYS = 14

_BLOCK = re.compile(
    r"^[ \t]*(?P<fence>`{3,}|~{3,})[ \t]*alert-fixer-verdict[ \t]*\n(?P<body>.*?)\n[ \t]*(?P=fence)[ \t]*$",
    re.MULTILINE | re.DOTALL,
)
_SHA = re.compile(r"^[0-9a-f]{7,40}$")


@dataclass(frozen=True)
class Matcher:
    name: str
    value: str
    is_equal: bool
    is_regex: bool


@dataclass(frozen=True)
class SilenceRequest:
    matchers: tuple[Matcher, ...]
    days: int | None
    reason: str
    #: Set when the request's shape was wrong; validation reports it.
    problem: str | None = None


@dataclass(frozen=True)
class Verdict:
    alertname: str
    verdict: str
    summary: str
    commits: tuple[str, ...] = ()
    expect_clear_by: float | None = None
    silence: SilenceRequest | None = None
    question: str = ""


@dataclass(frozen=True)
class ParsedVerdicts:
    by_name: dict[str, Verdict] = field(default_factory=dict)
    #: Why nothing was read, when nothing was.
    note: str = ""


def _text(raw: object, limit: int) -> str:
    return " ".join(raw.split())[:limit] if isinstance(raw, str) else ""


def _time(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.timestamp()


def _silence(raw: object) -> SilenceRequest:
    if not isinstance(raw, dict):
        return SilenceRequest((), None, "", problem="no silence object")
    matchers: list[Matcher] = []
    problem: str | None = None
    raw_matchers = raw.get("matchers")
    if not isinstance(raw_matchers, list):
        problem = "matchers is not a list"
        raw_matchers = []
    for m in raw_matchers:
        if not (isinstance(m, dict) and isinstance(m.get("name"), str)
                and isinstance(m.get("value"), str)):
            problem = "a matcher lacks a string name or value"
            continue
        matchers.append(Matcher(name=m["name"], value=m["value"],
                                is_equal=m.get("isEqual", True) is True,
                                is_regex=m.get("isRegex", False) is not False))
    days = raw.get("days")
    return SilenceRequest(
        matchers=tuple(matchers),
        days=days if isinstance(days, int) and not isinstance(days, bool) else None,
        reason=_text(raw.get("reason"), SUMMARY_MAX),
        problem=problem,
    )


def _verdict(raw: Mapping[str, object], alertname: str) -> Verdict | None:
    kind = raw.get("verdict")
    if kind not in VERDICTS:
        return None
    assert isinstance(kind, str)
    commits_raw = raw.get("commits")
    commits = tuple(c for c in commits_raw if isinstance(c, str) and _SHA.match(c)) \
        if isinstance(commits_raw, list) else ()
    return Verdict(
        alertname=alertname,
        verdict=kind,
        summary=_text(raw.get("summary"), SUMMARY_MAX),
        commits=commits,
        expect_clear_by=_time(raw.get("expect_clear_by")) if kind == "fixed" else None,
        silence=_silence(raw.get("silence")) if kind == "silenced" else None,
        question=_text(raw.get("question"), QUESTION_MAX),
    )


def parse_verdicts(text: str, batch: Sequence[str]) -> ParsedVerdicts:
    """Every batch alertname's verdict. Missing ones are filled in as
    ``deferred`` by the caller; ``note`` says why a whole block was unreadable."""
    blocks = list(_BLOCK.finditer(text or ""))
    if not blocks:
        return ParsedVerdicts(note="the run's final message has no alert-fixer-verdict block")
    try:
        data: object = json.loads(blocks[-1].group("body"))
    except ValueError as exc:
        return ParsedVerdicts(note=f"the verdict block is not JSON: {exc}")
    items = data.get("verdicts") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return ParsedVerdicts(note="the verdict block has no verdicts list")
    wanted = set(batch)
    out: dict[str, Verdict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("alertname")
        if not isinstance(name, str) or name not in wanted or name in out:
            continue
        verdict = _verdict({str(k): v for k, v in item.items()}, name)
        if verdict is not None:
            out[name] = verdict
    return ParsedVerdicts(by_name=out)


def validate_silence(alertname: str, request: SilenceRequest | None,
                     instances: Sequence[Mapping[str, str]]) -> str | None:
    """Why the silence is refused, or ``None`` when it may be created."""
    if request is None:
        return "no silence object"
    if request.problem:
        return request.problem
    if not request.matchers:
        return "no matchers"
    if any(not m.is_equal or m.is_regex for m in request.matchers):
        return "every matcher must be exact (isEqual true, isRegex false)"
    if not any(m.name == "alertname" and m.value == alertname for m in request.matchers):
        return f"no matcher alertname={alertname}"
    if request.days is None or not 1 <= request.days <= SILENCE_MAX_DAYS:
        return f"days must be 1 to {SILENCE_MAX_DAYS}"
    if not request.reason:
        return "no reason"
    if not instances:
        return "no firing instance is known to check the matchers against"
    for labels in instances:
        if not all(labels.get(m.name) == m.value for m in request.matchers):
            return "the matchers miss an instance that is firing now"
    return None


def _iso(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat()


def silence_body(silence: PendingSilence) -> dict[str, object]:
    """The ``POST /api/v2/silences`` payload."""
    return {
        "matchers": [{"name": n, "value": v, "isEqual": True, "isRegex": False}
                     for n, v in silence.matchers],
        "startsAt": _iso(silence.starts_at),
        "endsAt": _iso(silence.ends_at),
        "createdBy": "alert-fixer",
        "comment": f"{silence.reason} (alert fixer run {silence.run_id})",
    }
