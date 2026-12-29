"""The alert fixer's loop: one tick every ``ALERT_FIXER_INTERVAL_SECONDS``.

A tick reads the world, folds it into the state with the pure functions in
``transitions``, then does what the state now asks for:

  1. the off list (last good copy kept) and one poll of the alert sources;
  2. the in-flight job, read from the runner's in-memory ``jobs``;
  3. the silences waiting to be created; the waiting escalations whose
     alerts have all been gone 6 h are dropped, then the rest are sent, at
     most ``ESCALATIONS_PER_DAY`` in 24 hours. The first failed send ends the
     pass and holds sends for a doubling wait (4 min to 1 h);
  4. a save, then, when a run is due and the issue fixer does not hold infra,
     a new job through ``start_job``, and a second save.

While the disk breaker is open (``app.disk_breaker``), steps 3's escalations
and 4's new job wait; polls, job reads and silences go on.

Every IO port is injected (``Ports``), so a tick runs against fakes in tests.
Blocking calls go to a worker thread; ``start_job`` and the job lookup stay on
the event loop, where the runner's ``jobs`` dict lives. An exception never
ends the loop: it is logged, the state is read back from the file, and the
next tick runs as usual.
"""
import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from app.alert_fixer.config import AlertFixerConfig
from app.alert_fixer.escalation import escalate_over_ssh
from app.alert_fixer.prompt import build_prompt, escalation_payload
from app.alert_fixer.sources import Http, SourceError, UrllibHttp, fetch_off, fetch_poll
from app.alert_fixer.state import State, StateStore
from app.alert_fixer.transitions import (
    JobFailed,
    JobFinished,
    JobLost,
    JobObservation,
    JobRunning,
    apply_job,
    apply_poll,
    escalation_failed,
    escalation_retry_wait,
    escalation_sent,
    escalations_left,
    expire_escalations,
    mark_started,
    needs_job,
    plan_batch,
    silence_created,
    silence_failed,
    with_off,
)
from app.alert_fixer.verdict import silence_body
from app.fixer import config as fixer_config
from app.fixer.forgejo import ForgejoClient

log = logging.getLogger("alert_fixer")

INFRA_REPO = "infra"


@dataclass(frozen=True)
class JobView:
    """The fields of a runner ``jobs`` record the fixer reads."""

    status: str
    output: list[str] = field(default_factory=list)
    exit_code: int | None = None
    stderr: str = ""
    error: str = ""


class Jobs(Protocol):
    def start(self, prompt: str, run_id: str) -> str:
        """Queue a job; raises ``RuntimeError`` when the runner's queue is full."""
        ...

    def lookup(self, job_id: str) -> JobView | None: ...


@dataclass
class Ports:
    http: Http
    jobs: Jobs
    escalate: Callable[[bytes], str]
    infra_busy: Callable[[], bool]
    #: Why the disk breaker holds agents now; empty when it does not.
    held: Callable[[], list[str]]
    save: Callable[[State], None]
    clock: Callable[[], float] = time.time
    new_id: Callable[[], str] = lambda: uuid.uuid4().hex[:12]


# ------------------------------------------------------------ job reading #
def _assistant_text(event: dict[str, object]) -> str:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return ""
    return "\n".join(str(block.get("text")) for block in content
                     if isinstance(block, dict) and block.get("type") == "text"
                     and isinstance(block.get("text"), str))


def final_text(output: list[str]) -> str:
    """The run's final assistant message, from ``claude -p``'s stream-json lines:
    the ``result`` event, else the last assistant text."""
    result = ""
    last_assistant = ""
    for line in output:
        try:
            event: object = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result" and isinstance(event.get("result"), str):
            result = str(event["result"])
        elif event.get("type") == "assistant":
            text = _assistant_text({str(k): v for k, v in event.items()})
            if text:
                last_assistant = text
    return result or last_assistant


def observe(view: JobView | None) -> JobObservation:
    if view is None:
        return JobLost()
    text = final_text(view.output)
    if view.status == "completed":
        return JobFinished(text)
    if view.status == "timeout":
        return JobFailed("the run passed its 3 h limit", text)
    if view.status == "failed":
        tail = " ".join(view.stderr.split())[-300:]
        return JobFailed(f"the agent exited {view.exit_code}: {tail}".rstrip(": "), text)
    if view.status == "error":
        return JobFailed(f"the runner failed: {view.error[:300]}", text)
    return JobRunning()


# ------------------------------------------------------------------ tick #
async def _create_silences(state: State, cfg: AlertFixerConfig, ports: Ports, now: float) -> State:
    for silence in list(state.pending_silences):
        try:
            answer = await asyncio.to_thread(
                ports.http.post_json, f"{cfg.alertmanager_url}/api/v2/silences", silence_body(silence))
            silence_id = answer.get("silenceID") if isinstance(answer, dict) else None
            if not isinstance(silence_id, str) or not silence_id:
                raise SourceError("Alertmanager answered without a silenceID")
        except Exception as exc:
            log.warning("alert fixer: silence for %s not created: %s", silence.alertname, exc)
            state = silence_failed(state, silence.alertname, silence.run_id, str(exc)[:200],
                                   now, ports.new_id())
            continue
        log.info("alert fixer: silenced %s as %s", silence.alertname, silence_id)
        state = silence_created(state, silence.alertname, silence.run_id, silence_id)
    return state


