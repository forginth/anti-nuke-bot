"""Configuration layer — environment loading + per-guild security profiles.

``GuildConfig`` is persisted as JSON in the ``guilds`` table. Loading is
*schema-driven*: every field is coerced according to its type annotation, so a
field can never silently fail to round-trip (the previous implementation
dropped every ``str`` and ``None``-defaulted field on reload, which reset the
account-age gate and the panic restore state on each restart).
"""
from __future__ import annotations

import copy
import json
import os
import types
import typing
from dataclasses import asdict, dataclass, field, fields
from enum import StrEnum
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Action(StrEnum):
    """Every nuke vector the grid watches."""

    CHANNEL_DELETE = "channel_delete"
    CHANNEL_CREATE = "channel_create"
    ROLE_DELETE = "role_delete"
    ROLE_CREATE = "role_create"
    BAN = "ban"
    KICK = "kick"
    UNBAN = "unban"
    WEBHOOK_CREATE = "webhook_create"
    WEBHOOK_DELETE = "webhook_delete"
    PRUNE = "prune"
    BOT_ADD = "bot_add"
    GUILD_UPDATE = "guild_update"
    VANITY_UPDATE = "vanity_update"
    EMOJI_DELETE = "emoji_delete"
    DANGEROUS_GRANT = "dangerous_grant"


class Punish(StrEnum):
    """Response levels for a matched threat signature, mildest → harshest."""

    NONE = "none"
    STRIP = "strip"
    TIMEOUT = "timeout"
    KICK = "kick"
    BAN = "ban"


PUNISH_ORDER: tuple[Punish, ...] = (
    Punish.NONE, Punish.STRIP, Punish.TIMEOUT, Punish.KICK, Punish.BAN,
)

Threshold = tuple[int, float]

DEFAULT_THRESHOLDS: dict[str, Threshold] = {
    Action.CHANNEL_DELETE.value: (3, 15.0),
    Action.CHANNEL_CREATE.value: (5, 20.0),
    Action.ROLE_DELETE.value: (3, 15.0),
    Action.ROLE_CREATE.value: (5, 20.0),
    Action.BAN.value: (3, 15.0),
    Action.KICK.value: (3, 15.0),
    Action.UNBAN.value: (4, 20.0),
    Action.WEBHOOK_CREATE.value: (2, 30.0),
    Action.WEBHOOK_DELETE.value: (4, 20.0),
    Action.PRUNE.value: (1, 60.0),
    Action.BOT_ADD.value: (1, 60.0),
    Action.GUILD_UPDATE.value: (1, 30.0),
    Action.VANITY_UPDATE.value: (1, 30.0),
    Action.EMOJI_DELETE.value: (5, 20.0),
    Action.DANGEROUS_GRANT.value: (1, 30.0),
}

DEFAULT_PUNISHMENTS: dict[str, str] = {
    Action.CHANNEL_DELETE.value: Punish.BAN.value,
    Action.CHANNEL_CREATE.value: Punish.TIMEOUT.value,
    Action.ROLE_DELETE.value: Punish.BAN.value,
    Action.ROLE_CREATE.value: Punish.TIMEOUT.value,
    Action.BAN.value: Punish.BAN.value,
    Action.KICK.value: Punish.BAN.value,
    Action.UNBAN.value: Punish.KICK.value,
    Action.WEBHOOK_CREATE.value: Punish.BAN.value,
    Action.WEBHOOK_DELETE.value: Punish.KICK.value,
    Action.PRUNE.value: Punish.BAN.value,
    Action.BOT_ADD.value: Punish.BAN.value,
    Action.GUILD_UPDATE.value: Punish.BAN.value,
    Action.VANITY_UPDATE.value: Punish.TIMEOUT.value,
    Action.EMOJI_DELETE.value: Punish.TIMEOUT.value,
    Action.DANGEROUS_GRANT.value: Punish.BAN.value,
}

_VALID_PUNISH = {p.value for p in Punish}
_VALID_ACTIONS = {a.value for a in Action}

RAID_ACTIONS = ("none", "timeout", "kick", "ban")
AGE_ACTIONS = ("none", "kick", "ban")

