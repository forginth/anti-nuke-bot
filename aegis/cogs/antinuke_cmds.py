"""/antinuke — configuration, whitelist roster, health check and snapshots."""
from __future__ import annotations

import json

import discord
from discord import app_commands
from discord.ext import commands

from aegis.core import embeds
from aegis.core.checks import AegisCheckFailure, bot_missing, wl_gate
from aegis.core.config import Action, Punish
from aegis.core.store import LEVEL_OWNER
from aegis.core.timeutil import from_ts
from aegis.engine.structure import restore_snapshot, snapshot_of
from aegis.ui.views import ConfirmView

ACTION_CHOICES = [app_commands.Choice(name=a.value.replace("_", " "), value=a.value) for a in Action]
PUNISH_CHOICES = [app_commands.Choice(name=p.value, value=p.value) for p in Punish]
LEVEL_CHOICES = [
    app_commands.Choice(name="L1 · trusted (immune to the grid)", value=1),
    app_commands.Choice(name="L2 · admin (can configure)", value=2),
    app_commands.Choice(name="L3 · owner (controls the roster)", value=3),
]
REQUIRED_PERMS = dict(
    view_audit_log=True, ban_members=True, kick_members=True, manage_roles=True,
    manage_channels=True, manage_webhooks=True, moderate_members=True, manage_guild=True,
)


