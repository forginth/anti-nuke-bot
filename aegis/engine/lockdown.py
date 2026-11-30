"""Channel sealing / release with exact state restore (shared by /panic, /lock and /unlock)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from aegis.core.modutils import gather_bounded, lock_channel, lock_keys, unlock_channel

if TYPE_CHECKING:
    from aegis.core.bot import AegisBot


async def seal(bot: "AegisBot", guild: discord.Guild, channels: list, reason: str) -> tuple[int, list[int]]:
    """Lock ``channels`` for @everyone, remembering each channel's previous state.

    Returns ``(locked_count, failed_ids)``. A channel that is already sealed keeps its
    *original* saved state — re-locking must never overwrite it with "already locked".
    """
    cfg = await bot.cfgs.get(guild.id)
    todo = [c for c in channels if lock_keys(c) and str(c.id) not in cfg.lock_prev]
    already = sum(1 for c in channels if str(c.id) in cfg.lock_prev)
    results = await gather_bounded(lambda c: lock_channel(c, reason), todo, 8)
    sealed = {c.id: r for c, r in zip(todo, results) if isinstance(r, dict)}
    failed = [c.id for c, r in zip(todo, results) if not isinstance(r, dict)]
    if sealed:
        async with bot.cfgs.edit(guild.id) as draft:
            for cid, prev in sealed.items():
                draft.lock_prev[str(cid)] = prev
                if cid not in draft.locked_channels:
                    draft.locked_channels.append(cid)
    return len(sealed) + already, failed


async def release(bot: "AegisBot", guild: discord.Guild, channel_ids: list[int] | None, reason: str) -> tuple[int, list[int]]:
    """Restore sealed channels (all of them when ``channel_ids`` is None) → ``(restored, failed_ids)``.

    Channels deleted in the meantime are simply forgotten; failures stay tracked for a retry.
    """
    cfg = await bot.cfgs.get(guild.id)
    ids = [i for i in cfg.locked_channels if channel_ids is None or i in channel_ids]
    channels = {i: guild.get_channel(i) for i in ids}
    live = [i for i, c in channels.items() if c is not None]
    results = await gather_bounded(
        lambda i: unlock_channel(channels[i], reason, cfg.lock_prev.get(str(i))), live, 8
    )
    failed = [i for i, ok in zip(live, results) if ok is not True]
    done = [i for i in ids if i not in failed]
    if done:
        async with bot.cfgs.edit(guild.id) as draft:
            draft.locked_channels = [i for i in draft.locked_channels if i not in done]
            for i in done:
                draft.lock_prev.pop(str(i), None)
    return len(live) - len(failed), failed