# (min, max) — values outside are clamped on load so a hand-edited or corrupted
# config can never produce a degenerate trip-wire (e.g. "0 events").
_LIMITS: dict[str, tuple[float, float]] = {
    "raid_joins": (2, 500),
    "raid_window": (2.0, 600.0),
    "raid_mode_minutes": (1, 240),
    "min_account_age_days": (0, 365),
    "spam_messages": (2, 100),
    "spam_window": (1.0, 120.0),
    "dup_messages": (2, 50),
    "mention_limit": (1, 100),
    "max_emojis": (1, 200),
    "caps_percent": (0, 100),
    "strike_limit": (1, 20),
    "strike_window": (30.0, 86400.0),
    "strike_timeout_minutes": (1, 40320),
}

_LIST_CAPS = {
    "link_allow": 200, "badwords": 300, "locked_channels": 1000,
    "automod_ignored_channels": 200, "automod_ignored_roles": 100,
}

LockPrev = dict[str, dict[str, bool | None]]


@dataclass(slots=True)
class GuildConfig:
    """Per-guild security profile. JSON-serialisable, default-merged on load."""

    # ── anti-nuke ──
    antinuke_enabled: bool = True
    thresholds: dict[str, Threshold] = field(default_factory=lambda: dict(DEFAULT_THRESHOLDS))
    punishments: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PUNISHMENTS))

    # ── feeds ──
    log_channel_id: int | None = None          # security feed
    join_log_channel_id: int | None = None     # joins / exits
    message_log_channel_id: int | None = None  # edits / deletes (falls back to security feed)

    # ── raid guard ──
    raid_joins: int = 8
    raid_window: float = 10.0
    raid_lockdown: bool = True          # raise verification level while a raid is live
    raid_action: str = "none"           # none | timeout | kick | ban — applied to raid joiners
    raid_mode_minutes: int = 10         # raid mode auto-expires after this long without a new wave
    raid_until: float = 0.0             # epoch seconds, 0 = no raid in progress
    raid_prev_verification: int | None = None
    min_account_age_days: int = 0
    young_action: str = "none"          # none | kick | ban

    # ── automod ──
    anti_invite: bool = True
    anti_link: bool = False
    link_allow: list[str] = field(default_factory=list)
    spam_messages: int = 7
    spam_window: float = 5.0
    dup_messages: int = 3
    mention_limit: int = 6
    max_emojis: int = 12
    caps_percent: int = 0               # 0 = off
    badwords: list[str] = field(default_factory=list)
    strike_limit: int = 3
    strike_window: float = 900.0
    strike_timeout_minutes: int = 10
    automod_ignored_channels: list[int] = field(default_factory=list)
    automod_ignored_roles: list[int] = field(default_factory=list)

    # ── moderation ──
    dm_on_action: bool = True

    # ── panic / lockdown state ──
    panic_mode: bool = False
    panic_prev_verification: int | None = None
    locked_channels: list[int] = field(default_factory=list)
    # channel id (str) → previous tri-state values of the keys we changed on @everyone
    lock_prev: LockPrev = field(default_factory=dict)

    # ── (de)serialisation ────────────────────────────────────────
    @classmethod
    def from_json(cls, raw: str | None) -> "GuildConfig":
        cfg = cls()
        if not raw:
            return cfg
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return cfg
        if not isinstance(data, dict):
            return cfg
        hints = _hints()
        for key, value in data.items():
            if key not in hints:
                continue
            try:
                if key == "thresholds":
                    cfg.thresholds = _load_thresholds(value)
                elif key == "punishments":
                    cfg.punishments = _load_punishments(value)
                elif key == "lock_prev":
                    cfg.lock_prev = _load_lock_prev(value)
                else:
                    setattr(cfg, key, _coerce(value, hints[key]))
            except (TypeError, ValueError, OverflowError):
                continue  # keep the default for any single corrupt field
        cfg.normalize()
        return cfg

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    def clone(self) -> "GuildConfig":
        return copy.deepcopy(self)

    def normalize(self) -> None:
        """Clamp numbers, drop invalid enum values, cap list sizes."""
        for name, (lo, hi) in _LIMITS.items():
            value = getattr(self, name)
            setattr(self, name, type(value)(min(max(value, lo), hi)))
        if self.raid_action not in RAID_ACTIONS:
            self.raid_action = "none"
        if self.young_action not in AGE_ACTIONS:
            self.young_action = "none"
        for name, cap in _LIST_CAPS.items():
            setattr(self, name, list(getattr(self, name))[:cap])
        for fld in ("raid_prev_verification", "panic_prev_verification"):
            value = getattr(self, fld)
            if value is not None and not 0 <= value <= 4:
                setattr(self, fld, None)
        self.raid_until = max(0.0, float(self.raid_until))


