"""The alert fixer's verdict parsing and silence checks (C3)."""
import json

import pytest

from app.alert_fixer.state import PendingSilence
from app.alert_fixer.verdict import (
    Matcher,
    SilenceRequest,
    parse_verdicts,
    silence_body,
    validate_silence,
)


def block(payload: object, fence: str = "```") -> str:
    return f"{fence}alert-fixer-verdict\n{json.dumps(payload)}\n{fence}"


def test_the_last_block_counts() -> None:
    text = "\n".join([
        "Contract reminder:", block({"verdicts": [{"alertname": "A", "verdict": "stuck"}]}),
        "Done.", block({"verdicts": [{"alertname": "A", "verdict": "fixed", "summary": "ok",
                                       "commits": ["abc1234"]}]}),
    ])
    parsed = parse_verdicts(text, ["A"])
    assert parsed.by_name["A"].verdict == "fixed"
    assert parsed.by_name["A"].commits == ("abc1234",)


def test_unknown_alertnames_are_ignored_and_missing_ones_are_absent() -> None:
    text = block({"verdicts": [{"alertname": "Other", "verdict": "fixed"},
                               {"alertname": "A", "verdict": "cleared"}]})
    parsed = parse_verdicts(text, ["A", "B"])
    assert set(parsed.by_name) == {"A"}


def test_an_unknown_verdict_is_no_verdict() -> None:
    parsed = parse_verdicts(block({"verdicts": [{"alertname": "A", "verdict": "done"}]}), ["A"])
    assert parsed.by_name == {}


def test_the_first_verdict_for_an_alertname_wins() -> None:
    text = block({"verdicts": [{"alertname": "A", "verdict": "stuck"},
                               {"alertname": "A", "verdict": "fixed"}]})
    assert parse_verdicts(text, ["A"]).by_name["A"].verdict == "stuck"


@pytest.mark.parametrize("text,note", [
    ("no block here", "no alert-fixer-verdict block"),
    ("```alert-fixer-verdict\n{not json\n```", "not JSON"),
    (block({"verdict": []}), "no verdicts list"),
])
def test_an_unreadable_block_says_why(text: str, note: str) -> None:
    parsed = parse_verdicts(text, ["A"])
    assert parsed.by_name == {}
    assert note in parsed.note


def test_a_longer_fence_is_read() -> None:
    text = block({"verdicts": [{"alertname": "A", "verdict": "cleared"}]}, fence="````")
    assert parse_verdicts(text, ["A"]).by_name["A"].verdict == "cleared"


def test_summary_is_flattened_and_capped_and_bad_commits_dropped() -> None:
    text = block({"verdicts": [{"alertname": "A", "verdict": "fixed", "summary": "a\nb  " + "x" * 700,
                                "commits": ["deadbeef", "not a sha", 7]}]})
    v = parse_verdicts(text, ["A"]).by_name["A"]
    assert v.summary.startswith("a b x")
    assert len(v.summary) == 600
    assert v.commits == ("deadbeef",)


def test_expect_clear_by_is_read_for_fixed_only() -> None:
    text = block({"verdicts": [
        {"alertname": "A", "verdict": "fixed", "expect_clear_by": "2026-12-10T12:00:00Z"},
        {"alertname": "B", "verdict": "deferred", "expect_clear_by": "2026-12-10T12:00:00Z"},
        {"alertname": "C", "verdict": "fixed", "expect_clear_by": "soon"},
    ]})
    parsed = parse_verdicts(text, ["A", "B", "C"])
    assert parsed.by_name["A"].expect_clear_by == 1796904000.0
    assert parsed.by_name["B"].expect_clear_by is None
    assert parsed.by_name["C"].expect_clear_by is None


def test_silence_is_parsed_with_its_matchers() -> None:
    text = block({"verdicts": [{"alertname": "A", "verdict": "silenced", "silence": {
        "matchers": [{"name": "alertname", "value": "A", "isEqual": True, "isRegex": False}],
        "days": 3, "reason": "upstream outage"}}]})
    silence = parse_verdicts(text, ["A"]).by_name["A"].silence
    assert silence == SilenceRequest(matchers=(Matcher("alertname", "A", True, False),),
                                     days=3, reason="upstream outage")


# -------------------------------------------------------------- silences #
INSTANCES = [{"alertname": "A", "instance": "n1", "job": "x"},
             {"alertname": "A", "instance": "n2", "job": "x"}]


def request(*pairs: tuple[str, str], days: int | None = 3, reason: str = "isp down",
            equal: bool = True, regex: bool = False) -> SilenceRequest:
    return SilenceRequest(tuple(Matcher(n, v, equal, regex) for n, v in pairs), days, reason)


def test_a_silence_covering_every_instance_is_accepted() -> None:
    assert validate_silence("A", request(("alertname", "A"), ("job", "x")), INSTANCES) is None


@pytest.mark.parametrize("req,why", [
    (None, "no silence"),
    (request(), "no matchers"),
    (request(("job", "x")), "alertname=A"),
    (request(("alertname", "B")), "alertname=A"),
    (request(("alertname", "A"), equal=False), "exact"),
    (request(("alertname", "A"), regex=True), "exact"),
    (request(("alertname", "A"), days=0), "days"),
    (request(("alertname", "A"), days=15), "days"),
    (request(("alertname", "A"), days=None), "days"),
    (request(("alertname", "A"), reason=""), "reason"),
    (request(("alertname", "A"), ("instance", "n1")), "miss an instance"),
    (SilenceRequest((), 3, "r", problem="matchers is not a list"), "not a list"),
])
def test_a_silence_is_refused(req: SilenceRequest | None, why: str) -> None:
    problem = validate_silence("A", req, INSTANCES)
    assert problem is not None and why in problem


def test_a_silence_with_no_known_instances_is_refused() -> None:
    assert validate_silence("A", request(("alertname", "A")), []) is not None


def test_regex_flag_of_any_truthy_kind_is_refused() -> None:
    text = block({"verdicts": [{"alertname": "A", "verdict": "silenced", "silence": {
        "matchers": [{"name": "alertname", "value": "A", "isRegex": "yes"}], "days": 1, "reason": "r"}}]})
    silence = parse_verdicts(text, ["A"]).by_name["A"].silence
    assert validate_silence("A", silence, INSTANCES) is not None


def test_silence_body_is_exact_and_names_the_run() -> None:
    body = silence_body(PendingSilence(alertname="A", run_id="0123456789ab",
                                       matchers=[("alertname", "A")], starts_at=0.0,
                                       ends_at=86400.0, reason="isp down"))
    assert body == {
        "matchers": [{"name": "alertname", "value": "A", "isEqual": True, "isRegex": False}],
        "startsAt": "1970-01-01T00:00:00+00:00",
        "endsAt": "1970-01-02T00:00:00+00:00",
        "createdBy": "alert-fixer",
        "comment": "isp down (alert fixer run 0123456789ab)",
    }
