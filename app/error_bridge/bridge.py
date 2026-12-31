"""One Error bridge run: read GlitchTip and Forgejo, decide, then write or print.

The run reads every routed project's unresolved production Errors seen in the
last 24 hours, their 24 h event counts, and the issues ``error-bot`` has filed.
:mod:`app.error_bridge.rules` decides; this module does the I/O.

**The link between an Error and its issue** is written twice: a note on the
Error in GlitchTip naming the issue URL, for a person reading GlitchTip, and the
marker ``<!-- glitchtip-error: <id> -->`` in the issue body. The run finds a
link by reading the markers in issues ``error-bot`` created, because Forgejo is
where the issue's state lives and a marker cannot point at the wrong issue; a
note that failed to write therefore costs nothing but the note.

**Burst alerts**: every run also makes sure each server project has the
bridge's GlitchTip alert to Slack #alerts (:mod:`app.error_bridge.alerts`).
Without ``ERROR_BRIDGE_SLACK_WEBHOOK_URL`` that step fails the run and the
filing still happens.

**Dry run** (``ERROR_BRIDGE_DRY_RUN=true``) reads everything and writes nothing:
no issue, label, comment or note. Each line it prints is one thing a live run
would do.
"""
import datetime
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass

from app.error_bridge import alerts, rules
from app.error_bridge.config import BridgeConfig
from app.error_bridge.glitchtip import ErrorRecord, GlitchTipClient, parse_time
from app.fixer.forgejo import ForgejoClient

log = logging.getLogger("error_bridge")

#: How far back the run looks for issues error-bot filed, per repo: 20 pages of
#: 50. Far beyond what a daily run filing at most 10 reaches in years.
ISSUE_PAGES = 20
ISSUE_PAGE_SIZE = 50


@dataclass
class Outcome:
    """What a run did, or would do in a dry run. One line per action."""

    lines: list[str]
    failures: int = 0


class BridgeForgejo:
    """The Forgejo calls the bridge makes, over :class:`ForgejoClient` per owner."""

    def __init__(self, cfg: BridgeConfig,
                 make: Callable[[str], ForgejoClient] | None = None) -> None:
        self._cfg = cfg
        self._make = make or (lambda owner: ForgejoClient(cfg.forgejo_api,
                                                          cfg.forgejo_token, owner))
        self._clients: dict[str, ForgejoClient] = {}

    def client(self, repo: str) -> tuple[ForgejoClient, str]:
        owner, name = repo.split("/", 1)
        if owner not in self._clients:
            self._clients[owner] = self._make(owner)
        return self._clients[owner], name

    def filed_by_bot(self, repo: str) -> list[dict]:
        """Every issue (open and closed) the bot created in ``repo``, newest first."""
        client, name = self.client(repo)
        out: list[dict] = []
        for page in range(1, ISSUE_PAGES + 1):
            batch = client.issues_created_by(name, self._cfg.bot_login, page=page,
                                             limit=ISSUE_PAGE_SIZE)
            out.extend(batch)
            if len(batch) < ISSUE_PAGE_SIZE:
                break
        return out

    def regressions(self, repo: str, number: int) -> int:
        client, name = self.client(repo)
        return sum(1 for c in client.list_comments(name, number)
                   if rules.REGRESSION_MARKER in str(c.get("body") or ""))

    def missing_labels(self, repo: str, wanted: list[str]) -> list[str]:
        client, name = self.client(repo)
        have = client.label_names(name)
        return [label for label in wanted if label not in have]


def _labels(raw: dict) -> frozenset[str]:
    return frozenset(str(x.get("name")) for x in raw.get("labels") or [] if x.get("name"))


def link_index(forgejo: BridgeForgejo, repos: set[str]) -> dict[int, tuple[str, dict]]:
    """Error id -> (repo, issue) for every marker in an issue the bot filed.

    Where one Error was filed more than once, the newest issue wins.
    """
    index: dict[int, tuple[str, dict]] = {}
    for repo in sorted(repos):
        for raw in forgejo.filed_by_bot(repo):
            found = rules.MARKER_RE.search(str(raw.get("body") or ""))
            if found is None:
                continue
            error_id = int(found.group(1))
            known = index.get(error_id)
            if known is None or _created(raw) > _created(known[1]):
                index[error_id] = (repo, raw)
    return index


