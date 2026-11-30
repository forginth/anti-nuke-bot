"""Shared moderation helpers — hierarchy rules, channel lock/unlock, bounded concurrency."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from typing import TypeVar

import discord

T = TypeVar("T")
R = TypeVar("R")


def chunk(seq: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


async def gather_bounded(
    factory: Callable[[T], Awaitable[R]], items: Iterable[T], size: int = 8
) -> list[R | BaseException]:
    """Run ``factory(item)`` for every item with at most ``size`` in flight.

    Failures are *returned in place*, not raised — one bad item can never cancel
    its siblings (a ``TaskGroup`` does exactly that).
    """
    sem = asyncio.Semaphore(size)

    async def run(item: T) -> R:
        async with sem:
            return await factory(item)

    return await asyncio.gather(*(run(i) for i in items), return_exceptions=True)


# ── hierarchy ────────────────────────────────────────────────────


def hierarchy_block(
    guild: discord.Guild, author: discord.Member, target: discord.Member, *, allow_self: bool = False
) -> str | None:
    """Why ``author`` may not act on ``target`` — or ``None`` if the action may proceed.

    Applies BOTH Discord's rules for the invoking moderator and the bot's own reach,
    so the bot can never be used to bypass the moderator's rank.
    """
    me = guild.me
    if target.id == guild.owner_id:
        return "target is the server owner"
    if me is not None and target.id == me.id:
        return "target is me"
    if target.id == author.id and not allow_self:
        return "you cannot target yourself"
    if author.id != guild.owner_id and target.top_role >= author.top_role:
        return "target's highest role is equal to or above yours"
    if me is not None and target.top_role >= me.top_role:
        return "target outranks me — move my role higher"
    return None


def role_block(guild: discord.Guild, author: discord.Member, role: discord.Role) -> str | None:
    """Why ``author`` may not hand out / take away ``role`` through the bot."""
    me = guild.me
    if role.is_default():
        return "@everyone cannot be assigned"
    if role.managed:
        return "that role is managed by an integration"
    if me is not None and role >= me.top_role:
        return "that role is above my highest role"
    if author.id != guild.owner_id and role >= author.top_role:
        return "that role is equal to or above your highest role"
    return None


# ── channel lock / unlock (exact state restore) ──────────────────

LOCK_TEXT_KEYS = ("send_messages", "add_reactions", "create_public_threads", "send_messages_in_threads")
LOCK_VOICE_KEYS = ("connect",)

PrevState = dict[str, bool | None]


def lock_keys(channel: object) -> tuple[str, ...] | None:
    if isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
        return LOCK_TEXT_KEYS
    if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
        return LOCK_VOICE_KEYS
    return None


async def lock_channel(channel: discord.abc.GuildChannel, reason: str) -> PrevState | None:
    """Deny ``@everyone`` the lock permissions. Returns the *previous* tri-state values
    (``True``/``False``/``None``=inherit) so :func:`unlock_channel` can restore them
    exactly — or ``None`` if the channel type is unsupported or Discord refused."""
    keys = lock_keys(channel)
    if keys is None:
        return None
    default = channel.guild.default_role
    overwrite = channel.overwrites_for(default)
    prev: PrevState = {k: getattr(overwrite, k) for k in keys}
    for k in keys:
        setattr(overwrite, k, False)
    try:
        await channel.set_permissions(default, overwrite=overwrite, reason=reason)
    except discord.HTTPException:
        return None
    return prev


async def unlock_channel(channel: discord.abc.GuildChannel, reason: str, prev: PrevState | None) -> bool:
    """Restore what :func:`lock_channel` changed.

    With ``prev`` the channel returns to precisely its old state — a read-only
    announcements channel stays read-only. Without it (legacy locks) the keys are reset
    to *inherit*.
    """
    keys = lock_keys(channel)
    if keys is None:
        return False
    default = channel.guild.default_role
    overwrite = channel.overwrites_for(default)
    for k in keys:
        setattr(overwrite, k, (prev or {}).get(k))
    try:
        if overwrite.is_empty():
            await channel.set_permissions(default, overwrite=None, reason=reason)
        else:
            await channel.set_permissions(default, overwrite=overwrite, reason=reason)
    except discord.HTTPException:
        return False
    return True
