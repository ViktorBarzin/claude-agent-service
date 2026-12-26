"""The opus/sonnet/haiku aliases point at the newest model the pool answers for.

Live failure 2026-12-26 (infra#339): Claude Code resolved `sonnet` to
claude-sonnet-5-6, the agent pool answered not_found for it, and every caller on
the default model got a 503 although claude-sonnet-5-5 worked.
"""

import asyncio

from app.model_aliases import PoolUnavailable, newest_first, refresh

LISTED = ["claude-sonnet-4-20250514", "claude-sonnet-5-6", "claude-sonnet-5-5",
          "claude-sonnet-4-6", "claude-opus-5-5", "claude-opus-4-7",
          "claude-haiku-4-5-20251001", "claude-haiku-5-5", "claude-fable-5-2"]


class FakePool:
    def __init__(self, listed, broken=(), down=False):
        self.listed, self.broken, self.down = listed, set(broken), down
        self.asked: list[str] = []

    def models(self) -> list[str]:
        if self.down:
            raise PoolUnavailable("connection refused")
        return list(self.listed)

    def answers(self, model_id: str) -> bool:
        self.asked.append(model_id)
        return model_id not in self.broken


def test_versions_are_ranked_newest_first():
    assert newest_first(LISTED, "sonnet") == [
        "claude-sonnet-5-6", "claude-sonnet-5-5", "claude-sonnet-4-6", "claude-sonnet-4-20250514",
    ]
    assert newest_first(LISTED, "haiku") == ["claude-haiku-5-5", "claude-haiku-4-5-20251001"]


def test_an_unserved_newest_model_is_skipped_for_the_next_that_answers():
    pool = FakePool(LISTED, broken={"claude-sonnet-5-6"})
    env: dict[str, str] = {}

    picks = refresh(pool, env)

    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-sonnet-5-5"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-opus-5-5"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "claude-haiku-5-5"
    assert picks["sonnet"] == "claude-sonnet-5-5"
    assert pool.asked[:2] == ["claude-opus-5-5", "claude-sonnet-5-6"], "newest is tried first"


def test_a_newly_served_model_is_picked_up_on_the_next_check():
    env: dict[str, str] = {}
    refresh(FakePool(LISTED, broken={"claude-sonnet-5-6"}), env)
    refresh(FakePool(LISTED), env)

    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-sonnet-5-6"


def test_a_pool_outage_keeps_the_last_good_pick():
    env = {"ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5"}
    refresh(FakePool(LISTED, broken=set(LISTED)), env)

    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-sonnet-5-5"


def test_an_unreadable_model_list_changes_nothing():
    env = {"ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5"}
    assert refresh(FakePool(LISTED, down=True), env) == {}
    assert env == {"ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5"}


def test_without_a_pool_address_nothing_is_checked():
    from app.model_aliases import refresh_now

    env: dict[str, str] = {}
    assert asyncio.run(refresh_now(env)) == {}
    assert env == {}
