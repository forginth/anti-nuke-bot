"""In-memory stores over the database: guild configs and the trust roster."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import discord

from .config import GuildConfig
from .database import Database

if TYPE_CHECKING:
    from .bot import AegisBot

LEVEL_OWNER = 4  # server owner / bot owner / the bot itself — above any roster level


class ConfigStore:
    """Cached guild configs with *transactional* edits.

    ``get()`` returns the live config — treat it as read-only. All mutation goes
    through ``edit()``, which hands out a private copy, then validates, persists and
    publishes it atomically. Edits per guild are serialised so two concurrent slash
    commands can never overwrite each other's changes, and a failed edit leaves both
    the cache and the database untouched.

    Keep slow I/O (Discord API calls) *outside* ``edit()`` blocks: the guild's edit lock
    is held for the duration of the block.
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        self._cache: dict[int, GuildConfig] = {}
        self._edit_locks: dict[int, asyncio.Lock] = {}
        self._load_locks: dict[int, asyncio.Lock] = {}

    async def get(self, guild_id: int) -> GuildConfig:
        cfg = self._cache.get(guild_id)
        if cfg is not None:
            return cfg
        lock = self._load_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            cfg = self._cache.get(guild_id)
            if cfg is None:
                cfg = GuildConfig.from_json(await self._db.get_raw_config(guild_id))
                self._cache[guild_id] = cfg
            return cfg

    @asynccontextmanager
    async def edit(self, guild_id: int) -> AsyncIterator[GuildConfig]:
        lock = self._edit_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            draft = (await self.get(guild_id)).clone()
            yield draft  # an exception here skips the save below
            draft.normalize()
            await self._db.save_raw_config(guild_id, draft.to_json())
            self._cache[guild_id] = draft

    def cached(self) -> list[tuple[int, GuildConfig]]:
        return list(self._cache.items())


class TrustCache:
    """Whitelist roster with an in-memory mirror (no DB hit per audit event).

    Levels: 1 trusted (immune) · 2 admin (configure) · 3 owner (roster control).
    The server owner, ``OWNER_IDS`` and the bot itself are level 4.
    """

    def __init__(self, bot: "AegisBot") -> None:
        self._bot = bot
        self._rosters: dict[int, dict[int, int]] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    async def _roster(self, guild_id: int) -> dict[int, int]:
        roster = self._rosters.get(guild_id)
        if roster is not None:
            return roster
        lock = self._locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            roster = self._rosters.get(guild_id)
            if roster is None:
                roster = await self._bot.db.whitelist_entries(guild_id)
                self._rosters[guild_id] = roster
            return roster

    def is_owner(self, guild: discord.Guild | None, user_id: int) -> bool:
        bot = self._bot
        if user_id in bot.cfg.owner_ids:
            return True
        if bot.user is not None and user_id == bot.user.id:
            return True
        return guild is not None and user_id == guild.owner_id

    async def level(self, guild: discord.Guild, user_id: int) -> int:
        if self.is_owner(guild, user_id):
            return LEVEL_OWNER
        return (await self._roster(guild.id)).get(user_id, 0)

    async def is_trusted(self, guild: discord.Guild, user_id: int | None) -> bool:
        return user_id is not None and await self.level(guild, user_id) >= 1

    async def entries(self, guild_id: int) -> dict[int, int]:
        return dict(await self._roster(guild_id))

    async def grant(self, guild_id: int, user_id: int, level: int, by: int) -> None:
        roster = await self._roster(guild_id)
        await self._bot.db.whitelist_set(guild_id, user_id, level, by)
        roster[user_id] = level

    async def revoke(self, guild_id: int, user_id: int) -> bool:
        roster = await self._roster(guild_id)
        removed = await self._bot.db.whitelist_remove(guild_id, user_id)
        roster.pop(user_id, None)
        return removed
