"""Fixer configuration, read from the environment.

The loop's own knobs (allowlist, kill switch, labels) already live in
``app.afk.config``; this holds only what is specific to the Forgejo trigger —
where the forge is, who the bot is, what to dispatch, and where the doorbell
rings.

Two deliberate defaults:

  * **No budget or timeout ceiling.** ``max_budget_usd`` and ``timeout_seconds``
    are ``None``, so a run is never truncated mid-diagnosis (design doc,
    decision 14). Burn rate is bounded by the per-repo lock instead — one run at
    a time — not by caps. Both remain overridable per environment.
  * **Fail closed on the secret.** With no ``FIXER_WEBHOOK_SECRET`` the receiver
    refuses every delivery: an unsigned webhook endpoint that dispatches an agent
    with cluster write is not a state worth having, even briefly.
"""
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace

from app.afk import config as afk_config
from app.afk.types import Config as AfkConfig

ENV_FORGEJO_API = "FIXER_FORGEJO_API"
ENV_FORGEJO_WEB = "FIXER_FORGEJO_WEB"
ENV_FORGEJO_OWNER = "FIXER_FORGEJO_OWNER"
ENV_FORGEJO_TOKEN = "FIXER_FORGEJO_TOKEN"
ENV_WEBHOOK_SECRET = "FIXER_WEBHOOK_SECRET"
ENV_BOT_ACTOR = "FIXER_BOT_ACTOR"
ENV_TRIGGER_LABEL = "FIXER_TRIGGER_LABEL"
ENV_PAUSED_LABEL = "FIXER_PAUSED_LABEL"
ENV_HUMAN_LABEL = "FIXER_HUMAN_LABEL"
ENV_ESCALATE_TO = "FIXER_ESCALATE_TO"
ENV_AGENT = "FIXER_AGENT"
ENV_NTFY_URL = "FIXER_NTFY_URL"
ENV_NTFY_TOPIC = "FIXER_NTFY_TOPIC"
ENV_NTFY_TOKEN = "FIXER_NTFY_TOKEN"
ENV_MAX_BUDGET_USD = "FIXER_MAX_BUDGET_USD"
ENV_TIMEOUT_SECONDS = "FIXER_TIMEOUT_SECONDS"
#: The service an error playbook run goes to, and the bearer token it takes.
#: Empty means "not configured": an Error issue is then refused, not run here.
ENV_ERROR_RUNNER_URL = "FIXER_ERROR_RUNNER_URL"
ENV_ERROR_RUNNER_TOKEN = "FIXER_ERROR_RUNNER_TOKEN"
ENV_ERROR_TIMEOUT_SECONDS = "FIXER_ERROR_TIMEOUT_SECONDS"
ENV_ERROR_BOT = "FIXER_ERROR_BOT"
ENV_ERROR_FIXER = "FIXER_ERROR_FIXER"
ENV_GLITCHTIP_URL = "GLITCHTIP_URL"
#: At most this many fixer runs at once, across every repo.
ENV_MAX_RUNS = "FIXER_MAX_RUNS"

DEFAULT_FORGEJO_API = "https://forgejo.viktorbarzin.me/api/v1"
DEFAULT_FORGEJO_WEB = "https://forgejo.viktorbarzin.me"
DEFAULT_OWNER = "viktor"
DEFAULT_BOT_ACTOR = "infra-agent"
DEFAULT_TRIGGER_LABEL = "broken"
DEFAULT_PAUSED_LABEL = "paused"
DEFAULT_HUMAN_LABEL = "needs-human"
DEFAULT_ESCALATE_TO = "viktor"
# The CLI resolves agents by NAME, not by path: `--agent .claude/agents/issue-responder`
# fails with "not found" even though the file is there. The retired Woodpecker
# pipeline passed the path, which is where the wrong value came from.
DEFAULT_AGENT = "issue-responder"
DEFAULT_NTFY_URL = "https://ntfy.viktorbarzin.me"
DEFAULT_NTFY_TOPIC = "fixer"
DEFAULT_ERROR_BOT = "error-bot"
DEFAULT_ERROR_FIXER = "error-fixer"
DEFAULT_GLITCHTIP_URL = "https://glitchtip.viktorbarzin.me"
#: Two hours: up to 45 minutes for the deploy, 20 for watching the Error, and
#: the fix itself. A run past it is killed by the runner and handed to Viktor.
DEFAULT_ERROR_TIMEOUT_SECONDS = 7200
#: With one run per repo and two repos enrolled (infra, tv), two is the most
#: that could run before the Error bridge, so this cap changes nothing for
#: them; it stops a burst of Errors across app repos from starting ten.
DEFAULT_MAX_RUNS = 2


