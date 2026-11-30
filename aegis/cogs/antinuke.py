"""Anti-nuke listeners: gateway audit entries → engine; structure events → rollback cache."""
from __future__ import annotations

import discord
from discord.ext import commands

from aegis.engine.nuke import build_hit


class Antinuke(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        hit = build_hit(entry)
        if hit is not None:
            await self.bot.nuke.handle(hit)

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild) -> None:
        self.bot.structure.prime(guild)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, ch) -> None:
        self.bot.structure.channel_changed(ch)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, _before, after) -> None:
        self.bot.structure.channel_changed(after)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, ch) -> None:
        self.bot.structure.channel_deleted(ch)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        self.bot.structure.role_changed(role)

    @commands.Cog.listener()
    async def on_guild_role_update(self, _before, after: discord.Role) -> None:
        self.bot.structure.role_changed(after)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        self.bot.structure.role_deleted(role)


async def setup(bot) -> None:
    await bot.add_cog(Antinuke(bot))
