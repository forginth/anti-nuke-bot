"""Raid guard — join-wave detection, account-age gate, auto-expiring raid mode, /panic."""
from __future__ import annotations

import logging
import time
from collections import deque
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from aegis.core import embeds
from aegis.core.checks import wl_gate
from aegis.core.config import AGE_ACTIONS, RAID_ACTIONS
from aegis.core.modutils import lock_keys
from aegis.core.timeutil import utcnow
from aegis.engine.filters import name_stem
from aegis.engine.lockdown import release, seal

log = logging.getLogger("aegis.raid")
HIGHEST = discord.VerificationLevel.highest


class RaidGuard(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self._joins: dict[int, deque[tuple[float, int, str]]] = {}

    async def cog_load(self) -> None:
        self.expire.start()

    async def cog_unload(self) -> None:
        self.expire.cancel()

    # ── join intake ─────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        guild, bot = member.guild, self.bot
        cfg = await bot.cfgs.get(guild.id)
        now = time.monotonic()
        dq = self._joins.setdefault(guild.id, deque(maxlen=500))
        while dq and now - dq[0][0] > 600:
            dq.popleft()
        stem = name_stem(member.name)
        dq.append((now, member.id, stem))
        age = (utcnow() - member.created_at).days
        flags = []
        if len(stem) >= 3 and sum(1 for *_, s in dq if s == stem) >= 3:
            flags.append("clone-pattern name")
        if member.avatar is None:
            flags.append("default avatar")
        young = cfg.min_account_age_days and age < cfg.min_account_age_days
        if young:
            flags.append(f"account {age}d old (< {cfg.min_account_age_days}d)")

        emb = embeds.info("▸ MEMBER JOINED", f"{member.mention} · `{member.id}`")
        emb.add_field(name="account age", value=f"{age}d")
        emb.add_field(name="flags", value=", ".join(flags) or "none")
        await bot.send_feed(guild, emb, "join")

        trusted = await bot.trust.is_trusted(guild, member.id)
        if young and cfg.young_action != "none" and not trusted:
            await self._act(member, cfg.young_action, f"[AEGIS] account-age gate ({age}d < {cfg.min_account_age_days}d)")
            return

        wave = [uid for t, uid, _ in dq if now - t <= cfg.raid_window]
        live = cfg.raid_until > time.time()
        if len(wave) >= cfg.raid_joins or live:
            await self._raid(guild, cfg, wave if not live else [member.id], new=not live)

    async def _raid(self, guild: discord.Guild, cfg, ids: list[int], *, new: bool) -> None:
        bot = self.bot
        if new:
            prev = guild.verification_level.value
            bump = cfg.raid_lockdown and not cfg.panic_mode and guild.verification_level is not HIGHEST
            async with bot.cfgs.edit(guild.id) as draft:
                draft.raid_until = time.time() + draft.raid_mode_minutes * 60
                if bump:
                    draft.raid_prev_verification = prev
            if bump:
                try:
                    await guild.edit(verification_level=HIGHEST, reason="[AEGIS] raid mode")
                except discord.HTTPException:
                    log.warning("could not raise verification in %s", guild.id)
            emb = embeds.danger("▚ RAID MODE ENGAGED", f"`{len(ids)}` joins inside `{cfg.raid_window:g}s`")
            emb.add_field(name="response", value=f"verification {'raised' if bump else 'unchanged'} · member action `{cfg.raid_action}`"
                          f"\nauto-expires in `{cfg.raid_mode_minutes}m` without a new wave")
            await bot.send_security_log(guild, emb)
            await bot.alert_owners(guild, emb)
        else:  # still raiding — keep the mode alive
            async with bot.cfgs.edit(guild.id) as draft:
                draft.raid_until = time.time() + draft.raid_mode_minutes * 60
        if cfg.raid_action != "none":
            for uid in ids:
                member = guild.get_member(uid)
                if member and not await bot.trust.is_trusted(guild, uid):
                    await self._act(member, cfg.raid_action, "[AEGIS] raid mode")

    async def _act(self, member: discord.Member, action: str, reason: str) -> None:
        try:
            if action == "ban":
                await member.ban(reason=reason, delete_message_seconds=3600)
            elif action == "kick":
                await member.kick(reason=reason)
            elif action == "timeout":
                await member.timeout(timedelta(hours=1), reason=reason)
        except discord.HTTPException as exc:
            log.warning("raid action %s on %s failed: %s", action, member.id, exc)

    # ── raid expiry ─────────────────────────────────────────────
    @tasks.loop(seconds=30)
    async def expire(self) -> None:
        for guild in self.bot.guilds:
            cfg = await self.bot.cfgs.get(guild.id)
            if cfg.raid_until and time.time() > cfg.raid_until:
                await self.end_raid(guild)

    @expire.before_loop
    async def _wait(self) -> None:
        await self.bot.wait_until_ready()

    async def end_raid(self, guild: discord.Guild) -> bool:
        cfg = await self.bot.cfgs.get(guild.id)
        prev = cfg.raid_prev_verification
        async with self.bot.cfgs.edit(guild.id) as draft:
            draft.raid_until, draft.raid_prev_verification = 0.0, None
        restored = False
        # Only undo our own bump — never override a level an admin changed meanwhile, or panic's.
        if prev is not None and not cfg.panic_mode and guild.verification_level is HIGHEST:
            try:
                await guild.edit(verification_level=discord.VerificationLevel(prev), reason="[AEGIS] raid mode ended")
                restored = True
            except discord.HTTPException:
                log.warning("could not restore verification in %s", guild.id)
        await self.bot.send_security_log(guild, embeds.ok("RAID MODE ENDED", "verification level restored" if restored else "no verification change needed"))
        return True

    # ── /raidguard ──────────────────────────────────────────────
    raidguard = app_commands.Group(name="raidguard", description="Raid guard control")

    @raidguard.command(name="status", description="Show raid guard settings")
    @wl_gate(1)
    async def status(self, itx: discord.Interaction) -> None:
        c = await self.bot.cfgs.get(itx.guild.id)
        live = c.raid_until > time.time()
        emb = (embeds.danger if live else embeds.info)("RAID GUARD", "🔴 raid mode LIVE" if live else "🟢 quiet")
        emb.add_field(name="wave trigger", value=f"`{c.raid_joins}` joins / `{c.raid_window:g}s`")
        emb.add_field(name="member action", value=f"`{c.raid_action}`")
        emb.add_field(name="lockdown", value="raise verification" if c.raid_lockdown else "off")
        emb.add_field(name="auto-expiry", value=f"`{c.raid_mode_minutes}m`")
        emb.add_field(name="age gate", value=f"`{c.min_account_age_days}d` → `{c.young_action}`" if c.min_account_age_days else "off")
        await itx.response.send_message(embed=emb, ephemeral=True)

    @raidguard.command(name="sensitivity", description="Joins within a window that count as a raid wave")
    @wl_gate(2)
    async def sensitivity(self, itx: discord.Interaction, joins: app_commands.Range[int, 2, 500], window: app_commands.Range[float, 2, 600]) -> None:
        async with self.bot.cfgs.edit(itx.guild.id) as c:
            c.raid_joins, c.raid_window = joins, float(window)
        await itx.response.send_message(embed=embeds.ok("WAVE TRIGGER SET", f"`{joins}` joins / `{window:g}s`"), ephemeral=True)

    @raidguard.command(name="response", description="What to do while raid mode is live")
    @app_commands.choices(member_action=[app_commands.Choice(name=a, value=a) for a in RAID_ACTIONS])
    @wl_gate(2)
    async def response(self, itx: discord.Interaction, member_action: app_commands.Choice[str],
                       raise_verification: bool = True, expire_minutes: app_commands.Range[int, 1, 240] = 10) -> None:
        async with self.bot.cfgs.edit(itx.guild.id) as c:
            c.raid_action, c.raid_lockdown, c.raid_mode_minutes = member_action.value, raise_verification, expire_minutes
        await itx.response.send_message(embed=embeds.ok("RAID RESPONSE SET", f"action `{member_action.value}` · verification {'raised' if raise_verification else 'untouched'} · expiry `{expire_minutes}m`"), ephemeral=True)

    @raidguard.command(name="agegate", description="Act on accounts younger than N days (0 = off)")
    @app_commands.choices(action=[app_commands.Choice(name=a, value=a) for a in AGE_ACTIONS])
    @wl_gate(2)
    async def agegate(self, itx: discord.Interaction, days: app_commands.Range[int, 0, 365], action: app_commands.Choice[str]) -> None:
        async with self.bot.cfgs.edit(itx.guild.id) as c:
            c.min_account_age_days, c.young_action = days, action.value
        await itx.response.send_message(embed=embeds.ok("AGE GATE SET", f"`{days}d` → `{action.value}`"), ephemeral=True)

    @raidguard.command(name="end", description="End raid mode now and restore verification")
    @wl_gate(2)
    async def end(self, itx: discord.Interaction) -> None:
        await itx.response.defer(ephemeral=True)
        if (await self.bot.cfgs.get(itx.guild.id)).raid_until <= 0:
            await itx.followup.send(embed=embeds.warn("NO RAID IN PROGRESS"), ephemeral=True)
            return
        await self.end_raid(itx.guild)
        await itx.followup.send(embed=embeds.ok("RAID MODE ENDED"), ephemeral=True)

    # ── /panic ──────────────────────────────────────────────────
    panic = app_commands.Group(name="panic", description="Emergency server lockdown")

    @panic.command(name="on", description="Seal every channel and raise verification to maximum")
    @wl_gate(2)
    async def panic_on(self, itx: discord.Interaction) -> None:
        await itx.response.defer(ephemeral=True)
        guild, cfg = itx.guild, await self.bot.cfgs.get(itx.guild.id)
        if cfg.panic_mode:
            await itx.followup.send(embed=embeds.warn("PANIC ALREADY ACTIVE"), ephemeral=True)
            return
        sealed, failed = await seal(self.bot, guild, [c for c in guild.channels if lock_keys(c)], f"[AEGIS] panic by {itx.user}")
        prev = cfg.raid_prev_verification if cfg.raid_prev_verification is not None else guild.verification_level.value
        async with self.bot.cfgs.edit(guild.id) as draft:
            draft.panic_mode, draft.panic_prev_verification = True, prev
        try:
            await guild.edit(verification_level=HIGHEST, reason="[AEGIS] panic")
            note = "verification maxed"
        except discord.HTTPException:
            note = "verification NOT changed (missing Manage Server)"
        emb = embeds.danger("▚ PANIC ENGAGED", f"`{sealed}` channels sealed · `{len(failed)}` failed · {note}\nUse `/panic off` to restore everything exactly as it was.")
        await itx.followup.send(embed=emb, ephemeral=True)
        await self.bot.send_security_log(guild, emb)

    @panic.command(name="off", description="Lift panic: restore each channel and the verification level")
    @wl_gate(2)
    async def panic_off(self, itx: discord.Interaction) -> None:
        await itx.response.defer(ephemeral=True)
        guild, cfg = itx.guild, await self.bot.cfgs.get(itx.guild.id)
        restored, failed = await release(self.bot, guild, None, f"[AEGIS] panic lifted by {itx.user}")
        note = ""
        if cfg.panic_prev_verification is not None:  # `is not None`: level 0 (none) is a valid value to restore
            try:
                await guild.edit(verification_level=discord.VerificationLevel(cfg.panic_prev_verification), reason="[AEGIS] panic lifted")
                note = " · verification restored"
            except discord.HTTPException:
                note = " · verification NOT restored (missing Manage Server)"
        async with self.bot.cfgs.edit(guild.id) as draft:
            draft.panic_mode, draft.panic_prev_verification = False, None
        emb = (embeds.warn if failed else embeds.ok)("PANIC LIFTED", f"`{restored}` channels restored · `{len(failed)}` failed (retry with `/unlock`){note}")
        await itx.followup.send(embed=emb, ephemeral=True)
        await self.bot.send_security_log(guild, emb)


async def setup(bot) -> None:
    await bot.add_cog(RaidGuard(bot))
