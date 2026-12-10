"""The alert fixer's settings, read from the environment.

Every URL is a base: the fixer appends the API path itself, because
Alertmanager serves both the alert list and the silences from one base.
"""
import os
from collections.abc import Mapping
from dataclasses import dataclass

ENV_ENABLED = "ALERT_FIXER_ENABLED"
ENV_INTERVAL = "ALERT_FIXER_INTERVAL_SECONDS"
ENV_STATE = "ALERT_FIXER_STATE"
ENV_PROMETHEUS_URL = "ALERT_FIXER_PROMETHEUS_URL"
ENV_LOKI_URL = "ALERT_FIXER_LOKI_URL"
ENV_ALERTMANAGER_URL = "ALERT_FIXER_ALERTMANAGER_URL"
ENV_NOTIFY_URL = "ALERT_FIXER_NOTIFY_URL"
ENV_SSH_KEY = "ALERT_FIXER_SSH_KEY"
ENV_SSH_KNOWN_HOSTS = "ALERT_FIXER_SSH_KNOWN_HOSTS"
ENV_SSH_TARGET = "ALERT_FIXER_SSH_TARGET"

DEFAULT_INTERVAL = 120
DEFAULT_STATE = "/persistent/alert-fixer/state.json"
DEFAULT_PROMETHEUS_URL = "http://prometheus-server.monitoring.svc.cluster.local"
DEFAULT_LOKI_URL = "http://loki.monitoring.svc.cluster.local:3100"
DEFAULT_ALERTMANAGER_URL = "http://prometheus-alertmanager.monitoring.svc.cluster.local:9093"
DEFAULT_NOTIFY_URL = "http://notify-adapter.notify.svc.cluster.local:8080"
DEFAULT_SSH_KEY = "/secrets/alert-fixer-ssh/id_ed25519"
DEFAULT_SSH_KNOWN_HOSTS = "/secrets/alert-fixer-ssh/known_hosts"
DEFAULT_SSH_TARGET = "wizard@10.0.10.10"

#: The agent definition in infra ``.claude/agents/alert-fixer.md``.
AGENT = "alert-fixer"
#: The plan's run limit: 3 hours of execution.
RUN_TIMEOUT_SECONDS = 3 * 3600


@dataclass(frozen=True)
class AlertFixerConfig:
    enabled: bool = False
    interval_seconds: int = DEFAULT_INTERVAL
    state_path: str = DEFAULT_STATE
    prometheus_url: str = DEFAULT_PROMETHEUS_URL
    loki_url: str = DEFAULT_LOKI_URL
    alertmanager_url: str = DEFAULT_ALERTMANAGER_URL
    notify_url: str = DEFAULT_NOTIFY_URL
    ssh_key: str = DEFAULT_SSH_KEY
    ssh_known_hosts: str = DEFAULT_SSH_KNOWN_HOSTS
    ssh_target: str = DEFAULT_SSH_TARGET


def from_env(env: Mapping[str, str] | None = None) -> AlertFixerConfig:
    e = env if env is not None else os.environ

    def text(key: str, fallback: str) -> str:
        return (e.get(key) or "").strip() or fallback

    raw_interval = (e.get(ENV_INTERVAL) or "").strip()
    try:
        interval = int(raw_interval) if raw_interval else DEFAULT_INTERVAL
    except ValueError:
        interval = DEFAULT_INTERVAL
    return AlertFixerConfig(
        enabled=(e.get(ENV_ENABLED) or "").strip() == "1",
        interval_seconds=interval if interval > 0 else DEFAULT_INTERVAL,
        state_path=text(ENV_STATE, DEFAULT_STATE),
        prometheus_url=text(ENV_PROMETHEUS_URL, DEFAULT_PROMETHEUS_URL).rstrip("/"),
        loki_url=text(ENV_LOKI_URL, DEFAULT_LOKI_URL).rstrip("/"),
        alertmanager_url=text(ENV_ALERTMANAGER_URL, DEFAULT_ALERTMANAGER_URL).rstrip("/"),
        notify_url=text(ENV_NOTIFY_URL, DEFAULT_NOTIFY_URL).rstrip("/"),
        ssh_key=text(ENV_SSH_KEY, DEFAULT_SSH_KEY),
        ssh_known_hosts=text(ENV_SSH_KNOWN_HOSTS, DEFAULT_SSH_KNOWN_HOSTS),
        ssh_target=text(ENV_SSH_TARGET, DEFAULT_SSH_TARGET),
    )
