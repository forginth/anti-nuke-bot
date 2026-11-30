import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from aegis.core.config import Action
from aegis.engine.nuke import Hit, build_hit
from aegis.engine.structure import ChannelSpec, OverwriteSpec, RoleSpec, sanitize_role_perms
from tests.conftest import FakeGuild

AA = discord.AuditLogAction


def entry(guild, action, *, user=5, target=77, changes=(), options=None):
    data = {"id": str(discord.utils.time_snowflake(discord.utils.utcnow())), "action_type": action.value,
            "user_id": str(user), "target_id": str(target) if target else None, "changes": list(changes), "options": options}
    return discord.AuditLogEntry(data=data, guild=guild, app_commands={}, automod_rules={}, webhooks={}, integrations={}, users={})


# ── real gateway-entry parsing (the old code read entry.target_id, which discord.py 2.7 does not have) ──
def test_build_hit_channel_delete():
    g = FakeGuild()
    h = build_hit(entry(g, AA.channel_delete, changes=[{"key": "name", "old_value": "general"}]))
    assert (h.action, h.actor_id, h.target_id, h.evidence) == (Action.CHANNEL_DELETE, 5, 77, "general")


def test_build_hit_prune_weight_and_ignored_actions():
    g = FakeGuild()
    h = build_hit(entry(g, AA.member_prune, target=None, options={"delete_member_days": "7", "members_removed": "42"}))
    assert h.action is Action.PRUNE and h.weight == 42
    assert build_hit(entry(g, AA.message_delete)) is None


def test_build_hit_dangerous_permission_gain_only():
    g = FakeGuild()
    gain = build_hit(entry(g, AA.role_update, changes=[{"key": "permissions", "old_value": "0", "new_value": str(discord.Permissions(administrator=True).value)}]))
    assert gain.action is Action.DANGEROUS_GRANT and gain.undo == {"role_id": 77, "permissions": 0}
    benign = build_hit(entry(g, AA.role_update, changes=[{"key": "permissions", "old_value": "0", "new_value": str(discord.Permissions(send_messages=True).value)}]))
    assert benign is None


def test_build_hit_guild_update_captures_before_values():
    g = FakeGuild()
    h = build_hit(entry(g, AA.guild_update, target=g.id, changes=[{"key": "name", "old_value": "Home", "new_value": "PWNED"}]))
    assert h.action is Action.GUILD_UPDATE and h.undo == {"name": "Home"}
    v = build_hit(entry(g, AA.guild_update, target=g.id, changes=[{"key": "vanity_url_code", "old_value": "home", "new_value": "x"}]))
    assert v.action is Action.VANITY_UPDATE and v.undo["vanity"] == "home"


# ── engine behaviour ──
def hit(g, action=Action.CHANNEL_DELETE, actor=5, target=1):
    return Hit(g, actor, action, 1, target, f"chan-{target}")


async def test_trip_bans_once_and_restores_every_victim(env):
    bot, g = env
    for cid in (1, 2, 3):
        bot.structure._channels.setdefault(g.id, {})[cid] = ChannelSpec(cid, f"chan{cid}", 0, overwrites=[OverwriteSpec("role", g.id, "", 0, 1024)])
    assert not await bot.nuke.handle(hit(g, target=1))
    assert not await bot.nuke.handle(hit(g, target=2))
    assert await bot.nuke.handle(hit(g, target=3))          # default threshold: 3 in 15s
    g.ban.assert_awaited_once()
    assert g.create_text_channel.await_count == 3           # old code: only the tripping channel came back
    assert "overwrites" in g.create_text_channel.await_args.kwargs      # private channels stay private
    assert bot.nuke.is_contained(g.id, 5)
    assert (await bot.db.get_case(g.id, 1))["kind"] == "antinuke:ban"
    bot.send_security_log.assert_awaited(); bot.alert_owners.assert_awaited()


async def test_contained_actor_is_reverted_immediately_without_second_ban(env):
    bot, g = env
    for cid in range(1, 6):
        bot.structure._channels.setdefault(g.id, {})[cid] = ChannelSpec(cid, f"c{cid}", 0)
    for cid in (1, 2, 3):
        await bot.nuke.handle(hit(g, target=cid))
    g.create_text_channel.reset_mock()
    assert not await bot.nuke.handle(hit(g, target=4))      # 4th delete while the ban is landing
    assert g.create_text_channel.await_count == 1 and g.ban.await_count == 1


async def test_trusted_actors_and_disabled_grid_are_ignored(env):
    bot, g = env
    await bot.trust.grant(g.id, 5, 1, 100)
    assert not any([await bot.nuke.handle(hit(g, target=i)) for i in range(10)])
    assert not await bot.nuke.handle(hit(g, actor=g.owner_id)) and not await bot.nuke.handle(hit(g, actor=999))
    async with bot.cfgs.edit(g.id) as c:
        c.antinuke_enabled = False
    assert not any([await bot.nuke.handle(hit(g, actor=6, target=i)) for i in range(10)])
    g.ban.assert_not_awaited()


async def test_punishment_falls_back_when_ban_is_refused(env):
    bot, g = env
    resp = SimpleNamespace(status=403, reason="Forbidden")
    g.ban.side_effect = discord.Forbidden(resp, "hierarchy")
    member = SimpleNamespace(id=5, kick=AsyncMock(), roles=[], timeout=AsyncMock())
    g.members[5] = member
    applied, lines = await bot.nuke.punish(g, 5, discord.utils.get([*__import__("aegis.core.config", fromlist=["Punish"]).Punish], value="ban"), "t")
    assert applied.value == "kick" and member.kick.await_count == 1 and "falling back" in lines[0]


async def test_role_rebuild_withholds_dangerous_permissions(env):
    bot, g = env
    perms = discord.Permissions(send_messages=True, administrator=True, ban_members=True).value
    bot.structure._roles.setdefault(g.id, {}).update({10: RoleSpec(10, "Mods", 255, True, False, perms, 3)})
    h = lambda i: Hit(g, 5, Action.ROLE_DELETE, 1, 10, "r")  # noqa: E731
    for i in range(3):
        await bot.nuke.handle(h(i))
    made = g.create_role.await_args.kwargs
    assert made["permissions"].send_messages and not made["permissions"].administrator and not made["permissions"].ban_members
    assert bot.structure.role_remap(g.id)[10] == 7000


def test_sanitize_and_legacy_snapshot_formats():
    safe, withheld = sanitize_role_perms(discord.Permissions(administrator=True, send_messages=True).value)
    assert "administrator" in withheld and discord.Permissions(safe).send_messages
    legacy_ch = ChannelSpec.from_dict({"name": "general", "type": 0, "parent": "Text", "topic": "hi", "nsfw": False, "slowmode": 5})
    assert legacy_ch.category_name == "Text" and legacy_ch.slowmode == 5 and legacy_ch.overwrites == []
    legacy_role = RoleSpec.from_dict({"name": "Mod", "color": 255, "hoist": True, "mentionable": False, "permissions": 8})
    assert legacy_role.colour == 255 and legacy_role.id == 0
    assert ChannelSpec.from_dict(json.loads(json.dumps(legacy_ch.to_dict()))) == legacy_ch
