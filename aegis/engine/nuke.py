"""Anti-nuke engine — driven by gateway audit-log entries.

Why gateway entries (``on_audit_log_entry_create``) instead of polling the audit-log REST
endpoint after each event: the entry already names the executor, target and the
before/after values, arrives in real time, costs no API calls, and cannot be
mis-attributed or hidden by a burst cache.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import discord

from aegis.core import embeds
from aegis.core.config import DEFAULT_THRESHOLDS, PUNISH_ORDER, Action, Punish

from .structure import CAT, create_channel, create_role, is_dangerous

if TYPE_CHECKING:
    from aegis.core.bot import AegisBot

log = logging.getLogger("aegis.nuke")
AA = discord.AuditLogAction

CONTAIN_TTL = 900.0   # seconds an offender stays "contained" after a trip
RETRY_EVERY = 20.0    # seconds between re-punish attempts while containment has not landed
REPORT_EVERY = 30.0   # throttle for "offender still active" follow-up reports

_SIMPLE: dict[discord.AuditLogAction, Action] = {
    AA.channel_delete: Action.CHANNEL_DELETE, AA.channel_create: Action.CHANNEL_CREATE,
    AA.role_delete: Action.ROLE_DELETE, AA.role_create: Action.ROLE_CREATE,
    AA.ban: Action.BAN, AA.kick: Action.KICK, AA.unban: Action.UNBAN,
    AA.webhook_create: Action.WEBHOOK_CREATE, AA.webhook_delete: Action.WEBHOOK_DELETE,
    AA.member_prune: Action.PRUNE, AA.bot_add: Action.BOT_ADD,
    AA.emoji_delete: Action.EMOJI_DELETE, AA.sticker_delete: Action.EMOJI_DELETE,
}
REVERSIBLE = {
    Action.CHANNEL_DELETE, Action.CHANNEL_CREATE, Action.ROLE_DELETE, Action.ROLE_CREATE, Action.BAN,
    Action.UNBAN, Action.WEBHOOK_CREATE, Action.BOT_ADD, Action.DANGEROUS_GRANT,
    Action.GUILD_UPDATE, Action.VANITY_UPDATE,
}


@dataclass(slots=True)
class Hit:
    guild: discord.Guild
    actor_id: int
    action: Action
    weight: int = 1
    target_id: int | None = None
    evidence: str = ""
    undo: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Victim:
    at: float
    weight: int
    target_id: int | None
    evidence: str
    undo: dict[str, Any]


@dataclass(slots=True)
class Containment:
    until: float
    want: Punish
    applied: Punish | None = None
    last_retry: float = 0.0
    last_report: float = 0.0
    followups: int = 0
    reverted: int = 0


def build_hit(entry: discord.AuditLogEntry) -> Hit | None:
    """Translate a gateway audit entry into a threat ``Hit`` (or ``None`` if irrelevant)."""
    guild, actor = entry.guild, entry.user_id
    if guild is None or actor is None:
        return None
    a = entry.action
    tid = getattr(entry.target, "id", None)
    if (action := _SIMPLE.get(a)) is not None:
        if action is Action.PRUNE:
            n = min(max(int(getattr(entry.extra, "members_removed", 1) or 1), 1), 1000)
            return Hit(guild, actor, action, n, None, f"{n} members pruned")
        evidence = getattr(entry.before, "name", None) or (str(tid) if tid else "")
        return Hit(guild, actor, action, 1, tid, str(evidence))
    if a is AA.member_role_update:
        added = [r for r in getattr(entry.after, "roles", []) if isinstance(r, discord.Role) and is_dangerous(r.permissions)]
        if not added or tid is None:
            return None
        names = ", ".join(r.name for r in added)
        return Hit(guild, actor, Action.DANGEROUS_GRANT, 1, tid, f"granted {names} to <@{tid}>",
                   {"member_id": tid, "role_ids": [r.id for r in added]})
    if a is AA.role_update:
        before, after = getattr(entry.before, "permissions", None), getattr(entry.after, "permissions", None)
        if before is None or after is None or tid is None:
            return None
        gained = is_dangerous(discord.Permissions(after.value & ~before.value))
        if not gained:
            return None
        return Hit(guild, actor, Action.DANGEROUS_GRANT, 1, tid, f"role <@&{tid}> gained {', '.join(gained)}",
                   {"role_id": tid, "permissions": before.value})
    if a is AA.guild_update:
        undo: dict[str, Any] = {}
        names = []
        for key, label in (("name", "name"), ("icon", "icon"), ("vanity_url_code", "vanity")):
            if hasattr(entry.before, key) or hasattr(entry.after, key):
                undo[label] = getattr(entry.before, key, None)
                names.append(label)
        if not names:
            return None
        action = Action.VANITY_UPDATE if "vanity" in undo else Action.GUILD_UPDATE
        return Hit(guild, actor, action, 1, tid, f"changed server {', '.join(names)}", undo)
    return None


class NukeEngine:
    def __init__(self, bot: "AegisBot") -> None:
        self.bot = bot
        self._victims: dict[tuple[int, int, str], deque[Victim]] = {}
        self._contained: dict[tuple[int, int], Containment] = {}
        self._locks: dict[tuple[int, int], asyncio.Lock] = {}

    def is_contained(self, guild_id: int, actor_id: int) -> bool:
        st = self._contained.get((guild_id, actor_id))
        return bool(st and time.monotonic() < st.until)

    # ── intake ──────────────────────────────────────────────────
    async def handle(self, hit: Hit) -> bool:
        """Count a hit; trip containment when its vector crosses the threshold. True if tripped."""
        bot, guild = self.bot, hit.guild
        cfg = await bot.cfgs.get(guild.id)
        if not cfg.antinuke_enabled or await bot.trust.is_trusted(guild, hit.actor_id):
            return False
        key = (guild.id, hit.actor_id)
        now = time.monotonic()
        state = self._contained.get(key)
        if state and now < state.until:
            await self._followup(hit, state, cfg)
            return False

        limit, window = cfg.thresholds.get(hit.action.value, DEFAULT_THRESHOLDS[hit.action.value])
        dq = self._victims.setdefault((*key, hit.action.value), deque())
        while dq and dq[0].at < now - window:
            dq.popleft()
        dq.append(Victim(now, hit.weight, hit.target_id, hit.evidence, hit.undo))
        count = sum(v.weight for v in dq)
        if count < limit:
            return False

        async with self._locks.setdefault(key, asyncio.Lock()):
            state = self._contained.get(key)
            if state and time.monotonic() < state.until:  # a concurrent task tripped first
                await self._followup(hit, state, cfg)
                return False
            victims = list(dq)
            dq.clear()
            want = Punish(cfg.punishments.get(hit.action.value, Punish.BAN.value))
            state = self._contained[key] = Containment(time.monotonic() + CONTAIN_TTL, want)
            await self._trip(hit, victims, count, limit, window, state)
        return True

    async def _trip(self, hit: Hit, victims: list[Victim], count: int, limit: int, window: float, st: Containment) -> None:
        bot, guild = self.bot, hit.guild
        reason = f"[AEGIS] {hit.action.value}: {count}/{limit} in {window:g}s"
        st.applied, lines = await self.punish(guild, hit.actor_id, st.want, reason)
        undo_lines = await self.rollback(guild, hit.action, victims, hit.actor_id)
        try:
            await bot.db.add_case(guild.id, f"antinuke:{(st.applied or Punish.NONE).value}", hit.actor_id, bot.user.id, reason)
        except Exception:
            log.exception("could not record antinuke case")
        emb = embeds.danger(f"▚ THREAT CONTAINED ─ {hit.action.value.upper()}")
        emb.add_field(name="offender", value=f"<@{hit.actor_id}> · `{hit.actor_id}`")
        emb.add_field(name="signature", value=f"`{count}` events / limit `{limit}` in `{window:g}s`")
        emb.add_field(name="evidence", value=embeds.safe_text("\n".join(f"• {v.evidence}" for v in victims[:10]) or "—"), inline=False)
        emb.add_field(name="response", value=embeds.clip("\n".join(f"▸ {l}" for l in lines)), inline=False)
        emb.add_field(name="rollback", value=embeds.clip("\n".join(f"▸ {l}" for l in undo_lines)), inline=False)
        await bot.send_security_log(guild, emb)
        await bot.alert_owners(guild, emb)

    async def _followup(self, hit: Hit, st: Containment, cfg) -> None:
        """Offender is already contained: undo each further action immediately, no threshold."""
        guild, now = hit.guild, time.monotonic()
        st.followups += 1
        if hit.action in REVERSIBLE:
            lines = await self.rollback(guild, hit.action, [Victim(now, 1, hit.target_id, hit.evidence, hit.undo)], hit.actor_id)
            st.reverted += bool(lines)
        if st.want is not Punish.NONE and not st.applied and now - st.last_retry > RETRY_EVERY:
            st.last_retry = now
            st.applied, _ = await self.punish(guild, hit.actor_id, st.want, "[AEGIS] containment retry")
        if now - st.last_report > REPORT_EVERY:
            st.last_report = now
            emb = embeds.warn("▚ CONTAINED OFFENDER STILL ACTIVE", f"<@{hit.actor_id}> · `{st.followups}` further action(s), `{st.reverted}` reverted")
            await self.bot.send_security_log(guild, emb)

    # ── punishment ──────────────────────────────────────────────
    async def punish(self, guild: discord.Guild, actor_id: int, level: Punish, reason: str) -> tuple[Punish | None, list[str]]:
        """Apply ``level``; on failure fall back to the next-milder response (ban→kick→timeout→strip)."""
        if level is Punish.NONE:
            return Punish.NONE, ["monitor mode · no action taken"]
        member = guild.get_member(actor_id)
        if member is None:
            try:
                member = await guild.fetch_member(actor_id)
            except discord.HTTPException:
                member = None
        lines: list[str] = []
        chain = [p for p in reversed(PUNISH_ORDER[1:]) if PUNISH_ORDER.index(p) <= PUNISH_ORDER.index(level)]
        if member is None:  # already left — only a ban is meaningful
            chain = [Punish.BAN]
        for step in chain:
            try:
                if step is Punish.BAN:
                    await guild.ban(discord.Object(id=actor_id), delete_message_seconds=3600, reason=reason)
                elif step is Punish.KICK:
                    await member.kick(reason=reason)
                elif step is Punish.TIMEOUT:
                    await member.timeout(timedelta(days=7), reason=reason)
                else:
                    removed = await self._strip(guild, member, reason)
                    if not removed:
                        lines.append("strip: no removable roles")
                        continue
                    lines.append("stripped roles: " + ", ".join(removed[:8]))
                lines.append(f"{step.value} applied")
                return step, lines
            except discord.HTTPException as exc:
                lines.append(f"{step.value} failed ({exc.status}) — falling back")
        return None, lines + ["⚠ offender could not be contained (outranks the bot?)"]

    @staticmethod
    async def _strip(guild: discord.Guild, member: discord.Member, reason: str) -> list[str]:
        me = guild.me
        roles = [r for r in member.roles if not r.is_default() and not r.managed and (me is None or r < me.top_role)]
        if roles:
            await member.remove_roles(*roles, reason=reason, atomic=False)
        return [r.name for r in roles]

    # ── rollback ────────────────────────────────────────────────
    async def rollback(self, guild: discord.Guild, action: Action, victims: list[Victim], actor_id: int) -> list[str]:
        reason = "[AEGIS] automatic rollback"
        cache = self.bot.structure
        ids = [v.target_id for v in victims if v.target_id]
        gid = guild.id

        async def attempt(label: str, coro_fns: list) -> list[str]:
            done = 0
            for fn in coro_fns:
                try:
                    done += bool(await fn())
                except Exception as exc:  # one failed restore must never abort the report
                    log.warning("rollback %s failed: %r", label, exc)
            return [f"{label}: {done}/{len(coro_fns)} restored"] if coro_fns else []

        if action is Action.CHANNEL_DELETE:
            specs = sorted(filter(None, (cache.channel(gid, i) for i in ids)), key=lambda s: s.type != CAT)
            return await attempt("channels", [
                (lambda s=s: create_channel(guild, s, reason=reason, role_map=cache.role_remap(gid))) for s in specs
            ]) or ["channels: no snapshot available"]
        if action is Action.ROLE_DELETE:
            async def make(spec):
                role, withheld = await create_role(guild, spec, reason=reason)
                cache.remember_role(gid, spec.id, role.id)
                return role
            specs = [s for s in (cache.role(gid, i) for i in ids) if s]
            out = await attempt("roles", [(lambda s=s: make(s)) for s in specs])
            return out + ["members and dangerous permissions are NOT re-granted — review manually"] if out else ["roles: no snapshot available"]
        if action is Action.CHANNEL_CREATE:
            return await attempt("rogue channels removed", [
                (lambda c=c: c.delete(reason=reason)) for c in (guild.get_channel(i) for i in ids) if c])
        if action is Action.ROLE_CREATE:
            return await attempt("rogue roles removed", [
                (lambda r=r: r.delete(reason=reason)) for r in (guild.get_role(i) for i in ids) if r and not r.managed])
        if action is Action.BAN:
            return await attempt("bans reverted", [(lambda i=i: self._unban(guild, i, reason)) for i in ids])
        if action is Action.UNBAN:
            return await attempt("unbans reverted (re-banned)", [
                (lambda i=i: guild.ban(discord.Object(id=i), reason=reason)) for i in ids])
        if action is Action.WEBHOOK_CREATE:
            try:
                hooks = [h for h in await guild.webhooks() if h.id in set(ids)]
            except discord.HTTPException:
                return ["webhooks: could not list (missing Manage Webhooks?)"]
            return await attempt("rogue webhooks removed", [(lambda h=h: h.delete(reason=reason)) for h in hooks])
        if action is Action.BOT_ADD:
            return await attempt("unauthorised bots kicked", [
                (lambda m=m: m.kick(reason=reason)) for m in (guild.get_member(i) for i in ids) if m])
        if action is Action.DANGEROUS_GRANT:
            return await attempt("privilege grants revoked", [(lambda v=v: self._revoke(guild, v.undo, reason)) for v in victims])
        if action in (Action.GUILD_UPDATE, Action.VANITY_UPDATE):
            return await attempt("server identity reverted", [lambda: self._revert_guild(guild, victims[0].undo, reason)])
        return ["not reversible by design — logged only"]

    @staticmethod
    async def _unban(guild: discord.Guild, user_id: int, reason: str) -> bool:
        try:
            await guild.unban(discord.Object(id=user_id), reason=reason)
        except discord.NotFound:
            return False
        return True

    @staticmethod
    async def _revoke(guild: discord.Guild, undo: dict[str, Any], reason: str) -> bool:
        if "role_ids" in undo:
            member = guild.get_member(undo["member_id"])
            roles = [r for r in (guild.get_role(i) for i in undo["role_ids"]) if r]
            if member is None or not roles:
                return False
            await member.remove_roles(*roles, reason=reason, atomic=False)
            return True
        role = guild.get_role(undo.get("role_id", 0))
        if role is None:
            return False
        await role.edit(permissions=discord.Permissions(undo["permissions"]), reason=reason)
        return True

    @staticmethod
    async def _revert_guild(guild: discord.Guild, undo: dict[str, Any], reason: str) -> bool:
        kw: dict[str, Any] = {}
        if undo.get("name"):
            kw["name"] = undo["name"]
        if "icon" in undo:
            icon = undo["icon"]
            try:
                kw["icon"] = await icon.read() if icon else None
            except discord.HTTPException:
                pass
        if undo.get("vanity"):
            kw["vanity_code"] = undo["vanity"]
        if not kw:
            return False
        await guild.edit(reason=reason, **kw)
        return True

    # ── upkeep ──────────────────────────────────────────────────
    def housekeeping(self) -> None:
        now = time.monotonic()
        for key, dq in list(self._victims.items()):
            if not dq or dq[-1].at < now - 3600:
                del self._victims[key]
        for key, st in list(self._contained.items()):
            if now >= st.until:
                del self._contained[key]
                self._locks.pop(key, None)
