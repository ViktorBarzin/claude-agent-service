"""Per-repo, per-label fixer settings.

The fixer started with one enrolled repo, so its trigger label, trust rule,
agent, prompts, CI follow-through and bot account were single values. tv
brought a second set of answers, and the Error bridge brings a third that
applies on every app repo, tv included. So a repo now has an ordered list of
:class:`RepoProfile` entries, each keyed by the label that starts it, and
:func:`match` picks the one an issue's labels select.

``infra`` keeps exactly the values the fixer had before: the configured
trigger label (``broken``), any write collaborator may trigger, the configured
agent (``issue-responder``), the infra prompts, Woodpecker follow-through, the
configured bot ignored, and comments never trigger.

``tv`` follows the user-reports build contract
(tv ``docs/design/2026-10-16-user-reports-build-contract.md``):

- ``approved`` dispatches, and only when Viktor applied it; his approval takes
  ``needs-approval`` off, whether the run starts now or waits for the drain;
- ``tv-feedback-fixer`` runs with the tv prompts;
- the service does not follow CI: the agent watches the build and deploy itself,
  and the service only notices when the run ends;
- the bots (the fixer's own ``infra-agent``, the backend's ``tv-feedback-bot``
  and the Error accounts) are ignored;
- a reply comment from Viktor on an approved issue starts a continue turn.

Every repo other than ``infra`` also takes the two Error profiles, ahead of its
own (docs/plans/2026-12-03-error-bridge-and-user-reports.md in infra):

- ``error`` applied by ``error-bot`` starts the error playbook on a server
  Error, whose secret key proves where it came from;
- ``approved`` applied by Viktor on an issue labelled ``error-web`` starts it on
  a browser Error, which anyone holding the public key could have sent.

Both run on the restricted runner (no Vault, no cluster rights, a Forgejo token
that pushes only to the app repos), with a time limit and no CI follow-through.
An app repo has no ``broken`` profile: its write collaborators include
``error-fixer``, and a label from that account must never start
``issue-responder`` with the main pod's rights.
"""
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass

from app.afk.tracker import DEFAULT_TRUSTED_ASSOCIATIONS, _parse_blocked_by, _parse_priority
from app.afk.types import Issue
from app.fixer import prompts
from app.fixer.config import FixerConfig
from app.fixer.runstate import RunRecord

log = logging.getLogger("fixer.tick")

#: The service follows the pushed commit through Woodpecker (``ci.py``).
CI_WOODPECKER = "woodpecker"
#: The service does not follow CI; the run's end is the only thing it watches.
CI_NONE = "none"

PLAYBOOK_INFRA = "infra"
PLAYBOOK_TV = "tv"
PLAYBOOK_ERROR = "error"

#: The job runs in this pod (``app.main.start_job``), with this pod's rights.
RUNNER_MAIN = "main"
#: The job runs on the restricted service, reached over HTTP.
RUNNER_RESTRICTED = "restricted"

#: An ``agent`` of this value runs the CLI with no ``--agent`` at all: the
#: prompt is the whole playbook. Distinct from ``None``, which means "the
#: configured ``FIXER_AGENT``".
NO_AGENT = ""

INFRA_REPO = "infra"

TV_REPO = "tv"
TV_TRIGGER_LABEL = "approved"
TV_APPROVER = "viktor"
TV_AGENT = "tv-feedback-fixer"
TV_FEEDBACK_BOT = "tv-feedback-bot"
TV_NEEDS_APPROVAL = "needs-approval"

ERROR_LABEL = "error"
ERROR_WEB_LABEL = "error-web"
ERROR_APPROVED_LABEL = "approved"
ERROR_NEEDS_APPROVAL = "needs-approval"
#: How many corrective pushes an error run may make after its first. The
#: service does not follow an app repo's CI, so it never dispatches a
#: fix-forward turn itself; this cap is the run's own, in its prompt, and the
#: run's time limit is the backstop.
ERROR_MAX_FIX_FORWARD = 2

#: The marker the Error bridge writes into an issue body.
ERROR_MARKER_RE = re.compile(r"<!--\s*glitchtip-error:\s*(\d+)\s*-->")


