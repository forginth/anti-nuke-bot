"""Async SQLite persistence layer (aiosqlite, WAL mode).

Schema is a strict superset of earlier AEGIS releases: existing ``data/aegis.db``
files open unchanged, and unknown tables (e.g. legacy ``pm_*`` tables) are left
completely untouched.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import aiosqlite

log = logging.getLogger("aegis.db")

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS guilds (
    guild_id INTEGER PRIMARY KEY,
    config   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS whitelist (
    guild_id  INTEGER NOT NULL,
    user_id   INTEGER NOT NULL,
    level     INTEGER NOT NULL DEFAULT 1,
    added_by  INTEGER,
    added_at  REAL,
    PRIMARY KEY (guild_id, user_id)
);
CREATE TABLE IF NOT EXISTS cases (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    case_no      INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    user_id      INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason       TEXT,
    duration     TEXT,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cases_g ON cases (guild_id, case_no);
CREATE INDEX IF NOT EXISTS idx_cases_gu ON cases (guild_id, user_id);
CREATE TABLE IF NOT EXISTS warns (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason       TEXT,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_warns_gu ON warns (guild_id, user_id);
CREATE TABLE IF NOT EXISTS snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    created_at REAL NOT NULL,
    data       TEXT NOT NULL
);
"""


