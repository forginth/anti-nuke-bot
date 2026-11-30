import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aegis.core.database import Database  # noqa: E402
from aegis.core.store import ConfigStore, TrustCache  # noqa: E402
from aegis.engine.nuke import NukeEngine  # noqa: E402
from aegis.engine.structure import StructureCache  # noqa: E402


class FakeState:
    def get_emoji(self, *_): return None
    def get_sticker(self, *_): return None


class FakeGuild:
    """Just enough Guild for AuditLogEntry parsing and engine side effects."""

    def __init__(self, gid=1, owner_id=100):
        self.id, self.owner_id = gid, owner_id
        self._state = FakeState()
        self.members, self.roles_by_id, self.channels_by_id = {}, {}, {}
        self.me = None
        self.default_role = type('R', (), {'id': gid, 'name': '@everyone'})()  # hashable, like discord.Role
        self.categories = []
        self.bitrate_limit = 96000.0
        self.ban, self.unban = AsyncMock(), AsyncMock()
        self.fetch_member = AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason="x"), "unknown member"))
        self.create_text_channel = AsyncMock(side_effect=lambda name, **kw: SimpleNamespace(id=9000 + len(name), name=name))
        self.create_role = AsyncMock(side_effect=lambda **kw: SimpleNamespace(id=7000, name=kw["name"]))

    def get_member(self, i): return self.members.get(i)
    def get_role(self, i): return self.roles_by_id.get(i)
    def get_channel(self, i): return self.channels_by_id.get(i)
    def get_thread(self, i): return None
    def get_scheduled_event(self, i): return None
    def get_stage_instance(self, i): return None


@pytest.fixture
async def env(tmp_path):
    db = Database(tmp_path / "t.db")
    await db.connect()
    bot = SimpleNamespace(db=db, cfg=SimpleNamespace(owner_ids=frozenset()), user=SimpleNamespace(id=999),
                          structure=StructureCache(), send_security_log=AsyncMock(), alert_owners=AsyncMock())
    bot.cfgs, bot.trust = ConfigStore(db), TrustCache(bot)
    bot.nuke = NukeEngine(bot)
    yield bot, FakeGuild()
    await db.close()
