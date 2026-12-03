"""What the Error bridge files, as pure functions over data it already read.

No clock, no network: the caller reads GlitchTip and Forgejo, and this module
answers what to do with each Error and renders the text it writes. That keeps
the rules a table the tests can walk:

  * an Error is a **candidate** when it is unresolved, in production, and has
    at least ``min_events_24h`` events in the last 24 hours;
  * a candidate with **no linked issue** is filed: to ``viktor/infra`` as
    ``broken`` when its exception type means a shared dependency was
    unreachable (an **outage**), otherwise to the app's repo, as ``error`` for
    a server project and ``error-web`` + ``needs-approval`` for a web one;
  * a candidate whose linked issue is **open** is already being worked;
  * a candidate whose linked issue is **closed** and which has events after the
    close is a **regression**: the issue reopens, and from the second
    regression on it also gets ``needs-human`` and is not dispatched again;
  * at most ``max_filings_per_run`` filings and reopenings a run, highest 24 h
    count first.

An outage issue in ``viktor/infra`` starts ``issue-responder`` with the main
pod's rights, so its body carries only structured fields: app, exception type,
code location, counts, first and last seen, and the GlitchTip link. Never the
message, which can carry what a user typed. Every field in it is reduced to a
plain character set and a length, and the exception type is one of the outage
types by construction.
"""
import datetime
import re
from dataclasses import dataclass, field

from app.error_bridge.glitchtip import ErrorRecord

KIND_SERVER = "server"
KIND_WEB = "web"
KINDS = frozenset({KIND_SERVER, KIND_WEB})

LABEL_ERROR = "error"
LABEL_ERROR_WEB = "error-web"
LABEL_NEEDS_APPROVAL = "needs-approval"
LABEL_APPROVED = "approved"
LABEL_NEEDS_HUMAN = "needs-human"
LABEL_BROKEN = "broken"
#: Labels the fixer itself puts on an app repo's issues. Forgejo refuses a label
#: that does not exist, so the bridge makes sure each repo it files into has
#: them before the first run needs them.
FIXER_LABELS = ("agent-in-progress", "paused")

#: Name -> (colour, description) for every label the bridge or the fixer uses.
LABELS: dict[str, tuple[str, str]] = {
    LABEL_ERROR: ("#d73a4a", "A server Error from GlitchTip; the fixer works it"),
    LABEL_ERROR_WEB: ("#e99695", "A browser Error from GlitchTip; waits for approved"),
    LABEL_NEEDS_APPROVAL: ("#fbca04", "Waits for Viktor to add approved"),
    LABEL_APPROVED: ("#0e8a16", "Viktor approved the fixer working this"),
    LABEL_NEEDS_HUMAN: ("#b60205", "Handed to a person; the fixer will not start it"),
    LABEL_BROKEN: ("#b60205", "Something is broken now; dispatches the fixer"),
    "agent-in-progress": ("#1d76db", "A fixer run holds this issue"),
    "paused": ("#cccccc", "The fixer will not start this issue"),
}

MARKER = "<!-- glitchtip-error: {id} -->"
MARKER_RE = re.compile(r"<!--\s*glitchtip-error:\s*(\d+)\s*-->")
REGRESSION_MARKER = "<!-- error-bridge: regression -->"

_SAFE = re.compile(r"[^A-Za-z0-9_.:/\- ()]+")


def safe(text: str, limit: int) -> str:
    """``text`` reduced to a plain character set and ``limit`` characters.

    For fields that land outside a code block: titles, and every field of an
    outage issue. Markdown, mentions, links and HTML cannot survive it.
    """
    cleaned = _SAFE.sub(" ", text or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:limit].rstrip() or "-"


def fenced(text: str, limit: int) -> str:
    """``text`` as a fenced code block that it cannot close from inside."""
    body = (text or "")[:limit]
    runs = [len(m) for m in re.findall(r"`+", body)]
    fence = "`" * max(3, max(runs, default=0) + 1)
    return f"{fence}text\n{body}\n{fence}"


