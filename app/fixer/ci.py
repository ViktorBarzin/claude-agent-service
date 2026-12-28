"""CI verdict sources for the fixer.

``app.afk.ci_watcher`` folds three stages — build, deploy, rollout — into one
``PENDING``/``GREEN``/``RED`` verdict, with each stage behind an injected
Protocol. This module supplies the concrete clients for the fixer's one enrolled
repo, ``infra``.

For an infra change, **the apply is the decisive stage**. Infra applies in an
hourly Scheduled run, or a Run now on request (infra ADR-0064), and each good
apply records itself in ConfigMap ``woodpecker/infra-last-applied``: ``sha``,
the master commit it applied, and ``pending``, the stacks that failed and wait
for the next run. So the deploy client reads that marker: a commit is applied
when the marker's commit contains it and none of its stacks is pending. The
watcher's rollout stage stays unset, which makes a green deploy terminal.

The build stage is the honest gap. Infra's build/test/lint runs on GitHub Actions
against the mirror (infra ADR-0002), which needs a GitHub credential the fixer
otherwise has no use for. Rather than pretend, the stage is explicit about which
mode it is in:

  * with ``FIXER_GITHUB_TOKEN`` set, it queries the real check runs;
  * without it, :class:`UnobservedStage` reports ``SUCCESS`` and logs, once, that
    the stage is unobserved — so a reader of the logs knows the verdict rests on
    the apply alone rather than discovering it from behaviour.

That default is a deliberate trade: an infra change's real gate is the apply, and
treating an unobservable stage as failing would freeze every run instead.
"""
import json
import logging
import os
import ssl
import urllib.error
import urllib.request

from app.afk.ci_watcher import CIWatcher, StageResult

log = logging.getLogger(__name__)

ENV_WOODPECKER_URL = "FIXER_WOODPECKER_URL"
ENV_WOODPECKER_TOKEN = "FIXER_WOODPECKER_TOKEN"
ENV_WOODPECKER_REPO_ID = "FIXER_WOODPECKER_REPO_ID"
ENV_FORGEJO_API = "FIXER_FORGEJO_API"
ENV_FORGEJO_TOKEN = "FIXER_FORGEJO_TOKEN"
ENV_GITHUB_TOKEN = "FIXER_GITHUB_TOKEN"
ENV_GITHUB_REPO = "FIXER_GITHUB_REPO"
#: DRILL AFFORDANCE, off by default. With this set, the FIRST verdict asked for
#: any given commit comes back RED, and every later verdict for that same commit
#: is the real one. It exists because the fix-forward path is otherwise
#: unreachable in a drill: this repo's CI is apply-only, so a docs commit can
#: never turn it red, and the alternative — breaking a shared Terraform module to
#: force a failing plan — risks every stack's apply.
#:
#: What it does NOT simulate is Woodpecker's own red detection; that is covered by
#: unit tests over every status string the API returns.
ENV_FORCE_RED_ONCE = "FIXER_CI_FORCE_RED_ONCE"
FORCE_RED_STATE = "/persistent/fixer-runs/.forced-red"

DEFAULT_WOODPECKER_URL = "http://woodpecker-server.woodpecker.svc.cluster.local"
DEFAULT_WOODPECKER_REPO_ID = "1"
DEFAULT_GITHUB_REPO = "ViktorBarzin/infra"

DEFAULT_FORGEJO_API = "https://forgejo.viktorbarzin.me/api/v1"
INFRA_REPO = "viktor/infra"

#: The last good apply, written by infra's scripts/ci-apply-marker.
MARKER_NAMESPACE = "woodpecker"
MARKER_NAME = "infra-last-applied"
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"


def k8s_api() -> str:
    """The API server's address, from the env the kubelet sets, as client-go
    reads it.

    Not ``kubernetes.default.svc``: that name has two dots, and with the
    ``ndots:2`` Kyverno puts on every pod, Alpine's musl resolver tries it only
    as an absolute name, which does not resolve. Until 2026-12-28 every read of
    the apply marker failed that way, so no infra fix got a CI verdict.
    """
    host = os.environ.get("KUBERNETES_SERVICE_HOST", "")
    if not host:
        return "https://kubernetes.default.svc.cluster.local"
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"

#: Commits the fixer has started a Run now for. On the persistent volume for the
#: same reason as FORCE_RED_STATE: each tick is a fresh pod.
RUN_NOW_STATE = "/persistent/fixer-runs/.run-now"
#: The manual-pipeline variables that make default.yml a Run now.
RUN_NOW_VARIABLES = {"PIPELINE": "ci-run"}

_GITHUB_CONCLUSION = {
    "success": StageResult.SUCCESS,
    "neutral": StageResult.SUCCESS,
    "skipped": StageResult.SUCCESS,
    "failure": StageResult.FAILURE,
    "timed_out": StageResult.FAILURE,
    "cancelled": StageResult.FAILURE,
    "action_required": StageResult.FAILURE,
}