def _created(raw: dict) -> datetime.datetime:
    stamp = raw.get("created_at")
    return parse_time(stamp) if stamp else datetime.datetime.min.replace(
        tzinfo=datetime.timezone.utc)


def _linked(forgejo: BridgeForgejo, repo: str, raw: dict) -> rules.Linked:
    state = str(raw.get("state") or "open")
    closed_at = parse_time(raw["closed_at"]) if raw.get("closed_at") else None
    number = int(raw.get("number") or 0)
    return rules.Linked(repo=repo, number=number, state=state, closed_at=closed_at,
                        labels=_labels(raw),
                        regressions=forgejo.regressions(repo, number) if state == "closed" else 0)


def gather(cfg: BridgeConfig, glitchtip: GlitchTipClient, forgejo: BridgeForgejo,
           now: datetime.datetime) -> tuple[list[rules.Candidate], int]:
    """Every candidate with its 24 h count and link. Returns (candidates, failures)."""
    since = now - datetime.timedelta(hours=24)
    failures = 0
    seen: list[tuple[rules.Route, ErrorRecord]] = []
    for route in cfg.routes:
        try:
            for error in glitchtip.unresolved(route.project, cfg.environment, since):
                seen.append((route, error))
        except Exception as exc:  # one project must not stop the others
            failures += 1
            log.warning("error bridge: cannot read %s (%s)", route.project, exc)
    if not seen:
        return [], failures
    counts = glitchtip.counts_24h(e.id for _, e in seen)
    above = [(route, e) for route, e in seen
             if counts.get(e.id, 0) >= cfg.rules.min_events_24h]
    if not above:
        return [], failures
    repos = {route.repo for route, _ in above} | {cfg.rules.outage_repo}
    index = link_index(forgejo, repos)
    candidates = []
    for route, error in above:
        found = index.get(error.id)
        linked = _linked(forgejo, *found) if found else None
        candidates.append(rules.Candidate(error=error, route=route,
                                          count_24h=counts.get(error.id, 0), linked=linked))
    return candidates, failures


def run(cfg: BridgeConfig, glitchtip: GlitchTipClient, forgejo: BridgeForgejo,
        now: datetime.datetime) -> Outcome:
    """One run: decide, then write (or, in a dry run, print)."""
    candidates, failures = gather(cfg, glitchtip, forgejo, now)
    plan = rules.plan(candidates, cfg.rules)
    out = Outcome(lines=[], failures=failures)
    for action in plan.actions:
        if isinstance(action, rules.Skip):
            out.lines.append(_line("skip", action.candidate, reason=action.reason))
    _ensure_labels(cfg, forgejo, plan, out)
    for action in plan.writes:
        try:
            if isinstance(action, rules.FileNew):
                _file(cfg, glitchtip, forgejo, action, out)
            else:
                _reopen(cfg, glitchtip, forgejo, action, out)
        except Exception as exc:  # the next action may still succeed
            out.failures += 1
            log.warning("error bridge: Error %s: %s", action.candidate.error.id, exc)
    sync_alerts(cfg, glitchtip, out)
    return out


def sync_alerts(cfg: BridgeConfig, glitchtip: GlitchTipClient, out: Outcome) -> None:
    """Give every server project the bridge's burst alert, as it should be."""
    if not cfg.slack_webhook:
        out.failures += 1
        log.error("error bridge: ERROR_BRIDGE_SLACK_WEBHOOK_URL is not set; "
                  "burst alerts not checked")
        return
    for route in cfg.routes:
        if route.kind != rules.KIND_SERVER:
            continue
        try:
            change = alerts.decide(glitchtip.project_alerts(route.project),
                                   cfg.slack_webhook, cfg.environment)
            if change is None:
                continue
            verb = "create-alert" if isinstance(change, alerts.Create) else "update-alert"
            extra = {"alert": change.alert_id} if isinstance(change, alerts.Update) else {}
            out.lines.append(json.dumps({"action": verb, "project": route.project,
                                         "name": alerts.NAME, **extra}, sort_keys=True))
            if cfg.dry_run:
                continue
            if isinstance(change, alerts.Create):
                glitchtip.create_alert(route.project, change.payload)
            else:
                glitchtip.update_alert(route.project, change.alert_id, change.payload)
        except Exception as exc:  # one project must not stop the others
            out.failures += 1
            log.warning("error bridge: burst alert on %s: %s", route.project, exc)