@dataclass(frozen=True)
class RepoProfile:
    """How the fixer treats one kind of issue on one repo.

    ``trusted_actors`` of ``None`` means "the repo's write collaborators and
    owner, as Forgejo reports them". ``agent`` of ``None`` means the service's
    configured agent (``FIXER_AGENT``), submitted without naming one, as before;
    :data:`NO_AGENT` means no agent at all. ``cleared_on_approval`` lists labels
    a verified trigger takes off the issue. ``requires`` lists labels the issue
    must also carry for this profile to apply. ``run_login`` is the account the
    run comments as (``None``: the fixer's own bot). ``timeout_seconds`` of
    ``None`` means the configured ceiling (none, by default).
    """

    trigger_label: str
    trusted_actors: frozenset[str] | None
    agent: str | None
    ignored_actors: frozenset[str]
    ci_mode: str
    comment_trigger: bool
    playbook: str
    cleared_on_approval: frozenset[str] = frozenset()
    requires: frozenset[str] = frozenset()
    runner: str = RUNNER_MAIN
    run_login: str | None = None
    timeout_seconds: int | None = None


def _infra_profile(cfg: FixerConfig) -> RepoProfile:
    return RepoProfile(
        trigger_label=cfg.trigger_label,
        trusted_actors=None,
        agent=None,
        ignored_actors=frozenset({cfg.bot_actor}),
        ci_mode=CI_WOODPECKER,
        comment_trigger=False,
        playbook=PLAYBOOK_INFRA,
    )


def _tv_profile(cfg: FixerConfig) -> RepoProfile:
    return RepoProfile(
        trigger_label=TV_TRIGGER_LABEL,
        trusted_actors=frozenset({TV_APPROVER}),
        agent=TV_AGENT,
        ignored_actors=frozenset({cfg.bot_actor, TV_FEEDBACK_BOT,
                                  cfg.error_bot, cfg.error_fixer}),
        ci_mode=CI_NONE,
        comment_trigger=True,
        playbook=PLAYBOOK_TV,
        cleared_on_approval=frozenset({TV_NEEDS_APPROVAL}),
    )


def _error_server_profile(cfg: FixerConfig) -> RepoProfile:
    return RepoProfile(
        trigger_label=ERROR_LABEL,
        trusted_actors=frozenset({cfg.error_bot}),
        agent=NO_AGENT,
        # error-bot is the trigger here, so it cannot also be ignored; no
        # profile with it trusted takes comments, so its comments start nothing.
        ignored_actors=frozenset({cfg.bot_actor, cfg.error_fixer}),
        ci_mode=CI_NONE,
        comment_trigger=False,
        playbook=PLAYBOOK_ERROR,
        runner=RUNNER_RESTRICTED,
        run_login=cfg.error_fixer,
        timeout_seconds=cfg.error_timeout_seconds,
    )


def _error_web_profile(cfg: FixerConfig) -> RepoProfile:
    return RepoProfile(
        trigger_label=ERROR_APPROVED_LABEL,
        trusted_actors=frozenset({TV_APPROVER}),
        agent=NO_AGENT,
        ignored_actors=frozenset({cfg.bot_actor, cfg.error_bot, cfg.error_fixer}),
        ci_mode=CI_NONE,
        comment_trigger=False,
        playbook=PLAYBOOK_ERROR,
        cleared_on_approval=frozenset({ERROR_NEEDS_APPROVAL}),
        requires=frozenset({ERROR_WEB_LABEL}),
        runner=RUNNER_RESTRICTED,
        run_login=cfg.error_fixer,
        timeout_seconds=cfg.error_timeout_seconds,
    )


def profiles_for(repo: str, cfg: FixerConfig) -> list[RepoProfile]:
    """Every profile ``repo`` has, most specific first. Never empty."""
    if repo == INFRA_REPO:
        return [_infra_profile(cfg)]
    errors = [_error_server_profile(cfg), _error_web_profile(cfg)]
    if repo == TV_REPO:
        return [*errors, _tv_profile(cfg)]
    return errors


