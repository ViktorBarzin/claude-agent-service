"""A job workspace runs the clone's own ``.githooks``, and a commit there is
scanned by gitleaks: infra's pre-commit hands over to the clone's
``.git/hooks/pre-commit``, which ``prepare_workspace`` writes."""
import os
import stat
import subprocess
from pathlib import Path

import pytest

from app import main as app_main

# The tail of infra's .githooks/pre-commit: after its git-crypt checks it
# hands over to the clone's own hook.
INFRA_STYLE_PRE_COMMIT = """#!/usr/bin/env bash
local_hook="$(git rev-parse --path-format=absolute --git-common-dir)/hooks/pre-commit"
if [[ -x "$local_hook" && "$(realpath "$local_hook")" != "$(realpath "$0")" ]]; then
  exec "$local_hook" "$@"
fi
exit 0
"""

FAKE_GITLEAKS = """#!/bin/sh
echo "$*" >> "$GITLEAKS_LOG"
exit "${GITLEAKS_EXIT:-0}"
"""


def git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          env=env, check=False)


def make_base(tmp_path: Path, with_hooks: bool) -> Path:
    base = tmp_path / "base"
    base.mkdir()
    git(base, "init", "-q", "-b", "master")
    git(base, "config", "user.email", "t@example.com")
    git(base, "config", "user.name", "t")
    (base / "README").write_text("x\n")
    if with_hooks:
        hooks = base / ".githooks"
        hooks.mkdir()
        (hooks / "pre-commit").write_text(INFRA_STYLE_PRE_COMMIT)
        (hooks / "pre-commit").chmod(0o755)
    git(base, "add", "-A")
    git(base, "commit", "-q", "-m", "init")
    return base


@pytest.fixture
def workspace_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(app_main, "JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setattr(app_main, "GIT_CRYPT_KEY", "")
    monkeypatch.setattr(app_main, "_last_fetch_epoch", 1e18)  # no fetch from a remote
    return tmp_path


@pytest.mark.asyncio
async def test_a_clone_with_githooks_uses_them_and_scans_with_gitleaks(
        workspace_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = make_base(workspace_env, with_hooks=True)
    monkeypatch.setattr(app_main, "BASE_DIR", str(base))
    job = Path(await app_main.prepare_workspace("job1"))

    assert git(job, "config", "core.hooksPath").stdout.strip() == ".githooks"
    hook = job / ".git" / "hooks" / "pre-commit"
    assert hook.stat().st_mode & stat.S_IXUSR
    assert "gitleaks git --pre-commit --staged --redact --no-banner" in hook.read_text()

    bin_dir = workspace_env / "bin"
    bin_dir.mkdir()
    (bin_dir / "gitleaks").write_text(FAKE_GITLEAKS)
    (bin_dir / "gitleaks").chmod(0o755)
    log = workspace_env / "gitleaks.log"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "GITLEAKS_LOG": str(log),
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    (job / "new.txt").write_text("hello\n")
    git(job, "add", "new.txt", env=env)
    assert git(job, "commit", "-q", "-m", "clean", env=env).returncode == 0
    assert log.read_text().strip() == "git --pre-commit --staged --redact --no-banner"

    (job / "leak.txt").write_text("token\n")
    git(job, "add", "leak.txt", env=env)
    refused = git(job, "commit", "-q", "-m", "leak", env={**env, "GITLEAKS_EXIT": "1"})
    assert refused.returncode != 0


@pytest.mark.asyncio
async def test_without_gitleaks_the_hook_refuses_the_commit(
        workspace_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = make_base(workspace_env, with_hooks=True)
    monkeypatch.setattr(app_main, "BASE_DIR", str(base))
    job = Path(await app_main.prepare_workspace("job1"))
    env = {**os.environ, "PATH": "/usr/bin:/bin", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com"}
    if any(Path(d, "gitleaks").exists() for d in ("/usr/bin", "/bin")):
        pytest.skip("gitleaks is installed system-wide here")
    (job / "new.txt").write_text("hello\n")
    git(job, "add", "new.txt", env=env)
    result = git(job, "commit", "-q", "-m", "x", env=env)
    assert result.returncode != 0
    assert "gitleaks" in result.stderr


@pytest.mark.asyncio
async def test_a_clone_without_githooks_is_left_alone(
        workspace_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = make_base(workspace_env, with_hooks=False)
    monkeypatch.setattr(app_main, "BASE_DIR", str(base))
    job = Path(await app_main.prepare_workspace("job1"))
    assert git(job, "config", "core.hooksPath").stdout.strip() == ""
    assert not (job / ".git" / "hooks" / "pre-commit").exists()
