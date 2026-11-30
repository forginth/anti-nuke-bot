"""Utility — ping, info panels, dynamic help, owner sync."""
from __future__ import annotations

import time
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands

from aegis import __version__
from aegis.core import embeds
from aegis.core.checks import AegisCheckFailure
from aegis.core.timeutil import humanize


class Utility(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self.started = time.monotonic()

    @app_commands.command(name="ping", description="Gateway latency")
    async def ping(self, itx: discord.Interaction) -> None:
        await itx.response.send_message(embed=embeds.ok("PONG", f"gateway `{self.bot.latency * 1000:.0f} ms`"), ephemeral=True)

    @app_commands.command(name="botinfo", description="About this bot")
    async def botinfo(self, itx: discord.Interaction) -> None:
        emb = embeds.brand("SYSTEM")
        emb.add_field(name="version", value=f"v{__version__}")
        emb.add_field(name="uptime", value=humanize(timedelta(seconds=time.monotonic() - self.started)))
        emb.add_field(name="guilds", value=str(len(self.bot.guilds)))
        emb.add_field(name="discord.py", value=discord.__version__)
        await itx.response.send_message(embed=emb, ephemeral=True)

    @app_commands.command(name="serverinfo", description="Server overview")
    async def serverinfo(self, itx: discord.Interaction) -> None:
        g = itx.guild
        emb = embeds.brand(g.name.upper())
        emb.add_field(name="owner", value=f"<@{g.owner_id}>")
        emb.add_field(name="members", value=str(g.member_count))
        emb.add_field(name="created", value=discord.utils.format_dt(g.created_at, "R"))
        emb.add_field(name="channels", value=f"{len(g.text_channels)} text · {len(g.voice_channels)} voice · {len(g.categories)} cat")
        emb.add_field(name="roles", value=str(len(g.roles)))
        emb.add_field(name="verification", value=str(g.verification_level).title())
        emb.add_field(name="boosts", value=f"{g.premium_subscription_count} (tier {g.premium_tier})")
        if g.icon:
            emb.set_thumbnail(url=g.icon.url)
        await itx.response.send_message(embed=emb)

    @app_commands.command(name="userinfo", description="Inspect a user")
    async def userinfo(self, itx: discord.Interaction, user: discord.User | None = None) -> None:
        user = user or itx.user
        member = itx.guild.get_member(user.id)
        emb = embeds.brand(str(user).upper(), f"{user.mention} · `{user.id}`")
        emb.set_thumbnail(url=user.display_avatar.url)
        emb.add_field(name="created", value=discord.utils.format_dt(user.created_at, "R"))
        if member:
            emb.add_field(name="joined", value=discord.utils.format_dt(member.joined_at, "R") if member.joined_at else "?")
            emb.add_field(name="top role", value=member.top_role.mention)
            emb.add_field(name="roles", value=embeds.clip(", ".join(r.mention for r in reversed(member.roles[1:])), 1000, placeholder="none"), inline=False)
        emb.add_field(name="warnings", value=str(await self.bot.db.count_warns(itx.guild.id, user.id)))
        emb.add_field(name="cases", value=str(await self.bot.db.count_cases(itx.guild.id, user.id)))
        emb.add_field(name="grid clearance", value=f"L{min(await self.bot.trust.level(itx.guild, user.id), 3)}")
        await itx.response.send_message(embed=emb, ephemeral=True)

    @app_commands.command(name="avatar", description="Show an avatar")
    async def avatar(self, itx: discord.Interaction, user: discord.User | None = None) -> None:
        user = user or itx.user
        await itx.response.send_message(embed=embeds.brand(f"{user.display_name} ─ avatar").set_image(url=user.display_avatar.url), ephemeral=True)

    @app_commands.command(name="help", description="List every command")
    async def help(self, itx: discord.Interaction) -> None:
        by_cog: dict[str, list[str]] = {}
        for cmd in self.bot.tree.walk_commands():
            if isinstance(cmd, app_commands.Group):
                continue
            cog = getattr(cmd, "binding", None)
            by_cog.setdefault(type(cog).__name__ if cog else "Core", []).append(f"`/{cmd.qualified_name}` — {cmd.description}")
        emb = embeds.brand("COMMAND INDEX", "Generated from the live command tree.")
        for name, lines in sorted(by_cog.items()):
            chunk: list[str] = []
            for line in lines + [""]:
                if line == "" or sum(len(x) + 1 for x in chunk) + len(line) > 1000:
                    if chunk:
                        emb.add_field(name=name, value="\n".join(chunk), inline=False)
                        name = name + " (cont.)"
                        chunk = []
                if line:
                    chunk.append(line)
        await itx.response.send_message(embed=emb, ephemeral=True)

    @app_commands.command(name="sync", description="Owner: re-sync slash commands")
    async def sync(self, itx: discord.Interaction) -> None:
        if itx.user.id not in self.bot.cfg.owner_ids:
            raise AegisCheckFailure("Bot owners only (`OWNER_IDS`).")
        await itx.response.defer(ephemeral=True)
        await itx.followup.send(embed=embeds.ok("SYNC", await self.bot.sync_slash(force=True)), ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(Utility(bot))
