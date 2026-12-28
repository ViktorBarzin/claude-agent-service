"""One fixer tick: drain the queue, then drive whatever is in flight.

The webhook dispatches immediately when the repo is free, which covers the
common case. This module covers the two things a webhook cannot:

  * **Draining.** A ``broken`` issue that arrived while a run held the repo was
    refused, not queued in memory. Each tick re-reads the ready set and starts
    the best candidate once the lock frees, so nothing is lost by being second.
  * **Following through.** A run's commit has to be watched to green, and a red
    pipeline has to become a corrective turn. That is ``watcher.tick`` per
    in-flight issue, with the run's bookkeeping read from the issue footer.
    A repo whose profile has no CI follow-through (tv) is watched only
    for the run's end: the lock is released, and an issue left open without a
    person on it is handed to one.

The service runs ticks itself (:mod:`app.fixer.loop`): when a fixer run ends,
when infra's apply marker changes, and on a slow sweep. ``python3 -m
app.fixer.tick`` runs one by hand. A tick talks to the service's own HTTP API
and holds no state of its own: everything it needs is in the tracker (the
``agent-in-progress`` label) and in the issue (the footer), so a tick picks up
exactly where the last one left off, across restarts too.
"""
import argparse
import dataclasses
import datetime
import logging
import os
import sys
import time
import urllib.error
import urllib.request

from app.afk.ci_watcher import StageResult  # noqa: F401  (documents the CI contract)
from app.afk import dispatch_policy, run_state_machine
from app.afk.notifier import KIND_NEEDS_HUMAN, Notifier
from app.afk.phase_checklist import FIXER_LABELS
from app.afk.poller import Poller
from app.afk.types import Action, Config, Issue, RunState, ThreadStatus
from app.afk.watcher import InFlightRun, TickResult, Watcher, thread_status_for
from app.fixer import config as fixer_config
from app.fixer import ntfy, profiles
from app.fixer.checklist_tracker import ChecklistCollapsingTracker
from app.fixer.execute_client import UNREACHABLE, ExecuteClient
from app.fixer.forgejo import ForgejoClient
from app.fixer.runstate import (
    RunRecord,
    all_job_ids,
    find_pushed_commit,
    latest_record,
    parse_footer,
    render_comment,
)

log = logging.getLogger("fixer.tick")