def _line(verb: str, candidate: rules.Candidate, **extra: object) -> str:
    return json.dumps({"action": verb, "error": candidate.error.id,
                       "project": candidate.route.project,
                       "events_24h": candidate.count_24h, **extra}, sort_keys=True)


def _ensure_labels(cfg: BridgeConfig, forgejo: BridgeForgejo, plan: rules.Plan,
                   out: Outcome) -> None:
    """Make sure every repo this run writes to has the labels the flow uses."""
    wanted: dict[str, list[str]] = {}
    for action in plan.writes:
        if isinstance(action, rules.FileNew):
            repo = action.repo
            names = list(action.labels) + ([] if action.outage else
                                           [rules.LABEL_APPROVED, rules.LABEL_NEEDS_APPROVAL,
                                            rules.LABEL_NEEDS_HUMAN, *rules.FIXER_LABELS])
        else:
            repo = action.linked.repo
            names = list(action.add) + [rules.LABEL_NEEDS_HUMAN]
        wanted.setdefault(repo, [])
        wanted[repo].extend(n for n in names if n not in wanted[repo])
    for repo, names in sorted(wanted.items()):
        for label in forgejo.missing_labels(repo, names):
            out.lines.append(json.dumps({"action": "create-label", "repo": repo,
                                         "label": label}, sort_keys=True))
            if not cfg.dry_run:
                client, name = forgejo.client(repo)
                colour, description = rules.LABELS[label]
                client.create_label(name, label, colour, description)


def _file(cfg: BridgeConfig, glitchtip: GlitchTipClient, forgejo: BridgeForgejo,
          action: rules.FileNew, out: Outcome) -> None:
    candidate = action.candidate
    link = rules.error_link(cfg.glitchtip_web, cfg.org, candidate.error.id)
    title = rules.title(candidate, action.outage)
    body = rules.outage_body(candidate, link) if action.outage else rules.app_body(candidate, link)
    out.lines.append(_line("file", candidate, repo=action.repo, labels=list(action.labels),
                           title=title))
    if cfg.dry_run:
        return
    client, name = forgejo.client(action.repo)
    number = client.create_issue(name, title, body, list(action.labels))
    if not number:
        raise RuntimeError(f"forgejo filed no issue in {action.repo}")
    url = cfg.issue_url(action.repo, number)
    try:
        glitchtip.add_comment(candidate.error.id, rules.glitchtip_note(url))
    except Exception as exc:  # the marker in the issue is the link the run reads
        log.warning("error bridge: note on Error %s failed (%s); %s still links it",
                    candidate.error.id, exc, url)


def _reopen(cfg: BridgeConfig, glitchtip: GlitchTipClient, forgejo: BridgeForgejo,
            action: rules.Reopen, out: Outcome) -> None:
    candidate, linked = action.candidate, action.linked
    link = rules.error_link(cfg.glitchtip_web, cfg.org, candidate.error.id)
    out.lines.append(_line("reopen", candidate, repo=linked.repo, issue=linked.number,
                           regression=action.regression, needs_human=action.needs_human,
                           remove=list(action.remove), add=list(action.add)))
    if cfg.dry_run:
        return
    client, name = forgejo.client(linked.repo)
    # Labels first, so the reopened issue is never briefly dispatchable with the
    # old approval on it.
    for label in action.remove:
        client.remove_label(name, linked.number, label)
    for label in action.add:
        client.add_label(name, linked.number, label)
    client.comment(name, linked.number, rules.regression_comment(action, link))
    client.reopen(name, linked.number)
    url = cfg.issue_url(linked.repo, linked.number)
    try:
        glitchtip.add_comment(candidate.error.id, rules.glitchtip_note(url, reopened=True))
    except Exception as exc:
        log.warning("error bridge: note on Error %s failed (%s)", candidate.error.id, exc)