@dataclass(frozen=True)
class FixerConfig:
    """Everything the Forgejo trigger needs to know about its surroundings."""

    forgejo_api: str = DEFAULT_FORGEJO_API
    forgejo_web: str = DEFAULT_FORGEJO_WEB
    owner: str = DEFAULT_OWNER
    token: str = ""
    webhook_secret: str = ""
    bot_actor: str = DEFAULT_BOT_ACTOR
    trigger_label: str = DEFAULT_TRIGGER_LABEL
    paused_label: str = DEFAULT_PAUSED_LABEL
    human_label: str = DEFAULT_HUMAN_LABEL
    escalate_to: str = DEFAULT_ESCALATE_TO
    agent: str = DEFAULT_AGENT
    ntfy_url: str = DEFAULT_NTFY_URL
    ntfy_topic: str = DEFAULT_NTFY_TOPIC
    ntfy_token: str = ""
    max_budget_usd: float | None = None
    timeout_seconds: int | None = None
    error_runner_url: str = ""
    error_runner_token: str = ""
    error_timeout_seconds: int = DEFAULT_ERROR_TIMEOUT_SECONDS
    error_bot: str = DEFAULT_ERROR_BOT
    error_fixer: str = DEFAULT_ERROR_FIXER
    glitchtip_url: str = DEFAULT_GLITCHTIP_URL
    max_runs: int = DEFAULT_MAX_RUNS

    @property
    def error_runner_configured(self) -> bool:
        """Whether an error playbook run has somewhere to go."""
        return bool(self.error_runner_url) and bool(self.error_runner_token)

    @property
    def configured(self) -> bool:
        """Whether the receiver can safely admit a delivery at all.

        Both halves are required: the secret proves a delivery came from our
        Forgejo, and the token is what every follow-up action uses. Missing
        either means the endpoint answers "not configured" rather than acting on
        an unverifiable request.
        """
        return bool(self.webhook_secret) and bool(self.token)

    def issue_url(self, repo: str, number: int) -> str:
        """The human URL for an issue — what the doorbell links to."""
        return f"{self.forgejo_web.rstrip('/')}/{self.owner}/{repo}/issues/{number}"