class ServiceJobs:
    """The service's own ``/execute`` and ``/jobs/{id}``, over HTTP.

    A tick runs in its own pod, so it reaches the runner the same way any other
    in-cluster caller does. The bearer token is the service's existing API token.
    """

    def __init__(self, base_url: str, token: str, agent: str, cfg: fixer_config.FixerConfig):
        self._base = base_url.rstrip("/")
        self._token = token
        self._agent = agent
        self._cfg = cfg

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        import json
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self._base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {self._token}")
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}

    def submit(self, prompt: str, issue: str = "", agent: str | None = None,
               *, timeout_seconds: int | None = None) -> str:
        """Start a job. ``agent`` of ``None`` is this client's default agent;
        ``profiles.NO_AGENT`` runs the CLI with none. ``timeout_seconds``
        overrides the configured ceiling for this one job."""
        payload: dict = {"prompt": prompt,
                         "agent": self._agent if agent is None else agent,
                         "metadata": {"source": "fixer-tick", "issue": issue}}
        # Omit the ceilings entirely when unset, so the service's own optional
        # defaults apply rather than a value invented here.
        if self._cfg.max_budget_usd is not None:
            payload["max_budget_usd"] = self._cfg.max_budget_usd
        timeout = timeout_seconds if timeout_seconds is not None else self._cfg.timeout_seconds
        if timeout is not None:
            payload["timeout_seconds"] = timeout
        return str(self._call("POST", "/execute", payload).get("job_id") or "")

    def fetch(self, job_id: str) -> dict | None:
        """The job record, ``None`` if the runner has never heard of it, or
        ``UNREACHABLE`` if we could not ask.

        The distinction is the whole point. A 404 is an assertion — the runner is
        up and does not know this job, so the run is gone and should escalate.
        Anything else (connection refused mid-roll, a timeout, a 5xx) means we
        failed to ask, which says nothing about the run; treating that as death
        escalated a run that was two minutes into working.
        """
        try:
            return self._call("GET", f"/jobs/{job_id}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            log.warning("job fetch %s -> HTTP %s (treating as unknown)", job_id, exc.code)
            return dict(UNREACHABLE)
        except Exception as exc:  # noqa: BLE001 - any transport failure
            log.warning("job fetch %s unreachable (%s)", job_id, exc)
            return dict(UNREACHABLE)


class FixerDispatcher:
    """``ExecuteClient`` with the fixer's own prompt for a first turn.

    The poller builds a terse prompt of its own, which suits an agent that
    already carries a standing preamble. The fixer's runs are one-shot, so the
    prompt has to carry the context itself — this substitutes it, and leaves
    everything else about the port untouched.
    """

    def __init__(self, inner: ExecuteClient, forgejo: ForgejoClient,
                 cfg: fixer_config.FixerConfig, error_runner: ExecuteClient | None = None):
        self._inner = inner
        self._forgejo = forgejo
        self._cfg = cfg
        # The restricted runner, for error playbook runs; ``None`` when it is not
        # configured, in which case such a run is refused rather than run here.
        self._error_runner = error_runner

    def runner(self, name: str):
        """The job client for runner ``name``: what to poll a job's state on."""
        if name == profiles.RUNNER_MAIN:
            return self
        if self._error_runner is None:
            raise RuntimeError(f"runner {name!r} is not configured")
        return self._error_runner

    def dispatch(self, repo: str, issue: int, prompt: str,
                 *, kind: str = "first") -> str:
        """Dispatch a turn of ``kind`` for ``repo#issue``.

        ``prompt`` is accepted to satisfy the port and deliberately unused: the
        caller's prompt assumes a standing preamble that a one-shot run does not
        have, so the right prompt is built here from the issue and the run's own
        recorded state. ``kind`` says which one — an unrecognised kind raises
        rather than falling back to the first-turn prompt, because sending "fix
        this issue" to a turn that is mid-chain loses everything its predecessor
        established.
        """
        issue_obj = self._forgejo.get_issue(repo, issue)
        labels = [str((x or {}).get("name") or "") for x in issue_obj.get("labels") or []]
        profile = profiles.match(repo, labels, self._cfg)
        common = dict(
            owner=self._cfg.owner, repo=repo, number=issue,
            title=str(issue_obj.get("title") or ""),
            issue_url=self._cfg.issue_url(repo, issue),
        )
        body = str(issue_obj.get("body") or "")
        if kind == "first":
            own = profiles.first_turn(profile, **common, cfg=self._cfg, issue_body=body)
        elif kind == "fix_forward":
            bodies = [str(c.get("body") or "")
                      for c in self._forgejo.list_comments(repo, issue)]
            record = latest_record(bodies) or RunRecord(job_id="", started_at=0.0)
            own = profiles.fix_forward_turn(profile, **common, record=record)
        elif kind == "redispatch":
            own = profiles.redispatch_turn(profile, **common, cfg=self._cfg, issue_body=body)
        else:
            raise ValueError(f"unknown dispatch kind {kind!r}")
        if profile.runner == profiles.RUNNER_RESTRICTED:
            if self._error_runner is None:
                raise RuntimeError(f"{repo}#{issue} needs the error runner, "
                                   "which is not configured")
            self._error_runner.label = f"{repo}#{issue}"
            job_id = self._error_runner.dispatch(repo, issue, own, agent=profile.agent)
        else:
            self._inner.label = f"{repo}#{issue}"
            if profile.agent is None:
                job_id = self._inner.dispatch(repo, issue, own)
            else:
                job_id = self._inner.dispatch(repo, issue, own, agent=profile.agent)
        if kind == "first":
            # After the submission, so a failed one leaves the issue as it was.
            profiles.clear_on_approval(self._forgejo, profile, repo, issue, labels)
        return job_id

    def snapshot(self) -> dict:
        return self._inner.snapshot()

    def track(self, job_id: str) -> None:
        self._inner.track(job_id)


def build(cfg: fixer_config.FixerConfig, service_url: str, service_token: str):
    """Wire the real adapters. Returns everything a tick needs."""
    forgejo = ForgejoClient(cfg.forgejo_api, cfg.token, cfg.owner)
    # Each repo is read by its own trigger label and trust rule; infra's are
    # the ones this tracker always had.
    tracker = ChecklistCollapsingTracker(
        profiles.RepoTrackers(forgejo, cfg), forgejo, cfg.bot_actor,
    )
    jobs = ServiceJobs(service_url, service_token, cfg.agent, cfg)
    error_runner = None
    if cfg.error_runner_configured:
        error_jobs = ServiceJobs(cfg.error_runner_url, cfg.error_runner_token,
                                 profiles.NO_AGENT, cfg)

        def error_submit(prompt: str, label: str = "", agent: str | None = None) -> str:
            return error_jobs.submit(prompt, label, agent,
                                     timeout_seconds=cfg.error_timeout_seconds)

        error_runner = ExecuteClient(error_submit, error_jobs.fetch)
    dispatcher = FixerDispatcher(ExecuteClient(jobs.submit, jobs.fetch), forgejo, cfg,
                                 error_runner)
    notifier = Notifier(
        ntfy.make_sender(cfg.ntfy_url, cfg.ntfy_topic, cfg.ntfy_token),
        base_url=f"{cfg.forgejo_web.rstrip('/')}/{cfg.owner}",
        link_builder=ntfy.forgejo_link,
    )
    return forgejo, tracker, dispatcher, notifier


def drain(tracker, dispatcher, forgejo, loop_cfg: Config, cfg) -> int:
    """Start the best queued issue per free repo, within the cross-repo cap.

    The poller reports the repos already in flight; with one run per repo that
    is the number of runs, so the cap leaves ``max_runs`` minus that many slots.
    """
    def capped(issues, config, in_flight):
        return dispatch_policy.select_dispatchable(
            issues, config, in_flight, max_total=max(0, cfg.max_runs - len(in_flight)))

    result = Poller(tracker, dispatcher, dispatch=capped).run_once(loop_cfg)
    for started in result.dispatched:
        runner = profiles.match(started.issue.repo, started.issue.labels, cfg).runner
        record = RunRecord(job_id=started.thread_id, started_at=time.time(), runner=runner)
        _write_footer(forgejo, started.issue.repo, started.issue.number, record)
        log.info("drained %s#%s -> job %s (%s)", started.issue.repo,
                 started.issue.number, started.thread_id, started.reason)
    return len(result.dispatched)


#: How many times the footer write is attempted. The footer is the only record
#: that ties a running job to its issue, and a run without one is picked up by
#: the no-footer branch below, which releases the lock and hands the issue to a
#: human while the job is still going. Dispatch is stamped with the in-progress
#: label BEFORE this write (deliberately — a failed dispatch must not wedge the
#: issue behind a phantom lock), so a single failed POST here is what turns a
#: healthy run into an unfollowable one.
_FOOTER_WRITE_ATTEMPTS = 3


def _write_footer(forgejo, repo: str, number: int, record: RunRecord) -> bool:
    """Write the run's opening footer comment, retrying a transient failure."""
    body = render_comment(
        "Picked this up from the queue — investigating.\n\n"
        f"_Fixer run `{record.job_id}`._",
        record,
    )
    for attempt in range(1, _FOOTER_WRITE_ATTEMPTS + 1):
        try:
            forgejo.comment(repo, number, body)
            return True
        except Exception as exc:  # noqa: BLE001 - any failure loses the run
            if attempt == _FOOTER_WRITE_ATTEMPTS:
                # Nothing here can recover it: the job is running, the lock is
                # stamped, and no tick can connect the two. Name the job, so the
                # person who picks this up can find the run in the logs.
                log.error(
                    "could not record run state for %s#%s after %d attempts — "
                    "job %s is running and now unfollowable (%s)",
                    repo, number, attempt, record.job_id, exc,
                )
                return False
            log.warning("footer write for %s#%s failed (attempt %d/%d): %s",
                        repo, number, attempt, _FOOTER_WRITE_ATTEMPTS, exc)
    return False


def watch(forgejo, tracker, dispatcher, notifier, loop_cfg: Config, cfg) -> list[str]:
    """Drive every in-flight run one step. Returns one summary line per run."""
    watcher = Watcher(
        t3_client=dispatcher, tracker=tracker, ci_watcher=_ci_watcher(),
        notifier=notifier, ready_for_human_label=cfg.human_label,
        checklist_labels=FIXER_LABELS,
    )
    lines: list[str] = []
    for repo in loop_cfg.allowlist:
        if not profiles.repo_follows_ci(repo, cfg):
            lines.extend(_watch_run_end(forgejo, dispatcher, notifier, loop_cfg, cfg, repo))
            continue
        for raw in forgejo.list_issues(repo, loop_cfg.in_progress_label):
            number = int(raw.get("number") or 0)
            comments = forgejo.list_comments(repo, number)
            bodies = [str(c.get("body") or "") for c in comments]
            record = latest_record(bodies)
            if record is None:
                _hand_over_orphan(forgejo, repo, number, loop_cfg, cfg)
                lines.append(f"{repo}#{number}: orphaned, escalated")
                continue

            # EVERY job id the thread has carried is hex and appears in prose, so
            # none of them may be read as a pushed commit — not just this run's.
            job_ids = all_job_ids(bodies)
            commit = find_pushed_commit(bodies, exclude=job_ids) or record.commit
            dispatcher.track(record.job_id)
            issue = _issue_for(tracker, repo, number, raw)
            now = time.time()
            declared_at = _declared_at(comments, commit, job_ids)
            run = InFlightRun(
                issue=issue,
                thread_id=record.job_id,
                commit=commit,
                fix_forward_attempts=record.fix_forward_attempts,
                elapsed_seconds=record.elapsed_seconds(now),
                redispatch_attempts=record.redispatch_attempts,
                seconds_since_push=(None if declared_at is None
                                    else max(0.0, now - declared_at)),
            )
            observed = dispatcher.snapshot()
            state = next((t.get("latestTurn", {}).get("state")
                          for t in observed.get("threads", [])
                          if t.get("id") == record.job_id), None)
            result = watcher.tick(run, loop_cfg)
            log.info("watch %s#%s: job=%s turn=%s commit=%s attempts=%d "
                     "restarts=%d -> %s",
                     repo, number, record.job_id, state, commit,
                     record.fix_forward_attempts, record.redispatch_attempts,
                     result.action.value)
            _persist(forgejo, repo, number, record, result, commit,
                     observed_turn=state, human_label=cfg.human_label)
            lines.append(f"{repo}#{number}: {result.action.value}")
    return lines


def _hand_over_orphan(forgejo, repo: str, number: int, loop_cfg: Config, cfg) -> None:
    """An in-progress label with no footer behind it: nothing here can drive
    it, so hand it over rather than leaving it parked."""
    forgejo.remove_label(repo, number, loop_cfg.in_progress_label)
    forgejo.add_label(repo, number, cfg.human_label)
    forgejo.comment(repo, number, (
        "This was marked in progress but carries no run state, so "
        "no tick can follow it through. Handing it over.\n\n"
        "One thing to check before assuming nothing happened: the "
        "lock is stamped before the run's state is recorded, so a "
        "job may still be running for this issue and may still "
        "push. Search the service logs for this issue number "
        "before starting again."))


#: First line of the comment a run posts when it pushes a fix (tv).
FIX_SHIPPED_PREFIX = "Fix shipped:"

_NO_FIX_HANDOVER = ("The run ended without shipping a fix or asking a question; "
                    "over to Viktor.")
_OPEN_AFTER_FIX_HANDOVER = (
    "The run shipped a fix but ended with the issue still open and without "
    "asking for anything; over to Viktor to confirm the fix works. Left as it "
    "was, the queue would start this issue again.")


def _watch_run_end(forgejo, dispatcher, notifier, loop_cfg: Config, cfg,
                   repo: str) -> list[str]:
    """Drive a repo the service does not follow CI for: watch for the run's end.

    The agent follows its own build and deploy, so the only thing left to the
    service is the lock and the hand-over. While the job runs (or the runner
    cannot be asked) nothing happens. A job lost with nothing done restarts
    once, as on infra. Otherwise the run is over: the lock is released, and an
    issue still open with no one holding it goes to Viktor, because the drain
    would otherwise start it again on the next tick.
    """
    lines: list[str] = []
    now = time.time()
    for raw in forgejo.list_issues(repo, loop_cfg.in_progress_label):
        number = int(raw.get("number") or 0)
        comments = forgejo.list_comments(repo, number)
        record = latest_record([str(c.get("body") or "") for c in comments])
        if record is None:
            _hand_over_orphan(forgejo, repo, number, loop_cfg, cfg)
            lines.append(f"{repo}#{number}: orphaned, escalated")
            continue
        labels = _labels_of(raw)
        profile = profiles.match(repo, labels, cfg)
        state = RunState(
            thread_status=_turn_status(dispatcher, record.job_id, record.runner),
            ci_status=None,
            pushed=False,
            fix_forward_attempts=record.fix_forward_attempts,
            elapsed_seconds=record.elapsed_seconds(now),
            redispatch_attempts=record.redispatch_attempts,
        )
        action = run_state_machine.next_action(state, loop_cfg)
        shipped = _fix_shipped_since(comments, profile.run_login or cfg.bot_actor,
                                     record.started_at)
        # A restart goes where the run was, under the profile that started it. If
        # the labels no longer select a profile on that runner (a person took the
        # trigger label off mid-run), the run ends here instead of restarting
        # somewhere else.
        restartable = profiles.selects(profile, labels) and profile.runner == record.runner
        if action is Action.REDISPATCH and not shipped and restartable:
            new_job = dispatcher.dispatch(repo, number, "", kind="redispatch")
            _persist(forgejo, repo, number, record,
                     TickResult(action=Action.REDISPATCH, terminal=False, thread_id=new_job,
                                fix_forward_attempts=record.fix_forward_attempts,
                                redispatch_attempts=record.redispatch_attempts + 1),
                     None, human_label=cfg.human_label)
            lines.append(f"{repo}#{number}: redispatch")
            continue
        if action is Action.WAIT:
            lines.append(f"{repo}#{number}: wait")
            continue
        lines.append(_end_run(forgejo, notifier, loop_cfg, cfg, repo, raw, record, shipped))
    for raw in forgejo.list_issues(repo, loop_cfg.in_progress_label, state="closed"):
        # The agent closes the issue itself once the fix is proven live, which
        # takes the issue out of the list above with the lock still on it.
        number = int(raw.get("number") or 0)
        record = latest_record([str(c.get("body") or "")
                                for c in forgejo.list_comments(repo, number)])
        if record is not None and _turn_status(dispatcher, record.job_id, record.runner) in (
                None, ThreadStatus.RUNNING):
            continue
        forgejo.remove_label(repo, number, loop_cfg.in_progress_label)
        lines.append(f"{repo}#{number}: closed, lock released")
    return lines


def _labels_of(raw: dict) -> list[str]:
    return [str(lbl.get("name")) for lbl in raw.get("labels") or [] if lbl.get("name")]


def _turn_status(dispatcher, job_id: str, runner: str = profiles.RUNNER_MAIN):
    """The job's turn as a ``ThreadStatus``, or ``None`` when the runner could
    not say (which the state machine reads as "keep waiting").

    The job is asked of the runner that holds it: a restricted job's id means
    nothing to this pod's runner, which would call it vanished.
    """
    try:
        source = dispatcher if runner == profiles.RUNNER_MAIN else dispatcher.runner(runner)
    except RuntimeError as exc:
        # Unconfigured since the run started. Waiting keeps the lock, which is
        # the safe side; the log says why, every tick.
        log.warning("cannot ask about job %s: %s", job_id, exc)
        return None
    source.track(job_id)
    state = next((t.get("latestTurn", {}).get("state")
                  for t in source.snapshot().get("threads", [])
                  if t.get("id") == job_id), None)
    return thread_status_for(state)


def _fix_shipped_since(comments: list[dict], author: str, started_at: float) -> bool:
    """Whether ``author`` posted a "Fix shipped:" comment since the run started.

    A comment whose time cannot be read counts: Forgejo always sends one, and
    reading a garbled stamp as "before the run" would page Viktor for a run that
    did ship.
    """
    for comment in comments:
        if str((comment.get("user") or {}).get("login") or "") != author:
            continue
        lines = str(comment.get("body") or "").strip().splitlines()
        if not lines or not lines[0].startswith(FIX_SHIPPED_PREFIX):
            continue
        at = _epoch(comment.get("created_at"))
        if at is None or at >= started_at:
            return True
    return False


def _end_run(forgejo, notifier, loop_cfg: Config, cfg, repo: str, raw: dict,
             record: RunRecord, shipped: bool) -> str:
    """The run is over: release the lock, and hand an unheld open issue over."""
    number = int(raw.get("number") or 0)
    forgejo.remove_label(repo, number, loop_cfg.in_progress_label)
    labels = [str(lbl.get("name")) for lbl in raw.get("labels") or [] if lbl.get("name")]
    if cfg.human_label in labels:
        return f"{repo}#{number}: ended, with a human"
    text = _OPEN_AFTER_FIX_HANDOVER if shipped else _NO_FIX_HANDOVER
    forgejo.add_label(repo, number, cfg.human_label)
    forgejo.comment(repo, number, f"{text}\n\n_Fixer run `{record.job_id}`._")
    notifier.notify(KIND_NEEDS_HUMAN,
                    Issue(number=number, repo=repo, labels=labels, blocked_by=[],
                          labeled_by_trusted=True, priority=0),
                    record.job_id, text)
    if shipped:
        return f"{repo}#{number}: ended after a fix shipped, handed over"
    return f"{repo}#{number}: ended without a fix, handed over"


def _declared_at(comments: list[dict], commit: str | None,
                 job_ids: set[str]) -> float | None:
    """When ``commit`` was first declared on the issue, as a unix timestamp.

    The first comment that names it — by its ``Pushed-Commit:`` marker, or in a
    footer that recorded it — marks when the wait for its CI verdict began. The
    first, not the latest: a later footer that carries the same sha forward does
    not restart the clock. ``None`` when no comment names it or the timestamp is
    unreadable, which the state machine answers with the run's own start.
    """
    if not commit:
        return None
    for comment in comments:
        body = str(comment.get("body") or "")
        footer = parse_footer(body)
        if (find_pushed_commit([body], exclude=job_ids) == commit
                or (footer is not None and footer.commit == commit)):
            return _epoch(comment.get("created_at"))
    return None


def _epoch(stamp: object) -> float | None:
    """Forgejo's RFC 3339 ``created_at`` as a unix timestamp, or ``None``."""
    try:
        parsed = datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def _persist(forgejo, repo: str, number: int, record: RunRecord, result, commit,
             *, observed_turn: str | None = None,
             human_label: str = fixer_config.DEFAULT_HUMAN_LABEL) -> None:
    """Write the run's new state back into the issue, when it changed.

    Two actions change state a later tick needs, both because they start a new
    job: a fix-forward turn (new job id, bumped attempt count) and a re-dispatch
    after the runner lost the job (new job id, bumped restart count). Terminal
    actions have already had their say via the watcher's own comments, and WAIT
    changes nothing worth a comment — a tick that posted on every WAIT would bury
    the issue in noise.
    """
    if result.action is Action.CLOSE_SUCCESS and observed_turn == "running":
        # The defer ceiling released this verdict with the turn still going. The
        # close is right — the commit landed and CI is green — but the run is now
        # unwatched while a job may still hold a clone and push rights, and the
        # last footer names that job with nothing marking it abandoned. Leave the
        # note so a later stray commit can be traced back here.
        forgejo.comment(repo, number, (
            f"Closing on green CI, but job `{record.job_id}` was still running "
            f"when this closed — it passed the deferral ceiling, so the verdict "
            f"was released rather than waiting longer. Nothing more is watching "
            f"this issue; if a commit from that job appears later, this is where "
            f"it came from."
        ))
        return
    if result.action is Action.ESCALATE_NO_VERDICT:
        # The doorbell reaches one person; the issue is what everyone else reads.
        # Say what was waited on and for what, so nobody has to dig through the
        # tick logs to learn why the lock was released on a pushed run.
        forgejo.comment(repo, number, (
            f"Handing this over: `{commit}` was pushed and job `{record.job_id}` "
            f"is no longer running, but CI never reported a verdict on that "
            f"commit, so nothing more can move this run on its own. The lock is "
            f"released so the queue can move.\n\n"
            f"Worth checking whether the commit's pipeline ran and whether its "
            f"apply landed. If it did, this can be closed. If not, removing "
            f"`{human_label}` puts the issue back in the queue for a fresh run."
        ))
        return
    if result.action not in (Action.FIX_FORWARD, Action.REDISPATCH):
        return
    fix_forwards = record.fix_forward_attempts
    redispatches = record.redispatch_attempts
    if result.action is Action.FIX_FORWARD:
        fix_forwards += 1
        visible = (f"CI came back red on `{commit}`. Dispatched a corrective turn "
                   f"(attempt {fix_forwards}).")
    else:
        redispatches += 1
        visible = (
            f"The run's job was gone from the runner and nothing had been pushed "
            f"— usually the service being replaced mid-run. Started it again "
            f"(restart {redispatches}); no work was lost, because none had landed."
        )
    updated = RunRecord(
        job_id=result.thread_id or record.job_id,
        started_at=record.started_at,
        commit=commit,
        fix_forward_attempts=fix_forwards,
        redispatch_attempts=redispatches,
        chain_parent=record.chain_parent,
        notes=record.notes,
        runner=record.runner,
    )
    forgejo.comment(repo, number, render_comment(visible, updated))


def _issue_for(tracker, repo: str, number: int, raw: dict):
    """The ``Issue`` record for one raw issue, via the tracker's own conversion."""
    return tracker._to_issue(repo, raw)  # noqa: SLF001 - the conversion is the tracker's


def _ci_watcher():
    """The CI verdict source. Imported lazily so a tick that never watches does
    not need the adapter's own dependencies."""
    from app.fixer.ci import build_ci_watcher
    return build_ci_watcher()


@dataclasses.dataclass(frozen=True)
class TickReport:
    """What one tick did, for the loop that runs it."""

    #: False only when neither phase worked (or the tick could not start).
    ok: bool
    #: A run is in flight after the tick: one was watched or one was started.
    in_flight: bool
    started: int = 0
    lines: tuple[str, ...] = ()


def tick_once(service_url: str, token: str) -> TickReport:
    """One tick: drive every in-flight run, then start what the queue allows.

    Watch goes first, so a lock it releases (a closed run, a hand-over) frees
    the repo for the drain in the same tick. The two phases are independent
    and the next tick retries each, so one failing must not skip the other.
    That matters most during a deployment roll: /execute is briefly
    unreachable, and a tick that died on the drain would also skip driving
    every in-flight run.
    """
    cfg = fixer_config.from_env()
    loop_cfg = fixer_config.loop_config()
    if loop_cfg.kill_switch:
        log.info("kill switch set — tick does nothing")
        return TickReport(ok=True, in_flight=False)
    if not cfg.token:
        log.error("no FIXER_FORGEJO_TOKEN — cannot reach the tracker")
        return TickReport(ok=False, in_flight=False)

    forgejo, tracker, dispatcher, notifier = build(cfg, service_url, token)
    started, lines = 0, []
    drain_error = watch_error = None
    try:
        lines = watch(forgejo, tracker, dispatcher, notifier, loop_cfg, cfg)
    except Exception as exc:  # noqa: BLE001 - a tick reports and moves on
        watch_error = exc
        log.warning("tick: watch failed (%s) — the next tick retries", exc)
    try:
        started = drain(tracker, dispatcher, forgejo, loop_cfg, cfg)
    except Exception as exc:  # noqa: BLE001
        drain_error = exc
        log.warning("tick: drain failed (%s) — the next tick retries", exc)

    log.info("tick: %d dispatched, %d in flight%s", started, len(lines),
             (" — " + "; ".join(lines)) if lines else "")

    # Not ok only when NOTHING worked: a half-successful tick is a normal
    # transient (a rolling pod), and reporting it as a failure buries the real
    # failures in noise.
    if drain_error is not None and watch_error is not None:
        log.error("tick: both phases failed — drain=%s watch=%s", drain_error, watch_error)
        return TickReport(ok=False, in_flight=True)
    # A failed watch says nothing about what is in flight, so assume something is.
    return TickReport(ok=True, in_flight=bool(lines) or started > 0 or watch_error is not None,
                      started=started, lines=tuple(lines))


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description="One fixer tick.")
    parser.add_argument("--service-url",
                        default=os.environ.get("FIXER_SERVICE_URL",
                                               "http://localhost:8080"))
    parser.add_argument("--dry-run", action="store_true",
                        help="report what a tick would do, change nothing")
    args = parser.parse_args(argv)
    token = os.environ.get("API_BEARER_TOKEN", "")

    if args.dry_run:
        cfg = fixer_config.from_env()
        if not cfg.token:
            log.error("no FIXER_FORGEJO_TOKEN — cannot reach the tracker")
            return 1
        _, tracker, _, _ = build(cfg, args.service_url, token)
        ready = tracker.list_ready(fixer_config.loop_config().allowlist)
        log.info("dry run: %d ready, %s", len(ready),
                 [f"{i.repo}#{i.number}" for i in ready])
        return 0

    return 0 if tick_once(args.service_url, token).ok else 1


if __name__ == "__main__":
    sys.exit(main())
