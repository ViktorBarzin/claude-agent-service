"""The Error bridge's settings: a JSON file for the routing and rules, the
environment for where things are and the credentials.

The file ships beside this module (``projects.json``); ``ERROR_BRIDGE_CONFIG``
names another one to use instead. It is parsed strictly: an unknown kind, a
project routed twice or a repo without an owner stops the run before any call,
rather than filing to the wrong place.
"""
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from app.error_bridge.rules import KINDS, OutageRule, Route, Rules

ENV_CONFIG = "ERROR_BRIDGE_CONFIG"
ENV_DRY_RUN = "ERROR_BRIDGE_DRY_RUN"
ENV_GLITCHTIP_URL = "GLITCHTIP_URL"
ENV_GLITCHTIP_WEB_URL = "GLITCHTIP_WEB_URL"
ENV_GLITCHTIP_TOKEN = "GLITCHTIP_TOKEN"
ENV_FORGEJO_API = "FIXER_FORGEJO_API"
ENV_FORGEJO_WEB = "FIXER_FORGEJO_WEB"
ENV_FORGEJO_TOKEN = "ERROR_BOT_FORGEJO_TOKEN"
ENV_BOT_LOGIN = "FIXER_ERROR_BOT"
#: The Slack incoming webhook of #alerts, which the burst alerts post to.
ENV_SLACK_WEBHOOK = "ERROR_BRIDGE_SLACK_WEBHOOK_URL"

DEFAULT_CONFIG = Path(__file__).with_name("projects.json")
DEFAULT_GLITCHTIP_URL = "https://glitchtip.viktorbarzin.me"
DEFAULT_FORGEJO_API = "https://forgejo.viktorbarzin.me/api/v1"
DEFAULT_FORGEJO_WEB = "https://forgejo.viktorbarzin.me"
DEFAULT_BOT_LOGIN = "error-bot"

_TRUE = frozenset({"1", "true", "yes", "on"})


class ConfigError(ValueError):
    """The bridge's config file is not usable."""


@dataclass(frozen=True)
class BridgeConfig:
    org: str
    environment: str
    routes: tuple[Route, ...]
    rules: Rules
    glitchtip_url: str = DEFAULT_GLITCHTIP_URL
    glitchtip_web: str = DEFAULT_GLITCHTIP_URL
    glitchtip_token: str = ""
    forgejo_api: str = DEFAULT_FORGEJO_API
    forgejo_web: str = DEFAULT_FORGEJO_WEB
    forgejo_token: str = ""
    bot_login: str = DEFAULT_BOT_LOGIN
    slack_webhook: str = ""
    dry_run: bool = False

    def issue_url(self, repo: str, number: int) -> str:
        return f"{self.forgejo_web.rstrip('/')}/{repo}/issues/{number}"


def _repo(value: object, where: str) -> str:
    text = str(value or "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", text):
        raise ConfigError(f"{where}: repo {text!r} is not owner/name")
    return text


def _int(data: Mapping[str, object], key: str, default: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{key} must be an integer")
    return value


def _strings(data: Mapping[str, object], key: str) -> frozenset[str]:
    value = data.get(key) or []
    if not isinstance(value, list):
        raise ConfigError(f"{key} must be a list")
    return frozenset(str(item) for item in value)


def parse(data: Mapping[str, object]) -> tuple[str, str, tuple[Route, ...], Rules]:
    """The file's contents as routes and rules. Raises :class:`ConfigError`."""
    projects = data.get("projects") or []
    if not isinstance(projects, list):
        raise ConfigError("projects must be a list")
    routes: list[Route] = []
    seen: set[str] = set()
    for i, raw in enumerate(projects):
        if not isinstance(raw, dict):
            raise ConfigError(f"projects[{i}] is not an object")
        slug = str(raw.get("slug") or "")
        kind = str(raw.get("kind") or "")
        if not slug or slug in seen:
            raise ConfigError(f"projects[{i}]: slug {slug!r} is empty or routed twice")
        if kind not in KINDS:
            raise ConfigError(f"projects[{i}]: kind {kind!r} is not one of {sorted(KINDS)}")
        seen.add(slug)
        routes.append(Route(slug, _repo(raw.get("repo"), f"projects[{i}]"), kind))
    try:
        pattern = re.compile(str(data.get("outage_message_pattern") or "(?!)"), re.IGNORECASE)
    except re.error as exc:
        raise ConfigError(f"outage_message_pattern: {exc}") from exc
    rules = Rules(
        min_events_24h=_int(data, "min_events_24h", 3),
        max_filings_per_run=_int(data, "max_filings_per_run", 10),
        regressions_before_human=_int(data, "regressions_before_human", 2),
        outage_repo=_repo(data.get("outage_repo"), "outage_repo"),
        outage=OutageRule(types=_strings(data, "outage_types"),
                          message_types=_strings(data, "outage_message_types"),
                          message_pattern=pattern),
    )
    if rules.min_events_24h < 1 or rules.max_filings_per_run < 0 \
            or rules.regressions_before_human < 1:
        raise ConfigError("min_events_24h and regressions_before_human must be at least 1, "
                          "max_filings_per_run at least 0")
    org = str(data.get("glitchtip_org") or "")
    environment = str(data.get("environment") or "")
    if not org or not environment:
        raise ConfigError("glitchtip_org and environment are required")
    return org, environment, tuple(routes), rules


def load(env: Mapping[str, str] | None = None) -> BridgeConfig:
    """The config file and the environment, as one :class:`BridgeConfig`."""
    e = env if env is not None else os.environ
    path = Path((e.get(ENV_CONFIG) or "").strip() or DEFAULT_CONFIG)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} is not a JSON object")
    org, environment, routes, rules = parse(data)

    def text(key: str, fallback: str = "") -> str:
        return (e.get(key) or "").strip() or fallback

    glitchtip_url = text(ENV_GLITCHTIP_URL, DEFAULT_GLITCHTIP_URL)
    return BridgeConfig(
        org=org, environment=environment, routes=routes, rules=rules,
        glitchtip_url=glitchtip_url,
        glitchtip_web=text(ENV_GLITCHTIP_WEB_URL, DEFAULT_GLITCHTIP_URL),
        glitchtip_token=text(ENV_GLITCHTIP_TOKEN),
        forgejo_api=text(ENV_FORGEJO_API, DEFAULT_FORGEJO_API),
        forgejo_web=text(ENV_FORGEJO_WEB, DEFAULT_FORGEJO_WEB),
        forgejo_token=text(ENV_FORGEJO_TOKEN),
        bot_login=text(ENV_BOT_LOGIN, DEFAULT_BOT_LOGIN),
        slack_webhook=text(ENV_SLACK_WEBHOOK),
        dry_run=text(ENV_DRY_RUN).lower() in _TRUE,
    )
