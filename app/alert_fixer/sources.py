"""Which alerts fire, read from their rules' evaluators and joined with Alertmanager.

Firing alerts come from Prometheus and the Loki ruler, never from
Alertmanager's alert list: anyone who can reach Alertmanager can post an alert
to it, so its list could carry forged ones. Alertmanager answers one question
only: is this alert silenced or inhibited. An alert is **eligible** when it
fires in Prometheus or Loki AND Alertmanager holds an active, unsilenced,
uninhibited alert whose labels contain all of its labels (Alertmanager adds
external labels, so equality would miss).

The join and the filters are pure (``build_poll``); the HTTP is a thin client
the loop injects.
"""
import hashlib
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

from app.alert_fixer.config import AlertFixerConfig

log = logging.getLogger("alert_fixer")

Source = Literal["prometheus", "loki"]

SEVERITIES = ("warning", "critical")
#: The fixer's own alerts never reach it: a fixer that fixes its own staleness
#: alert would loop.
OWN_PREFIX = "AlertFixer"

_SAFE_VALUE = re.compile(r"^[A-Za-z0-9._:/@-]{1,80}$")
_SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,79}$")


def sanitize_value(value: str) -> str:
    """A label value the agent may see: plain values pass, others become their length."""
    if _SAFE_VALUE.match(value):
        return value
    return f"<redacted: {len(value)} chars>"


def sanitize_labels(labels: Mapping[str, str]) -> dict[str, str]:
    """Labels as the agent sees them. A label whose NAME is not a plain
    identifier is dropped; Prometheus never produces one, so one is forged."""
    return {k: sanitize_value(v) for k, v in sorted(labels.items()) if _SAFE_NAME.match(k)}


def is_plain(value: str) -> bool:
    return bool(_SAFE_VALUE.match(value))


