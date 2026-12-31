# Claude Agent Service

In-cluster FastAPI wrapper that runs the Claude CLI headlessly for other
services (issue automation, recruiter triage, nextcloud todos, …). This
glossary covers three capabilities layered on top of it — **breakglass**, the
**fixer** and the **alert fixer** — while the existing job-runner concepts
(Job, Execute, OpenAI-compat) are documented in the code.

## Language

### Breakglass

**Breakglass**:
The emergency capability for regaining control of the **devvm** when it is down
but the cluster is healthy — a Claude-driven web UI that SSHes *into* the devvm
to diagnose/repair and can power-cycle it via the PVE host.
_Avoid_: "disaster recovery", "the cold breakglass" (that is the separate
cluster-down SSH path — see **Warm case / Cold case**).

**Breakglass agent**:
The single, isolated Claude agent the breakglass UI talks to. It has host
access (sudo on the devvm, PVE power verbs) and a deliberately narrow tool
surface — no web/untrusted-input tools — so it carries no prompt-injection
vector.
_Avoid_: reusing the general job-runner agents (recruiter-triage,
nextcloud-todos-exec) for breakglass — those ingest untrusted input.

**Warm case** / **Cold case**:
The **warm case** is "devvm wedged, cluster healthy" — the breakglass's entire
scope. The **cold case** is "cluster or PVE host down", which an in-cluster UI
cannot survive (devvm and all nodes are guests of one PVE host) and is handled
elsewhere (knock-gated PVE SSH design + iDRAC), explicitly out of scope here.
_Avoid_: calling the in-cluster UI a general "devvm is down" tool — it only
covers the warm case.

**Forced-command verb**:
A single whitelisted operation a breakglass SSH key may invoke — enforced by
`command="…" restrict` in the host's `authorized_keys`, never a free shell on
the PVE host. The verbs are `status | forensics | reset | stop | start |
cycle`, scoped to VM 102 only.
_Avoid_: "remote command", "ssh command" (those imply an open shell).

**Cycle**:
A full **stop→start** of VM 102 — distinct from a warm reset/reboot because it
spawns a fresh QEMU process and so applies staged VM config (the fix for the
2026-06-11 QEMU I/O stall). A warm reset reuses the wedged process.
_Avoid_: using "reset" or "reboot" to mean a stop→start.

**Forensics**:
The unconditional pre-mutation state capture (`qm status/config/pending` + QMP
query, guest diagnostics) that runs *before* any mutating verb, so an erroneous
reset never destroys the evidence of why the devvm was wedged.
_Avoid_: "logs", "snapshot" (this is a point-in-time diagnostic dump, not a
disk snapshot).

### Fixer

Design record: `docs/2026-08-25-forgejo-fixer-design.md`.

**Fixer**:
The capability that turns a labelled Forgejo issue into a diagnosed, repaired,
deployed change without a human in the loop: a `broken` issue on `viktor/infra`
(the cluster and the infra repo), an approved User report on `viktor/tv`, and
an **Error** issue on an app repo. Each runs the playbook its **Repo profile**
names.
_Avoid_: "the AFK loop" (that is the parked, T3-executed pipeline this reuses
parts of), "the issue-responder" (that is the agent definition the fixer runs,
not the capability).

**Fixer run**:
One `/execute` job dispatched for one issue. Runs are **one-shot**: a run holds
no session, so anything a successor needs is written to the issue.
_Avoid_: "session", "thread" (both imply continuity a run does not have).

**`broken`** / **`change`**:
The two labels a person — or a person's agent — applies. **`broken`** means
something is not working right now and **dispatches a fixer**. **`change`** is a
proposal with nothing currently failing, and dispatches nothing.
_Avoid_: `user-report` / `feature-request` (the retired GitHub vocabulary; they
name the reporter or the wish rather than the observed state).

**Follow-up issue**:
The mechanism for continuing across one-shot runs: a run that cannot fix the
whole root cause files a new `broken` issue naming what remains, which
dispatches the next run.
_Avoid_: "retry" (a follow-up is new work with a new root cause, not the same
work again).

**Chain**:
A root issue plus the follow-up issues descended from it. Each issue records its
chain parent, so the whole path is readable from the tracker.

**Per-repo lock**:
The invariant that at most one fixer run holds a repo at a time. With the
**Run cap** it bounds burn rate. `infra` and `tv` runs have no budget, time or
depth caps; an Error playbook run has a time limit.
_Avoid_: "rate limit", "quota" (a second issue simply queues).

