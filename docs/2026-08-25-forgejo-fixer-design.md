# The fixer — a `broken` issue on Forgejo repairs itself

**Status:** built and live, 2026-08-25 · **Date:** 2026-08-25 · **Repo:**
`claude-agent-service` (control plane) + `infra` (labels, webhook, agent
definition) · **Owner:** Viktor (wizard) · **Flow:** grill-with-docs

> Provenance: the output of a grilling session on 2026-08-25. It records the
> decisions and the evidence each one rests on, including the alternatives that
> were considered and set aside.

## Problem

emo (Emil, OS user `emo`, tier `power-user`) works on this box daily and reaches
walls he cannot pass on his own. Today those walls end at Viktor: emo writes up
what he found, and the work waits until Viktor is available.

The shape of the wall is narrow, and the evidence is specific. Across emo's 126
Claude transcripts, every access denial is **cluster-side**:

| Denial | Namespaces |
|---|---|
| `get`/`list` `secrets`, `externalsecrets` | tuya-bridge, changedetection, wireguard, openclaw, immich |
| `create pods` (debug/exec), `pods/exec`, `pods/portforward` | tuya-bridge, freedify |
| `delete pods` (stuck pod) | immich |
| `get middlewares`, `list resourcequotas` | traefik, immich |

`Error from server (Forbidden)` appears 50 times. Two absences are informative:
no `protected branch` or `pre-receive hook declined` (git is
already unblocked — `ebarzin` is on the master push+merge whitelist), and the 8
`sudo: a password is required` hits are all on the Synology as
`uid=1027(Administrator)`, not on the devvm. Nothing in a month of his work
needed root on this box.

Where his reports land is the other half of the problem. Forgejo `viktor/infra`
holds 29 issues — 18 by `viktor`, **11 by `ebarzin`**, three of them filed on
2026-08-24. GitHub `ViktorBarzin/infra` holds 85 issues, **100% authored by
`ViktorBarzin`**. The automation — `.github/workflows/issue-automation.yml` →
Woodpecker → `claude-agent-service` → the `issue-responder` agent — fires only on
GitHub. So reports arrive in the tracker with no automation, and the automation
watches the tracker only one person uses.

His issues are also not outages. #27 *"frigate: move off the 0.17.0 beta onto
0.17.2"*, #28 *"docs: runbook for Vault failing closed on a full audit volume"*
("Emil ran into this from a non-admin workstation session"), #29
*"server_safe_poweroff: prune the Task Scheduler run output"*. They are
researched change proposals he cannot land himself.

## Goal

A `broken` issue on Forgejo `viktor/infra` gets diagnosed and repaired
autonomously — including editing code and pushing to `master` — so emo is
unblocked while Viktor is away, and Viktor reads what happened afterwards.

Deliberately not in scope: giving emo a session as `wizard`. That path was
considered and set aside, because `wizard` holds `(ALL:ALL) NOPASSWD: ALL` — a
shell as `wizard` is devvm root, the git-crypt master key, `infra/secrets/`
plaintext, `secret/viktor`, a cluster-admin kubeconfig, and a Vaultwarden with
305 personal logins. The fixer needs none of that, and `claude-agent-service`
already holds precisely the cluster capability the evidence calls for.

## What already exists

Most of this design is wiring rather than new machinery, and the pieces were
built with care by earlier work. Naming what each one already does:

| Piece | State today |
|---|---|
| `claude-agent-exec` ClusterRole | Cluster-wide CRUD on pods, `pods/exec`, **secrets**, configmaps, services, PVCs, namespaces, events + apps/batch/networking + rbac roles/rolebindings. Its own comment: *"close to cluster-admin in blast radius"*. Every denial above sits inside it. |
| `.claude/agents/issue-responder.md` | *"investigates, resolves if confident, escalates if complex"* — incident playbook (verify real → classify sev → restart/scale/fix TF → `tg plan` → `tg apply`) and feature playbook, with a written safety envelope, comment formats and a commit convention. |
| `app/afk/run_state_machine.py` | `pushed + green → CLOSE_SUCCESS`; `pushed + red + budget → FIX_FORWARD`; budget out → `FREEZE_ESCALATE`; nothing pushed + thread dead → `ESCALATE_PREPUSH`; pushed + turn over + no verdict past the ceiling → `ESCALATE_NO_VERDICT`. A pure function over a decision table. |
| `app/afk/ci_watcher.py` | Folds GHA build → Woodpecker deploy → Keel rollout into one `PENDING`/`GREEN`/`RED` verdict, clients injected behind Protocols. |
| `app/afk/dispatch_policy.py` | Trust gate → allowlist → **per-repo lock** → `blocked_by` → priority. At most one decision per repo. No IO. |
| `app/afk/tracker.py` | Read/write port onto the tracker behind an injected client. Its decisions are forge-agnostic; `labeled_by_trusted` is fail-closed from the actor of the most recent label application. |
| `app/afk/notifier.py` | Terminal-state doorbell (`done` / `needs-human` / `frozen`), pure render + injected sender. |
| Forgejo mailer | `FORGEJO__mailer__ENABLED`, smtp+starttls — issue comments already email the author. |
| `ntfy` stack | Self-hosted; the natural sender for the doorbell. |

