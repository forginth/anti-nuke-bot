"""Permission gates for slash commands."""
from __future__ import annotations

import discord
from discord import app_commands


class AegisCheckFailure(app_commands.CheckFailure):
    """Carries a user-facing message through to the global error handler."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


def wl_gate(level: int):
    """Whitelist clearance gate.

    L1 trusted · L2 admin · L3 owner. Server owner + bot owners always pass.
    """

    async def predicate(itx: discord.Interaction) -> bool:
        bot = itx.client
        if itx.guild is None:
            raise AegisCheckFailure("This protocol runs inside a server only.")
        held = await bot.trust.level(itx.guild, itx.user.id)
        if held >= level:
            return True
        shown = held if held < 4 else 3
        raise AegisCheckFailure(f"Clearance **L{level}** required — you hold **L{shown}** on this grid.")

    return app_commands.check(predicate)


def mod_gate(**perms: bool):
    """Native Discord permission gate for moderation commands (guild-level permissions)."""

    async def predicate(itx: discord.Interaction) -> bool:
        if itx.guild is None or not isinstance(itx.user, discord.Member):
            raise AegisCheckFailure("Server members only.")
        have = itx.user.guild_permissions
        missing = [
            name.replace("_", " ")
            for name, required in perms.items()
            if required and not getattr(have, name, False)
        ]
        if missing:
            raise AegisCheckFailure("Missing permission: **" + ", ".join(missing) + "**")
        return True

    return app_commands.check(predicate)


def bot_missing(guild: discord.Guild, **perms: bool) -> list[str]:
    """Names of guild-level permissions the bot lacks (empty list = all good)."""
    me = guild.me
    if me is None:
        return [n.replace("_", " ") for n, req in perms.items() if req]
    have = me.guild_permissions
    return [n.replace("_", " ") for n, req in perms.items() if req and not getattr(have, n, False)]
