from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from aegis.core.modutils import hierarchy_block, lock_channel, role_block, unlock_channel
from aegis.engine.filters import (
    SpamTracker, WordFilter, caps_ratio, count_emojis, extract_hosts, find_invite_codes, host_allowed, name_stem,
)


# ── word filter ──
@pytest.mark.parametrize("text", ["what a class act", "please assist me", "scunthorpe is a town", "a passage"])
def test_wordfilter_no_substring_false_positives(text):
    assert WordFilter(["ass", "cunt", "hit"]).match(text) is None


@pytest.mark.parametrize("text", ["you ass", "ASS", "assss", "a s s", "a.s.s", "@ss", "ａｓｓ", "аss"])
def test_wordfilter_catches_evasions(text):
    assert WordFilter(["ass"]).match(text) == "ass"


def test_wordfilter_phrases_and_wildcards():
    wf = WordFilter(["free nitro", "bad*"])
    assert wf.match("get FREE   nitro here") == "free nitro" and wf.match("badger") == "bad*"
    assert wf.match("free pizza") is None


# ── invites / links ──
@pytest.mark.parametrize("text,code", [("join discord.gg/abc123", "abc123"), ("discord . gg / abc123", "abc123"),
                                       ("discord(.)gg/abc123", "abc123"), ("https://discord.com/invite/xYz-1", "xyz-1"),
                                       ("dsc.gg/foo", "foo")])
def test_invite_detection(text, code):
    assert find_invite_codes(text) == [code]


def test_link_host_extraction_blocks_userinfo_trick():
    assert extract_hosts("see https://good.com@evil.com/x") == ["evil.com"]
    assert extract_hosts("go to example.com now, mail me a@b.com") == ["example.com"]
    assert host_allowed("sub.youtube.com", ["https://www.youtube.com/"]) and not host_allowed("evilyoutube.com", ["youtube.com"])
    assert extract_hosts("https://good.com:8443/p") == ["good.com"]


def test_emoji_caps_stem():
    assert count_emojis("hi <:ab:123> <a:bc:456> 😀😀") == 4
    assert caps_ratio("HELLO EVERYONE LOOK AT THIS") > 0.9 and caps_ratio("HI") is None
    assert name_stem("user_1234") == name_stem("User-1299") == "user"


def test_spam_tracker_burst_and_bounds():
    t = SpamTracker(max_users=10)
    for i in range(5):
        t.record(1, 7, 55, 1000 + i, "same", now=100 + i)
    assert t.velocity(1, 7, 5, now=105) == 5 and t.duplicates(1, 7, "same", now=105) == 5
    assert len(t.recent(1, 7, 10, now=105)) == 5
    for u in range(50):
        t.record(1, u + 100, 1, 1, None, now=200)
    assert len(t) <= 10


# ── hierarchy (privilege-escalation fixes) ──
class R:
    def __init__(self, pos, managed=False, default=False): self.position, self.managed, self._d = pos, managed, default
    def is_default(self): return self._d
    def __ge__(self, o): return self.position >= o.position
    def __gt__(self, o): return self.position > o.position


def M(uid, pos): return SimpleNamespace(id=uid, top_role=R(pos))


def test_hierarchy_applies_to_the_invoking_moderator():
    guild = SimpleNamespace(owner_id=1, me=M(99, 50))
    mod, admin, junior = M(10, 20), M(11, 30), M(12, 5)
    assert hierarchy_block(guild, mod, admin)                 # lower mod must not act on a higher admin via the bot
    assert hierarchy_block(guild, mod, junior) is None
    assert hierarchy_block(guild, mod, M(1, 1))               # server owner untouchable
    assert hierarchy_block(guild, mod, M(13, 60))             # outranks the bot
    assert hierarchy_block(guild, mod, guild.me) and hierarchy_block(guild, mod, mod)


def test_role_block_stops_self_escalation():
    guild = SimpleNamespace(owner_id=1, me=M(99, 50))
    mod = M(10, 20)
    assert role_block(guild, mod, R(30))                      # above the moderator → previously allowed via the bot
    assert role_block(guild, mod, R(20))                      # equal rank also blocked
    assert role_block(guild, mod, R(10)) is None
    assert role_block(guild, mod, R(5, managed=True)) and role_block(guild, mod, R(0, default=True))
    assert role_block(guild, M(1, 1), R(40)) is None          # owner may


# ── lock / unlock exact restore ──
class FakeChan(discord.TextChannel):
    def __init__(self, overwrite):
        self.guild = SimpleNamespace(default_role=SimpleNamespace(id=1))
        self.ow, self.set_permissions = overwrite, AsyncMock(side_effect=self._set)
    def overwrites_for(self, _): return self.ow
    async def _set(self, _t, *, overwrite, reason=None): self.ow = overwrite if overwrite is not None else discord.PermissionOverwrite()


async def test_unlock_keeps_read_only_channel_read_only():
    ch = FakeChan(discord.PermissionOverwrite(send_messages=False, view_channel=True))   # announcements-style channel
    prev = await lock_channel(ch, "lock")
    assert ch.ow.send_messages is False and prev["send_messages"] is False
    assert await unlock_channel(ch, "unlock", prev)
    assert ch.ow.send_messages is False and ch.ow.view_channel is True    # old code reset to None → channel became writable


async def test_unlock_removes_overwrite_it_created_and_restores_explicit_allow():
    ch = FakeChan(discord.PermissionOverwrite())
    prev = await lock_channel(ch, "x"); await unlock_channel(ch, "x", prev)
    assert ch.ow.is_empty() and ch.set_permissions.await_args.kwargs["overwrite"] is None
    ch2 = FakeChan(discord.PermissionOverwrite(send_messages=True))
    prev2 = await lock_channel(ch2, "x"); await unlock_channel(ch2, "x", prev2)
    assert ch2.ow.send_messages is True