class Database:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Database.connect() was never awaited")
        return self._db

    async def connect(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self._path, timeout=15)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        await self._db.execute("PRAGMA busy_timeout=10000")
        await self._db.executescript(SCHEMA)
        await self._migrate()
        await self._db.commit()

    async def _migrate(self) -> None:
        # Unique case numbers per guild. Older databases might (in theory) already hold
        # duplicates from the old read-then-insert race; never fail boot because of it.
        try:
            await self.db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_cases_guild_no ON cases (guild_id, case_no)"
            )
        except aiosqlite.IntegrityError:
            log.warning("duplicate case numbers found — unique index skipped (atomic insert still protects new cases)")
        await self.db.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(SCHEMA_VERSION),),
        )

    async def close(self) -> None:
        if self._db is not None:
            try:
                await self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except aiosqlite.Error:
                pass
            await self._db.close()
            self._db = None

    # ── meta ─────────────────────────────────────────────────────
    async def get_meta(self, key: str) -> str | None:
        async with self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
        return row["value"] if row else None

    async def set_meta(self, key: str, value: str) -> None:
        async with self._lock:
            await self.db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            await self.db.commit()

    # ── guild config ─────────────────────────────────────────────
    async def get_raw_config(self, guild_id: int) -> str | None:
        async with self.db.execute("SELECT config FROM guilds WHERE guild_id = ?", (guild_id,)) as cur:
            row = await cur.fetchone()
        return row["config"] if row else None

    async def save_raw_config(self, guild_id: int, raw: str) -> None:
        async with self._lock:
            await self.db.execute(
                "INSERT INTO guilds (guild_id, config) VALUES (?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET config = excluded.config",
                (guild_id, raw),
            )
            await self.db.commit()

    # ── whitelist ────────────────────────────────────────────────
    async def whitelist_entries(self, guild_id: int) -> dict[int, int]:
        async with self.db.execute(
            "SELECT user_id, level FROM whitelist WHERE guild_id = ?", (guild_id,)
        ) as cur:
            rows = await cur.fetchall()
        return {r["user_id"]: r["level"] for r in rows}

    async def whitelist_set(self, guild_id: int, user_id: int, level: int, added_by: int) -> None:
        async with self._lock:
            await self.db.execute(
                "INSERT INTO whitelist (guild_id, user_id, level, added_by, added_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(guild_id, user_id) DO UPDATE SET level = excluded.level, "
                "added_by = excluded.added_by, added_at = excluded.added_at",
                (guild_id, user_id, level, added_by, time.time()),
            )
            await self.db.commit()

    async def whitelist_remove(self, guild_id: int, user_id: int) -> bool:
        async with self._lock:
            cur = await self.db.execute(
                "DELETE FROM whitelist WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
            )
            await self.db.commit()
            return cur.rowcount > 0

    # ── cases ────────────────────────────────────────────────────
    async def add_case(
        self,
        guild_id: int,
        kind: str,
        user_id: int,
        moderator_id: int,
        reason: str,
        duration: str = "",
    ) -> int:
        """Insert a case and return its per-guild number.

        Number allocation and insert happen in ONE statement, so concurrent callers can
        never be issued the same number (the old SELECT-then-INSERT handed out duplicates).
        """
        async with self._lock:
            async with self.db.execute(
                "INSERT INTO cases (guild_id, case_no, kind, user_id, moderator_id, reason, duration, created_at) "
                "SELECT ?, COALESCE(MAX(case_no), 0) + 1, ?, ?, ?, ?, ?, ? FROM cases WHERE guild_id = ? "
                "RETURNING case_no",
                (guild_id, kind, user_id, moderator_id, reason[:1500], duration, time.time(), guild_id),
            ) as cur:
                row = await cur.fetchone()
            await self.db.commit()
        return int(row["case_no"])

    async def get_case(self, guild_id: int, case_no: int) -> aiosqlite.Row | None:
        async with self.db.execute(
            "SELECT * FROM cases WHERE guild_id = ? AND case_no = ?", (guild_id, case_no)
        ) as cur:
            return await cur.fetchone()

    async def count_cases(self, guild_id: int, user_id: int | None = None) -> int:
        if user_id is None:
            sql, params = "SELECT COUNT(*) AS c FROM cases WHERE guild_id = ?", (guild_id,)
        else:
            sql, params = "SELECT COUNT(*) AS c FROM cases WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        async with self.db.execute(sql, params) as cur:
            return int((await cur.fetchone())["c"])

    async def list_cases(
        self, guild_id: int, user_id: int | None = None, limit: int = 10, offset: int = 0
    ) -> list[aiosqlite.Row]:
        if user_id is None:
            sql = "SELECT * FROM cases WHERE guild_id = ? ORDER BY case_no DESC LIMIT ? OFFSET ?"
            params: tuple = (guild_id, limit, offset)
        else:
            sql = (
                "SELECT * FROM cases WHERE guild_id = ? AND user_id = ? "
                "ORDER BY case_no DESC LIMIT ? OFFSET ?"
            )
            params = (guild_id, user_id, limit, offset)
        async with self.db.execute(sql, params) as cur:
            return list(await cur.fetchall())

    # ── warnings ─────────────────────────────────────────────────
    async def add_warn(self, guild_id: int, user_id: int, moderator_id: int, reason: str) -> tuple[int, int]:
        """Returns ``(warn_id, total_warns_for_user)``."""
        async with self._lock:
            cur = await self.db.execute(
                "INSERT INTO warns (guild_id, user_id, moderator_id, reason, created_at) VALUES (?, ?, ?, ?, ?)",
                (guild_id, user_id, moderator_id, reason[:1500], time.time()),
            )
            warn_id = cur.lastrowid
            async with self.db.execute(
                "SELECT COUNT(*) AS c FROM warns WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
            ) as c2:
                total = (await c2.fetchone())["c"]
            await self.db.commit()
        return int(warn_id or 0), int(total)

    async def count_warns(self, guild_id: int, user_id: int) -> int:
        async with self.db.execute(
            "SELECT COUNT(*) AS c FROM warns WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        ) as cur:
            return int((await cur.fetchone())["c"])

    async def list_warns(self, guild_id: int, user_id: int, limit: int = 15) -> list[aiosqlite.Row]:
        async with self.db.execute(
            "SELECT * FROM warns WHERE guild_id = ? AND user_id = ? ORDER BY id DESC LIMIT ?",
            (guild_id, user_id, limit),
        ) as cur:
            return list(await cur.fetchall())

    async def delete_warn(self, guild_id: int, warn_id: int) -> bool:
        async with self._lock:
            cur = await self.db.execute(
                "DELETE FROM warns WHERE guild_id = ? AND id = ?", (guild_id, warn_id)
            )
            await self.db.commit()
            return cur.rowcount > 0

    async def clear_warns(self, guild_id: int, user_id: int) -> int:
        async with self._lock:
            cur = await self.db.execute(
                "DELETE FROM warns WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
            )
            await self.db.commit()
            return cur.rowcount or 0

    # ── snapshots ────────────────────────────────────────────────
    async def save_snapshot(self, guild_id: int, data: str, keep: int = 3) -> None:
        async with self._lock:
            await self.db.execute(
                "INSERT INTO snapshots (guild_id, created_at, data) VALUES (?, ?, ?)",
                (guild_id, time.time(), data),
            )
            await self.db.execute(
                "DELETE FROM snapshots WHERE guild_id = ? AND id NOT IN ("
                "SELECT id FROM snapshots WHERE guild_id = ? ORDER BY id DESC LIMIT ?)",
                (guild_id, guild_id, keep),
            )
            await self.db.commit()

    async def latest_snapshot(self, guild_id: int) -> aiosqlite.Row | None:
        async with self.db.execute(
            "SELECT * FROM snapshots WHERE guild_id = ? ORDER BY id DESC LIMIT 1", (guild_id,)
        ) as cur:
            return await cur.fetchone()