def profile_for(repo: str, cfg: FixerConfig) -> RepoProfile:
    """The repo's own profile: the one its non-Error issues get.

    For an app repo with no profile of its own that is the server Error
    profile, so an issue none of its labels select is refused by the gates as
    not a trigger.
    """
    own = profiles_for(repo, cfg)
    return own[-1] if repo in (INFRA_REPO, TV_REPO) else own[0]


def match(repo: str, labels: Iterable[str], cfg: FixerConfig) -> RepoProfile:
    """The profile ``labels`` select on ``repo``.

    The first whose trigger label is on the issue, with every label it requires;
    the repo's own profile when none is, so the gates answer "not a trigger".
    """
    have = frozenset(labels)
    for profile in profiles_for(repo, cfg):
        if profile.trigger_label in have and profile.requires <= have:
            return profile
    return profile_for(repo, cfg)


def selects(profile: RepoProfile, labels: Iterable[str]) -> bool:
    """Whether ``labels`` carry ``profile``'s trigger and every label it requires."""
    have = frozenset(labels)
    return profile.trigger_label in have and profile.requires <= have


def repo_follows_ci(repo: str, cfg: FixerConfig) -> bool:
    """Whether the service follows CI for any run on ``repo``."""
    return any(p.ci_mode == CI_WOODPECKER for p in profiles_for(repo, cfg))


def clear_on_approval(client, profile: RepoProfile, repo: str, number: int,
                      labels: Iterable[str]) -> None:
    """Take the profile's ``cleared_on_approval`` labels off, if the issue has them."""
    for label in sorted(profile.cleared_on_approval & frozenset(labels)):
        client.remove_label(repo, number, label)


def error_id(issue_body: str) -> int | None:
    """The GlitchTip Error id the bridge recorded in an issue body, if any."""
    found = ERROR_MARKER_RE.search(issue_body or "")
    return int(found.group(1)) if found else None


# --------------------------------------------------------------------------- #
# Prompts by playbook.
# --------------------------------------------------------------------------- #
def _error_turn(profile: RepoProfile, cfg: FixerConfig, *, owner: str, repo: str,
                number: int, title: str, issue_url: str, issue_body: str,
                restart: bool) -> str:
    return prompts.error_turn(
        owner=owner, repo=repo, number=number, title=title, issue_url=issue_url,
        error_id=error_id(issue_body), web=ERROR_WEB_LABEL in profile.requires,
        glitchtip_url=cfg.glitchtip_url, forgejo_api=cfg.forgejo_api,
        forgejo_web=cfg.forgejo_web, max_fix_forward=ERROR_MAX_FIX_FORWARD,
        restart=restart,
    )


def first_turn(profile: RepoProfile, *, owner: str, repo: str, number: int, title: str,
               issue_url: str, cfg: FixerConfig | None = None,
               issue_body: str = "") -> str:
    common = dict(owner=owner, repo=repo, number=number, title=title, issue_url=issue_url)
    if profile.playbook == PLAYBOOK_ERROR:
        return _error_turn(profile, cfg or FixerConfig(), **common,
                           issue_body=issue_body, restart=False)
    if profile.playbook == PLAYBOOK_TV:
        return prompts.tv_first_turn(**common)
    return prompts.first_turn(**common, trigger_label=profile.trigger_label)


def redispatch_turn(profile: RepoProfile, *, owner: str, repo: str, number: int,
                    title: str, issue_url: str, cfg: FixerConfig | None = None,
                    issue_body: str = "") -> str:
    common = dict(owner=owner, repo=repo, number=number, title=title, issue_url=issue_url)
    if profile.playbook == PLAYBOOK_ERROR:
        return _error_turn(profile, cfg or FixerConfig(), **common,
                           issue_body=issue_body, restart=True)
    if profile.playbook == PLAYBOOK_TV:
        return prompts.tv_redispatch_turn(**common)
    return prompts.redispatch_turn(**common)