async def _send_escalations(state: State, ports: Ports, now: float) -> State:
    if state.pending_escalations and (wait := escalation_retry_wait(state, now)):
        log.info("alert fixer: the last escalation failed; %d wait %ds more",
                 len(state.pending_escalations), wait)
        return state
    for esc in list(state.pending_escalations):
        if escalations_left(state, now) == 0:
            log.info("alert fixer: the day's escalations are used; %d wait",
                     len(state.pending_escalations))
            break
        payload = escalation_payload(state, esc)
        try:
            link = await asyncio.to_thread(ports.escalate, payload)
        except Exception as exc:
            state = escalation_failed(state, esc.escalation_id, now)
            log.warning("alert fixer: escalation %s not sent, sends wait %ds: %s",
                        esc.escalation_id, escalation_retry_wait(state, now), exc)
            break
        log.info("alert fixer: escalated %s as %s", ",".join(esc.reasons), link)
        state = escalation_sent(state, esc.escalation_id, link, now)
    return state


async def tick(state: State, cfg: AlertFixerConfig, ports: Ports) -> State:
    now = ports.clock()
    state = with_off(state, await asyncio.to_thread(fetch_off, ports.http, cfg))
    poll = await asyncio.to_thread(fetch_poll, ports.http, cfg)
    if poll is None:
        log.warning("alert fixer: poll failed; nothing changes this tick")
    state = apply_poll(state, poll, now, ports.new_id())

    if state.run is not None and state.run.job_id is not None:
        state = apply_job(state, observe(ports.jobs.lookup(state.run.job_id)), now)

    state = await _create_silences(state, cfg, ports, now)
    state = expire_escalations(state, now)
    held = ports.held()
    if held:
        log.info("alert fixer: disk breaker open (%s); no escalation and no run",
                 ", ".join(held))
    else:
        state = await _send_escalations(state, ports, now)
    await asyncio.to_thread(ports.save, state)

    if held or not needs_job(state, now):
        return state
    if await asyncio.to_thread(ports.infra_busy):
        log.info("alert fixer: an issue fixer run holds infra; the run waits")
        return state
    state = plan_batch(state, now, ports.new_id())
    run = state.run
    if run is None or run.job_id is not None:
        return state
    try:
        job_id = ports.jobs.start(build_prompt(state, run), run.run_id)
    except RuntimeError as exc:
        log.warning("alert fixer: run %s not started (%s); next tick tries again", run.run_id, exc)
        return state
    log.info("alert fixer: run %s started as job %s for %s", run.run_id, job_id,
             ",".join(run.alertnames))
    state = mark_started(state, job_id, now)
    await asyncio.to_thread(ports.save, state)
    return state


# ------------------------------------------------------------------ loop #
class _Latest:
    state: State | None = None


_latest = _Latest()


def latest() -> State | None:
    """The state after the last tick, for ``/metrics`` and the state endpoint."""
    return _latest.state


async def run_forever(cfg: AlertFixerConfig, ports: Ports, store: StateStore) -> None:
    state = await asyncio.to_thread(store.load)
    _latest.state = state
    log.info("alert fixer: started, %d records, every %ds", len(state.records), cfg.interval_seconds)
    while True:
        try:
            state = await tick(state, cfg, ports)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("alert fixer: tick failed; reading the saved state back")
            try:
                state = await asyncio.to_thread(store.load)
            except Exception:
                log.exception("alert fixer: state file unreadable")
        _latest.state = state
        await asyncio.sleep(cfg.interval_seconds)


# ------------------------------------------------------------ production #
def infra_busy_check() -> Callable[[], bool]:
    """Whether an issue fixer run holds infra: any open viktor/infra issue
    labelled ``agent-in-progress``. Without a token, or on a Forgejo error,
    the answer is "not busy": the alert fixer proceeds."""
    cfg = fixer_config.from_env()
    label = fixer_config.loop_config().in_progress_label
    if not cfg.token:
        return lambda: False
    client = ForgejoClient(cfg.forgejo_api, cfg.token, cfg.owner)

    def check() -> bool:
        try:
            return bool(client.list_issues(INFRA_REPO, label))
        except Exception as exc:
            log.warning("alert fixer: busy check failed (%s); proceeding", exc)
            return False

    return check


def production_ports(cfg: AlertFixerConfig, jobs: Jobs, store: StateStore,
                     held: Callable[[], list[str]]) -> Ports:
    return Ports(
        http=UrllibHttp(),
        jobs=jobs,
        escalate=lambda payload: escalate_over_ssh(cfg, payload),
        infra_busy=infra_busy_check(),
        held=held,
        save=store.save,
    )
