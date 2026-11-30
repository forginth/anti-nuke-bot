"""Automod — invites, links, word filter, mention/emoji/caps limits, spam velocity & duplicates."""
from __future__ import annotations

import logging
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from aegis.core import embeds
from aegis.core.checks import AegisCheckFailure, wl_gate
from aegis.engine.filters import (
    SpamTracker, caps_ratio, content_key, count_emojis, extract_hosts, find_invite_codes,
    host_allowed, normalize_domain, word_filter_for,
)

log = logging.getLogger("aegis.automod")


class AutoMod(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self.spam = SpamTracker()
        self._own_invites: dict[str, bool] = {}

    async def cog_load(self) -> None:
        self.cleanup.start()

    async def cog_unload(self) -> None:
        self.cleanup.cancel()

    @tasks.loop(minutes=2)
    async def cleanup(self) -> None:
        self.spam.prune()

    # ── intake ──────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        await self._inspect(message, track=True)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if before.content != after.content:
            await self._inspect(after, track=False)

    async def _exempt(self, message: discord.Message, cfg) -> bool:
        author = message.author
        if message.guild is None or author.bot or message.webhook_id or not isinstance(author, discord.Member):
            return True
        p = author.guild_permissions
        if p.administrator or p.manage_messages or p.manage_guild:
            return True
        if message.channel.id in cfg.automod_ignored_channels or any(r.id in cfg.automod_ignored_roles for r in author.roles):
            return True
        return await self.bot.trust.is_trusted(message.guild, author.id)

    async def _is_own_invite(self, guild: discord.Guild, code: str) -> bool:
        if code not in self._own_invites:
            try:
                inv = await self.bot.fetch_invite(code)
                self._own_invites[code] = bool(inv.guild and inv.guild.id == guild.id)
            except discord.HTTPException:
                self._own_invites[code] = False
            if len(self._own_invites) > 500:
                self._own_invites.clear()
        return self._own_invites[code]

    async def _violation(self, message: discord.Message, cfg, track: bool) -> tuple[str, str, bool] | None:
        """→ ``(rule, detail, whole_burst)`` for the first rule broken, else None."""
        text, guild, author = message.content, message.guild, message.author
        if track:
            self.spam.record(guild.id, author.id, message.channel.id, message.id, content_key(text))
        if cfg.anti_invite:
            for code in find_invite_codes(text):
                if not await self._is_own_invite(guild, code):
                    return "invite link", f"discord.gg/{code}", False
        if cfg.anti_link:
            for host in extract_hosts(text):
                if not host_allowed(host, cfg.link_allow):
                    return "link not on allow-list", host, False
        if cfg.badwords and (term := word_filter_for(cfg.badwords).match(text)):
            return "blocked term", f"matched `{term}`", False
        mentions = len(message.mentions) + len(message.role_mentions)
        if mentions > cfg.mention_limit:
            return "mention flood", f"{mentions} mentions (limit {cfg.mention_limit})", False
        if (n := count_emojis(text)) > cfg.max_emojis:
            return "emoji flood", f"{n} emojis (limit {cfg.max_emojis})", False
        if cfg.caps_percent and (r := caps_ratio(text)) is not None and r * 100 >= cfg.caps_percent:
            return "excessive caps", f"{r:.0%} capitals", False
        if track:
            fast = self.spam.velocity(guild.id, author.id, cfg.spam_window)
            if fast >= cfg.spam_messages:
                return "spam velocity", f"{fast} messages in {cfg.spam_window:g}s", True
            dup = self.spam.duplicates(guild.id, author.id, content_key(text))
            if dup >= cfg.dup_messages:
                return "duplicate spam", f"same message ×{dup}", True
        return None

    async def _inspect(self, message: discord.Message, *, track: bool) -> None:
        if message.guild is None:
            return
        cfg = await self.bot.cfgs.get(message.guild.id)
        if await self._exempt(message, cfg):
            return
        found = await self._violation(message, cfg, track)
        if found:
            await self._enforce(message, cfg, *found)

    # ── enforcement ─────────────────────────────────────────────
    async def _delete(self, channel_id: int, message_id: int, guild: discord.Guild) -> None:
        channel = guild.get_channel(channel_id) or guild.get_thread(channel_id)
        if channel is None:
            return
        self.bot.self_deleted.add(message_id)
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.HTTPException:
            pass  # already gone / not allowed

    async def _enforce(self, message: discord.Message, cfg, rule: str, detail: str, burst: bool) -> None:
        guild, author = message.guild, message.author
        targets = {(message.channel.id, message.id)}
        if burst:
            targets |= set(self.spam.recent(guild.id, author.id, max(cfg.spam_window, 10.0)))
            self.spam.clear(guild.id, author.id)
        for cid, mid in targets:
            await self._delete(cid, mid, guild)
        strikes = self.bot.tracker.hit((guild.id, "strike", author.id), cfg.strike_window)
        try:
            await message.channel.send(f"{author.mention} ⛔ blocked: **{rule}**.", delete_after=8)
        except discord.HTTPException:
            pass
        isolation = ""
        if strikes >= cfg.strike_limit:
            self.bot.tracker.reset((guild.id, "strike", author.id))
            try:
                await author.timeout(timedelta(minutes=cfg.strike_timeout_minutes), reason=f"[AEGIS] automod: {strikes} strikes")
                await self.bot.db.add_case(guild.id, "automod:timeout", author.id, self.bot.user.id, f"{strikes} strikes · last: {rule}", f"{cfg.strike_timeout_minutes}m")
                isolation = f"isolated for `{cfg.strike_timeout_minutes}m`"
            except discord.HTTPException:
                isolation = "⚠ isolation FAILED (target outranks me or I lack Moderate Members)"
        emb = embeds.warn("▸ FILTER HIT", f"{author.mention} in {message.channel.mention}")
        emb.add_field(name="rule", value=rule)
        emb.add_field(name="detail", value=embeds.safe_text(detail, 200))
        emb.add_field(name="strikes", value=f"`{strikes}/{cfg.strike_limit}`")
        if len(targets) > 1:
            emb.add_field(name="burst", value=f"`{len(targets)}` messages removed")
        if isolation:
            emb.add_field(name="action", value=isolation, inline=False)
        await self.bot.send_security_log(guild, emb)

    # ── /automod ────────────────────────────────────────────────
    automod = app_commands.Group(name="automod", description="Automod configuration")

    @automod.command(name="status", description="Show automod settings")
    @wl_gate(1)
    async def status(self, itx: discord.Interaction) -> None:
        c = await self.bot.cfgs.get(itx.guild.id)
        on = lambda b: "ON" if b else "off"  # noqa: E731
        emb = embeds.info("AUTOMOD")
        emb.add_field(name="invites", value=on(c.anti_invite))
        emb.add_field(name="links", value=f"{on(c.anti_link)} · {len(c.link_allow)} allowed")
        emb.add_field(name="blocked terms", value=f"{len(c.badwords)}")
        emb.add_field(name="spam", value=f"{c.spam_messages} msgs / {c.spam_window:g}s · dup ×{c.dup_messages}")
        emb.add_field(name="limits", value=f"mentions {c.mention_limit} · emojis {c.max_emojis} · caps {c.caps_percent or 'off'}%")
        emb.add_field(name="strikes", value=f"{c.strike_limit} in {c.strike_window:g}s → timeout {c.strike_timeout_minutes}m")
        await itx.response.send_message(embed=emb, ephemeral=True)

    @automod.command(name="toggle", description="Turn invite or link blocking on/off")
    @app_commands.choices(rule=[app_commands.Choice(name="invites", value="anti_invite"), app_commands.Choice(name="links", value="anti_link")])
    @wl_gate(2)
    async def toggle(self, itx: discord.Interaction, rule: app_commands.Choice[str], enabled: bool) -> None:
        async with self.bot.cfgs.edit(itx.guild.id) as c:
            setattr(c, rule.value, enabled)
        await itx.response.send_message(embed=embeds.ok("AUTOMOD", f"{rule.name} → **{'on' if enabled else 'off'}**"), ephemeral=True)

    @automod.command(name="linkallow", description="Add/remove an allowed domain (subdomains included)")
    @app_commands.choices(action=[app_commands.Choice(name=n, value=n) for n in ("add", "remove", "list")])
    @wl_gate(2)
    async def linkallow(self, itx: discord.Interaction, action: app_commands.Choice[str], domain: str = "") -> None:
        d = normalize_domain(domain)
        if action.value != "list" and not d:
            raise AegisCheckFailure("Give a domain, e.g. `youtube.com`.")
        async with self.bot.cfgs.edit(itx.guild.id) as c:
            if action.value == "add" and d not in c.link_allow:
                c.link_allow.append(d)
            elif action.value == "remove" and d in c.link_allow:
                c.link_allow.remove(d)
            shown = ", ".join(c.link_allow) or "none"
        await itx.response.send_message(embed=embeds.ok("LINK ALLOW-LIST", embeds.safe_text(shown, 1800)), ephemeral=True)

    @automod.command(name="badword", description="Manage blocked terms (comma-separated; phrases and bad* wildcards allowed)")
    @app_commands.choices(action=[app_commands.Choice(name=n, value=n) for n in ("add", "remove", "list")])
    @wl_gate(2)
    async def badword(self, itx: discord.Interaction, action: app_commands.Choice[str], terms: str = "") -> None:
        items = [t.strip().lower() for t in terms.split(",") if t.strip()]
        async with self.bot.cfgs.edit(itx.guild.id) as c:
            if action.value == "add":
                c.badwords += [t for t in items if t not in c.badwords]
            elif action.value == "remove":
                c.badwords = [w for w in c.badwords if w not in items]
            count, shown = len(c.badwords), ", ".join(c.badwords)
        # the list can be sensitive — only ever show it privately
        await itx.response.send_message(embed=embeds.ok("BLOCKED TERMS", f"`{count}` active" + (f"\n||{embeds.safe_text(shown, 1500)}||" if action.value == "list" and shown else "")), ephemeral=True)

    @automod.command(name="limits", description="Tune spam, mention, emoji and caps limits (leave blank to keep)")
    @wl_gate(2)
    async def limits(self, itx: discord.Interaction, spam_messages: app_commands.Range[int, 2, 100] | None = None,
                     spam_window: app_commands.Range[float, 1, 120] | None = None, duplicates: app_commands.Range[int, 2, 50] | None = None,
                     mentions: app_commands.Range[int, 1, 100] | None = None, emojis: app_commands.Range[int, 1, 200] | None = None,
                     caps_percent: app_commands.Range[int, 0, 100] | None = None) -> None:
        async with self.bot.cfgs.edit(itx.guild.id) as c:
            for attr, val in (("spam_messages", spam_messages), ("spam_window", spam_window), ("dup_messages", duplicates),
                              ("mention_limit", mentions), ("max_emojis", emojis), ("caps_percent", caps_percent)):
                if val is not None:
                    setattr(c, attr, float(val) if attr == "spam_window" else val)
        await itx.response.send_message(embed=embeds.ok("LIMITS UPDATED", "See `/automod status`."), ephemeral=True)

    @automod.command(name="ignore", description="Toggle automod immunity for a channel or role")
    @wl_gate(2)
    async def ignore(self, itx: discord.Interaction, channel: discord.TextChannel | None = None, role: discord.Role | None = None) -> None:
        if not channel and not role:
            raise AegisCheckFailure("Pick a channel or a role.")
        lines = []
        async with self.bot.cfgs.edit(itx.guild.id) as c:
            for obj, store in ((channel, c.automod_ignored_channels), (role, c.automod_ignored_roles)):
                if obj:
                    (store.remove if obj.id in store else store.append)(obj.id)
                    lines.append(f"{obj.mention} → {'ignored' if obj.id in store else 'filtered again'}")
        await itx.response.send_message(embed=embeds.ok("AUTOMOD IGNORE", "\n".join(lines)), ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(AutoMod(bot))