The AFK loop landed on `master` (`e34640c`) on 2026-06-15 with 412 tests and
ships disabled — `kill_switch=True` plus an empty allowlist, and arming needs
both. Its executor, the `t3-afk` T3 instance, was scaled to 0/0 the same day
("no current plans to use the autonomous AFK pipeline") with its PVC, Service,
Ingress and ExternalSecret preserved. This design does not revive it.

## The design

One trigger, one tracker, one agent at a time.

```mermaid
flowchart TD
  E["emo's blocked session<br/>(or Viktor)"] -->|"file-issue → Forgejo API"| I["Forgejo viktor/infra<br/>issue labelled <b>broken</b>"]
  I -->|"webhook: issues + issue_label<br/>HMAC, in-cluster URL"| H["claude-agent-service<br/><b>POST /hooks/forgejo</b> (new)"]

  H --> G{"gates"}
  G -->|"actor not a collaborator"| X1["ignore"]
  G -->|"actor is infra-agent"| X2["ignore — loop guard"]
  G -->|"label <b>paused</b>"| X3["ignore — brake"]
  G -->|"AFK_KILL_SWITCH"| X4["ignore — global brake"]
  G -->|"repo lock held"| X5["queue"]
  G -->|"all clear"| D["POST /execute<br/>agent: issue-responder<br/>no budget cap, no timeout"]

  D --> R["fixer run<br/>label agent-in-progress"]
  R --> V["verify the symptom is real<br/>classify sev · diagnose"]
  V --> F["repair: kubectl · edit infra code<br/>tg plan → tg apply · push origin master"]
  F --> P["fixer tick in the service<br/>on run end, apply marker change, sweep<br/>run_state_machine.next_action"]

  P -->|"CI green + symptom gone"| C["comment evidence · close<br/>ntfy: done"]
  P -->|"CI red"| FF["FIX_FORWARD → dispatch again"]
  FF --> R
  P -->|"root cause only partly fixed"| N["file a follow-up <b>broken</b> issue"]
  N --> I
  P -->|"cannot proceed"| ESC["needs-human · assign viktor<br/>ntfy: needs-human / frozen"]
```

### Trigger and authorization

A Forgejo webhook of type `forgejo` on `viktor/infra`, subscribed to the
`issues` and `issue_label` events, posting to the cluster-internal service URL.
The repo already demonstrates this pattern: its only existing hook posts to
`http://woodpecker-server.woodpecker.svc.cluster.local/api/hook?access_token=…`
on `push`.

Authorization is the label, on a private repo where only collaborators can
apply one. Forgejo `viktor/infra` has exactly one collaborator, `ebarzin`, plus
the owner `viktor` — which is the intended set. `tracker.labeled_by_trusted`
already implements this rule fail-closed: the actor of the most recent
application of the gating label decides, and an unattributable label is never
trusted.

Two forced choices worth recording. **Forgejo Actions** is enabled on the repo
but no runner exists anywhere in the cluster, and standing one up is in-cluster
CI compute, which infra ADR-0002 rules out. **Woodpecker** cannot be the
receiver either: its hook endpoint understands push/PR/tag, not issue events, so
it would need a translator regardless. A webhook into the service that
ultimately runs the agent reaches the same dispatch with one hop fewer.

### Why Forgejo rather than GitHub

Beyond "it is where the reports already are": `origin` in the **devvm's** infra
clone is Forgejo, so a commit's issue reference resolves against the same tracker
a run was dispatched from.

> **Correction, 2026-08-28.** That was written from the devvm and was false in
> the pod, which is where runs actually happen: the init container cloned
> `github.com/ViktorBarzin/infra` — the mirror. So agent pushes landed downstream
> of canonical and `ref #N` resolved against GitHub's unrelated issue numbers.
> The fix-forward drill exposed it: a run committed `c526d61f`, pushed it, got
> exit 0 and a real `b4552ed7..c526d61f` from github.com, and reported the issue
> resolved — then the next Forgejo→GitHub sync force-overwrote GitHub's master
> and the commit ended up on no branch anywhere. The run was honest; the remote
> was wrong. The pod now clones Forgejo with the `infra-agent` credential in the
> remote URL (infra `e2aabf99`).
>
> Two things this cost worth remembering: a push that exits 0 is not evidence it
> reached the repo you meant, and git config set in an init container never
> reaches the container the agent runs in — which is why an earlier
> bot-identity `insteadOf` rule was inert.

### Execution model

One-shot `/execute` jobs, the path the responder uses today. No T3 revival, no
session state to keep alive. Continuity is expressed in the tracker instead:

- Each run either **fixes the whole root cause**, or **files a follow-up
  `broken` issue** that triggers the next run. The issue graph is the work
  queue.
- The agent's comment carries a machine-readable footer — job id, pushed sha,
  attempt count, chain parent — so a cold-started successor knows what its
  predecessor did. No new datastore; the tracker is the memory, and the trail
  stays human-readable.
- Before closing, the run **re-checks the original symptom**, not only that CI
  went green. A green deploy that did not fix the reported thing counts as
  further work, so it fix-forwards rather than closing.

