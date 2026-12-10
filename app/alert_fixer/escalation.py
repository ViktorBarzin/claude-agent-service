"""Escalation (C2): one SSH call to the devvm's forced command ``t3-escalate``.

The key in the pod is locked on the devvm to that one command, which reads the
JSON payload on stdin, opens a T3 thread for Viktor and prints
``{"threadId": ..., "link": ...}``. It is idempotent per ``run_id``, so a
retry after a lost answer returns the same thread.
"""
import json
import subprocess
from collections.abc import Callable

from app.alert_fixer.config import AlertFixerConfig

#: (argv, stdin, timeout) -> (exit code, stdout, stderr)
Runner = Callable[[list[str], bytes, float], tuple[int, bytes, bytes]]

TIMEOUT_SECONDS = 120.0


class EscalationError(RuntimeError):
    """The devvm did not open a thread."""


def _subprocess_runner(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes, bytes]:
    proc = subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout, check=False)
    return proc.returncode, proc.stdout, proc.stderr


def ssh_argv(cfg: AlertFixerConfig) -> list[str]:
    return [
        "ssh", "-i", cfg.ssh_key,
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={cfg.ssh_known_hosts}",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        cfg.ssh_target,
    ]


def _last_json_line(stdout: bytes) -> dict[str, object]:
    for line in reversed(stdout.decode(errors="replace").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            parsed: object = json.loads(line)
        except ValueError:
            return {}
        return {str(k): v for k, v in parsed.items()} if isinstance(parsed, dict) else {}
    return {}


def escalate_over_ssh(cfg: AlertFixerConfig, payload: bytes,
                      runner: Runner = _subprocess_runner) -> str:
    """Open the thread; return its link. Raises ``EscalationError``."""
    try:
        code, out, err = runner(ssh_argv(cfg), payload, TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        raise EscalationError(f"ssh did not run: {exc}") from exc
    answer = _last_json_line(out)
    link = answer.get("link")
    if code == 0 and isinstance(link, str) and link:
        return link
    detail = answer.get("error") or err.decode(errors="replace").strip()[-300:]
    raise EscalationError(f"t3-escalate exit {code}: {detail}")
