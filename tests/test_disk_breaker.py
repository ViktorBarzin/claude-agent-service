"""The disk breaker: agents wait while the shared disk's alerts fire."""
import urllib.parse

import pytest

from app import disk_breaker
from app.disk_breaker import BreakerOpen, DiskBreaker, firing, from_env, query

ALERTS = ("DevvmIOStalled", "HDDSaturated")


def answer(*names: str, **extra: str) -> dict[str, object]:
    return {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": {"__name__": "ALERTS", "alertname": n, "alertstate": "firing", **extra},
         "value": [0, "1"]} for n in names]}}


class FakeProm:
    def __init__(self) -> None:
        self.reply: object = answer()
        self.error: Exception | None = None
        self.urls: list[str] = []

    def get_json(self, url: str) -> object:
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        return self.reply


def breaker(prom: FakeProm) -> DiskBreaker:
    return DiskBreaker(prom.get_json, "http://prom/", ALERTS)


def test_the_query_names_each_alert_and_leaves_out_the_backup_disk() -> None:
    q = query(ALERTS)
    assert q == 'ALERTS{alertstate="firing",alertname=~"DevvmIOStalled|HDDSaturated",device!="sdd"}'


def test_refresh_asks_prometheus_for_the_query() -> None:
    prom = FakeProm()
    breaker(prom).refresh()
    parsed = urllib.parse.urlparse(prom.urls[0])
    assert parsed.netloc == "prom" and parsed.path == "/api/v1/query"
    assert urllib.parse.parse_qs(parsed.query)["query"] == [query(ALERTS)]


def test_it_holds_until_the_first_answer() -> None:
    assert breaker(FakeProm()).reasons() == [disk_breaker.NOT_CHECKED]


def test_a_quiet_disk_closes_it() -> None:
    b = breaker(FakeProm())
    assert b.refresh() == []
    assert b.reasons() == []
    b.check()


def test_a_firing_disk_alert_opens_it_with_the_alertnames() -> None:
    prom = FakeProm()
    prom.reply = answer("HDDSaturated", "DevvmIOStalled", "HDDSaturated")
    b = breaker(prom)
    assert b.refresh() == ["DevvmIOStalled", "HDDSaturated"]
    with pytest.raises(BreakerOpen) as exc:
        b.check()
    assert exc.value.reasons == ["DevvmIOStalled", "HDDSaturated"]
    assert isinstance(exc.value, RuntimeError)


def test_it_closes_again_when_the_alerts_clear() -> None:
    prom = FakeProm()
    prom.reply = answer("DevvmIOStalled")
    b = breaker(prom)
    b.refresh()
    prom.reply = answer()
    b.refresh()
    assert b.reasons() == []


@pytest.mark.parametrize("error", [OSError("refused"), ValueError("bad json"), RuntimeError("HTTP 503")])
def test_an_unanswered_query_holds_agents(error: Exception) -> None:
    prom = FakeProm()
    prom.error = error
    assert breaker(prom).refresh() == [disk_breaker.UNREACHABLE]


@pytest.mark.parametrize("reply", [None, {"status": "error"}, {"status": "success", "data": {}}])
def test_an_answer_of_the_wrong_shape_holds_agents(reply: object) -> None:
    prom = FakeProm()
    prom.reply = reply
    assert breaker(prom).refresh() == [disk_breaker.UNREACHABLE]


def test_firing_reads_the_alertnames_of_a_vector() -> None:
    assert firing(answer("B", "A")) == ["A", "B"]
    with pytest.raises(ValueError):
        firing({"status": "success", "data": {"result": "x"}})


def test_a_disabled_breaker_never_holds_and_never_asks() -> None:
    prom = FakeProm()
    prom.reply = answer("DevvmIOStalled")
    b = DiskBreaker(prom.get_json, "http://prom", ALERTS, enabled=False)
    assert b.refresh() == []
    assert b.reasons() == []
    assert prom.urls == []


def test_from_env_defaults_to_on_with_the_four_disk_alerts() -> None:
    prom = FakeProm()
    b = from_env(prom.get_json, {})
    assert b.enabled
    b.refresh()
    q = urllib.parse.parse_qs(urllib.parse.urlparse(prom.urls[0]).query)["query"][0]
    assert q == query(disk_breaker.DEFAULT_ALERTS)
    assert prom.urls[0].startswith(disk_breaker.DEFAULT_PROMETHEUS_URL + "/api/v1/query?")


def test_from_env_reads_its_settings() -> None:
    prom = FakeProm()
    b = from_env(prom.get_json, {"AGENT_BREAKER_ALERTS": " A, B ,",
                                 "AGENT_BREAKER_PROMETHEUS_URL": "http://p:9090/"})
    b.refresh()
    assert prom.urls[0].startswith("http://p:9090/api/v1/query?")
    assert urllib.parse.parse_qs(urllib.parse.urlparse(prom.urls[0]).query)["query"] == [query(("A", "B"))]
    assert not from_env(prom.get_json, {"AGENT_BREAKER_ENABLED": "0"}).enabled
