"""GlitchTip's API, the part the Error bridge reads and the writes it makes.

GlitchTip 7 speaks the Sentry web API under ``/api/0/``. The bridge needs four
calls, all checked against the GlitchTip source in the pod
(``/code/apps/issue_events/api``):

  * ``GET projects/<org>/<project>/issues/?query=is:unresolved&environment=...``
    lists a project's Errors, newest ``lastSeen`` first, 100 a page, with a
    Sentry ``Link`` header for the next page;
  * ``GET organizations/<org>/issues-stats/?groups=<id>&statsPeriod=24h`` gives
    each Error's hourly event counts for the last 24 hours. ``userCount`` there
    is the total count again, not a count of people, so it is not read;
  * ``POST issues/<id>/comments/`` with ``{"data": {"text": ...}}`` adds a note
    on the Error, which is where the bridge records the Forgejo issue.

It also lists, creates and updates a project's alerts
(``projects/<org>/<project>/alerts/``, ``/code/apps/alerts/api.py``); what it
writes there is :mod:`app.error_bridge.alerts`.

Transport is injected, as in :mod:`app.fixer.forgejo`: production uses stdlib
``urllib``, the tests replay saved responses.
"""
import datetime
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass

# (method, url, body|None) -> (status, headers, raw bytes)
Transport = Callable[[str, str, dict | None], tuple[int, dict[str, str], bytes]]

PAGE_SIZE = 100
#: The stats endpoint reads at most 200 ids a call; asking for fewer keeps the
#: query string short.
STATS_CHUNK = 100
#: A project with more than this many pages of Errors seen in a day is not one
#: the bridge can help with; stop rather than walk the whole history.
MAX_PAGES = 20

_NEXT_LINK = re.compile(r'<([^>]+)>;\s*rel="next";\s*results="(true|false)"')


class GlitchTipError(RuntimeError):
    """A call to GlitchTip failed."""


@dataclass(frozen=True)
class ErrorRecord:
    """One GlitchTip Error (a group of events), reduced to what the bridge reads."""

    id: int
    project: str
    title: str
    culprit: str
    exc_type: str
    value: str
    filename: str
    function: str
    level: str
    first_seen: datetime.datetime
    last_seen: datetime.datetime
    count: int


def _urllib_transport(token: str) -> Transport:
    def send(method: str, url: str, body: dict | None) -> tuple[int, dict[str, str], bytes]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers.items()), e.read()

    return send


def parse_time(raw: object) -> datetime.datetime:
    """An ISO 8601 stamp from GlitchTip as an aware datetime."""
    parsed = datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


def parse_error(raw: dict, project: str) -> ErrorRecord:
    """One entry of the issues list as an :class:`ErrorRecord`."""
    meta = raw.get("metadata") or {}
    return ErrorRecord(
        id=int(raw["id"]),
        project=project,
        title=str(raw.get("title") or ""),
        culprit=str(raw.get("culprit") or ""),
        exc_type=str(meta.get("type") or ""),
        value=str(meta.get("value") or ""),
        filename=str(meta.get("filename") or ""),
        function=str(meta.get("function") or ""),
        level=str(raw.get("level") or ""),
        first_seen=parse_time(raw.get("firstSeen")),
        last_seen=parse_time(raw.get("lastSeen")),
        count=int(raw.get("count") or 0),
    )


class GlitchTipClient:
    """Read the Errors of one GlitchTip organization, comment on them, and keep
    its projects' alerts."""

    def __init__(self, base_url: str, token: str, org: str,
                 transport: Transport | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._org = org
        self._send: Transport = transport or _urllib_transport(token)

    def _get(self, url: str) -> tuple[object, dict[str, str]]:
        status, headers, raw = self._send("GET", url, None)
        if status >= 400:
            raise GlitchTipError(f"glitchtip GET {url} -> HTTP {status}")
        return (json.loads(raw) if raw else None), headers

    def unresolved(self, project: str, environment: str,
                   since: datetime.datetime) -> list[ErrorRecord]:
        """The project's unresolved Errors in ``environment`` last seen at or
        after ``since``, newest first."""
        q = urllib.parse.urlencode({"query": "is:unresolved", "environment": environment,
                                    "sort": "-last_seen", "limit": PAGE_SIZE})
        url: str | None = (f"{self._base}/api/0/projects/{self._org}/"
                           f"{urllib.parse.quote(project)}/issues/?{q}")
        out: list[ErrorRecord] = []
        for _ in range(MAX_PAGES):
            if url is None:
                break
            data, headers = self._get(url)
            if not isinstance(data, list):
                raise GlitchTipError(f"glitchtip: {project} issues is not a list")
            page = [parse_error(item, project) for item in data]
            recent = [e for e in page if e.last_seen >= since]
            out.extend(recent)
            if len(recent) < len(page):
                break  # sorted by lastSeen, so the rest are older still
            url = _next_url(headers)
        return out

    def counts_24h(self, error_ids: Iterable[int]) -> dict[int, int]:
        """Events per Error over the last 24 hours, summed from hourly buckets."""
        ids = sorted(set(error_ids))
        out: dict[int, int] = {}
        for start in range(0, len(ids), STATS_CHUNK):
            chunk = ids[start:start + STATS_CHUNK]
            q = urllib.parse.urlencode([("groups", i) for i in chunk]
                                       + [("statsPeriod", "24h")])
            data, _ = self._get(f"{self._base}/api/0/organizations/{self._org}/"
                                f"issues-stats/?{q}")
            for entry in data if isinstance(data, list) else []:
                buckets = ((entry.get("stats") or {}).get("24h")) or []
                out[int(entry["id"])] = sum(int(b[1]) for b in buckets if len(b) > 1)
        return out

    def add_comment(self, error_id: int, text: str) -> None:
        """Add a note on the Error."""
        self._write("POST", f"{self._base}/api/0/issues/{error_id}/comments/",
                    {"data": {"text": text}})


    def _alerts_url(self, project: str) -> str:
        return f"{self._base}/api/0/projects/{self._org}/{urllib.parse.quote(project)}/alerts/"

    def _write(self, method: str, url: str, body: dict) -> None:
        status, _, _ = self._send(method, url, body)
        if status >= 400:
            raise GlitchTipError(f"glitchtip {method} {url} -> HTTP {status}")

    def project_alerts(self, project: str) -> list[dict]:
        """The project's alerts, as GlitchTip serves them."""
        data, _ = self._get(self._alerts_url(project))
        if not isinstance(data, list):
            raise GlitchTipError(f"glitchtip: {project} alerts is not a list")
        return data

    def create_alert(self, project: str, body: dict) -> None:
        self._write("POST", self._alerts_url(project), body)

    def update_alert(self, project: str, alert_id: int, body: dict) -> None:
        self._write("PUT", f"{self._alerts_url(project)}{int(alert_id)}/", body)


def _next_url(headers: dict[str, str]) -> str | None:
    link = next((v for k, v in headers.items() if k.lower() == "link"), "")
    found = _NEXT_LINK.search(link)
    if found is None or found.group(2) != "true":
        return None
    return found.group(1)