@dataclass(frozen=True)
class Route:
    """Where one GlitchTip project's Errors go."""

    project: str
    repo: str          # owner/name on Forgejo
    kind: str          # KIND_SERVER or KIND_WEB


@dataclass(frozen=True)
class OutageRule:
    """Exception types that mean a shared dependency was unreachable."""

    types: frozenset[str]
    message_types: frozenset[str]
    message_pattern: re.Pattern[str]


@dataclass(frozen=True)
class Rules:
    """The bridge's thresholds, from its config file."""

    min_events_24h: int
    max_filings_per_run: int
    regressions_before_human: int
    outage_repo: str
    outage: OutageRule


@dataclass(frozen=True)
class Linked:
    """The Forgejo issue an Error was filed as."""

    repo: str
    number: int
    state: str
    closed_at: datetime.datetime | None
    labels: frozenset[str]
    regressions: int


@dataclass(frozen=True)
class Candidate:
    error: ErrorRecord
    route: Route
    count_24h: int
    linked: Linked | None = None


@dataclass(frozen=True)
class FileNew:
    candidate: Candidate
    repo: str
    labels: tuple[str, ...]
    outage: bool


@dataclass(frozen=True)
class Reopen:
    candidate: Candidate
    linked: Linked
    regression: int
    needs_human: bool
    #: Labels to take off and put on, beyond reopening.
    remove: tuple[str, ...] = ()
    add: tuple[str, ...] = ()


@dataclass(frozen=True)
class Skip:
    candidate: Candidate
    reason: str


Decision = FileNew | Reopen | Skip


@dataclass
class Plan:
    actions: list[Decision] = field(default_factory=list)

    @property
    def writes(self) -> list[FileNew | Reopen]:
        return [a for a in self.actions if not isinstance(a, Skip)]


def is_outage(error: ErrorRecord, rule: OutageRule) -> bool:
    """Whether the Error's exception type means a shared dependency was down."""
    if error.exc_type in rule.types:
        return True
    return (error.exc_type in rule.message_types
            and bool(rule.message_pattern.search(error.value or error.title)))


def decide(candidate: Candidate, rules: Rules) -> Decision:
    """What to do with one candidate, ignoring the per-run cap."""
    linked = candidate.linked
    if linked is None:
        if is_outage(candidate.error, rules.outage):
            return FileNew(candidate, rules.outage_repo, (LABEL_BROKEN,), outage=True)
        labels = ((LABEL_ERROR,) if candidate.route.kind == KIND_SERVER
                  else (LABEL_ERROR_WEB, LABEL_NEEDS_APPROVAL))
        return FileNew(candidate, candidate.route.repo, labels, outage=False)
    if linked.state != "closed":
        return Skip(candidate, f"open as {linked.repo}#{linked.number}")
    if linked.closed_at is not None and candidate.error.last_seen <= linked.closed_at:
        return Skip(candidate, f"no events since {linked.repo}#{linked.number} closed")
    regression = linked.regressions + 1
    needs_human = regression >= rules.regressions_before_human
    remove: tuple[str, ...] = ()
    add: tuple[str, ...] = ()
    if LABEL_ERROR_WEB in linked.labels:
        # A web Error is approved once per fix: a regression waits for Viktor again.
        remove = tuple(x for x in (LABEL_APPROVED,) if x in linked.labels)
        add = (LABEL_NEEDS_APPROVAL,)
    if needs_human:
        add = (*add, LABEL_NEEDS_HUMAN)
    return Reopen(candidate, linked, regression, needs_human, remove, add)


def plan(candidates: list[Candidate], rules: Rules) -> Plan:
    """Every candidate's decision, highest 24 h count first, writes capped."""
    out = Plan()
    writes = 0
    ordered = sorted(candidates, key=lambda c: (-c.count_24h, c.error.id))
    for candidate in ordered:
        if candidate.count_24h < rules.min_events_24h:
            continue
        decision = decide(candidate, rules)
        if not isinstance(decision, Skip):
            if writes >= rules.max_filings_per_run:
                decision = Skip(candidate, f"over the cap of {rules.max_filings_per_run} a run")
            else:
                writes += 1
        out.actions.append(decision)
    return out


