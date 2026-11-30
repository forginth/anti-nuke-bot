import asyncio
import json

import pytest

from aegis.core.config import GuildConfig
from aegis.core.database import Database
from aegis.core.timeutil import parse_duration
from aegis.engine.window import RateTracker, SlidingWindow


def test_config_roundtrips_fields_the_old_loader_dropped():
    c = GuildConfig()
    c.young_action, c.min_account_age_days, c.panic_prev_verification, c.raid_action = "kick", 7, 0, "ban"
    back = GuildConfig.from_json(c.to_json())
    assert back.young_action == "kick"          # old loader: reset to "none" on every restart
    assert back.panic_prev_verification == 0    # old loader: dropped (None-defaulted field)
    assert back.raid_action == "ban"


def test_config_survives_garbage_and_clamps():
    assert GuildConfig.from_json("not json").antinuke_enabled
    bad = json.dumps({"raid_joins": 0, "thresholds": {"ban": [0, -5], "nope": [1, 1]}, "punishments": {"ban": "explode"},
                      "young_action": "vaporize", "badwords": "not-a-list", "lock_prev": {"12": {"send_messages": 1}}})
    c = GuildConfig.from_json(bad)
    assert c.raid_joins == 2 and c.thresholds["ban"] == (1, 1.0) and "nope" not in c.thresholds
    assert c.punishments["ban"] == "ban" and c.young_action == "none" and c.badwords == []
    assert c.lock_prev["12"] == {"send_messages": True}


def test_legacy_config_with_list_locked_channels_loads():
    c = GuildConfig.from_json(json.dumps({"locked_channels": [1, 2], "panic_mode": True}))
    assert c.locked_channels == [1, 2] and c.panic_mode and c.lock_prev == {}


@pytest.mark.parametrize("text,secs", [("30s", 30), ("1h30m", 5400), ("2d 12h", 216000), ("1w", 604800)])
def test_parse_duration(text, secs):
    assert parse_duration(text).total_seconds() == secs


@pytest.mark.parametrize("bad", ["", "abc", "0m", "10", "5x", None])
def test_parse_duration_rejects(bad):
    assert parse_duration(bad) is None


async def test_concurrent_case_numbers_are_unique(tmp_path):
    db = Database(tmp_path / "c.db"); await db.connect()
    nums = await asyncio.gather(*[db.add_case(1, "ban", i, 9, "r") for i in range(30)])
    assert sorted(nums) == list(range(1, 31))   # old code: every caller got #1
    assert await db.add_case(2, "ban", 1, 9, "r") == 1   # numbering is per guild
    await db.close()


async def test_config_edit_is_atomic_and_rolls_back(env):
    bot, g = env
    async with bot.cfgs.edit(g.id) as c:
        c.raid_joins = 20
    with pytest.raises(RuntimeError):
        async with bot.cfgs.edit(g.id) as c:
            c.raid_joins = 99
            raise RuntimeError("boom")
    assert (await bot.cfgs.get(g.id)).raid_joins == 20
    assert GuildConfig.from_json(await bot.db.get_raw_config(g.id)).raid_joins == 20


def test_rate_tracker_prunes_and_caps():
    t = RateTracker(max_keys=50)
    for i in range(200):
        t.hit(("k", i), 60)
    assert len(t) <= 50
    w = SlidingWindow(10)
    assert [w.record(now=n) for n in (0, 1, 2)] == [1, 2, 3] and w.count(now=11.5) == 1
    t2 = RateTracker(); t2.hit("x", 0.0001); import time; time.sleep(0.01)
    assert t2.prune_idle() == 1 and len(t2) == 0
