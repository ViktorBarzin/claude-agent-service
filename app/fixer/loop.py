"""The fixer's follow-through inside the service: a tick when something
happened, and a slow sweep for what no event carries.

Until 2026-12-28 a CronJob ran :mod:`app.fixer.tick` every 10 minutes in a
fresh pod, 144 pods a day, most of which found nothing to do. The tick's two
jobs have events of their own:

* **Draining.** A ``broken`` issue that arrived while a run held its repo
  waits for the lock to free, and the lock frees when a fixer run ends. This
  process is the runner, so a run's end pokes the loop
  (:data:`RUN_SOURCES`). The webhook pokes it after a dispatch too, so the
  sweep knows a run is in flight.
* **Following through.** An infra fix is done when an apply contains its
  commit, and infra's CI records each apply in the ConfigMap
  ``woodpecker/infra-last-applied`` (:mod:`app.fixer.ci`). Forgejo sends no
  webhook for a commit status, and the apply is the verdict the watcher reads
  anyway, so :func:`watch_apply_marker` watches that ConfigMap through the
  Kubernetes API and pokes the loop when it changes.

No event carries time: a run past its deferral ceiling, a verdict that never
came (``ci_verdict_max_seconds``), a run on the restricted error runner, whose
end this process does not see, or an event lost to a restart. A sweep covers
them: every :data:`BUSY_SWEEP_SECONDS` while a run is in flight, as the
CronJob did, and every :data:`IDLE_SWEEP_SECONDS` otherwise.

Ticks never overlap: one at a time, in a worker thread, because the tick's
clients are blocking. The Deployment runs one replica with the Recreate
strategy, as the CronJob's ``Forbid`` did.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator

from app.fixer.ci import MARKER_NAME, MARKER_NAMESPACE, SA_DIR, k8s_api

log = logging.getLogger("fixer.loop")

ENV_ENABLED = "FIXER_LOOP_ENABLED"

#: ``metadata.source`` of the jobs a fixer run is made of: the webhook's
#: first turn, and every turn a tick starts.
RUN_SOURCES = frozenset({"fixer", "fixer-tick"})

#: How long after a poke the tick starts, so a burst (a run's end and its
#: last comment, two webhook deliveries) is one tick.
SETTLE_SECONDS = 5.0
BUSY_SWEEP_SECONDS = 10 * 60.0
IDLE_SWEEP_SECONDS = 60 * 60.0

#: Seconds the API server keeps one watch open; the watcher then reconnects.
WATCH_SECONDS = 30 * 60
RECONNECT_SECONDS = 30.0



def enabled() -> bool:
    return (os.environ.get(ENV_ENABLED) or "").strip() == "1"


class FixerLoop:
    """Runs ``tick`` when poked, and on the sweep while nobody pokes.

    ``tick`` returns a report with ``ok`` and ``in_flight``
    (:class:`app.fixer.tick.TickReport`); ``in_flight`` picks the next sweep.
    """

    def __init__(self, tick: Callable[[], object], *, settle: float = SETTLE_SECONDS,
                 busy_sweep: float = BUSY_SWEEP_SECONDS,
                 idle_sweep: float = IDLE_SWEEP_SECONDS,
                 clock: Callable[[], float] = time.time) -> None:
        self._tick = tick
        self._settle = settle
        self._busy_sweep = busy_sweep
        self._idle_sweep = idle_sweep
        self._clock = clock
        self._event: asyncio.Event | None = None
        self._aio: asyncio.AbstractEventLoop | None = None
        self._poked_early = False
        #: Unix time of the last tick that worked; 0 before the first.
        self.last_success = 0.0
        self.last_ok = True
        self.ticks = 0

    def poke(self, reason: str) -> None:
        """Ask for a tick soon. Safe from any thread."""
        log.info("fixer loop: poked (%s)", reason)
        if self._aio is None or self._event is None:
            self._poked_early = True
            return
        self._aio.call_soon_threadsafe(self._event.set)

    async def run_forever(self) -> None:
        self._aio = asyncio.get_running_loop()
        self._event = asyncio.Event()
        # The first tick comes at once: it picks up whatever a restart left.
        in_flight = True
        first = True
        while True:
            if not first:
                if not self._poked_early:
                    sweep = self._busy_sweep if in_flight else self._idle_sweep
                    try:
                        await asyncio.wait_for(self._event.wait(), timeout=sweep)
                    except asyncio.TimeoutError:
                        pass
                await asyncio.sleep(self._settle)
            first = False
            self._poked_early = False
            self._event.clear()
            in_flight = await self._run_tick()

    async def _run_tick(self) -> bool:
        try:
            report = await asyncio.to_thread(self._tick)
        except Exception:  # noqa: BLE001 - the loop outlives any one tick
            log.exception("fixer loop: tick raised")
            self.last_ok = False
            return True
        self.ticks += 1
        self.last_ok = bool(getattr(report, "ok", False))
        if self.last_ok:
            self.last_success = self._clock()
        return bool(getattr(report, "in_flight", True))

    def metrics(self) -> str:
        """Prometheus text for this loop."""
        return (
            "# HELP fixer_loop_last_success_timestamp_seconds Unix time of the last fixer tick "
            "that worked; 0 before the first. FixerLoopStale.\n"
            "# TYPE fixer_loop_last_success_timestamp_seconds gauge\n"
            f"fixer_loop_last_success_timestamp_seconds {self.last_success:.0f}\n"
            "# HELP fixer_loop_last_tick_ok 1 when the last fixer tick worked, 0 when both its "
            "phases failed.\n"
            "# TYPE fixer_loop_last_tick_ok gauge\n"
            f"fixer_loop_last_tick_ok {1 if self.last_ok else 0}\n"
        )


# --------------------------------------------------------------------------- #
# The apply marker, watched through the Kubernetes API.
# --------------------------------------------------------------------------- #
def _open_marker_watch() -> Iterable[bytes]:
    """One watch of the marker ConfigMap, as the API server's JSON lines.

    Without a resourceVersion the server starts with the object's current
    state, so a reconnect also reports a change made while no watch was open.
    """
    with open(os.path.join(SA_DIR, "token")) as fh:
        token = fh.read().strip()
    context = ssl.create_default_context(cafile=os.path.join(SA_DIR, "ca.crt"))
    query = urllib.parse.urlencode({
        "watch": "true",
        "fieldSelector": f"metadata.name={MARKER_NAME}",
        "timeoutSeconds": str(WATCH_SECONDS),
    })
    req = urllib.request.Request(
        f"{k8s_api()}/api/v1/namespaces/{MARKER_NAMESPACE}/configmaps?{query}")
    req.add_header("Authorization", f"Bearer {token}")
    resp = urllib.request.urlopen(req, timeout=WATCH_SECONDS + 60, context=context)
    return _lines(resp)


def _lines(resp) -> Iterator[bytes]:
    with resp:
        yield from resp


def watch_apply_marker(poke: Callable[[str], None], stop: threading.Event, *,
                       open_watch: Callable[[], Iterable[bytes]] = _open_marker_watch,
                       reconnect: float = RECONNECT_SECONDS) -> None:
    """Poke on every change of the apply marker's data until ``stop`` is set.

    Only ``sha`` and ``pending`` count, the two keys a CI verdict reads
    (:class:`app.fixer.ci.InfraApplyMarker`); other jobs keep their own keys in
    the same ConfigMap. The first state seen is the baseline: the loop's own
    first tick covers whatever was there before this process started.
    """
    last: tuple[str, str] | None = None
    while not stop.is_set():
        try:
            for line in open_watch():
                if stop.is_set():
                    return
                event = json.loads(line)
                if event.get("type") not in ("ADDED", "MODIFIED"):
                    continue
                data = (event.get("object") or {}).get("data") or {}
                verdict = (str(data.get("sha", "")), str(data.get("pending", "")))
                if last is not None and verdict != last:
                    poke(f"apply marker: {verdict[0][:12]}")
                last = verdict
        except Exception as exc:  # noqa: BLE001 - any failure: wait, then watch again
            log.warning("fixer loop: apply marker watch failed (%s); again in %.0fs",
                        exc, reconnect)
            stop.wait(reconnect)


# --------------------------------------------------------------------------- #
# The one loop of this process.
# --------------------------------------------------------------------------- #
_loop: FixerLoop | None = None


def current() -> FixerLoop | None:
    return _loop


def poke(reason: str) -> None:
    """Ask the running loop for a tick; a no-op where the loop is off."""
    if _loop is not None:
        _loop.poke(reason)


def start(tick: Callable[[], object]) -> tuple[asyncio.Task, threading.Event]:
    """Start the loop and the apply marker watch. Returns the task and the
    watch's stop event, for the app's shutdown."""
    global _loop
    _loop = FixerLoop(tick)
    stop = threading.Event()
    threading.Thread(target=watch_apply_marker, args=(_loop.poke, stop),
                     name="fixer-apply-marker", daemon=True).start()
    return asyncio.create_task(_loop.run_forever()), stop