# ── coercion helpers ────────────────────────────────────────────

_HINTS: dict[str, typing.Any] | None = None


def _hints() -> dict[str, typing.Any]:
    global _HINTS
    if _HINTS is None:
        resolved = typing.get_type_hints(GuildConfig)
        _HINTS = {f.name: resolved[f.name] for f in fields(GuildConfig)}
    return _HINTS


def _to_bool(value: typing.Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _coerce(value: typing.Any, hint: typing.Any) -> typing.Any:
    if hint is bool:
        return _to_bool(value)
    if hint is int:
        return int(value)
    if hint is float:
        return float(value)
    if hint is str:
        return str(value)
    origin = typing.get_origin(hint)
    args = typing.get_args(hint)
    if origin in (typing.Union, types.UnionType):
        inner = [a for a in args if a is not type(None)]
        if value is None or value == "":
            return None
        return _coerce(value, inner[0])
    if origin is list:
        if not isinstance(value, list):
            raise TypeError("expected list")
        return [_coerce(v, args[0]) for v in value]
    raise TypeError(f"unsupported config type {hint!r}")


def _load_thresholds(value: typing.Any) -> dict[str, Threshold]:
    merged = dict(DEFAULT_THRESHOLDS)
    if not isinstance(value, dict):
        return merged
    for action, pair in value.items():
        if action not in _VALID_ACTIONS or not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        try:
            count, window = int(pair[0]), float(pair[1])
        except (TypeError, ValueError):
            continue
        merged[action] = (min(max(count, 1), 500), min(max(window, 1.0), 3600.0))
    return merged


def _load_punishments(value: typing.Any) -> dict[str, str]:
    merged = dict(DEFAULT_PUNISHMENTS)
    if not isinstance(value, dict):
        return merged
    for action, punish in value.items():
        if action in _VALID_ACTIONS and punish in _VALID_PUNISH:
            merged[action] = punish
    return merged


def _load_lock_prev(value: typing.Any) -> LockPrev:
    out: LockPrev = {}
    if not isinstance(value, dict):
        return out
    for cid, prev in list(value.items())[:1000]:
        if not str(cid).isdigit() or not isinstance(prev, dict):
            continue
        out[str(cid)] = {
            str(k): (None if v is None else bool(v)) for k, v in prev.items() if isinstance(k, str)
        }
    return out


# ── process-level config ────────────────────────────────────────


@dataclass(slots=True)
class BotConfig:
    token: str
    owner_ids: frozenset[int]
    dev_guild_id: int | None
    db_path: Path
    data_dir: Path
    log_level: str = "INFO"


def load_bot_config(env_file: Path | None = None) -> BotConfig:
    load_dotenv(env_file or PROJECT_ROOT / ".env")
    token = (os.getenv("DISCORD_TOKEN") or "").strip().strip('"').strip("'")
    if not token or "paste-your" in token:
        raise SystemExit(
            "[aegis] DISCORD_TOKEN missing — copy .env.example to .env and paste your bot token."
        )
    owners = frozenset(
        int(x) for x in (os.getenv("OWNER_IDS") or "").replace(" ", "").split(",") if x.strip().isdigit()
    )
    dev = (os.getenv("DEV_GUILD_ID") or "").strip()
    data_dir = Path(os.getenv("AEGIS_DATA_DIR") or PROJECT_ROOT / "data")
    return BotConfig(
        token=token,
        owner_ids=owners,
        dev_guild_id=int(dev) if dev.isdigit() else None,
        db_path=data_dir / "aegis.db",
        data_dir=data_dir,
        log_level=(os.getenv("AEGIS_LOG_LEVEL") or "INFO").upper(),
    )