def _get_json(url: str, headers: dict[str, str]) -> object | None:
    req = urllib.request.Request(url, method="GET")
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError) as exc:
        log.warning("ci: %s -> %s", url, exc)
        return None


def _post_json(url: str, headers: dict[str, str], body: dict) -> object | None:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError) as exc:
        log.warning("ci: POST %s -> %s", url, exc)
        return None


def read_apply_marker() -> dict[str, str] | None:
    """The marker's data, read with the pod's service account, or None."""
    try:
        with open(os.path.join(SA_DIR, "token")) as fh:
            token = fh.read().strip()
        context = ssl.create_default_context(cafile=os.path.join(SA_DIR, "ca.crt"))
        req = urllib.request.Request(
            f"{k8s_api()}/api/v1/namespaces/{MARKER_NAMESPACE}/configmaps/{MARKER_NAME}")
        req.add_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(req, timeout=20, context=context) as resp:
            data = json.loads(resp.read()).get("data")
    except (OSError, ValueError, urllib.error.URLError) as exc:
        log.warning("ci: reading ConfigMap %s/%s -> %s", MARKER_NAMESPACE, MARKER_NAME, exc)
        return None
    return data if isinstance(data, dict) else None


class UnobservedStage:
    """A stage this deployment cannot see, reported as SUCCESS with a log line.

    Used for the GitHub Actions build stage when no GitHub credential is
    configured. It logs the first time it is consulted per process, so the
    reason a verdict rests on fewer stages is visible without reading the code.
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._announced = False

    def _announce(self) -> None:
        if not self._announced:
            log.info("ci: the %s stage is unobserved in this deployment; "
                     "verdicts rest on the remaining stages", self._name)
            self._announced = True

    def run_conclusion(self, repo: str, commit: str) -> StageResult:
        self._announce()
        return StageResult.SUCCESS


class GitHubChecks:
    """The GitHub Actions build stage, over the mirror's check runs."""

    def __init__(self, token: str, repo_slug: str = DEFAULT_GITHUB_REPO) -> None:
        self._token = token
        self._slug = repo_slug

    def run_conclusion(self, repo: str, commit: str) -> StageResult:
        data = _get_json(
            f"https://api.github.com/repos/{self._slug}/commits/{commit}/check-runs",
            {"Authorization": f"token {self._token}",
             "Accept": "application/vnd.github+json"},
        )
        runs = (data or {}).get("check_runs") if isinstance(data, dict) else None
        if not runs:
            return StageResult.NONE
        worst = StageResult.SUCCESS
        for run in runs:
            if run.get("status") != "completed":
                return StageResult.PENDING
            result = _GITHUB_CONCLUSION.get(str(run.get("conclusion")), StageResult.PENDING)
            if result is StageResult.FAILURE:
                return StageResult.FAILURE
            if result is StageResult.PENDING:
                worst = StageResult.PENDING
        return worst


def _force_red_once(commit: str) -> bool:
    """True the first time a verdict is asked for ``commit``, while armed.

    The seen-set is a file on the persistent volume rather than process state,
    because each tick runs in a fresh pod — in memory it would fire every tick
    and the run would never leave fix-forward.
    """
    if not (os.environ.get(ENV_FORCE_RED_ONCE) or "").strip():
        return False
    try:
        os.makedirs(os.path.dirname(FORCE_RED_STATE), exist_ok=True)
        seen: set[str] = set()
        if os.path.exists(FORCE_RED_STATE):
            with open(FORCE_RED_STATE) as fh:
                seen = {line.strip() for line in fh if line.strip()}
        if commit in seen:
            return False
        with open(FORCE_RED_STATE, "a") as fh:
            fh.write(commit + "\n")
        log.warning("ci: FORCING RED once for %s (drill affordance %s is set)",
                    commit, ENV_FORCE_RED_ONCE)
        return True
    except OSError as exc:
        # Armed but unable to keep its state. Say so: read as "not armed" this
        # cost three days of ticks in which the affordance looked active and
        # never fired, because the tick pod did not mount the volume this path
        # lives on and the write raised PermissionError.
        log.warning("ci: %s is set but the once-marker at %s is unwritable "
                    "(%s) — NOT forcing red", ENV_FORCE_RED_ONCE,
                    FORCE_RED_STATE, exc)
        return False


def _stacks(files: list[str]) -> set[str]:
    return {f.split("/")[1] for f in files if f.startswith("stacks/") and f.count("/") >= 2}


def _start_run_now_once(commit: str, start) -> None:
    """Start one Run now for ``commit``, the first time it is seen unapplied.

    The commit is recorded before the request, so a refused request is not
    repeated every tick; the hourly Scheduled run applies the commit anyway.
    """
    try:
        os.makedirs(os.path.dirname(RUN_NOW_STATE), exist_ok=True)
        seen: set[str] = set()
        if os.path.exists(RUN_NOW_STATE):
            with open(RUN_NOW_STATE) as fh:
                seen = {line.strip() for line in fh if line.strip()}
        if commit in seen:
            return
        with open(RUN_NOW_STATE, "a") as fh:
            fh.write(commit + "\n")
    except OSError as exc:
        log.warning("ci: cannot record Run now state at %s (%s); leaving %s to "
                    "the hourly Scheduled run", RUN_NOW_STATE, exc, commit)
        return
    number = start()
    if number is None:
        log.warning("ci: could not start a Run now for %s; the hourly Scheduled "
                    "run applies it", commit)
    else:
        log.info("ci: started infra Run now #%s for %s", number, commit)