def fingerprint(labels: Mapping[str, str]) -> str:
    """A stable id for one instance: its full label set."""
    blob = json.dumps(sorted(labels.items()), separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Instance:
    labels: dict[str, str]
    fingerprint: str


@dataclass(frozen=True)
class AlertGroup:
    """Every firing instance of one alertname this poll."""

    alertname: str
    severity: str
    source: Source
    #: All firing instances, eligible or not.
    instances: tuple[Instance, ...]
    #: The instances Alertmanager holds unsilenced and uninhibited.
    eligible: tuple[Instance, ...]


@dataclass(frozen=True)
class Poll:
    """One successful poll. ``sources_ok`` names the rule sources that
    answered: an alert from a source that did not is neither present nor absent."""

    groups: dict[str, AlertGroup] = field(default_factory=dict)
    sources_ok: frozenset[str] = frozenset()


class SourceError(RuntimeError):
    """A source answered with something that is not its API's shape."""


def _labels_of(raw: object) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    labels = raw.get("labels")
    if not isinstance(labels, dict):
        return None
    return {str(k): str(v) for k, v in labels.items() if isinstance(v, str)}


def parse_rule_alerts(raw: object) -> list[dict[str, str]]:
    """The firing alerts in a Prometheus-style ``/api/v1/alerts`` answer."""
    if not isinstance(raw, dict) or raw.get("status") != "success":
        raise SourceError("not a successful /api/v1/alerts answer")
    data = raw.get("data")
    alerts = data.get("alerts") if isinstance(data, dict) else None
    if not isinstance(alerts, list):
        raise SourceError("no data.alerts list")
    out: list[dict[str, str]] = []
    for alert in alerts:
        if not isinstance(alert, dict) or alert.get("state") != "firing":
            continue
        labels = _labels_of(alert)
        if labels is not None:
            out.append(labels)
    return out


def parse_alertmanager_alerts(raw: object) -> list[dict[str, str]]:
    """The active, unsilenced, uninhibited alerts in an ``/api/v2/alerts``
    answer. The query asks for exactly those; the status is checked again so a
    proxy that drops the query string cannot widen the set."""
    if not isinstance(raw, list):
        raise SourceError("not an /api/v2/alerts list")
    out: list[dict[str, str]] = []
    for alert in raw:
        if not isinstance(alert, dict):
            continue
        status = alert.get("status")
        if isinstance(status, dict):
            if status.get("state") not in (None, "active"):
                continue
            if status.get("silencedBy") or status.get("inhibitedBy"):
                continue
        labels = _labels_of(alert)
        if labels is not None:
            out.append(labels)
    return out


def parse_off(raw: object) -> list[str]:
    """The notify page's off list (C1): ``{"off": [alertname, ...]}``."""
    if not isinstance(raw, dict) or not isinstance(raw.get("off"), list):
        raise SourceError("not an /agent-off answer")
    off = raw["off"]
    assert isinstance(off, list)
    return sorted({str(name) for name in off if isinstance(name, str)})


def _considered(labels: Mapping[str, str]) -> bool:
    name = labels.get("alertname", "")
    return (labels.get("severity") in SEVERITIES
            and is_plain(name)
            and not name.startswith(OWN_PREFIX))


def build_poll(
    prometheus: list[dict[str, str]] | None,
    loki: list[dict[str, str]] | None,
    alertmanager: list[dict[str, str]],
) -> Poll:
    """Join the rule sources with Alertmanager. ``None`` is a source that did
    not answer this poll."""
    am_by_name: dict[str, list[dict[str, str]]] = {}
    for labels in alertmanager:
        am_by_name.setdefault(labels.get("alertname", ""), []).append(labels)

    def in_am(labels: dict[str, str]) -> bool:
        return any(all(am.get(k) == v for k, v in labels.items())
                   for am in am_by_name.get(labels.get("alertname", ""), []))

    firing: dict[str, tuple[Source, list[Instance], list[Instance]]] = {}
    sources_ok: set[str] = set()
    feeds: list[tuple[Source, list[dict[str, str]] | None]] = [
        ("prometheus", prometheus), ("loki", loki)]
    for source, alerts in feeds:
        if alerts is None:
            continue
        sources_ok.add(source)
        for labels in alerts:
            if not _considered(labels):
                continue
            name = labels["alertname"]
            entry = firing.setdefault(name, (source, [], []))
            inst = Instance(labels=dict(labels), fingerprint=fingerprint(labels))
            if any(i.fingerprint == inst.fingerprint for i in entry[1]):
                continue
            entry[1].append(inst)
            if in_am(labels):
                entry[2].append(inst)

    groups: dict[str, AlertGroup] = {}
    for name, (source, instances, eligible) in firing.items():
        severity = "critical" if any(i.labels.get("severity") == "critical"
                                     for i in instances) else "warning"
        groups[name] = AlertGroup(alertname=name, severity=severity, source=source,
                                  instances=tuple(instances), eligible=tuple(eligible))
    return Poll(groups=groups, sources_ok=frozenset(sources_ok))


# ------------------------------------------------------------------- IO #
class Http(Protocol):
    def get_json(self, url: str) -> object: ...

    def post_json(self, url: str, body: Mapping[str, object]) -> object: ...


class UrllibHttp:
    """In-cluster HTTP, stdlib only. Raises on transport errors and on any
    status of 400 or more."""

    def __init__(self, timeout: float = 20.0) -> None:
        self._timeout = timeout

    def _send(self, req: urllib.request.Request) -> object:
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:200].decode("utf-8", "replace")
            raise SourceError(f"{req.get_method()} {req.full_url} -> HTTP {exc.code} {detail}") from None
        return json.loads(raw) if raw else None

    def get_json(self, url: str) -> object:
        return self._send(urllib.request.Request(url, method="GET"))

    def post_json(self, url: str, body: Mapping[str, object]) -> object:
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        return self._send(req)


_AM_QUERY = urllib.parse.urlencode({"active": "true", "silenced": "false", "inhibited": "false"})


def fetch_poll(http: Http, cfg: AlertFixerConfig) -> Poll | None:
    """One poll, or ``None`` when it failed: Alertmanager did not answer, or
    neither rule source did. A failed poll changes nothing."""
    try:
        am = parse_alertmanager_alerts(http.get_json(f"{cfg.alertmanager_url}/api/v2/alerts?{_AM_QUERY}"))
    except Exception as exc:  # any failure is "no data"
        log.warning("alert fixer: Alertmanager did not answer: %s", exc)
        return None

    def rules(url: str) -> list[dict[str, str]] | None:
        try:
            return parse_rule_alerts(http.get_json(url))
        except Exception as exc:
            log.warning("alert fixer: %s did not answer: %s", url, exc)
            return None

    prom = rules(f"{cfg.prometheus_url}/api/v1/alerts")
    loki = rules(f"{cfg.loki_url}/prometheus/api/v1/alerts")
    if prom is None and loki is None:
        return None
    return build_poll(prom, loki, am)


def fetch_off(http: Http, cfg: AlertFixerConfig) -> list[str] | None:
    """The off list, or ``None`` when the notify adapter did not answer."""
    try:
        return parse_off(http.get_json(f"{cfg.notify_url}/agent-off"))
    except Exception as exc:
        log.warning("alert fixer: the notify adapter did not answer: %s", exc)
        return None