def fix_forward_turn(profile: RepoProfile, *, owner: str, repo: str, number: int,
                     title: str, issue_url: str, record: RunRecord) -> str:
    """Only a repo whose CI the service follows has a corrective turn."""
    if profile.ci_mode != CI_WOODPECKER:
        raise ValueError(f"{repo} has no fix-forward turn: the service does not follow its CI")
    return prompts.fix_forward_turn(owner=owner, repo=repo, number=number, title=title,
                                    issue_url=issue_url, record=record)


def continue_turn(profile: RepoProfile, *, owner: str, repo: str, number: int, title: str,
                  issue_url: str, reply: str) -> str:
    """The turn a trusted reply comment starts. Only comment-triggered repos have one."""
    if not profile.comment_trigger:
        raise ValueError(f"{repo} is not triggered by comments")
    return prompts.tv_continue_turn(owner=owner, repo=repo, number=number, title=title,
                                    issue_url=issue_url, reply=reply)


# --------------------------------------------------------------------------- #
# The drain's tracker.
# --------------------------------------------------------------------------- #
def _label_names(raw: dict) -> list[str]:
    return [str(lbl.get("name")) for lbl in raw.get("labels") or [] if lbl.get("name")]


class RepoTrackers:
    """The drain's tracker across every enrolled repo and every profile.

    For each repo it lists the issues each profile's trigger label selects, and
    decides trust per issue from the profile that issue's labels select: a fixed
    trusted set is checked by the login that last applied the trigger label, and
    a collaborator-trust profile (infra) by the author association Forgejo's
    client synthesises, exactly as before. Every profile is expressible, so no
    repo's settings can stop the drain for the others; a repo whose issues
    cannot be listed is skipped for the tick and logged.
    """

    def __init__(self, client, cfg: FixerConfig) -> None:
        self._client = client
        self._cfg = cfg

    def _trusted(self, repo: str, number: int, profile: RepoProfile) -> bool:
        """Whether the LAST application of the trigger label came from someone
        the profile trusts. Fail-closed: no attributable application, no trust."""
        last: dict | None = None
        for event in self._client.label_events(repo, number):
            if event.get("event") != "labeled":
                continue
            if (event.get("label") or {}).get("name") != profile.trigger_label:
                continue
            last = event
        if last is None:
            return False
        if profile.trusted_actors is None:
            return last.get("author_association") in DEFAULT_TRUSTED_ASSOCIATIONS
        login = str((last.get("actor") or {}).get("login") or "")
        return bool(login) and login in profile.trusted_actors

    def _issue(self, repo: str, raw: dict, profile: RepoProfile | None) -> Issue:
        number = int(raw["number"])
        labels = _label_names(raw)
        trusted = (profile is not None and selects(profile, labels)
                   and self._trusted(repo, number, profile))
        return Issue(number=number, repo=repo, labels=labels,
                     blocked_by=_parse_blocked_by(raw.get("body")),
                     labeled_by_trusted=trusted, priority=_parse_priority(labels))

    def list_ready(self, repos) -> list[Issue]:
        out: dict[tuple[str, int], Issue] = {}
        for repo in repos:
            try:
                for profile in profiles_for(repo, self._cfg):
                    for raw in self._client.list_issues(repo, profile.trigger_label):
                        labels = _label_names(raw)
                        if match(repo, labels, self._cfg) != profile:
                            continue
                        key = (repo, int(raw["number"]))
                        if key not in out:
                            out[key] = self._issue(repo, raw, profile)
            except Exception as exc:  # one repo must not stop the rest
                log.warning(
                    "drain: could not list %s (%s), skipped this tick", repo, exc)
        return list(out.values())

    def list_in_progress(self, repos, label) -> list[Issue]:
        return [self._to_issue(repo, raw) for repo in repos
                for raw in self._client.list_issues(repo, label)]

    def _to_issue(self, repo, raw) -> Issue:
        return self._issue(repo, raw, match(repo, _label_names(raw), self._cfg))

    def add_label(self, repo, issue, label):
        self._client.add_label(repo, issue, label)

    def remove_label(self, repo, issue, label):
        self._client.remove_label(repo, issue, label)

    def comment(self, repo, issue, body):
        self._client.comment(repo, issue, body)

    def close(self, repo, issue):
        self._client.close(repo, issue)