**Fix forward**:
The response to a red pipeline on a commit the fixer pushed: dispatch another
corrective run rather than reverting. Chosen over revert-on-red.
_Avoid_: "rollback", "revert" (the fixer does not undo its own commit).

**Freeze**:
The terminal state when fix-forward cannot continue: the broken commit is left
in place, the issue is labelled `needs-human` and assigned to `viktor`, and the
doorbell fires.
_Avoid_: "fail" (the run reached a definite state and handed over deliberately).

**Brake**:
The two human stops. The **`paused`** label stops the next dispatch for one
issue, instantly and without a deploy. **`AFK_KILL_SWITCH`** stops all dispatch
globally via a committed config change. Neither cancels a run already in flight.
_Avoid_: "kill switch" for the label (that name belongs to the global one).

**Doorbell**:
The terminal-state alert (`done` / `needs-human` / `frozen`) sent to ntfy. The
reporter separately receives Forgejo's own email on every comment.
_Avoid_: "notification" unqualified — the reporter's email and the owner's
doorbell are different channels with different audiences.

**Repo profile**:
The fixer's settings for one kind of issue on one enrolled repo
(`app/fixer/profiles.py`), keyed by the label that starts it: who may apply that
label, agent, prompts, runner, CI follow-through, time limit, ignored bot
accounts and whether a reply comment starts a run. A repo has an ordered list of
profiles and an issue's labels select one. `infra` has one, with the values
above. `tv` dispatches on `approved` from `viktor` only, runs
`tv-feedback-fixer`, leaves CI to the agent, and continues on Viktor's reply
(tv's user-reports build contract). Every repo but `infra` also has the two
**Error profiles**, ahead of its own. Trust is by login for a fixed set, and by
write collaborator for `infra`.
_Avoid_: "repo config" (the environment config is global; a profile is per repo
and label).

**Error**:
A GlitchTip issue: one group of events with the same fingerprint. "Issue" alone
always means a Forgejo issue (infra `CONTEXT.md`, "Product analytics").
A **server Error** comes from a `<app>-server` project, whose DSN key is secret;
a **web Error** comes from an `<app>` project, whose key is public, so anyone
could have sent it.
_Avoid_: "GlitchTip issue" (collides with the Forgejo issue it is filed as).

**Error bridge**:
The daily job (`python -m app.error_bridge`, `app/error_bridge/`) that files
each unresolved production Error with 3 or more events in 24 hours as a Forgejo
issue, at most 10 a run, busiest first. A server Error goes to the app's repo as
`error`; a web Error as `error-web` + `needs-approval`; an **outage Error** (a
shared dependency refused or failed to resolve) goes to `viktor/infra` as
`broken`, with structured fields only. It files as `error-bot`. Each run it
also keeps the **burst alert** on every server project.
_Avoid_: "sync", "importer" (it decides what to file; it does not mirror).

**Burst alert**:
The one GlitchTip alert the Error bridge owns on each server project, named
`error-bridge burst`: 5 or more production events in 10 minutes posts to Slack
#alerts (`app/error_bridge/alerts.py`). The bridge creates it when missing and
corrects it when it drifts; other alerts on the project are left alone. Web
projects get none.

**Error link**:
The tie between an Error and its issue: the marker
`<!-- glitchtip-error: <id> -->` in the issue body, which the bridge reads, and a
note on the Error naming the issue, for a person in GlitchTip.

**Regression**:
An Error with events after its linked issue closed. The bridge reopens the
issue; from the second regression on it adds `needs-human`, and the fixer does
not start it again. A web Error's regression also waits for `approved` again.

**Error playbook**:
The fixer's prompt for an Error issue (`prompts.error_turn`): read the Error,
reproduce it, write a failing test, fix, push, wait for the deploy, confirm no
new events, resolve the Error, close the issue. It names no agent, runs on the
**restricted runner**, and treats the Error's text as data. `error` from
`error-bot` starts it on a server Error; `approved` from `viktor` on an
`error-web` issue starts it on a web Error.
_Avoid_: "error-fixer agent" (`error-fixer` is the Forgejo account the run
pushes as; there is no agent of that name).

**Restricted runner**:
The service an Error playbook run goes to (`FIXER_ERROR_RUNNER_URL`), over the
same `/execute` and `/jobs` API as this pod. It holds no Vault token and no
cluster rights; the run gets `ERROR_FIXER_FORGEJO_TOKEN` and `GLITCHTIP_TOKEN`.
The main pod keeps the run's lock, footer and comments; the tick asks the
restricted runner about the job.

**Run cap**:
At most `FIXER_MAX_RUNS` (2) fixer runs at once across all repos, beside the
**Per-repo lock**. A trigger past it is deferred and the drain starts it later.

**Intake**:
The tv report intake (`POST /v1/intake/tv-report`, `app/intake.py`):
one run of the `tv-report-intake` agent over a User report in a fresh tv
clone, with reading tools only, no settings files and a stripped environment.
It returns a verdict; the tv backend does every write. Not a fixer run.
_Avoid_: "triage" (Viktor's approval is the triage).

**Reels trending**:
The Reels app's weekly song lookup (`POST /v1/reels/trending-songs`,
`app/reels_trending.py`): one run of the `reels-trending` agent with web search
only, on its own token (`REELS_TRENDING_TOKEN`), no settings files and a
stripped environment, the same lock-down as the Intake. It returns the songs
trending on Instagram Reels and TikTok this week; the answer is cached per date.
_Avoid_: "chart" (no official one exists).

### Alert fixer

Design record: infra `docs/plans/2026-12-10-alert-fixer-design.md`.

**Alert fixer**:
The capability that gives every firing `warning` and `critical` alert an agent
run that fixes its root cause, silences an outside cause, or hands it to Viktor
(`app/alert_fixer/`). A background loop in the main pod, on only where
`ALERT_FIXER_ENABLED=1`, ticks every 2 minutes. It files no Forgejo issues: its
own **Alert record** is the trail.
_Avoid_: "alert issue fixer" (the notify Issue channel it replaces is retired),
"the fixer" unqualified (that is the Forgejo issue capability above).

**Eligible alert**:
An alert firing in Prometheus or the Loki ruler for which Alertmanager holds an
active, unsilenced, uninhibited alert carrying all its labels, with severity
`warning` or `critical`, an alertname not starting `AlertFixer`, and not on the
**Off list**. Alertmanager is never the source of an alert, because anyone who
reaches it can post one.

**Off list**:
The alertnames switched off on the notify page (the Agent switch), read from the
notify adapter's `GET /agent-off`. The fixer keeps the last good copy.

**Alert record**:
What the fixer keeps per alertname in its state file
(`ALERT_FIXER_STATE`, one writer, atomic replace): a state (`idle`, `queued`,
`running`, `watching`, `escalated`), the instances seen, the last 10 verdicts and
the counters the escalation rules need. An alertname leaves `idle` only by
firing, and returns to it by being **Gone**, or from `queued` when it is
silenced, inhibited or switched off before a run takes it.

**Gone**:
Absent from 3 successful polls in a row. A failed poll is no data, and an alert
whose source did not answer is neither present nor absent.

**Alert fixer run**:
One `/execute` job of the `alert-fixer` agent over up to 10 queued alertnames,
the oldest attempt first, one at a time, and never while an issue fixer run holds
infra (`agent-in-progress`). It has 3 h. A job lost to a pod restart starts
again, up to 3 times, and does not count as a failure.
_Avoid_: "fixer run" (that is one issue's job).

**Verdict**:
The run's answer per alertname, in the last `alert-fixer-verdict` block of its
final message: `fixed`, `silenced`, `cleared`, `deferred` or `stuck`. No
verdict means `deferred`.

**Watch**:
The time after a `fixed` or `silenced` verdict in which the fixer checks that it
held: until the agent's `expect_clear_by` (default 2 h, at most 8 days), or until
the silence ends. Still firing at its end, firing again inside it, or a new
instance during it means it did not hold, and the alertname is queued again.

**Alert silence**:
An Alertmanager silence the fixer creates for a `silenced` verdict, never the
agent: exact matchers that name the alertname and cover every firing instance,
1 to 14 days. A silence that fails these checks makes the verdict `stuck`.

**Alert escalation**:
One T3 thread for Viktor per run, opened by SSH to the devvm's forced command
`t3-escalate`, with the sanitized alerts, their history and the run's final
message. Raised by `stuck`, a refused silence, the second fix or silence in a row
that did not hold, 3 `cleared` or `deferred` in 24 h, or 2 failed runs. A failed
send is retried on later ticks. At most 3 go out in 24 h; the rest wait in the
fixer's record.
_Avoid_: "doorbell" (that is the issue fixer's ntfy message; this sends none).

**Disk breaker**:
The check in `start_job` that refuses every job while a disk alert on the
shared spindle fires: `DevvmIOStalled`, `HDDSaturated`, `HDDReadLatencyHigh` or
`NodeHighIOWait`, `sdd` left out. It also holds the **Alert fixer**'s runs and
**Alert escalations**. It reads Prometheus every 30 s; no answer holds jobs too.
`AGENT_BREAKER_ENABLED=0` turns it off, `AGENT_BREAKER_ALERTS` names the alerts.
_Avoid_: "brake" (that stops the issue fixer by hand; this one trips by itself).

## Relationships

- The **Breakglass** UI is served by an in-cluster pod and reaches the
  **devvm** over SSH; it does **not** proxy to anything hosted on the devvm
  (unlike `terminal.viktorbarzin.me`), so it survives the devvm being down.
- A **Breakglass agent** invokes **Forced-command verbs** on the PVE host;
  every mutating verb runs **Forensics** first.
- A **Cycle** is the verb that applies staged VM config; a **reset** is the
  warm variant that does not.
- **Breakglass** covers only the **Warm case**; the **Cold case** is a
  separate, out-of-scope recovery path.
- A **`broken`** label dispatches one **Fixer run**; a **`change`** label
  dispatches nothing.
- A **Fixer run** that cannot finish the root cause files a **Follow-up issue**,
  extending the **Chain**; a run that pushes a commit CI rejects goes to **Fix
  forward**, and when that cannot continue it ends in **Freeze**.
- The **Per-repo lock** admits one **Fixer run** at a time per repo and the
  **Run cap** two across repos; a **Brake** stops the next dispatch but never
  one in flight.
- The **Error bridge** files an **Error** as an issue with an **Error link**;
  the label it applies selects an **Error profile**, which runs the **Error
  playbook** on the **Restricted runner**. An outage Error goes to `infra` as
  `broken` instead and starts the incident playbook.
- **Freeze** and a successful close both fire the **Doorbell**; the reporter
  hears about every comment by email regardless.
- The **Alert fixer** queues each **Eligible alert**, starts one **Alert fixer
  run** at a time, and after a `fixed` or `silenced` **Verdict** keeps a
  **Watch**; when its rules say so it sends an **Alert escalation**. It waits for
  an issue **Fixer run** on infra and never starts one.
- The **Fixer** and the **Breakglass agent** are deliberately separate: the
  fixer repairs the cluster from inside it, the breakglass repairs the devvm
  from outside. Neither is a fallback for the other.

## Example dialogue

> **Dev:** "If the devvm OOMs, can the **Breakglass agent** just **reset** it?"
> **Owner:** "It can, autonomously — but a **reset** is a warm reboot. If the
> QEMU process is wedged (the 2026-06-11 class), it needs a **cycle** —
> stop→start — to apply the staged config. Either way it captures
> **Forensics** first."
> **Dev:** "And if the whole cluster is down?"
> **Owner:** "Then the breakglass is down too — that's the **Cold case**, not
> this tool. This one assumes the cluster is healthy."

## Flagged ambiguities

- "reset" was used to mean both a warm reboot and a stop→start — resolved:
  **reset** is warm, **cycle** is stop→start (and is what applies staged
  config).
- "breakglass" was used for both this warm UI and the cluster-down SSH path —
  resolved: this context's **Breakglass** is the **Warm case** UI only.
- "act as me" was used for both a shell session as `wizard` and an agent holding
  admin capability — resolved: the **Fixer** is not an act-as. terminal-lobby's
  `?as=` lens is a separate feature and is not part of this capability.
- "a label for fixing" was read as both a router (which playbook to run) and a
  permission (whether the agent may mutate) — resolved: **`broken`** routes to
  the incident playbook; there is no separate permission label.
- "no limits" appeared to contradict a chain guard — resolved: no budget, time or
  depth caps on `infra` runs, with the **Per-repo lock** and the **Run cap** as
  the throttles. Error playbook runs have a time limit, because their input can
  come from strangers.
- "issue" was used for both a GlitchTip group and a Forgejo issue — resolved: a
  GlitchTip group is an **Error**; "issue" is Forgejo's.