def from_env(env: Mapping[str, str] | None = None) -> FixerConfig:
    """Load from the environment, falling back to the defaults above."""
    e = env if env is not None else os.environ

    def opt_float(key: str) -> float | None:
        raw = (e.get(key) or "").strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    def opt_int(key: str) -> int | None:
        raw = (e.get(key) or "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    def text(key: str, fallback: str) -> str:
        raw = (e.get(key) or "").strip()
        return raw or fallback

    return FixerConfig(
        forgejo_api=text(ENV_FORGEJO_API, DEFAULT_FORGEJO_API),
        forgejo_web=text(ENV_FORGEJO_WEB, DEFAULT_FORGEJO_WEB),
        owner=text(ENV_FORGEJO_OWNER, DEFAULT_OWNER),
        token=text(ENV_FORGEJO_TOKEN, ""),
        webhook_secret=text(ENV_WEBHOOK_SECRET, ""),
        bot_actor=text(ENV_BOT_ACTOR, DEFAULT_BOT_ACTOR),
        trigger_label=text(ENV_TRIGGER_LABEL, DEFAULT_TRIGGER_LABEL),
        paused_label=text(ENV_PAUSED_LABEL, DEFAULT_PAUSED_LABEL),
        human_label=text(ENV_HUMAN_LABEL, DEFAULT_HUMAN_LABEL),
        escalate_to=text(ENV_ESCALATE_TO, DEFAULT_ESCALATE_TO),
        agent=text(ENV_AGENT, DEFAULT_AGENT),
        ntfy_url=text(ENV_NTFY_URL, DEFAULT_NTFY_URL),
        ntfy_topic=text(ENV_NTFY_TOPIC, DEFAULT_NTFY_TOPIC),
        ntfy_token=text(ENV_NTFY_TOKEN, ""),
        max_budget_usd=opt_float(ENV_MAX_BUDGET_USD),
        timeout_seconds=opt_int(ENV_TIMEOUT_SECONDS),
        error_runner_url=text(ENV_ERROR_RUNNER_URL, ""),
        error_runner_token=text(ENV_ERROR_RUNNER_TOKEN, ""),
        error_timeout_seconds=_positive(opt_int(ENV_ERROR_TIMEOUT_SECONDS),
                                        DEFAULT_ERROR_TIMEOUT_SECONDS),
        error_bot=text(ENV_ERROR_BOT, DEFAULT_ERROR_BOT),
        error_fixer=text(ENV_ERROR_FIXER, DEFAULT_ERROR_FIXER),
        glitchtip_url=text(ENV_GLITCHTIP_URL, DEFAULT_GLITCHTIP_URL),
        max_runs=_positive(opt_int(ENV_MAX_RUNS), DEFAULT_MAX_RUNS),
    )


def _positive(value: int | None, fallback: int) -> int:
    """``value`` when it is a positive int, else ``fallback``: zero or less would
    stop every run (or end each at once), which no setting means to do."""
    return value if value is not None and value > 0 else fallback


# The fixer runs with NO fix-forward ceiling (design doc, decision 14): a run is
# bounded by the per-repo lock — one at a time — not by attempts or wall-clock.
# ``run_state_machine`` compares strictly against these bounds, so "unbounded" is
# expressed as a value no real run reaches rather than by changing that pure
# function's contract. ``sys.maxsize`` keeps both fields the ``int`` their
# dataclass declares.
UNBOUNDED = sys.maxsize

#: How many times a run may restart after the runner loses its job. Unlike the
#: fix-forward budget this one is BOUNDED and small: the case it exists for is
#: the service being replaced mid-run, which one restart clears, and a job that
#: disappears twice is not a rolling deployment.
ENV_MAX_REDISPATCH_ATTEMPTS = "FIXER_MAX_REDISPATCH_ATTEMPTS"
DEFAULT_MAX_REDISPATCH_ATTEMPTS = 1

#: How long the watcher defers a verdict while the turn is still running. This
#: one deliberately does NOT join the fix-forward budgets in being unbounded:
#: those bound the agent's work, which the design leaves uncapped, whereas this
#: bounds only how long the watcher waits. With no job timeout on the fixer's
#: dispatches there is nothing else to end the wait, so a turn that wedged after
#: pushing would hold the in-progress lock and every issue behind it.
ENV_CLOSE_DEFER_SECONDS = "FIXER_CLOSE_DEFER_SECONDS"
DEFAULT_CLOSE_DEFER_SECONDS = 7200


def loop_config(env: Mapping[str, str] | None = None) -> AfkConfig:
    """The AFK loop config as the fixer runs it.

    Everything comes from ``app.afk.config.from_env`` — allowlist, kill switch,
    labels — except the two fix-forward bounds, which default to unbounded here
    instead of the loop's 5 attempts / 3600 seconds. An explicit
    ``AFK_FIX_FORWARD_MAX_*`` in the environment still wins, so a deployment can
    put a ceiling back without a code change.

    The re-dispatch bound goes the other way: it stays small (1 by default) and
    is raised only by setting ``FIXER_MAX_REDISPATCH_ATTEMPTS``. A lost job is
    cheap to retry but says nothing about progress, so an unbounded retry there
    could rediscover the same fault forever without anyone noticing.
    """
    e = env if env is not None else os.environ
    base = afk_config.from_env(e)
    attempts = base.fix_forward_max_attempts
    seconds = base.fix_forward_max_seconds
    if not (e.get(afk_config.ENV_FIX_FORWARD_MAX_ATTEMPTS) or "").strip():
        attempts = UNBOUNDED
    if not (e.get(afk_config.ENV_FIX_FORWARD_MAX_SECONDS) or "").strip():
        seconds = UNBOUNDED
    raw = (e.get(ENV_MAX_REDISPATCH_ATTEMPTS) or "").strip()
    try:
        redispatches = int(raw) if raw else DEFAULT_MAX_REDISPATCH_ATTEMPTS
    except ValueError:
        redispatches = DEFAULT_MAX_REDISPATCH_ATTEMPTS
    raw_defer = (e.get(ENV_CLOSE_DEFER_SECONDS) or "").strip()
    try:
        defer = int(raw_defer) if raw_defer else DEFAULT_CLOSE_DEFER_SECONDS
    except ValueError:
        defer = DEFAULT_CLOSE_DEFER_SECONDS
    if defer <= 0:
        # Zero would release every green verdict on the first tick, which is the
        # behaviour the ceiling exists to prevent. Refuse it rather than obey.
        defer = DEFAULT_CLOSE_DEFER_SECONDS
    return replace(base, fix_forward_max_attempts=attempts,
                   fix_forward_max_seconds=seconds,
                   max_redispatch_attempts=max(0, redispatches),
                   close_defer_max_seconds=defer,
                   human_label=from_env(e).human_label)
