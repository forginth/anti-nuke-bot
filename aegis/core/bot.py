"""AegisBot — client shell: services, command sync, feeds, global error handling."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging

import discord
from discord import app_commands
from discord.ext import commands

from aegis.engine.nuke import NukeEngine
from aegis.engine.structure import StructureCache
from aegis.engine.window import RateTracker

from . import embeds
from .checks import AegisCheckFailure
from .config import BotConfig, GuildConfig
from .database import Database
from .store import ConfigStore, TrustCache

log = logging.getLogger("aegis")

COGS = (
    "aegis.cogs.antinuke",
    "aegis.cogs.antinuke_cmds",
    "aegis.cogs.raidguard",
    "aegis.cogs.automod",
    "aegis.cogs.moderation",
    "aegis.cogs.logging_cog",
    "aegis.cogs.utility",
)
FEEDS = {"security": "log_channel_id", "join": "join_log_channel_id", "message": "message_log_channel_id"}


class AegisTree(app_commands.CommandTree):
    async def interaction_check(self, itx: discord.Interaction) -> bool:
        if itx.guild is None:
            raise AegisCheckFailure("AEGIS operates inside servers only.")
        return True


class AegisBot(commands.Bot):
    def __init__(self, cfg: BotConfig) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        intents.moderation = True  # gateway audit-log entries + ban events
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            tree_cls=AegisTree,
            help_command=None,
            allowed_mentions=discord.AllowedMentions.none(),
            activity=discord.Activity(type=discord.ActivityType.watching, name="the grid ▚ /help"),
        )
        self.cfg = cfg
        self.db = Database(cfg.db_path)
        self.cfgs = ConfigStore(self.db)
        self.trust = TrustCache(self)
        self.tracker = RateTracker()
        self.structure = StructureCache()
        self.nuke = NukeEngine(self)
        self.self_deleted: set[int] = set()  # message ids the bot removed (keeps the message log free of echoes)
        self._maintenance: asyncio.Task | None = None

    # ── lifecycle ───────────────────────────────────────────────
    async def setup_hook(self) -> None:
        await self.db.connect()
        for ext in COGS:
            await self.load_extension(ext)
        self.tree.on_error = self._on_tree_error
        await self.sync_slash()
        self._maintenance = asyncio.create_task(self._maintain(), name="aegis-maintenance")

    async def close(self) -> None:
        if self._maintenance:
            self._maintenance.cancel()
        await super().close()
        await self.db.close()

    async def _maintain(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                self.tracker.prune_idle()
                self.structure.housekeeping()
                self.nuke.housekeeping()
                if len(self.self_deleted) > 2000:
                    self.self_deleted.clear()
            except Exception:
                log.exception("maintenance tick failed")

    async def on_ready(self) -> None:
        for guild in self.guilds:
            self.structure.prime(guild)
        log.info("online as %s · %d guild(s)", self.user, len(self.guilds))

    async def on_guild_join(self, guild: discord.Guild) -> None:
        self.structure.prime(guild)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        self.structure.forget(guild.id)

    # ── command sync ────────────────────────────────────────────
    async def sync_slash(self, *, force: bool = False) -> str:
        """Sync commands only when the definition changed (Discord rate-limits registrations).

        With ``DEV_GUILD_ID`` commands go to that guild only (instant); otherwise global.
        The global/guild scopes are kept mutually exclusive so commands never appear twice.
        """
        dev = self.cfg.dev_guild_id
        payload = json.dumps([c.to_dict(self.tree) for c in self.tree.get_commands()], sort_keys=True, default=str)
        scope = f"guild:{dev}" if dev else "global"
        digest = hashlib.sha1(f"{scope}:{payload}".encode()).hexdigest()
        if not force and await self.db.get_meta("command_digest") == digest:
            return f"commands unchanged ({scope})"
        if dev:
            guild = discord.Object(id=dev)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            self.tree.clear_commands(guild=None)
            await self.tree.sync()  # clear stale global copies
        else:
            await self.tree.sync()
        await self.db.set_meta("command_digest", digest)
        log.info("commands synced (%s)", scope)
        return f"synced ({scope})"

    # ── feeds & alerts ──────────────────────────────────────────
    async def send_feed(self, guild: discord.Guild, embed: discord.Embed, feed: str = "security") -> bool:
        cfg: GuildConfig = await self.cfgs.get(guild.id)
        cid = getattr(cfg, FEEDS[feed])
        if cid is None and feed == "message":
            cid = cfg.log_channel_id
        channel = guild.get_channel(cid) if cid else None
        if channel is None or not hasattr(channel, "send"):
            return False
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("feed %s in guild %s failed: %s", feed, guild.id, exc)
            return False
        return True

    async def send_security_log(self, guild: discord.Guild, embed: discord.Embed) -> bool:
        return await self.send_feed(guild, embed, "security")

    async def alert_owners(self, guild: discord.Guild, embed: discord.Embed) -> None:
        owner = guild.owner
        if owner is None:
            try:
                owner = await guild.fetch_member(guild.owner_id)
            except discord.HTTPException:
                return
        try:
            await owner.send(content=f"**{guild.name}** — security alert", embed=embed)
        except discord.HTTPException:
            pass  # DMs closed

    # ── errors ──────────────────────────────────────────────────
    async def _on_tree_error(self, itx: discord.Interaction, error: app_commands.AppCommandError) -> None:
        err = getattr(error, "original", error)
        if isinstance(err, AegisCheckFailure):  # may arrive wrapped in CommandInvokeError
            msg = err.message
        elif isinstance(error, app_commands.CommandOnCooldown):
            msg = f"Cooling down — retry in {error.retry_after:.0f}s."
        elif isinstance(err, discord.NotFound) and getattr(err, "code", 0) == 10062:
            return  # interaction expired before we could answer
        elif isinstance(err, discord.Forbidden):
            msg = "Discord refused that — I lack the permission, or the target outranks me."
        elif isinstance(err, discord.NotFound):
            msg = "That target no longer exists."
        elif isinstance(error, app_commands.CheckFailure):
            msg = "You cannot use that command here."
        else:
            log.error("command %s failed", getattr(itx.command, "qualified_name", "?"), exc_info=err)
            msg = f"Runtime fault `{type(err).__name__}` — logged."
        emb = embeds.danger("ACCESS DENIED" if isinstance(err, app_commands.CheckFailure) else "FAULT", msg)
        try:
            if itx.response.is_done():
                await itx.followup.send(embed=emb, ephemeral=True)
            else:
                await itx.response.send_message(embed=emb, ephemeral=True)
        except discord.HTTPException:
            pass

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if not isinstance(error, commands.CommandNotFound):
            log.error("prefix command error", exc_info=error)
