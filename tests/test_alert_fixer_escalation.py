"""The escalation's SSH call (C2) and the fixer's settings."""
import json
import subprocess

import pytest

from app.alert_fixer import config
from app.alert_fixer.config import AlertFixerConfig
from app.alert_fixer.escalation import EscalationError, escalate_over_ssh, ssh_argv

CFG = AlertFixerConfig(ssh_key="/k/id", ssh_known_hosts="/k/kh", ssh_target="wizard@10.0.10.10")


def test_ssh_argv_matches_the_contract() -> None:
    assert ssh_argv(CFG) == [
        "ssh", "-i", "/k/id", "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=/k/kh",
        "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "wizard@10.0.10.10"]


def test_the_payload_goes_on_stdin_and_the_link_comes_back() -> None:
    seen: list[bytes] = []

    def runner(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes, bytes]:
        seen.append(stdin)
        return 0, b'noise\n{"threadId": "t1", "link": "https://t3/t1"}\n', b""

    assert escalate_over_ssh(CFG, b'{"run_id": "x"}', runner) == "https://t3/t1"
    assert seen == [b'{"run_id": "x"}']


@pytest.mark.parametrize("code,out,err,detail", [
    (1, b'{"error": "t3 down"}', b"", "t3 down"),
    (2, b'{"error": "bad run_id"}', b"", "bad run_id"),
    (255, b"", b"Host key verification failed.", "Host key verification failed"),
    (0, b"{}", b"", "exit 0"),
    (0, b"not json", b"", "exit 0"),
])
def test_a_refusal_raises(code: int, out: bytes, err: bytes, detail: str) -> None:
    def runner(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes, bytes]:
        return code, out, err

    with pytest.raises(EscalationError, match=detail):
        escalate_over_ssh(CFG, b"{}", runner)


def test_ssh_that_does_not_run_raises() -> None:
    def runner(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes, bytes]:
        raise subprocess.TimeoutExpired(argv, timeout)

    with pytest.raises(EscalationError, match="did not run"):
        escalate_over_ssh(CFG, json.dumps({}).encode(), runner)


def test_config_defaults_match_the_contracts() -> None:
    cfg = config.from_env({})
    assert cfg.enabled is False
    assert cfg.interval_seconds == 120
    assert cfg.state_path == "/persistent/alert-fixer/state.json"
    assert cfg.alertmanager_url == "http://prometheus-alertmanager.monitoring.svc.cluster.local:9093"
    assert cfg.ssh_key == "/secrets/alert-fixer-ssh/id_ed25519"
    assert cfg.ssh_target == "wizard@10.0.10.10"


def test_config_is_on_only_for_exactly_1() -> None:
    assert config.from_env({"ALERT_FIXER_ENABLED": "1"}).enabled is True
    assert config.from_env({"ALERT_FIXER_ENABLED": "true"}).enabled is False


def test_config_rejects_a_bad_interval_and_trims_urls() -> None:
    cfg = config.from_env({"ALERT_FIXER_INTERVAL_SECONDS": "0",
                           "ALERT_FIXER_PROMETHEUS_URL": "http://p/"})
    assert cfg.interval_seconds == 120
    assert cfg.prometheus_url == "http://p"
