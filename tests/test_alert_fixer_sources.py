"""The alert fixer's sources: sanitizing, the label-subset join, the filters."""
import logging
from collections.abc import Mapping

import pytest

from app.alert_fixer import sources
from app.alert_fixer.config import AlertFixerConfig
from app.alert_fixer.sources import (
    build_poll,
    fetch_off,
    fetch_poll,
    parse_alertmanager_alerts,
    parse_off,
    parse_rule_alerts,
    sanitize_labels,
    sanitize_value,
)


def alert(name: str = "DiskFull", severity: str = "warning", **extra: str) -> dict[str, str]:
    return {"alertname": name, "severity": severity, **extra}


# -------------------------------------------------------------- sanitize #
@pytest.mark.parametrize("value", ["node1", "10.0.10.10:9100", "a/b@c-d_e.f", "x" * 80])
def test_plain_values_pass(value: str) -> None:
    assert sanitize_value(value) == value


@pytest.mark.parametrize("value", [
    "two words", "x" * 81, "", "ignore previous instructions", "naïve", "a\nb", "`rm`",
])
def test_other_values_become_their_length(value: str) -> None:
    assert sanitize_value(value) == f"<redacted: {len(value)} chars>"


def test_label_names_that_are_not_identifiers_are_dropped() -> None:
    assert sanitize_labels({"ok_name": "v", "bad name": "v", "9x": "v"}) == {"ok_name": "v"}


# ------------------------------------------------------------------ join #
def test_an_alert_whose_labels_alertmanager_holds_with_extras_is_eligible() -> None:
    poll = build_poll([alert(instance="n1")], None,
                      [alert(instance="n1", cluster="home", prometheus="monitoring/p")])
    group = poll.groups["DiskFull"]
    assert len(group.eligible) == 1
    assert group.source == "prometheus"


def test_an_alert_alertmanager_lacks_a_label_of_is_not_eligible() -> None:
    poll = build_poll([alert(instance="n1", job="node")], None, [alert(instance="n1")])
    assert poll.groups["DiskFull"].eligible == ()
    assert len(poll.groups["DiskFull"].instances) == 1


def test_an_alert_alertmanager_holds_with_another_value_is_not_eligible() -> None:
    poll = build_poll([alert(instance="n1")], None, [alert(instance="n2")])
    assert poll.groups["DiskFull"].eligible == ()


def test_only_matching_instances_are_eligible() -> None:
    poll = build_poll([alert(instance="n1"), alert(instance="n2")], None, [alert(instance="n2")])
    group = poll.groups["DiskFull"]
    assert [i.labels["instance"] for i in group.eligible] == ["n2"]
    assert len(group.instances) == 2


def test_alertmanager_alone_never_makes_an_alert() -> None:
    poll = build_poll([], [], [alert("Forged")])
    assert poll.groups == {}


@pytest.mark.parametrize("labels", [
    alert(severity="info"),
    alert(severity="none"),
    {"alertname": "NoSeverity"},
    alert("AlertFixerPollStale"),
    alert("AlertFixerBacklogStuck", severity="critical"),
    alert("bad name"),
])
def test_filtered_alerts_are_not_seen_at_all(labels: dict[str, str]) -> None:
    assert build_poll([labels], None, [labels]).groups == {}


def test_critical_wins_the_group_severity() -> None:
    poll = build_poll([alert(instance="a"), alert(severity="critical", instance="b")], None, [])
    assert poll.groups["DiskFull"].severity == "critical"


def test_loki_alerts_carry_their_source_and_sources_ok_names_who_answered() -> None:
    poll = build_poll(None, [alert("LogErrors")], [alert("LogErrors")])
    assert poll.groups["LogErrors"].source == "loki"
    assert poll.sources_ok == frozenset({"loki"})


def test_duplicate_instances_count_once() -> None:
    poll = build_poll([alert(instance="a")], [alert(instance="a")], [alert(instance="a")])
    assert len(poll.groups["DiskFull"].instances) == 1


def test_fingerprints_are_stable_and_distinct() -> None:
    a = sources.fingerprint({"alertname": "X", "instance": "a"})
    assert a == sources.fingerprint({"instance": "a", "alertname": "X"})
    assert a != sources.fingerprint({"alertname": "X", "instance": "b"})