Burn rate is bounded by serialization rather than by caps. `dispatch_policy`'s
per-repo lock means at most one fixer runs at a time; `infra` is the only
enrolled repo, so a second `broken` issue queues behind the first. There is no
dollar billing to bound — the agent authenticates with `CLAUDE_CODE_OAUTH_TOKEN`,
a subscription credential, so `--max-budget-usd` is a notional ceiling the CLI
computes rather than a bill. The cost of an unbounded run is rate-limit
headroom, shared with Viktor's own sessions.

### Vocabulary

Two labels a human (or a human's agent) applies, and a set the fixer maintains.
The names are load-bearing: a model has to tag correctly from the name alone, so
they describe the observed state rather than the reporter or the wish.

| Label | Meaning | Effect |
|---|---|---|
| `broken` | Something is not working right now | **Dispatches the fixer** |
| `change` | A proposal; nothing is failing | Filed only; no dispatch |
| `agent-in-progress` | A fixer run holds this issue | Poller input; visible state |
| `paused` | Human brake on this one issue | Skipped by poller and dispatch |
| `needs-human` | Escalated | Assigned to `viktor`, doorbell fired |
| `incident`, `sev1`/`sev2`/`sev3`, `postmortem-required` | Applied by the fixer during triage | Drives the post-mortem pipeline for sev1/sev2 |

This vocabulary has to reach the agents that apply it, or the trigger misfires:
both users' `file-issue` skills, the `issue-responder` definition, and
`CONTEXT.md`'s glossary.

## Built and live — 2026-08-25

Everything below shipped the same day it was designed. The chain was verified
end to end with a deliberate probe filed as `emo`
([`viktor/infra#30`](https://forgejo.viktorbarzin.me/viktor/infra/issues/30)):
the webhook dispatched, the run read the issue, ran the "verify it is actually
broken" step, concluded correctly that nothing was broken, reported its
evidence, relabelled the issue `change`, closed it, and changed nothing in the
cluster.

What went in:

| Piece | Where |
|---|---|
| `POST /hooks/forgejo` + the pure admission gates | `app/fixer/{receiver,gates,signature}.py` |
| Forgejo adapter satisfying the existing tracker port | `app/fixer/forgejo.py` |
| Run state as a hidden footer on the run's own comment | `app/fixer/runstate.py` |
| One-shot `/execute` behind the loop's T3-shaped ports | `app/fixer/execute_client.py` |
| CI verdict (infra's apply marker decisive, GHA stage optional) | `app/fixer/ci.py` |
| The tick: drive in-flight runs, then drain the queue | `app/fixer/tick.py` |
| When a tick runs: a fixer run's end, an apply marker change, a dispatch, a sweep (10 min with a run in flight, 60 min idle) | `app/fixer/loop.py` |
| Doorbell over ntfy, write-only to one topic | `app/fixer/ntfy.py` |
| Unbounded budget/timeout; `start_job` shared with `/execute` | `app/main.py` |
| Responder rewritten for Forgejo, platform stacks in scope | `infra/.claude/agents/issue-responder.md` |
| Bot identity, both secrets, env, `FIXER_LOOP_ENABLED` (the `fixer-tick` CronJob until 2026-12-28) | `infra/stacks/claude-agent-service/main.tf` |
| `file-issue` on Forgejo with each caller's own PAT | vendored + both users' skill dirs |
| The fixer section in emo's `CLAUDE.md` | `/home/emo/.claude/CLAUDE.md` |

Out-of-band identities created (not Terraform-managed, recorded here):
`infra-agent` on Forgejo (write:repository + write:issue, collaborator on
`viktor/infra`), a write-only `fixer` ntfy user scoped to the `fixer` topic, the
ten labels, and the repo webhook. emo's own Forgejo PAT was reminted with
`write:issue` added — his previous one was repository-scoped only, so the
filing path would have 403'd for him.

The 23 open GitHub issues were migrated to Forgejo with backlinks and closed on
GitHub; `ViktorBarzin/infra` now has no open issues. Everything moved as
`change` except the one `user-report`, which is `broken`.

### What live running found that the design did not

Five defects surfaced only by running the real thing, which is worth recording
because each was invisible to the tests:

1. **The fix-forward budget contradicted the no-caps decision.** The loop's
   shipped bounds (5 attempts / 3600s) are compared strictly, so every run older
   than an hour would have frozen instead of correcting. The fixer now loads an
   unbounded default and leaves the pure state machine's contract alone.
2. **The agent is resolved by name, not by path.** `--agent
   .claude/agents/issue-responder` fails with "not found" while listing
   `issue-responder` as available. The path form came from the retired Woodpecker
   pipeline.
3. **Inferring the pushed commit from prose does not work, and was removed.**
   Job ids are 12 hex characters and every run prints its own; excluding those
   was still not enough — a live run that correctly changed *nothing* was
   recorded as having pushed because its report named the running image tag
   (`b0ef3eca`). Each false positive left the state machine waiting on CI for a
   commit that did not exist. A run now **declares** its commit on its own line
   (`Pushed-Commit: <sha>`) and nothing else is read as one. An undeclared push
   reads as not-pushed and escalates to a human — a missing marker costs one
   notification, a phantom commit costs a stuck run.
4. **The doorbell needed authentication.** ntfy here is
   `NTFY_AUTH_DEFAULT_ACCESS=deny-all`, so the first real escalation relabelled
   the issue correctly and then failed to tell anyone (403).
5. **The progress checklist described the wrong work.** Inherited from the AFK
   loop, it claimed "Failing test written (TDD red)" on an incident fix, on an
   issue a person reads. The fixer now passes phases that describe a repair.

Two smaller ones: the tick CronJob needed `working_dir = /srv`, where the image
bakes the app; and a run that closes its own issue must drop the
`agent-in-progress` label, which a closed issue no longer needs but a reader
still sees.

### Still open

- **The GitHub Actions build stage is unobserved** unless `FIXER_GITHUB_TOKEN`
  is set. The apply is the decisive stage for infra, so verdicts rest on it;
  the log says so on every tick rather than leaving it implicit. Since infra
  ADR-0064 the apply is read from ConfigMap `woodpecker/infra-last-applied`, not
  from a push pipeline: a commit is applied when that marker's commit contains
  it and none of its stacks is pending, and the fixer starts one Run now for a
  commit it sees unapplied.
- **A webhook delivery during a pod roll is lost.** Observed during this build:
  Forgejo delivered while Keel was rolling the deployment, so the issue sat
  until the next tick drained it. That is the drain working as designed, at up
  to two minutes of latency.
- **Chain depth and rate caps are gone**, replaced by the per-repo lock. Nothing
  yet exercises a long fix-forward chain, so the convergence behaviour is
  reasoned about rather than observed.

## Decisions

| # | Decision | Choice | Rationale |
|---|---|---|---|
| 1 | What blocks emo | Admin capability only | The transcript evidence is 100% cluster-side |
| 2 | Mechanism | A fixer agent, not a session as Viktor | The needed capability already exists in-cluster; a `wizard` shell would grant far more |
| 3 | Capability envelope | Full `claude-agent-exec` | No new policy layer to build; the agent's own instructions are the policy |
| 4 | Tracker | **Forgejo only** — GitHub automation retired | Reports already land there; `origin` and `fixes #N` agree there |
| 5 | Trigger | The `broken` label | Only broken things wake the fixer |
| 6 | Label model | Router: `broken` → incident path, `change` → filed only | Viktor's own notes stay notes |
| 7 | Vocabulary | `broken` / `change` + the fixer's own set | Tagged correctly from the name alone |
| 8 | Agent identity | Dedicated Forgejo bot `infra-agent` | Clean attribution; makes the loop guard a one-line author check |
| 9 | Platform stacks | The `never modify vault/dbaas/traefik/authentik/kyverno` rule is **dropped** | A platform outage is when Viktor's absence hurts most |
| 10 | Repo scope | `infra` only | The repo with the warm clone and the CI/CD chain; app-code bugs escalate |
| 11 | After push | Watch until green, **fix forward** | `run_state_machine` already implements exactly this |
| 12 | Executor | One-shot `/execute` jobs | No T3 rig to revive or maintain |
| 13 | Continuation | Whole root cause, or a follow-up issue that self-triggers | Tracker as queue; no session state |
| 14 | Throttle | **No caps**; serialized by the per-repo lock | One fixer at a time pins burn rate without truncating any single fix |
| 15 | Reach | Cluster + infra repo; out-of-cluster escalates | Keeps autonomous mutation inside the declarative, revertible surface |
| 16 | Brake | `paused` label (instant) + `AFK_KILL_SWITCH` (global) | Two speeds; neither cancels a job already in flight |
| 17 | Who files | emo's Claude files `broken` autonomously | The blocked session holds the context and no human relay is available |
| 18 | GitHub backlog | Migrate the 23 open issues to Forgejo | One backlog in one place; #71 becomes a `broken` issue the fixer can take |

## Safety posture

What bounds this:

- **Serialization.** One fixer at a time, `infra` only. A runaway consumes one
  job's worth of headroom at a time, not a fleet's.
- **The agent's own instructions.** `issue-responder.md`'s envelope stays as
  written except for the platform-stack rule: never delete PVCs/PVs or user
  data, never modify Vault secrets directly, never force-push or reset, always
  `tg plan` before `tg apply`, escalate when a plan shows destroys, all changes
  through Terraform. These are prompt-level, not enforced — they are guidance the
  agent follows, not a boundary it cannot cross.
- **Recoverability.** Git remotes and backups, the same posture the rest of this
  box relies on for emo (2026-07-07: safety rests on backups and ACLs at the
  OS/infra layer, not on Claude primitives).
- **Terraform state locking** prevents a concurrent `tg apply` between the fixer
  and a human. A `presence` claim was considered and dropped: the agent image
  carries no `pymysql` or `homelab` CLI, and state locking already covers the
  collision that matters.
- **Attribution.** Every action lands as an `infra-agent` comment, label, or
  commit, with the reporter and the chain parent recorded in the issue.

### Risks accepted

- **Reporting path.** Dropping the platform-stack
  exclusion means a bad Vault, traefik, or authentik change can remove the
  agent's ability to tell anyone what it did. Mitigated by ordering — on those
  five stacks it captures findings and comments them **before** mutating, the
  same rule breakglass's `forensics` step encodes — but not eliminated.
- **The brake.** Both stops prevent the next
  dispatch; neither cancels one mid-flight. `kubectl scale` remains the only hard
  stop and takes the other consumers of `claude-agent-service` with it.
- **Coverage.** Roughly five of his eleven issues are
  `broken`; the rest are `change`, and app-code bugs (#23, the tuya-bridge
  gunicorn hang) are out of repo scope. This makes the urgent half self-service,
  not all of it. The trigger can widen later without redesign.
- **Chained triggers.** emo's Claude files `broken` autonomously, and a
  fixer can file a follow-up `broken`. The per-repo lock and the `paused` label
  are what stand between that and a chain nobody asked for.

## What gets built, reused, retired

**Reused unchanged:** `run_state_machine`, `ci_watcher`, `dispatch_policy` (per-repo
lock, trust gate), `notifier`, `tracker`'s forge-agnostic decisions,
`claude-agent-exec` RBAC, Forgejo's mailer, the `ntfy` stack.

**Retired:** `.github/workflows/issue-automation.yml`,
`.woodpecker/issue-automation.yml` (its only trigger was that workflow), and the
responder's dependency on `secret/viktor`.

**Built:**

1. `POST /hooks/forgejo` — signature validation, the five gates, dispatch.
2. `ForgejoClient` implementing `tracker.py`'s existing client port. The image
   carries no `gh` and no HTTP library beyond the stdlib (requirements are
   `fastapi` + `uvicorn`), so this is plain HTTP over `urllib` or a new `httpx`
   dependency.
3. `issue-responder.md` rewritten against the Forgejo API, using the
   `infra-agent` PAT and dropping the platform-stack exclusion.
4. Unbounded budget/timeout: `--max-budget-usd` is currently always appended and
   `timeout_seconds` defaults to 2700 via `asyncio.wait_for`. Both become
   optional (omit the flag; `timeout=None`).
5. The poller CronJob (`app/afk/poller.py`, never deployed) driving
   `next_action` over issues labelled `agent-in-progress`.
6. `file-issue` rewritten for Forgejo in **both** users' skill directories —
   emo's copy currently reads `secret/viktor` and is a no-op in his account —
   using each user's own Forgejo PAT from `~/.git-credentials` and setting the
   new labels.
7. The `infra-agent` Forgejo account and its PAT in Vault. Forgejo users are not
   Terraform-managed (the stack has no Forgejo provider), so this is an
   out-of-band identity, recorded here.
8. The label set created on `viktor/infra`, which has no labels at all today.
9. A one-off migration of the 23 open GitHub issues, with backlinks, closing the
   GitHub originals.
10. Config retarget: `ready_label` → `broken`, allowlist → `[infra]`,
    `AFK_KILL_SWITCH=false`, an ntfy sender wired into the notifier.

Items 1, 2 and 4 carry testable behaviour and are built test-first, matching the
existing `app/afk` suite's style (pure decisions, injected ports, fakes).

## What later drills found

The four cluster drills passed 4/4 twice (`scale-zero`, `bad-image`,
`bad-selector`, `crashloop`), and the second suite — after the fixes below —
needed 38% fewer turns, 46% less wall-clock and 86% fewer tool errors for the
same outcome. A run also filed its own follow-up issue, correctly labelled
`change`, reporting a real latent bug it noticed while working
(`ingress_factory` dereferencing a null `var.sablier`).

Seven further defects came out of running it rather than testing it:

1. **A run ended its turn on a plan.** It diagnosed a scaled-to-zero deployment
   perfectly — ruling out HPA, ResourceQuota, Kyverno and Sablier — then wrote
   "I will reconcile with `kubectl scale`" and stopped. A run is one turn, so
   that was the end, and the service stayed down.
2. **Escalation was not terminal.** `needs-human` drops the in-progress lock but
   leaves the trigger label, so the next tick re-dispatched the issue the loop
   had just given up on. With no rate caps that is a runaway; the dispatch gate
   now refuses an escalated issue, checked first.
3. **A transient fetch failure escalated a live run.** `fetch` returned `None`
   for every error, and `None` meant "the runner forgot this job". A 404 is an
   assertion; a timeout is not. They are separate now, and the watch tick logs
   the turn state it saw so the next surprise explains itself.
4. **The agent claimed credit for a human's action**, inferring cause from a
   `Scaled up` event that records no actor.
5. **The agent definition's paths were the devvm's, not the pod's** — every
   Environment entry pointed at a directory that does not exist in the
   container, so every run rediscovered the layout.
6. **The remote was the mirror** (above), which is the one that lost work.
7. **The drill affordance for fix-forward had never fired.** The tick pod
   mounted no volumes, so the once-per-commit marker the affordance keeps at
   `/persistent/fixer-runs/.forced-red` was being written to the container root;
   the container runs as uid 1000 and `/` is not writable, so the write raised
   `PermissionError`. It was caught by an `except OSError: return False` that
   also means "not armed", so for three days of ticks the affordance looked
   active and did nothing, and the branch it exists to exercise stayed untested
   while appearing covered. The volume is mounted on the tick now (infra
   `7ceeef01`), and the handler logs the unwritable path instead of reporting it
   as disarmed. Its unit tests pointed `FORCE_RED_STATE` at a writable
   `tmp_path`, so they exercised the logic but never the real path, and passed
   throughout. There is now a test for the unwritable case.

Run logs made 5 and 6 findable at all: every run streams its events to
`/persistent/fixer-runs/<date>/<issue>-<jobid>.jsonl`, flushed per line, with a
summary carrying turns, a tool histogram and tool failures by name.

### Fix-forward, end to end

With the affordance working, `repo-defect` exercised the branch on infra#69 and
the loop converged on the first corrective cycle:

```
12:32:16  job=2a6c024df289  turn=unknown    commit=None      attempts=0 -> wait
12:34:02  job=2a6c024df289  turn=completed  commit=1d185d61   attempts=0 -> fix_forward
12:36:03  job=2146aa9f5ef9  turn=running    commit=1d185d61   attempts=1 -> close_success
```

The forced red drove a corrective turn, which the run recorded on the issue as a
new job id with `fix_forward_attempts: 1`; the second verdict for the same commit
was the real one and the run closed. Total 325s against 162s for the same drill
without a corrective cycle. That makes all five actions of the state machine —
`WAIT`, `FIX_FORWARD`, `CLOSE_SUCCESS`, `ESCALATE_PREPUSH`, `FREEZE_ESCALATE` —
exercised against the live loop rather than only in unit tests.

## Two reliability gaps, and how they were closed

Both came out of the fix-forward work rather than from a drill failing, and both
were fixed on 2026-08-28.

### A lost job was read as a failed turn

A job the runner cannot find returned a 404, and a 404 read as `errored`, so the
run escalated to `needs-human`. The usual cause is not a failure: `/execute`
keeps jobs in an in-process dict, so replacing the service mid-run takes them
with it. It happened twice during drills — both times because a push of mine
rebuilt the image while a run was working — and both times a person would have
been handed an issue whose only problem was a pod roll.

A 404 now reads as a new `VANISHED` thread state rather than `ERROR`, and a
vanished job with nothing pushed re-dispatches the run from the issue. The three
readings stay distinct, which is the point:

| What the runner said | Reading | Action |
|---|---|---|
| a terminal failure status | `ERROR` — the turn failed | escalate |
| 404, no such job | `VANISHED` — the record is gone | restart once |
| could not be reached | `UNKNOWN` — we do not know | wait |

The restart budget is separate from fix-forward's and small (1, via
`FIXER_MAX_REDISPATCH_ATTEMPTS`): one restart clears a rolling deployment, and a
job that disappears twice is not a deployment. Restarts are counted in the issue
footer beside the fix-forward attempts, so the bound survives the process.
Footers written before the field existed read as zero, so a run in flight across
the upgrade keeps its state.

### A CI verdict was acted on while the turn was still running

`next_action` consulted the CI verdict for a pushed commit without looking at
whether the agent had stopped. Two things followed, and the second is the worse
one:

- `CLOSE_SUCCESS` closed the issue under a live turn — what infra#69 did at
  `turn=running`. Nothing was lost, but the turn still held a clone and push
  credentials, and a push it made afterwards would have landed on a closed issue
  that nothing was watching: the tick only follows issues carrying the
  in-progress label, and closing removes it.
- `FIX_FORWARD` would dispatch a corrective turn alongside the turn already
  running, putting two agents on the same issue and the same branch.

A pushed run whose thread is `RUNNING` now waits, and the verdict is acted on one
tick after the turn stops — which in the normal case costs nothing, because CI
usually outlasts the turn.

Cancelling the live turn was the other candidate and is not available today:
there is no cancel endpoint, and `/execute` discards both the asyncio task and
the subprocess handle, so nothing retains a way to stop a run. Waiting needs none
of that and leaves the agent's work intact.

A review pass over this change found that the first version of it had no bound
on the path that matters. "Wait for the turn to stop" leans on the turn having a
clock, and the fixer dispatches with `max_budget_usd=None` and
`timeout_seconds=None` on purpose (decision 14: a run is bounded by the per-repo
lock rather than by caps that would truncate a hard diagnosis mid-way). So on the
fixer's own path there was nothing to end the wait, and a turn that wedged after
pushing would have deferred the close indefinitely while holding the in-progress
lock, with every other ready issue queued behind it.

`close_defer_max_seconds` (7200, `FIXER_CLOSE_DEFER_SECONDS`) bounds how long the
watcher waits before acting on a verdict it already has. It caps nothing the agent
does and kills nothing, so the no-caps decision is untouched. Past the ceiling a
green verdict closes and a red one escalates rather than fixing forward, because a
second agent must not join a turn that is still live. Zero or less is refused
rather than obeyed — that would release every verdict on the first tick, which is
the behaviour the ceiling exists to prevent — and the ceiling does not apply
before a push, so a long first turn keeps working.

A close that does race a live turn now says so on the issue and names the job.
The close writes no footer of its own, so the last one still names that job with
nothing marking it abandoned; the note is what connects a later stray commit back
to the run it came from.

The same review measured the near-miss on infra#69 from the run logs: the
orphaned turn outlived the close by **8 seconds** and pushed nothing. That was
luck, not a bound — a tick firing early in a long corrective turn would leave a
proportionally larger window.

### Two more paths that acted on a live run

A cross-check of the deferral found two others in the same family — something
decides a run is over while its job is still going.

**The dispatch lock was inferred from the ready set.** It read the in-progress
label off the issues returned by `list_ready`, which holds only while an in-flight
issue keeps its trigger label. Nothing in the loop removes it, but a person can,
and reasonably might, on an issue an agent is already working. The issue then
leaves the ready set, the repo stops counting as in flight, and the next drain
starts a second run in the same repo — two agents, one branch. The webhook path
never had this; its lock queries the in-progress label directly, and drain asks
the same way now.

That fix was nearly inert. `ChecklistCollapsingTracker` is what the fixer hands
the poller, and it forwards methods by hand; the lock reads the new capability
through `getattr` with a silent fallback, so a missing passthrough would not have
raised — it would have quietly restored the bug. There is a passthrough now, and
a test that names the whole forwarded surface so the next port method fails loudly
instead of degrading. The wrapper had no tests before.

**A failed footer write left a running job unfollowable.** Dispatch stamps the
in-progress label before the footer comment is written, deliberately, so that a
failed dispatch leaves the issue purely ready rather than wedged behind a phantom
lock. That leaves a window where the label exists and the footer does not, and a
tick in that window takes the no-footer branch: it releases the lock and hands the
issue to a human while the job runs on. If the pod dies in the window the job dies
with it, so escalating is then right; the case that matters is the comment POST
failing while the job survives. The write is retried, a final failure is logged
with the job id, and the escalation comment says a job may still be live rather
than implying nothing happened.

Reordering to comment-before-label was considered and rejected: a failed comment
would then leave the issue ready with no lock, and the next tick would dispatch a
second run.

### Two things found while reading that path

- **Corrective turns were never told they were corrective.**
  `FixerDispatcher.dispatch` discarded the prompt it was handed and always built
  the first-turn prompt, so `prompts.fix_forward_turn` — which takes the run
  record and its predecessor's notes — was never called. The corrective turn on
  infra#69 worked out what had happened by reading the issue thread, where the
  tick had posted "CI came back red". It got there by diligence, not by being
  told. Dispatch now takes an explicit kind, and an unrecognised kind raises
  rather than falling back to a first-turn prompt. There were no tests for the
  dispatcher at all, which is the more useful fact: a discarded argument is
  invisible until something asserts on it.
- **CI ran none of the tests.** The `lint-and-test` job already gated the build
  and ran `echo "no test steps configured"`, so the suite covering this loop ran
  only on whichever machine last edited the code, while Keel rolls whatever image
  lands. It runs pytest now — 657 tests, and the first run passed end to end.
- **A cancelled run left the agent running.** `asyncio.wait_for` cancels the
  coroutine at its next await point, and the child process never hears about it.
  A timed-out job flipped its record to `timeout` while `claude` kept working and
  kept spending, and `cleanup_workspace` then deleted the workspace underneath
  it. The subprocess is killed in a `finally` now, the shape the streaming
  endpoint already used. This one never reached the fixer, which passes no
  timeout; it affected every other caller, which keeps the 2700s default.

### A pushed run waited on a verdict that could not arrive

infra#95 held the per-repo lock from 2026-09-13 to 09-23, with infra#97 and #99
queued behind it. The run pushed `f69e3dcc` at 11:14 on 09-13 and declared it;
the service pod was replaced at 11:15:50, so the job vanished; Woodpecker
pipeline #2873 on that commit went green at 11:16:32. The tick was suspended at
the time (the overnight freeze of 09-13) and resumed on 09-18. From then on every
tick logged `turn=vanished commit=f69e3dcc... -> wait`.

The restart on a lost job did not apply, and should not have: it covers a job
lost before anything was pushed, and this run's work had landed. Two things kept
the run waiting instead of closing:

- **The CI adapter read only the newest 50 pipelines.** Woodpecker caps a page
  at 50, and by 09-18 pipeline #2873 was on page 4. The adapter returned the same
  "no pipeline yet" it returns for a commit pushed a moment ago, so the watcher
  kept waiting. It now searches back up to 20 pages (1000 pipelines), stops at
  the end of the history, and logs when it gives up so the two cases can be told
  apart.
- **Nothing ended a pushed run whose verdict never came.** Every exit from the
  pushed branch needs a green or red verdict. A pipeline that never ran, one
  stuck `blocked`, or one the adapter cannot find leaves the run waiting with the
  lock held. `ESCALATE_NO_VERDICT` now hands the run to a human once the turn is
  over and CI has not reported within `ci_verdict_max_seconds` (7200) of the
  commit being declared. Over the 200 infra pipelines between 09-13 and 09-23 the
  longest ran 31 minutes and the longest queue wait was 138 seconds. The clock
  starts at the `Pushed-Commit:` comment, not the run's start, so a long
  diagnosis is not charged against its pipeline. A `RUNNING` turn keeps its
  deferral, and an unreachable runner is not treated as a finished turn.

Two more defects came out of watching the unstuck queue run:

- **The tick was an endpoint of the Service it calls.** Its pod template reused
  the Service's selector labels and has no readiness probe, so each running
  tick pod was a Ready endpoint. About half its own requests went to itself and
  were refused: 309 of 713 watch ticks over 2026-09-22/23 read `turn=unknown`,
  and some drains waited a tick. Requests from inside the service pod never
  showed it, because they ran between ticks. The tick pods now carry
  `app=fixer-tick` (infra `5a3dde6f`), and a tick caught running at 22:34:02
  was absent from the Service's endpoints.
- **A long CLI output line killed the run.** asyncio caps a subprocess line at
  64 KiB by default, and the CLI's stream-json reports every Edit with the whole
  original file. The infra#97 run edited `prometheus_chart_values.tpl`
  (478 KB), the read raised "Separator is not found, and chunk exceed the
  limit", and the job ended as `error` with the agent killed mid-edit. Every
  reader of CLI output now accepts lines up to 64 MiB (`3050af5`).

## Errors from GlitchTip, 2026-12-03

The fixer now works GlitchTip Errors on the app repos too. The plan is infra
`docs/plans/2026-12-03-error-bridge-and-user-reports.md`, approved by Viktor
after two blind reviews. This section records how the code carries it.

```mermaid
flowchart LR
  GT[GlitchTip Errors] -->|daily| B[Error bridge, error-bot]
  B -->|"error / error-web + needs-approval"| R[App repo issue]
  B -->|"broken, structured fields only"| I[viktor/infra issue]
  R -->|webhook or drain| F[Fixer, main pod]
  I -->|webhook or drain| F
  F -->|"/execute, FIXER_ERROR_RUNNER_URL"| X[Restricted runner: error playbook]
  F -->|in-process| M[issue-responder, main pod]
  X -->|push as error-fixer| R
```

**Profiles by repo and label.** A repo has an ordered list of profiles
(`profiles.profiles_for`) and an issue's labels select one (`profiles.match`).
`infra` has only its own; `tv` has the two Error profiles ahead of its User
report profile; every other repo has only the Error profiles. An app repo has
no `broken` profile on purpose: `error-fixer` is a write collaborator there, and
its label must not start `issue-responder` with the main pod's rights.

**Trust by login.** The drain used `Tracker`, which speaks author associations,
and `RepoTrackers._for` refused any fixed trusted set but `{owner}` with a
`ValueError`. The tick built a tracker for every enrolled repo, so one such
profile stopped the drain for all of them. `RepoTrackers` now reads the login
that last applied the trigger label for a fixed set, and the association for
`infra`'s collaborator trust, as before. A repo whose issues cannot be listed is
skipped for the tick.

**The restricted runner.** An Error playbook run goes to the service at
`FIXER_ERROR_RUNNER_URL` with `FIXER_ERROR_RUNNER_TOKEN`, through the same
`/execute` and `/jobs` API, with no agent (`profiles.NO_AGENT`; `app/main.py`
omits `--agent` for an empty name) and `FIXER_ERROR_TIMEOUT_SECONDS` (7200).
The main pod stamps the lock, writes the footer and posts the comments as
before; the tick asks the restricted runner for the job's state, because this
pod's runner would call an unknown job vanished and start it again. With the
runner unconfigured, an Error issue is refused (`runner-not-configured`), never
run in the main pod.

**Limits.** The **Run cap** (`FIXER_MAX_RUNS`, 2) counts enrolled repos holding
`agent-in-progress`, in the receiver and in the drain
(`dispatch_policy.select_dispatchable(max_total=...)`). With `infra` and `tv`
enrolled the per-repo lock already allowed at most two, so the cap changes
nothing for them. App repos have no CI follow-through (`ci_mode` none: `ci.py`
reads Woodpecker repo 1 only), so the service never dispatches a fix-forward
turn for them; the playbook allows two corrective pushes and the time limit
backs that.

**A Forgejo trap found on the way.** Forgejo drops a filter label the repo does
not have and returns every issue (measured on `viktor/infra` with a made-up
label, 2026-12-03). An app repo without `agent-in-progress` would have read as
locked by all of its open issues, and the watch would have handed each one
over. `ForgejoClient.list_issues` now keeps only issues that carry the label,
and the bridge creates the fixer's labels in each repo it files into.

**What stays the same for infra and tv.** Their gates, prompts, agents, trust
and CI handling are unchanged, and their tests pass unchanged except two that
named the old values on purpose: `tv` now ignores `error-bot` and `error-fixer`
(before, they were refused one gate later as untrusted), and an unknown repo
no longer gets `infra`'s profile.

## Open questions

Things this design asserts less firmly than the rest, to confirm during the
build rather than assume:

- **The exact webhook contract.** Forgejo is 11.0.14 (gitea-1.22.0 API) and hook
  events are a free-form string array in the API schema. `issues` and
  `issue_label` are the expected names and the signature header is expected to be
  `X-Forgejo-Signature` (with `X-Gitea-Signature` as a compatibility alias), but
  both should be confirmed against a live delivery before the gates are written
  against them.
- **Which payload `action` values carry a label change** — `label_updated`
  versus a separate `issue_label` delivery — decides whether one handler or two
  is right.
- **Whether the poller needs its own liveness signal.** With one-shot jobs there
  is no T3 thread status, so `RunState.thread_status` maps onto `/jobs/{job_id}`.
  A job that dies with the pod leaves an `agent-in-progress` label with nothing
  behind it; the poller needs a way to notice that and re-dispatch or escalate.
- **Post-mortem pipeline on Forgejo.** It is kept for sev1/sev2, and its agents
  write to `docs/post-mortems/`. Whether anything in that pipeline is
  GitHub-coupled has not been checked.
