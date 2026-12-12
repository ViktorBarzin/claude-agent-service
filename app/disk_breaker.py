"""The disk breaker: no agent job starts while the shared disk is saturated.

The devvm's disk and etcd share one spindle on the Proxmox host, ``sdc``. On
2026-12-12 the disk alerts on it made the alert fixer open Opus threads on the
devvm, and the reads of those threads deepened the saturation that raised the
alerts. The breaker cuts that loop. While any of its alerts fires,
``start_job`` refuses every job and the alert fixer holds its escalations.
The work waits. Nothing is dropped.

A background task asks Prometheus every ``REFRESH_SECONDS``. Readers get the
last answer and never wait on the network. A query without an answer holds
agents too, because a storm costs more than an idle fixer.
"""
import asyncio
import logging
import urllib.parse
from collections.abc import Callable, Mapping, Sequence

log = logging.getLogger("disk_breaker")

ENV_ENABLED = "AGENT_BREAKER_ENABLED"
ENV_ALERTS = "AGENT_BREAKER_ALERTS"
ENV_PROMETHEUS_URL = "AGENT_BREAKER_PROMETHEUS_URL"

DEFAULT_ALERTS = ("DevvmIOStalled", "HDDSaturated", "HDDReadLatencyHigh", "NodeHighIOWait")
DEFAULT_PROMETHEUS_URL = "http://prometheus-server.monitoring.svc.cluster.local"
REFRESH_SECONDS = 30.0
#: The backup disk. It shares nothing with the devvm or etcd, so its alerts
#: do not hold agents.
IGNORED_DEVICE = "sdd"

NOT_CHECKED = "not-checked-yet"
UNREACHABLE = "prometheus-unreachable"

GetJson = Callable[[str], object]


class BreakerOpen(RuntimeError):
    """A job was refused because the breaker is open."""

    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("disk breaker open: " + ", ".join(reasons))
        self.reasons = list(reasons)


def query(alerts: Sequence[str]) -> str:
    names = "|".join(alerts)
    return f'ALERTS{{alertstate="firing",alertname=~"{names}",device!="{IGNORED_DEVICE}"}}'


def firing(answer: object) -> list[str]:
    """The alertnames in a Prometheus instant-query answer, sorted and unique.
    Raises ``ValueError`` for an answer of any other shape."""
    if not isinstance(answer, dict) or answer.get("status") != "success":
        raise ValueError("not a successful Prometheus answer")
    data = answer.get("data")
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, list):
        raise ValueError("no result vector")
    names: set[str] = set()
    for series in result:
        metric = series.get("metric") if isinstance(series, dict) else None
        name = metric.get("alertname") if isinstance(metric, dict) else None
        if isinstance(name, str) and name:
            names.add(name)
    return sorted(names)


class DiskBreaker:
    def __init__(self, get_json: GetJson, prometheus_url: str, alerts: Sequence[str],
                 enabled: bool = True) -> None:
        self.enabled = enabled
        self._get_json = get_json
        self._url = (f"{prometheus_url.rstrip('/')}/api/v1/query?"
                     + urllib.parse.urlencode({"query": query(alerts)}))
        self._reasons: list[str] = [NOT_CHECKED] if enabled else []

    def reasons(self) -> list[str]:
        """Why agents wait now. Empty when the breaker is closed."""
        return list(self._reasons)

    def check(self) -> None:
        """Raise ``BreakerOpen`` when the breaker is open."""
        if self._reasons:
            raise BreakerOpen(self._reasons)

    def refresh(self) -> list[str]:
        """Ask Prometheus once and keep the answer."""
        if not self.enabled:
            return []
        try:
            reasons = firing(self._get_json(self._url))
        except (OSError, ValueError, RuntimeError) as exc:
            log.warning("disk breaker: Prometheus did not answer (%s); agents wait", exc)
            reasons = [UNREACHABLE]
        if reasons != self._reasons:
            if reasons:
                log.warning("disk breaker: open (%s); no agent job starts", ", ".join(reasons))
            else:
                log.info("disk breaker: closed; agent jobs start again")
        self._reasons = reasons
        return reasons


def from_env(get_json: GetJson, env: Mapping[str, str]) -> DiskBreaker:
    enabled = (env.get(ENV_ENABLED) or "1").strip() != "0"
    alerts = tuple(a.strip() for a in (env.get(ENV_ALERTS) or "").split(",") if a.strip())
    url = (env.get(ENV_PROMETHEUS_URL) or "").strip() or DEFAULT_PROMETHEUS_URL
    return DiskBreaker(get_json, url, alerts or DEFAULT_ALERTS, enabled=enabled)


async def run_forever(breaker: DiskBreaker, interval: float = REFRESH_SECONDS) -> None:
    while True:
        await asyncio.to_thread(breaker.refresh)
        await asyncio.sleep(interval)