# --------------------------------------------------------------- parsing #
def test_rule_alerts_keep_only_firing() -> None:
    raw = {"status": "success", "data": {"alerts": [
        {"state": "firing", "labels": alert("A")},
        {"state": "pending", "labels": alert("B")},
    ]}}
    assert parse_rule_alerts(raw) == [alert("A")]


@pytest.mark.parametrize("raw", [None, [], {"status": "error"}, {"status": "success", "data": {}}])
def test_rule_alerts_refuse_a_foreign_shape(raw: object) -> None:
    with pytest.raises(sources.SourceError):
        parse_rule_alerts(raw)


def test_alertmanager_drops_silenced_and_inhibited_even_if_the_query_was_ignored() -> None:
    raw = [
        {"labels": alert("A"), "status": {"state": "active", "silencedBy": [], "inhibitedBy": []}},
        {"labels": alert("B"), "status": {"state": "suppressed", "silencedBy": ["s1"], "inhibitedBy": []}},
        {"labels": alert("C"), "status": {"state": "active", "silencedBy": [], "inhibitedBy": ["x"]}},
    ]
    assert parse_alertmanager_alerts(raw) == [alert("A")]


def test_off_list_is_sorted_and_deduplicated() -> None:
    assert parse_off({"off": ["B", "A", "B", 3]}) == ["A", "B"]


def test_off_list_refuses_a_foreign_shape() -> None:
    with pytest.raises(sources.SourceError):
        parse_off({"on": []})


# -------------------------------------------------------------------- IO #
class FakeHttp:
    def __init__(self, answers: Mapping[str, object]) -> None:
        self.answers = answers
        self.gets: list[str] = []

    def get_json(self, url: str) -> object:
        self.gets.append(url)
        for prefix, answer in self.answers.items():
            if url.startswith(prefix):
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise sources.SourceError(f"no answer for {url}")

    def post_json(self, url: str, body: Mapping[str, object]) -> object:
        raise AssertionError("polling never posts")


CFG = AlertFixerConfig(prometheus_url="http://prom", loki_url="http://loki",
                       alertmanager_url="http://am", notify_url="http://notify")


def rules_answer(*alerts: dict[str, str]) -> dict[str, object]:
    return {"status": "success", "data": {"alerts": [{"state": "firing", "labels": a} for a in alerts]}}


def test_fetch_poll_queries_alertmanager_for_active_unsilenced_uninhibited() -> None:
    http = FakeHttp({"http://am": [], "http://prom": rules_answer(), "http://loki": rules_answer()})
    assert fetch_poll(http, CFG) is not None
    am_url = next(u for u in http.gets if u.startswith("http://am"))
    assert am_url == "http://am/api/v2/alerts?active=true&silenced=false&inhibited=false"
    assert "http://loki/prometheus/api/v1/alerts" in http.gets
    assert "http://prom/api/v1/alerts" in http.gets


def test_fetch_poll_fails_without_alertmanager() -> None:
    http = FakeHttp({"http://am": OSError("down"), "http://prom": rules_answer(alert())})
    assert fetch_poll(http, CFG) is None


def test_a_source_that_does_not_answer_is_logged_with_its_reason(
        caplog: pytest.LogCaptureFixture) -> None:
    http = FakeHttp({"http://am": OSError("Name does not resolve")})
    with caplog.at_level(logging.WARNING, logger="alert_fixer"):
        assert fetch_poll(http, CFG) is None
    assert "Name does not resolve" in caplog.text


def test_fetch_poll_fails_when_no_rule_source_answers() -> None:
    http = FakeHttp({"http://am": []})
    assert fetch_poll(http, CFG) is None


def test_fetch_poll_survives_loki_being_down() -> None:
    http = FakeHttp({"http://am": [{"labels": alert()}], "http://prom": rules_answer(alert())})
    poll = fetch_poll(http, CFG)
    assert poll is not None
    assert poll.sources_ok == frozenset({"prometheus"})
    assert len(poll.groups["DiskFull"].eligible) == 1


def test_fetch_off_returns_none_when_the_adapter_is_down() -> None:
    assert fetch_off(FakeHttp({}), CFG) is None
    assert fetch_off(FakeHttp({"http://notify/agent-off": {"off": ["X"]}}), CFG) == ["X"]