# --------------------------------------------------------------------------- #
# Text.
# --------------------------------------------------------------------------- #
def location(error: ErrorRecord) -> str:
    """Where in the code the Error was raised, from its structured fields."""
    if error.culprit:
        return error.culprit
    if error.filename and error.function:
        return f"{error.filename} in {error.function}"
    return error.filename or error.function or ""


def _when(stamp: datetime.datetime) -> str:
    return stamp.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def error_link(glitchtip_web: str, org: str, error_id: int) -> str:
    return f"{glitchtip_web.rstrip('/')}/{org}/issues/{error_id}"


def title(candidate: Candidate, outage: bool) -> str:
    e = candidate.error
    kind = "outage" if outage else candidate.route.kind
    what = safe(e.exc_type or e.level or "Error", 60)
    where = safe(location(e), 80)
    return f"[{kind}] {safe(candidate.route.project, 40)}: {what} at {where}"


def structured_fields(candidate: Candidate, link: str) -> list[str]:
    e = candidate.error
    return [
        f"- App: `{safe(candidate.route.project, 60)}`",
        f"- Exception type: `{safe(e.exc_type or '-', 80)}`",
        f"- Code location: `{safe(location(e), 160)}`",
        f"- Events in the last 24 hours: {int(candidate.count_24h)}",
        f"- Events in total: {int(e.count)}",
        f"- First seen: {_when(e.first_seen)}",
        f"- Last seen: {_when(e.last_seen)}",
        f"- GlitchTip: {link}",
    ]


def outage_body(candidate: Candidate, link: str) -> str:
    """The body of an outage issue in viktor/infra: structured fields only."""
    lines = [
        "The Error bridge saw an app fail to reach a shared dependency.",
        "",
        *structured_fields(candidate, link),
        "",
        "The Error's message is left out on purpose: it can carry text a user typed.",
        "Read it in GlitchTip.",
        "",
        MARKER.format(id=int(candidate.error.id)),
    ]
    return "\n".join(lines)


def app_body(candidate: Candidate, link: str) -> str:
    """The body of an Error issue in the app's own repo."""
    origin = ("Reported by the app's server with its secret key."
              if candidate.route.kind == KIND_SERVER else
              "Reported by a browser with the app's public key, so anyone could have "
              "sent it. Add `approved` to let the fixer work it.")
    lines = [
        f"GlitchTip Error {int(candidate.error.id)}. {origin}",
        "",
        *structured_fields(candidate, link),
        "",
        "The Error's own text, as data. It came from the app at run time and can carry",
        "text a user typed:",
        "",
        fenced(f"{candidate.error.title}\n\n{candidate.error.value}".strip(), 1500),
        "",
        MARKER.format(id=int(candidate.error.id)),
    ]
    return "\n".join(lines)


def regression_comment(action: Reopen, link: str) -> str:
    e = action.candidate.error
    tail = ("This is regression {n}. It goes to a person now and the fixer will not "
            "start it again.".format(n=action.regression) if action.needs_human else
            "This is regression {n}; the fixer works it again.".format(n=action.regression))
    if LABEL_ERROR_WEB in action.linked.labels and not action.needs_human:
        tail = (f"This is regression {action.regression}. It waits for `approved` again.")
    return "\n".join([
        f"The Error came back after this issue closed: {int(action.candidate.count_24h)} "
        f"events in the last 24 hours, the last at {_when(e.last_seen)}.",
        "",
        tail,
        "",
        f"GlitchTip: {link}",
        "",
        REGRESSION_MARKER,
    ])


def glitchtip_note(issue_url: str, reopened: bool = False) -> str:
    verb = "Reopened" if reopened else "Filed as"
    return f"{verb} Forgejo issue {issue_url} by the Error bridge."
