"""Moderation suite — every action is rank-checked against the *invoking moderator*, logged as a case."""
from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from aegis.core import embeds
from aegis.core.checks import AegisCheckFailure, bot_missing, mod_gate
from aegis.core.modutils import gather_bounded, hierarchy_block, role_block
from aegis.core.timeutil import clamp_timeout, humanize, parse_duration
from aegis.engine.lockdown import release, seal

DURATIONS = ["60s", "5m", "10m", "1h", "6h", "1d", "3d", "7d", "28d"]


class Moderation(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot

    # ── helpers ─────────────────────────────────────────────────
    def _block(self, itx: discord.Interaction, target: discord.Member, verb: str, **bot_perms: bool) -> None:
        """Raise a user-facing error unless the invoker may act on ``target`` and the bot can too."""
        if (why := hierarchy_block(itx.guild, itx.user, target)):
            raise AegisCheckFailure(f"Cannot {verb}: {why}.")
        if (missing := bot_missing(itx.guild, **bot_perms)):
            raise AegisCheckFailure(f"I lack **{', '.join(missing)}**.")

    async def _record(self, itx: discord.Interaction, kind: str, user_id: int, reason: str, duration: str = "") -> int:
        no = await self.bot.db.add_case(itx.guild.id, kind, user_id, itx.user.id, reason, duration)
        emb = embeds.info(f"▸ {kind.upper()} · case #{no}", f"<@{user_id}> by {itx.user.mention}")
        emb.add_field(name="reason", value=embeds.safe_text(reason, 900), inline=False)
        await self.bot.send_security_log(itx.guild, emb)
        return no

    async def _dm(self, user: discord.abc.User, guild: discord.Guild, verb: str, reason: str) -> None:
        if not (await self.bot.cfgs.get(guild.id)).dm_on_action:
            return
        try:
            await user.send(embed=embeds.warn(f"{verb} in {guild.name}", embeds.safe_text(reason, 900)))
        except discord.HTTPException:
            pass  # DMs closed

    def _done(self, title: str, case: int, extra: str = "") -> discord.Embed:
        return embeds.ok(title, f"case `#{case}`{extra}")

    @staticmethod
    def _uid(user: discord.User | None, user_id: str | None) -> int:
        if user:
            return user.id
        if user_id and user_id.strip().isdigit():
            return int(user_id.strip())
        raise AegisCheckFailure("Pick a user or give a numeric `user_id`.")

    # ── bans ────────────────────────────────────────────────────
    @app_commands.command(name="ban", description="Ban a user")
    @mod_gate(ban_members=True)
    async def ban(self, itx: discord.Interaction, user: discord.User, reason: str = "no reason given",
                  delete_days: app_commands.Range[int, 0, 7] = 0) -> None:
        member = itx.guild.get_member(user.id)
        if member:
            self._block(itx, member, "ban", ban_members=True)
            await self._dm(member, itx.guild, "Banned", reason)
        elif user.id == itx.user.id or user.id == itx.guild.owner_id:
            raise AegisCheckFailure("Cannot ban that user.")
        await itx.guild.ban(user, reason=f"{itx.user} · {reason}", delete_message_seconds=delete_days * 86400)
        await itx.response.send_message(embed=self._done("BANNED", await self._record(itx, "ban", user.id, reason)), ephemeral=True)

    @app_commands.command(name="softban", description="Ban + unban to purge a day of messages")
    @mod_gate(ban_members=True)
    async def softban(self, itx: discord.Interaction, member: discord.Member, reason: str = "no reason given") -> None:
        self._block(itx, member, "softban", ban_members=True)
        await self._dm(member, itx.guild, "Softbanned", reason)
        await itx.guild.ban(member, reason=f"softban · {itx.user} · {reason}", delete_message_seconds=86400)
        await itx.guild.unban(member, reason="softban release")
        await itx.response.send_message(embed=self._done("SOFTBANNED", await self._record(itx, "softban", member.id, reason)), ephemeral=True)

    @app_commands.command(name="massban", description="Ban up to 25 users by ID (space/comma separated)")
    @mod_gate(ban_members=True)
    async def massban(self, itx: discord.Interaction, ids: str, reason: str = "mass ban") -> None:
        targets = list(dict.fromkeys(int(t) for t in ids.replace(",", " ").split() if t.isdigit()))[:25]
        if not targets:
            raise AegisCheckFailure("No valid IDs found.")
        if (missing := bot_missing(itx.guild, ban_members=True)):
            raise AegisCheckFailure(f"I lack **{', '.join(missing)}**.")
        await itx.response.defer(ephemeral=True)
        skipped = []
        allowed = []
        for uid in targets:
            member = itx.guild.get_member(uid)
            if (member and hierarchy_block(itx.guild, itx.user, member)) or uid == itx.guild.owner_id:
                skipped.append(uid)  # rank check applies to every target, not just single bans
            else:
                allowed.append(uid)
        results = await gather_bounded(lambda u: itx.guild.ban(discord.Object(id=u), reason=f"massban · {itx.user} · {reason}"), allowed, 4)
        done = [u for u, r in zip(allowed, results) if not isinstance(r, BaseException)]
        for uid in done:
            await self.bot.db.add_case(itx.guild.id, "ban", uid, itx.user.id, f"massban · {reason}")
        await itx.followup.send(embed=embeds.ok("MASSBAN COMPLETE", f"banned `{len(done)}` · failed `{len(allowed) - len(done)}` · skipped by rank `{len(skipped)}`"), ephemeral=True)
        await self.bot.send_security_log(itx.guild, embeds.info("▸ MASSBAN", f"{itx.user.mention} banned `{len(done)}` user(s)\n{embeds.safe_text(reason, 500)}"))

    @app_commands.command(name="unban", description="Unban a user by ID")
    @mod_gate(ban_members=True)
    async def unban(self, itx: discord.Interaction, user_id: str, reason: str = "no reason given") -> None:
        uid = self._uid(None, user_id)
        try:
            await itx.guild.unban(discord.Object(id=uid), reason=f"{itx.user} · {reason}")
        except discord.NotFound:
            raise AegisCheckFailure("That user is not banned.") from None
        await itx.response.send_message(embed=self._done("UNBANNED", await self._record(itx, "unban", uid, reason)), ephemeral=True)

    # ── kick / timeout ──────────────────────────────────────────
    @app_commands.command(name="kick", description="Kick a member")
    @mod_gate(kick_members=True)
    async def kick(self, itx: discord.Interaction, member: discord.Member, reason: str = "no reason given") -> None:
        self._block(itx, member, "kick", kick_members=True)
        await self._dm(member, itx.guild, "Kicked", reason)
        await member.kick(reason=f"{itx.user} · {reason}")
        await itx.response.send_message(embed=self._done("KICKED", await self._record(itx, "kick", member.id, reason)), ephemeral=True)

    @app_commands.command(name="timeout", description="Time a member out (e.g. 10m, 2h, 1d12h — max 28d)")
    @mod_gate(moderate_members=True)
    async def timeout(self, itx: discord.Interaction, member: discord.Member, duration: str, reason: str = "no reason given") -> None:
        td = parse_duration(duration)
        if td is None:
            raise AegisCheckFailure("Bad duration — try `30m`, `2h`, `1d12h`.")
        td = clamp_timeout(td)
        self._block(itx, member, "timeout", moderate_members=True)
        await self._dm(member, itx.guild, f"Timed out ({humanize(td)})", reason)
        await member.timeout(td, reason=f"{itx.user} · {reason}")
        await itx.response.send_message(embed=self._done("TIMED OUT", await self._record(itx, "timeout", member.id, reason, humanize(td)), f" · `{humanize(td)}`"), ephemeral=True)

    @timeout.autocomplete("duration")
    async def _dur_ac(self, _itx: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=d, value=d) for d in DURATIONS if current.lower() in d][:25]

    @app_commands.command(name="untimeout", description="Remove a member's timeout")
    @mod_gate(moderate_members=True)
    async def untimeout(self, itx: discord.Interaction, member: discord.Member, reason: str = "no reason given") -> None:
        self._block(itx, member, "untimeout", moderate_members=True)
        await member.timeout(None, reason=f"{itx.user} · {reason}")
        await itx.response.send_message(embed=self._done("TIMEOUT LIFTED", await self._record(itx, "untimeout", member.id, reason)), ephemeral=True)

    # ── warnings ────────────────────────────────────────────────
    @app_commands.command(name="warn", description="Warn a member")
    @mod_gate(moderate_members=True)
    async def warn(self, itx: discord.Interaction, member: discord.Member, reason: str) -> None:
        self._block(itx, member, "warn")
        _, total = await self.bot.db.add_warn(itx.guild.id, member.id, itx.user.id, reason)
        await self._dm(member, itx.guild, f"Warning #{total}", reason)
        no = await self._record(itx, "warn", member.id, reason)
        note = "\n⚠ repeat offender — consider `/timeout` or `/kick`" if total >= 3 else ""
        await itx.response.send_message(embed=self._done("WARNED", no, f" · total warnings `{total}`{note}"), ephemeral=True)

    @app_commands.command(name="warnings", description="List a user's warnings")
    @mod_gate(moderate_members=True)
    async def warnings(self, itx: discord.Interaction, user: discord.User | None = None, user_id: str | None = None) -> None:
        uid = self._uid(user, user_id)
        rows = await self.bot.db.list_warns(itx.guild.id, uid)
        body = "\n".join(f"`#{r['id']}` <t:{int(r['created_at'])}:d> by <@{r['moderator_id']}> — {embeds.safe_text(r['reason'], 120)}" for r in rows)
        await itx.response.send_message(embed=embeds.info(f"WARNINGS ─ {uid}", body or "clean record"), ephemeral=True)

    @app_commands.command(name="delwarn", description="Delete one warning by its ID")
    @mod_gate(moderate_members=True)
    async def delwarn(self, itx: discord.Interaction, warn_id: int) -> None:
        ok = await self.bot.db.delete_warn(itx.guild.id, warn_id)
        await itx.response.send_message(embed=embeds.ok("WARNING DELETED") if ok else embeds.warn("NO SUCH WARNING"), ephemeral=True)

    @app_commands.command(name="clearwarnings", description="Delete all of a user's warnings")
    @mod_gate(moderate_members=True)
    async def clearwarnings(self, itx: discord.Interaction, user: discord.User | None = None, user_id: str | None = None) -> None:
        n = await self.bot.db.clear_warns(itx.guild.id, self._uid(user, user_id))
        await itx.response.send_message(embed=embeds.ok("WARNINGS CLEARED", f"`{n}` removed"), ephemeral=True)

    # ── channel tools ───────────────────────────────────────────
    @app_commands.command(name="purge", description="Delete up to N recent messages (optionally filtered)")
    @mod_gate(manage_messages=True)
    async def purge(self, itx: discord.Interaction, amount: app_commands.Range[int, 1, 500], user: discord.Member | None = None,
                    contains: str | None = None, bots_only: bool = False) -> None:
        channel = itx.channel
        if not hasattr(channel, "purge"):
            raise AegisCheckFailure("Cannot purge this channel type.")
        perms = channel.permissions_for(itx.guild.me)
        if not (perms.manage_messages and perms.read_message_history):
            raise AegisCheckFailure("I need **Manage Messages** and **Read Message History** here.")
        await itx.response.defer(ephemeral=True)
        needle = contains.lower() if contains else None
        filtered = bool(user or needle or bots_only)
        taken = 0

        def check(m: discord.Message) -> bool:
            nonlocal taken
            if taken >= amount or m.pinned:
                return False
            if (user and m.author.id != user.id) or (bots_only and not m.author.bot) or (needle and needle not in m.content.lower()):
                return False
            taken += 1
            self.bot.self_deleted.add(m.id)
            return True

        # slash commands leave no message behind, so there is no "+1" for the invocation
        await channel.purge(limit=min(amount * 5 + 50, 1000) if filtered else amount, check=check, reason=f"purge by {itx.user}")
        await itx.followup.send(embed=embeds.ok("PURGED", f"`{taken}` message(s) removed"), ephemeral=True)
        await self.bot.send_security_log(itx.guild, embeds.info("▸ PURGE", f"{itx.user.mention} removed `{taken}` message(s) in {channel.mention}"))

    @app_commands.command(name="slowmode", description="Set slowmode in seconds (0 = off)")
    @mod_gate(manage_channels=True)
    async def slowmode(self, itx: discord.Interaction, seconds: app_commands.Range[int, 0, 21600], channel: discord.TextChannel | None = None) -> None:
        channel = channel or itx.channel
        if not isinstance(channel, discord.TextChannel):
            raise AegisCheckFailure("Slowmode works on text channels.")
        await channel.edit(slowmode_delay=seconds, reason=f"slowmode by {itx.user}")
        await itx.response.send_message(embed=embeds.ok("SLOWMODE", f"{channel.mention} → `{seconds}s`"), ephemeral=True)

    @app_commands.command(name="lock", description="Lock a channel for @everyone (restorable exactly with /unlock)")
    @mod_gate(manage_channels=True)
    async def lock(self, itx: discord.Interaction, channel: discord.TextChannel | discord.VoiceChannel | None = None, reason: str = "locked") -> None:
        channel = channel or itx.channel
        await itx.response.defer(ephemeral=True)
        done, failed = await seal(self.bot, itx.guild, [channel], f"{itx.user} · {reason}")
        await itx.followup.send(embed=embeds.ok("LOCKED", channel.mention) if done and not failed else embeds.danger("LOCK FAILED", "Unsupported channel or I lack **Manage Channels** there."), ephemeral=True)

    @app_commands.command(name="unlock", description="Restore a channel locked with /lock or /panic")
    @mod_gate(manage_channels=True)
    async def unlock(self, itx: discord.Interaction, channel: discord.TextChannel | discord.VoiceChannel | None = None) -> None:
        channel = channel or itx.channel
        await itx.response.defer(ephemeral=True)
        cfg = await self.bot.cfgs.get(itx.guild.id)
        if channel.id not in cfg.locked_channels:
            await itx.followup.send(embed=embeds.warn("NOT LOCKED BY AEGIS", "I only restore channels I locked — your own permission setup is never touched."), ephemeral=True)
            return
        done, _ = await release(self.bot, itx.guild, [channel.id], f"unlock by {itx.user}")
        await itx.followup.send(embed=embeds.ok("UNLOCKED", channel.mention) if done else embeds.danger("UNLOCK FAILED", "Check my **Manage Channels** permission."), ephemeral=True)

    # ── roles & nicknames ───────────────────────────────────────
    role = app_commands.Group(name="role", description="Give or remove roles")

    async def _role_change(self, itx: discord.Interaction, member: discord.Member, role: discord.Role, add: bool) -> None:
        # the invoker's rank applies — the bot must never be a way around it
        if (why := role_block(itx.guild, itx.user, role)):
            raise AegisCheckFailure(f"Cannot change that role: {why}.")
        self._block(itx, member, "edit roles for", manage_roles=True)
        reason = f"{itx.user} · role {'add' if add else 'remove'}"
        await (member.add_roles if add else member.remove_roles)(role, reason=reason)
        await itx.response.send_message(embed=embeds.ok("ROLE " + ("GRANTED" if add else "REMOVED"), f"{role.mention} → {member.mention}"), ephemeral=True)

    @role.command(name="add", description="Give a role")
    @mod_gate(manage_roles=True)
    async def role_add(self, itx: discord.Interaction, member: discord.Member, role: discord.Role) -> None:
        await self._role_change(itx, member, role, True)

    @role.command(name="remove", description="Take a role away")
    @mod_gate(manage_roles=True)
    async def role_remove(self, itx: discord.Interaction, member: discord.Member, role: discord.Role) -> None:
        await self._role_change(itx, member, role, False)

    @app_commands.command(name="nickname", description="Change or reset a member's nickname")
    @mod_gate(manage_nicknames=True)
    async def nickname(self, itx: discord.Interaction, member: discord.Member, nick: app_commands.Range[str, 1, 32] | None = None) -> None:
        self._block(itx, member, "rename", manage_nicknames=True)
        await member.edit(nick=nick, reason=f"nickname by {itx.user}")
        await itx.response.send_message(embed=embeds.ok("NICKNAME", f"{member.mention} → `{nick or 'reset'}`"), ephemeral=True)

    # ── cases ───────────────────────────────────────────────────
    case = app_commands.Group(name="case", description="Case files")

    @case.command(name="view", description="Show one case")
    @mod_gate(moderate_members=True)
    async def case_view(self, itx: discord.Interaction, number: int) -> None:
        row = await self.bot.db.get_case(itx.guild.id, number)
        if row is None:
            raise AegisCheckFailure("No such case.")
        await itx.response.send_message(embed=embeds.case_embed(row, itx.guild), ephemeral=True)

    @case.command(name="list", description="Recent cases, optionally for one user")
    @mod_gate(moderate_members=True)
    async def case_list(self, itx: discord.Interaction, user: discord.User | None = None, user_id: str | None = None) -> None:
        uid = self._uid(user, user_id) if (user or user_id) else None
        rows = await self.bot.db.list_cases(itx.guild.id, uid, 10)
        body = "\n".join(f"`#{r['case_no']}` **{r['kind']}** <@{r['user_id']}> — {embeds.safe_text(r['reason'], 70)}" for r in rows)
        await itx.response.send_message(embed=embeds.info("CASE FILES", body or "no cases"), ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(Moderation(bot))