class InfraApplyMarker:
    """The deploy stage: whether infra's last good apply contains the commit.

    ``RED`` only when the apply that contains the commit left one of the
    commit's stacks pending; a commit not yet contained is ``PENDING``, and the
    first time it is seen so the stage starts a Run now instead of waiting for
    the next hourly run. A source that cannot be read is ``NONE``: we failed to
    ask, which says nothing about the commit, and the next tick asks again.
    """

    def __init__(self, woodpecker_url: str, woodpecker_token: str, repo_id: str,
                 forgejo_api: str, forgejo_token: str, read_marker=None) -> None:
        self._wp = woodpecker_url.rstrip("/")
        self._wp_token = woodpecker_token
        self._repo_id = repo_id
        self._forgejo = f"{forgejo_api.rstrip('/')}/repos/{INFRA_REPO}"
        self._forgejo_headers = {"Authorization": f"token {forgejo_token}"} if forgejo_token else {}
        self._read_marker = read_marker or read_apply_marker

    def _compare(self, base: str, head: str) -> dict | None:
        data = _get_json(f"{self._forgejo}/compare/{base}...{head}", self._forgejo_headers)
        return data if isinstance(data, dict) else None

    def _commit_stacks(self, commit: str) -> set[str] | None:
        """The stacks ``commit`` changed; for a merge, both sides since their fork."""
        data = _get_json(f"{self._forgejo}/git/commits/{commit}?stat=false", self._forgejo_headers)
        if not isinstance(data, dict):
            return None
        parents = [p.get("sha", "") for p in data.get("parents") or []]
        if len(parents) < 2:
            return _stacks([f.get("filename", "") for f in data.get("files") or []])
        stacks: set[str] = set()
        for base, head in ((parents[0], parents[1]), (parents[1], parents[0])):
            side = self._compare(base, head)
            if side is None:
                return None
            stacks |= _stacks([f.get("filename", "") for f in side.get("files") or []])
        return stacks

    def _start_run_now(self) -> int | None:
        data = _post_json(f"{self._wp}/api/repos/{self._repo_id}/pipelines",
                          {"Authorization": f"Bearer {self._wp_token}"},
                          {"branch": "master", "variables": RUN_NOW_VARIABLES})
        number = data.get("number") if isinstance(data, dict) else None
        return number if isinstance(number, int) else None

    def deploy_conclusion(self, repo: str, commit: str) -> StageResult:
        if _force_red_once(commit):
            return StageResult.FAILURE
        marker = self._read_marker()
        applied = (marker or {}).get("sha", "")
        if not applied:
            return StageResult.NONE
        # Commits in ``commit`` that the applied commit lacks; none means the
        # last good apply contains it.
        ahead = self._compare(applied, commit)
        if ahead is None or not isinstance(ahead.get("total_commits"), int):
            return StageResult.NONE
        if ahead["total_commits"] > 0:
            _start_run_now_once(commit, self._start_run_now)
            return StageResult.PENDING
        pending = set((marker or {}).get("pending", "").split())
        if not pending:
            return StageResult.SUCCESS
        stacks = self._commit_stacks(commit)
        if stacks is None:
            return StageResult.NONE
        failed = stacks & pending
        if failed:
            log.info("ci: %s is in the last good apply %s, but %s failed and stays pending",
                     commit, applied, ", ".join(sorted(failed)))
            return StageResult.FAILURE
        return StageResult.SUCCESS


def build_ci_watcher(env: dict[str, str] | None = None) -> CIWatcher:
    """Assemble the watcher's CI source from the environment."""
    e = env if env is not None else dict(os.environ)
    github_token = (e.get(ENV_GITHUB_TOKEN) or "").strip()
    build_stage = (
        GitHubChecks(github_token, e.get(ENV_GITHUB_REPO) or DEFAULT_GITHUB_REPO)
        if github_token
        else UnobservedStage("GitHub Actions build")
    )
    deploy_stage = InfraApplyMarker(
        e.get(ENV_WOODPECKER_URL) or DEFAULT_WOODPECKER_URL,
        (e.get(ENV_WOODPECKER_TOKEN) or "").strip(),
        e.get(ENV_WOODPECKER_REPO_ID) or DEFAULT_WOODPECKER_REPO_ID,
        e.get(ENV_FORGEJO_API) or DEFAULT_FORGEJO_API,
        (e.get(ENV_FORGEJO_TOKEN) or "").strip(),
    )
    # No rollout client: for infra the apply IS the landing, so a green deploy
    # is terminal (ci_watcher documents that behaviour).
    return CIWatcher(github=build_stage, woodpecker=deploy_stage)