class AntinukeCmds(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot

    antinuke = app_commands.Group(name="antinuke", description="Anti-nuke grid control")
    whitelist = app_commands.Group(name="whitelist", description="Trust roster", parent=antinuke)
    snapshot = app_commands.Group(name="snapshot", description="Structure checkpoints", parent=antinuke)

    # ── status / toggles ────────────────────────────────────────
    @antinuke.command(name="status", description="Show the grid's current configuration")
    @wl_gate(1)
    async def status(self, itx: discord.Interaction) -> None:
        cfg = await self.bot.cfgs.get(itx.guild.id)
        rows = "\n".join(
            f"{a.value:<16} {cfg.thresholds[a.value][0]:>3}/{cfg.thresholds[a.value][1]:<5g}s → {cfg.punishments[a.value]}"
            for a in Action
        )
        emb = (embeds.ok if cfg.antinuke_enabled else embeds.warn)(
            f"ANTI-NUKE ─ {'ARMED' if cfg.antinuke_enabled else 'DISARMED'}", f"```\n{rows}\n```"
        )
        emb.add_field(name="security feed", value=f"<#{cfg.log_channel_id}>" if cfg.log_channel_id else "not set (`/logs set`)")
        emb.add_field(name="roster", value=f"{len(await self.bot.trust.entries(itx.guild.id))} entries")
        await itx.response.send_message(embed=emb, ephemeral=True)

    @antinuke.command(name="enable", description="Arm the anti-nuke grid")
    @wl_gate(2)
    async def enable(self, itx: discord.Interaction) -> None:
        async with self.bot.cfgs.edit(itx.guild.id) as cfg:
            cfg.antinuke_enabled = True
        await itx.response.send_message(embed=embeds.ok("GRID ARMED"), ephemeral=True)

    @antinuke.command(name="disable", description="Disarm the anti-nuke grid (asks for confirmation)")
    @wl_gate(2)
    async def disable(self, itx: discord.Interaction) -> None:
        view = ConfirmView(itx.user.id, confirm_label="DISARM")
        await itx.response.send_message(
            embed=embeds.warn("DISARM GRID?", "Nuke vectors will no longer be punished or rolled back."), view=view, ephemeral=True)
        view.message = await itx.original_response()
        await view.wait()
        if view.value:
            async with self.bot.cfgs.edit(itx.guild.id) as cfg:
                cfg.antinuke_enabled = False
            await itx.followup.send(embed=embeds.warn("GRID DISARMED"), ephemeral=True)

    @antinuke.command(name="threshold", description="Set a vector's trip-wire (events within a time window)")
    @app_commands.choices(action=ACTION_CHOICES)
    @wl_gate(2)
    async def threshold(self, itx: discord.Interaction, action: app_commands.Choice[str],
                        count: app_commands.Range[int, 1, 100], window: app_commands.Range[float, 1, 600]) -> None:
        async with self.bot.cfgs.edit(itx.guild.id) as cfg:
            cfg.thresholds[action.value] = (count, float(window))
        await itx.response.send_message(
            embed=embeds.ok("TRIP-WIRE SET", f"`{action.value}` → `{count}` events / `{window:g}s`"), ephemeral=True)

    @antinuke.command(name="punish", description="Set the response to a vector")
    @app_commands.choices(action=ACTION_CHOICES, response=PUNISH_CHOICES)
    @wl_gate(2)
    async def punish(self, itx: discord.Interaction, action: app_commands.Choice[str], response: app_commands.Choice[str]) -> None:
        async with self.bot.cfgs.edit(itx.guild.id) as cfg:
            cfg.punishments[action.value] = response.value
        await itx.response.send_message(
            embed=embeds.ok("RESPONSE SET", f"`{action.value}` → **{response.value}**"), ephemeral=True)

    @antinuke.command(name="health", description="Check that I have the permissions and rank the grid needs")
    @wl_gate(1)
    async def health(self, itx: discord.Interaction) -> None:
        guild, cfg = itx.guild, await self.bot.cfgs.get(itx.guild.id)
        missing = bot_missing(guild, **REQUIRED_PERMS)
        above = [r for r in guild.roles if not r.managed and not r.is_default() and guild.me and r > guild.me.top_role]
        feed = guild.get_channel(cfg.log_channel_id) if cfg.log_channel_id else None
        lines = [
            ("permissions", not missing, "all present" if not missing else "missing: " + ", ".join(missing)),
            ("role rank", not above, "no unmanaged role outranks me" if not above
             else f"{len(above)} role(s) outrank me — move my role to the top"),
            ("security feed", feed is not None, f"#{feed.name}" if feed else "not set — use `/logs set`"),
            ("armed", cfg.antinuke_enabled, "grid armed" if cfg.antinuke_enabled else "grid disarmed"),
        ]
        good = all(ok for _, ok, _ in lines)
        emb = (embeds.ok if good else embeds.warn)("GRID HEALTH", "\n".join(f"{'✅' if ok else '⚠️'} **{n}** — {d}" for n, ok, d in lines))
        await itx.response.send_message(embed=emb, ephemeral=True)

    # ── whitelist ───────────────────────────────────────────────
    @whitelist.command(name="add", description="Add or update a roster entry")
    @app_commands.choices(level=LEVEL_CHOICES)
    @wl_gate(3)
    async def wl_add(self, itx: discord.Interaction, user: discord.User, level: app_commands.Choice[int]) -> None:
        held = await self.bot.trust.level(itx.guild, itx.user.id)
        if level.value >= 3 and held < LEVEL_OWNER:
            raise AegisCheckFailure("Only the server owner can grant **L3** — it controls the roster itself.")
        if await self.bot.trust.level(itx.guild, user.id) >= 3 and held < LEVEL_OWNER:
            raise AegisCheckFailure("Only the server owner can change an L3 entry.")
        await self.bot.trust.grant(itx.guild.id, user.id, level.value, itx.user.id)
        await itx.response.send_message(embed=embeds.ok("ROSTER UPDATED", f"{user.mention} → **L{level.value}**"), ephemeral=True)

    @whitelist.command(name="remove", description="Remove a roster entry")
    @wl_gate(3)
    async def wl_remove(self, itx: discord.Interaction, user: discord.User) -> None:
        held = await self.bot.trust.level(itx.guild, itx.user.id)
        if (await self.bot.trust.entries(itx.guild.id)).get(user.id, 0) >= 3 and held < LEVEL_OWNER:
            raise AegisCheckFailure("Only the server owner can remove an L3 entry.")
        removed = await self.bot.trust.revoke(itx.guild.id, user.id)
        await itx.response.send_message(
            embed=embeds.ok("ROSTER UPDATED", f"{user.mention} removed.") if removed else embeds.warn("NOT ON ROSTER", user.mention),
            ephemeral=True)

    @whitelist.command(name="list", description="Show the roster")
    @wl_gate(1)
    async def wl_list(self, itx: discord.Interaction) -> None:
        entries = await self.bot.trust.entries(itx.guild.id)
        body = "\n".join(f"`L{lvl}` <@{uid}>" for uid, lvl in sorted(entries.items(), key=lambda kv: -kv[1])) or "empty — only the server owner is immune"
        await itx.response.send_message(embed=embeds.info("TRUST ROSTER", body), ephemeral=True)

    # ── snapshots ───────────────────────────────────────────────
    @snapshot.command(name="create", description="Checkpoint roles and channels (incl. permission overwrites)")
    @wl_gate(2)
    async def snap_create(self, itx: discord.Interaction) -> None:
        data = snapshot_of(itx.guild)
        await self.bot.db.save_snapshot(itx.guild.id, json.dumps(data))
        await itx.response.send_message(
            embed=embeds.ok("CHECKPOINT SAVED", f"`{len(data['roles'])}` roles · `{len(data['channels'])}` channels"), ephemeral=True)

    @snapshot.command(name="info", description="Show the latest checkpoint")
    @wl_gate(1)
    async def snap_info(self, itx: discord.Interaction) -> None:
        row = await self.bot.db.latest_snapshot(itx.guild.id)
        if row is None:
            raise AegisCheckFailure("No checkpoint yet — run `/antinuke snapshot create`.")
        data = json.loads(row["data"])
        await itx.response.send_message(embed=embeds.info(
            "LATEST CHECKPOINT",
            f"taken {discord.utils.format_dt(from_ts(row['created_at']), 'R')}\n`{len(data.get('roles', []))}` roles · `{len(data.get('channels', []))}` channels"),
            ephemeral=True)

    @snapshot.command(name="restore", description="Re-create roles/channels missing since the latest checkpoint")
    @wl_gate(3)
    async def snap_restore(self, itx: discord.Interaction) -> None:
        row = await self.bot.db.latest_snapshot(itx.guild.id)
        if row is None:
            raise AegisCheckFailure("No checkpoint to restore from.")
        view = ConfirmView(itx.user.id, confirm_label="RESTORE")
        await itx.response.send_message(
            embed=embeds.warn("RESTORE CHECKPOINT?", "Missing roles and channels are re-created. Existing ones are not touched."),
            view=view, ephemeral=True)
        view.message = await itx.original_response()
        await view.wait()
        if not view.value:
            return
        await itx.followup.send(embed=embeds.info("RESTORING…"), ephemeral=True)
        roles, chans, failed = await restore_snapshot(itx.guild, json.loads(row["data"]), reason=f"[AEGIS] checkpoint restore by {itx.user}")
        await itx.followup.send(embed=embeds.ok(
            "CHECKPOINT RESTORED", f"roles `{roles}` · channels `{chans}` · failures `{failed}`\nDangerous role permissions are never re-granted."),
            ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(AntinukeCmds(bot))
