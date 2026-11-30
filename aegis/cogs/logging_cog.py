"""Security logging — message edits/deletes, member exits, and /logs feed routing."""
from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from aegis.core import embeds
from aegis.core.bot import FEEDS
from aegis.core.checks import AegisCheckFailure, wl_gate

FEED_CHOICES = [
    app_commands.Choice(name="security (threats, automod, mod actions)", value="security"),
    app_commands.Choice(name="join (joins & exits)", value="join"),
    app_commands.Choice(name="message (edits & deletes)", value="message"),
]


class SecurityLog(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot or message.id in self.bot.self_deleted:
            return
        emb = embeds.warn("▸ MESSAGE REMOVED", f"{message.author.mention} in {message.channel.mention}")
        emb.add_field(name="content", value=embeds.safe_text(message.content or "(attachment/embed only)"), inline=False)
        if message.attachments:
            emb.add_field(name="attachments", value=str(len(message.attachments)))
        await self.bot.send_feed(message.guild, emb, "message")

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if after.guild is None or after.author.bot or before.content == after.content:
            return
        emb = embeds.info("▸ MESSAGE EDITED", f"{after.author.mention} in {after.channel.mention} · [jump]({after.jump_url})")
        emb.add_field(name="before", value=embeds.safe_text(before.content), inline=False)
        emb.add_field(name="after", value=embeds.safe_text(after.content), inline=False)
        await self.bot.send_feed(after.guild, emb, "message")

    @commands.Cog.listener()
    async def on_bulk_message_delete(self, messages: list[discord.Message]) -> None:
        if messages and messages[0].guild:
            real = [m for m in messages if m.id not in self.bot.self_deleted]
            if real:
                await self.bot.send_feed(real[0].guild, embeds.warn("▸ BULK DELETE", f"`{len(real)}` messages in {real[0].channel.mention}"), "message")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.bot:
            return
        roles = ", ".join(r.mention for r in member.roles[1:][:10]) or "none"
        emb = embeds.info("▸ MEMBER LEFT", f"{member.mention} · `{member.id}`")
        emb.add_field(name="roles", value=roles)
        if member.joined_at:
            emb.add_field(name="member for", value=discord.utils.format_dt(member.joined_at, "R"))
        await self.bot.send_feed(member.guild, emb, "join")

    logs = app_commands.Group(name="logs", description="Log feed routing")

    @logs.command(name="set", description="Send a feed to a channel")
    @app_commands.choices(feed=FEED_CHOICES)
    @wl_gate(2)
    async def logs_set(self, itx: discord.Interaction, feed: app_commands.Choice[str], channel: discord.TextChannel) -> None:
        perms = channel.permissions_for(itx.guild.me)
        if not (perms.send_messages and perms.embed_links):
            raise AegisCheckFailure(f"I need Send Messages + Embed Links in {channel.mention}.")
        async with self.bot.cfgs.edit(itx.guild.id) as cfg:
            setattr(cfg, FEEDS[feed.value], channel.id)
        await itx.response.send_message(embed=embeds.ok("FEED ROUTED", f"`{feed.value}` → {channel.mention}"), ephemeral=True)
        await channel.send(embed=embeds.info("FEED ONLINE", f"`{feed.value}` events will appear here."))

    @logs.command(name="clear", description="Stop a feed")
    @app_commands.choices(feed=FEED_CHOICES)
    @wl_gate(2)
    async def logs_clear(self, itx: discord.Interaction, feed: app_commands.Choice[str]) -> None:
        async with self.bot.cfgs.edit(itx.guild.id) as cfg:
            setattr(cfg, FEEDS[feed.value], None)
        await itx.response.send_message(embed=embeds.ok("FEED CLEARED", f"`{feed.value}`"), ephemeral=True)

    @logs.command(name="view", description="Show where each feed goes")
    @wl_gate(1)
    async def logs_view(self, itx: discord.Interaction) -> None:
        cfg = await self.bot.cfgs.get(itx.guild.id)
        body = "\n".join(f"**{name}** → " + (f"<#{getattr(cfg, field)}>" if getattr(cfg, field) else "not set") for name, field in FEEDS.items())
        await itx.response.send_message(embed=embeds.info("LOG FEEDS", body + "\n\nmessage feed falls back to security when unset."), ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(SecurityLog(bot))
