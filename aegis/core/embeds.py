"""Neon embed language — the AEGIS visual identity."""
from __future__ import annotations

import discord

from aegis import __version__ as VERSION  # single source of truth for the version string

from .timeutil import from_ts


class Palette:
    NEON = 0x00E5FF
    VIOLET = 0x8B5CF6
    OK = 0x2DFFA9
    WARN = 0xFFB020
    DANGER = 0xFF3B6B
    GRID = 0x11151C


BRAND = "AEGIS ▚ SEC-GRID"

# Discord embed limits
DESC_MAX = 4096
FIELD_MAX = 1024


def clip(text: str | None, limit: int = FIELD_MAX, *, placeholder: str = "—") -> str:
    """Truncate to ``limit`` characters (with an ellipsis) — never empty."""
    if not text:
        return placeholder
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def safe_text(text: str | None, limit: int = FIELD_MAX) -> str:
    """User-supplied text made safe to echo: no pings, no broken code fences."""
    return clip(discord.utils.escape_mentions(text or "").replace("```", "ˋˋˋ"), limit)


def _finish(embed: discord.Embed, hint: str = "") -> discord.Embed:
    suffix = f" · {hint}" if hint else ""
    embed.set_footer(text=f"{BRAND} v{VERSION}{suffix}")
    return embed


def brand(title: str, description: str | None = None, *, color: int = Palette.NEON) -> discord.Embed:
    embed = discord.Embed(
        title=title, description=clip(description, DESC_MAX, placeholder="") or None,
        color=color, timestamp=discord.utils.utcnow(),
    )
    embed.set_author(name=BRAND)
    return _finish(embed)


def ok(title: str, description: str | None = None) -> discord.Embed:
    return brand(title, description, color=Palette.OK)


def warn(title: str, description: str | None = None) -> discord.Embed:
    return brand(title, description, color=Palette.WARN)


def danger(title: str, description: str | None = None) -> discord.Embed:
    return brand(title, description, color=Palette.DANGER)


def info(title: str, description: str | None = None) -> discord.Embed:
    return brand(title, description, color=Palette.VIOLET)


def bar(ratio: float, width: int = 12) -> str:
    """Neon progress meter: ▰▰▰▰▰▱▱▱"""
    ratio = max(0.0, min(1.0, ratio))
    filled = round(ratio * width)
    return "▰" * filled + "▱" * (width - filled)


def case_embed(row, guild: discord.Guild) -> discord.Embed:
    embed = discord.Embed(
        title=f"CASE #{row['case_no']} ─ {str(row['kind']).upper()}",
        color=Palette.NEON,
        timestamp=from_ts(row["created_at"]),
    )
    embed.add_field(name="subject", value=f"<@{row['user_id']}> · `{row['user_id']}`")
    embed.add_field(name="moderator", value=f"<@{row['moderator_id']}>")
    embed.add_field(name="issued", value=discord.utils.format_dt(from_ts(row["created_at"]), "R"))
    embed.add_field(name="reason", value=safe_text(row["reason"], 1000) if row["reason"] else "no reason logged", inline=False)
    if row["duration"]:
        embed.add_field(name="duration", value=row["duration"])
    embed.set_footer(text=f"{BRAND} v{VERSION} · {guild.name}")
    return embed
