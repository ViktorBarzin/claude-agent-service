"""Point the opus, sonnet and haiku aliases at the newest model that answers.

Claude Code resolves a bare alias to the newest model it knows, and that model
can be one the agent pool cannot serve yet: on 2026-12-26 `sonnet` meant
claude-sonnet-5-6, the pool's subscriptions answered not_found for it, and every
caller on the default model got a 503 (infra#339). Claude Code reads
ANTHROPIC_DEFAULT_<FAMILY>_MODEL to decide what an alias means, so this module
asks the pool which models it lists, sends each family's ids a one-token
request newest first, and sets the variable to the first that answers. Every
`claude` this service starts inherits it, so `--model sonnet` and an agent
definition's `model: opus` both get a model that works.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.request
from collections.abc import MutableMapping, Sequence
from typing import Protocol

log = logging.getLogger(__name__)

FAMILY_ENV: dict[str, str] = {
    "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
}
# Passed through by the modules that build a scrubbed environment for `claude`.
MODEL_ALIAS_ENV: tuple[str, ...] = tuple(FAMILY_ENV.values())

REFRESH_SECONDS = 3600
_TIMEOUT_S = 60.0

# claude-sonnet-4-6, claude-opus-5, claude-sonnet-4-20250514: a major version,
# an optional one- or two-digit minor, an optional date.
_ID_RE = re.compile(r"^claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-(\d{8}))?$")


class PoolUnavailable(RuntimeError):
    """The pool's model list could not be read."""


class Pool(Protocol):
    def models(self) -> list[str]: ...
    def answers(self, model_id: str) -> bool: ...


def newest_first(model_ids: Sequence[str], family: str) -> list[str]:
    """The family's ids, newest version first."""
    ranked: list[tuple[tuple[int, int, int], str]] = []
    for model_id in model_ids:
        match = _ID_RE.match(model_id)
        if match and match.group(1) == family:
            major, minor, date = match.group(2), match.group(3), match.group(4)
            ranked.append(((int(major), int(minor or 0), int(date or 0)), model_id))
    return [model_id for _, model_id in sorted(ranked, reverse=True)]


class HttpPool:
    """The agent pool, over its Anthropic-compatible API."""

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}", "x-api-key": token,
                        "anthropic-version": "2023-06-01", "content-type": "application/json"}

    def models(self) -> list[str]:
        request = urllib.request.Request(f"{self.base_url}/v1/models", headers=self.headers)
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
                data = json.load(response).get("data", [])
        except (OSError, ValueError) as exc:
            raise PoolUnavailable(str(exc)) from exc
        return [str(entry["id"]) for entry in data if isinstance(entry, dict) and "id" in entry]

    def answers(self, model_id: str) -> bool:
        """Does the pool serve this model? One token is enough to tell."""
        body = json.dumps({"model": model_id, "max_tokens": 1,
                           "messages": [{"role": "user", "content": "ok"}]}).encode()
        request = urllib.request.Request(f"{self.base_url}/v1/messages", data=body,
                                         headers=self.headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
                return response.status == 200
        except urllib.error.HTTPError as exc:
            log.info("model aliases: %s answered %d", model_id, exc.code)
            return False
        except OSError as exc:
            log.warning("model aliases: %s did not answer: %s", model_id, exc)
            return False


def pool_from_env(environ: MutableMapping[str, str]) -> HttpPool | None:
    base_url = environ.get("ANTHROPIC_BASE_URL") or ""
    token = environ.get("ANTHROPIC_AUTH_TOKEN") or ""
    return HttpPool(base_url, token) if base_url and token else None


def refresh(pool: Pool, environ: MutableMapping[str, str]) -> dict[str, str]:
    """Set each family's variable to its newest answering model; return the picks.

    A family with no answering model keeps its current value, so a pool outage
    does not move every alias back to Claude Code's built-in default.
    """
    try:
        listed = pool.models()
    except PoolUnavailable as exc:
        log.warning("model aliases: could not list the pool's models: %s", exc)
        return {}

    picks: dict[str, str] = {}
    for family, var in FAMILY_ENV.items():
        for model_id in newest_first(listed, family):
            if pool.answers(model_id):
                picks[family] = model_id
                if environ.get(var) != model_id:
                    log.info("model aliases: %s -> %s", family, model_id)
                environ[var] = model_id
                break
        else:
            log.warning("model aliases: no %s model answers; keeping %s",
                        family, environ.get(var) or "the CLI default")
    return picks


async def refresh_now(environ: MutableMapping[str, str] = os.environ) -> dict[str, str]:
    """Check once. Without a pool address and key there is nothing to check."""
    pool = pool_from_env(environ)
    if pool is None:
        return {}
    return await asyncio.to_thread(refresh, pool, environ)


async def run_forever(environ: MutableMapping[str, str] = os.environ,
                      interval: float = REFRESH_SECONDS) -> None:
    """Re-check every interval; the caller does the first check at startup."""
    while True:
        await asyncio.sleep(interval)
        await refresh_now(environ)
