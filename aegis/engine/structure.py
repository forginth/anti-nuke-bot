"""Server-structure specs + a live cache used to undo deletions.

One spec format serves both live rollback (channel/role deleted by a nuker) and
persisted ``/antinuke snapshot`` checkpoints. The cache is kept current from gateway
events, so the *pre-deletion* state (incl. permission overwrites, category, position)
is known even when the audit entry arrives before the delete event.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field, fields
from typing import Any

import discord

DANGEROUS_PERMS = (
    "administrator", "manage_guild", "manage_roles", "manage_channels",
    "manage_webhooks", "ban_members", "kick_members", "manage_messages",
)
# Channel-level bits never resurrected on restore (a poisoned overwrite must not survive a rollback).
_STRUCTURAL = discord.Permissions(manage_channels=True, manage_roles=True, manage_webhooks=True).value

CAT, TEXT, VOICE, NEWS, STAGE, FORUM, MEDIA = 4, 0, 2, 5, 13, 15, 16
DEAD_TTL = 1800.0


def is_dangerous(perms: discord.Permissions) -> list[str]:
    return [p for p in DANGEROUS_PERMS if getattr(perms, p)]


def sanitize_role_perms(value: int) -> tuple[int, list[str]]:
    """Strip dangerous bits from a permission integer → ``(safe_value, withheld_names)``."""
    perms = discord.Permissions(value)
    withheld = is_dangerous(perms)
    for name in withheld:
        setattr(perms, name, False)
    return perms.value, withheld


@dataclass(slots=True)
class OverwriteSpec:
    kind: str  # "role" | "member"
    id: int
    name: str
    allow: int
    deny: int


@dataclass(slots=True)
class ChannelSpec:
    id: int
    name: str
    type: int
    position: int = 0
    category_id: int | None = None
    category_name: str | None = None
    topic: str | None = None
    nsfw: bool = False
    slowmode: int = 0
    bitrate: int | None = None
    user_limit: int | None = None
    overwrites: list[OverwriteSpec] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ChannelSpec":
        """Accepts current *and* legacy (v2 ``parent``-only) snapshot dicts."""
        known = {f.name for f in fields(cls)}
        kw = {k: v for k, v in d.items() if k in known and k != "overwrites"}
        kw.setdefault("id", 0)
        kw.setdefault("category_name", d.get("parent"))
        kw["overwrites"] = [OverwriteSpec(**o) for o in d.get("overwrites", []) if isinstance(o, dict)]
        return cls(**kw)


@dataclass(slots=True)
class RoleSpec:
    id: int
    name: str
    colour: int = 0
    hoist: bool = False
    mentionable: bool = False
    permissions: int = 0
    position: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "RoleSpec":
        known = {f.name for f in fields(cls)}
        kw = {k: v for k, v in d.items() if k in known}
        kw.setdefault("id", 0)
        kw.setdefault("colour", d.get("color", 0))
        return cls(**kw)


def channel_spec(ch: discord.abc.GuildChannel) -> ChannelSpec:
    cat = getattr(ch, "category", None)
    overwrites = []
    for target, ow in ch.overwrites.items():
        allow, deny = ow.pair()
        is_role = isinstance(target, discord.Role) or getattr(target, "type", None) is discord.Role
        overwrites.append(OverwriteSpec(
            "role" if is_role else "member", target.id,
            target.name if isinstance(target, discord.Role) else "", allow.value, deny.value,
        ))
    return ChannelSpec(
        id=ch.id, name=ch.name, type=ch.type.value, position=ch.position,
        category_id=cat.id if cat else None, category_name=cat.name if cat else None,
        topic=getattr(ch, "topic", None), nsfw=bool(getattr(ch, "nsfw", False)),
        slowmode=int(getattr(ch, "slowmode_delay", 0) or 0),
        bitrate=getattr(ch, "bitrate", None), user_limit=getattr(ch, "user_limit", None),
        overwrites=overwrites,
    )


def role_spec(role: discord.Role) -> RoleSpec:
    return RoleSpec(role.id, role.name, role.colour.value, role.hoist, role.mentionable,
                    role.permissions.value, role.position)


class StructureCache:
    """Live specs per guild + a short-lived graveyard of deleted channels/roles."""

    def __init__(self) -> None:
        self._channels: dict[int, dict[int, ChannelSpec]] = {}
        self._roles: dict[int, dict[int, RoleSpec]] = {}
        self._dead_channels: dict[tuple[int, int], tuple[float, ChannelSpec]] = {}
        self._dead_roles: dict[tuple[int, int], tuple[float, RoleSpec]] = {}
        self._remap: dict[int, dict[int, int]] = {}  # guild → old role id → restored role id

    def prime(self, guild: discord.Guild) -> None:
        self._channels[guild.id] = {c.id: channel_spec(c) for c in guild.channels}
        self._roles[guild.id] = {r.id: role_spec(r) for r in guild.roles}

    def forget(self, guild_id: int) -> None:
        self._channels.pop(guild_id, None)
        self._roles.pop(guild_id, None)
        self._remap.pop(guild_id, None)

    def channel_changed(self, ch: discord.abc.GuildChannel) -> None:
        self._channels.setdefault(ch.guild.id, {})[ch.id] = channel_spec(ch)

    def channel_deleted(self, ch: discord.abc.GuildChannel) -> None:
        spec = channel_spec(ch)
        self._channels.get(ch.guild.id, {}).pop(ch.id, None)
        self._dead_channels[(ch.guild.id, ch.id)] = (time.monotonic(), spec)

    def role_changed(self, role: discord.Role) -> None:
        self._roles.setdefault(role.guild.id, {})[role.id] = role_spec(role)

    def role_deleted(self, role: discord.Role) -> None:
        spec = role_spec(role)
        self._roles.get(role.guild.id, {}).pop(role.id, None)
        self._dead_roles[(role.guild.id, role.id)] = (time.monotonic(), spec)

    def channel(self, gid: int, cid: int) -> ChannelSpec | None:
        dead = self._dead_channels.get((gid, cid))
        return dead[1] if dead else self._channels.get(gid, {}).get(cid)

    def role(self, gid: int, rid: int) -> RoleSpec | None:
        dead = self._dead_roles.get((gid, rid))
        return dead[1] if dead else self._roles.get(gid, {}).get(rid)

    def remember_role(self, gid: int, old_id: int, new_id: int) -> None:
        self._remap.setdefault(gid, {})[old_id] = new_id

    def role_remap(self, gid: int) -> dict[int, int]:
        return self._remap.get(gid, {})

    def housekeeping(self) -> None:
        cutoff = time.monotonic() - DEAD_TTL
        for store in (self._dead_channels, self._dead_roles):
            for key in [k for k, (ts, _) in store.items() if ts < cutoff]:
                del store[key]


# ── materialisation ─────────────────────────────────────────────


def _role_by_name(guild: discord.Guild, name: str) -> discord.Role | None:
    return discord.utils.find(lambda r: r.name == name, guild.roles) if name else None


def build_overwrites(
    guild: discord.Guild, spec: ChannelSpec, role_map: dict[int, int] | None = None
) -> dict[discord.Role | discord.Object, discord.PermissionOverwrite]:
    out: dict[Any, discord.PermissionOverwrite] = {}
    role_map = role_map or {}
    for ow in spec.overwrites:
        if ow.kind == "role":
            if ow.id == guild.id:
                target: Any = guild.default_role
            else:
                target = (guild.get_role(role_map.get(ow.id, ow.id)) or _role_by_name(guild, ow.name))
            if target is None:
                continue
        else:
            target = discord.Object(id=ow.id)
        out[target] = discord.PermissionOverwrite.from_pair(
            discord.Permissions(ow.allow & ~_STRUCTURAL), discord.Permissions(ow.deny)
        )
    return out


def find_category(guild: discord.Guild, spec: ChannelSpec) -> discord.CategoryChannel | None:
    if spec.category_id:
        cat = guild.get_channel(spec.category_id)
        if isinstance(cat, discord.CategoryChannel):
            return cat
    if spec.category_name:
        return discord.utils.find(lambda c: c.name == spec.category_name, guild.categories)
    return None


async def create_channel(
    guild: discord.Guild, spec: ChannelSpec, *, reason: str, role_map: dict[int, int] | None = None
) -> discord.abc.GuildChannel | None:
    """Re-create a channel from its spec. Returns ``None`` for unsupported types."""
    ows = build_overwrites(guild, spec, role_map)
    common: dict[str, Any] = {"reason": reason, "overwrites": ows, "position": max(spec.position, 0)}
    if spec.type == CAT:
        return await guild.create_category(spec.name, **common)
    common["category"] = find_category(guild, spec)
    if spec.type in (VOICE, STAGE):
        extra: dict[str, Any] = {"user_limit": spec.user_limit or 0}
        if spec.bitrate:
            extra["bitrate"] = min(spec.bitrate, int(guild.bitrate_limit))
        make = guild.create_voice_channel if spec.type == VOICE else guild.create_stage_channel
        return await make(spec.name, **common, **extra)
    if spec.type in (TEXT, NEWS, FORUM, MEDIA):
        extra = {"nsfw": spec.nsfw, "slowmode_delay": spec.slowmode}
        if spec.topic:
            extra["topic"] = spec.topic
        if spec.type in (FORUM, MEDIA):
            return await guild.create_forum(spec.name, **common, **extra, media=spec.type == MEDIA)
        return await guild.create_text_channel(spec.name, **common, **extra, news=spec.type == NEWS)
    return None


async def create_role(guild: discord.Guild, spec: RoleSpec, *, reason: str) -> tuple[discord.Role, list[str]]:
    """Re-create a role with dangerous permissions withheld → ``(role, withheld_names)``."""
    safe, withheld = sanitize_role_perms(spec.permissions)
    role = await guild.create_role(
        name=spec.name, permissions=discord.Permissions(safe), colour=discord.Colour(spec.colour),
        hoist=spec.hoist, mentionable=spec.mentionable, reason=reason,
    )
    me = guild.me
    if me is not None and spec.position > 0:
        try:  # best effort — cannot sit at or above our own top role
            await role.edit(position=min(spec.position, me.top_role.position - 1), reason=reason)
        except discord.HTTPException:
            pass
    return role, withheld


async def restore_snapshot(guild: discord.Guild, data: dict[str, Any], *, reason: str) -> tuple[int, int, int]:
    """Re-create roles/channels from a persisted snapshot that are missing in ``guild``.

    Matching is by name (roles) and type+name (channels); nothing existing is touched.
    Returns ``(roles_created, channels_created, failures)``. Accepts legacy v2 snapshots.
    """
    roles = [RoleSpec.from_dict(r) for r in data.get("roles", []) if isinstance(r, dict) and r.get("name")]
    chans = [ChannelSpec.from_dict(c) for c in data.get("channels", []) if isinstance(c, dict) and c.get("name")]
    by_name = {r.name.lower(): r for r in guild.roles}
    role_map: dict[int, int] = {}
    made_r = made_c = failed = 0
    for spec in sorted(roles, key=lambda s: s.position):
        have = by_name.get(spec.name.lower())
        if have is None:
            try:
                have, _ = await create_role(guild, spec, reason=reason)
            except discord.HTTPException:
                failed += 1
                continue
            by_name[spec.name.lower()] = have
            made_r += 1
        if spec.id:
            role_map[spec.id] = have.id
    existing = {(c.type.value, c.name.lower()) for c in guild.channels}
    for spec in sorted(chans, key=lambda s: (s.type != CAT, s.position)):
        if (spec.type, spec.name.lower()) in existing:
            continue
        try:
            if await create_channel(guild, spec, reason=reason, role_map=role_map):
                existing.add((spec.type, spec.name.lower()))
                made_c += 1
        except discord.HTTPException:
            failed += 1
    return made_r, made_c, failed


def snapshot_of(guild: discord.Guild) -> dict[str, Any]:
    return {
        "v": 3,
        "roles": [role_spec(r).to_dict() for r in guild.roles if not r.is_default() and not r.managed],
        "channels": [channel_spec(c).to_dict() for c in guild.channels],
    }
