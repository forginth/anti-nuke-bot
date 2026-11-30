"""Pure text-analysis helpers for the filter lattice (no Discord I/O — fully unit-testable)."""
from __future__ import annotations

import re
import time
import unicodedata
from collections import deque
from collections.abc import Iterable, Sequence
from urllib.parse import urlparse

# ── normalisation ───────────────────────────────────────────────

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­᠎"), None)
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i", "|": "i", "€": "e", "+": "t"})
# Cyrillic / Greek look-alikes commonly used to dodge filters.
_CONFUSABLES = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y", "і": "i", "ѕ": "s", "ј": "j",
    "ο": "o", "α": "a", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ρ": "p", "τ": "t", "υ": "u",
})


def normalize(text: str) -> str:
    """Casefold, strip diacritics / zero-width characters, fold full-width and look-alike letters."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.translate(_ZERO_WIDTH).casefold().translate(_CONFUSABLES)


def leet(text: str) -> str:
    return text.translate(_LEET)


_SPACED = re.compile(r"(?<!\w)(?:\w[\s.\-_*,]{1,2}){2,}\w(?!\w)")


def join_spaced_letters(text: str) -> str:
    """``s h i t`` / ``s.h.i.t`` → ``shit`` (only runs of single characters are joined)."""
    return _SPACED.sub(lambda m: re.sub(r"[\s.\-_*,]", "", m.group(0)), text)


# ── word filter ─────────────────────────────────────────────────


class WordFilter:
    """Word-boundary matcher with evasion handling.

    * whole-word by default — ``ass`` does **not** match ``class`` or ``assist``;
    * ``*`` wildcard at either end (``bad*`` matches ``badger``);
    * elongation (``shiiiit``), leetspeak (``sh1t``), spaced letters (``s h i t``),
      diacritics, full-width and look-alike characters;
    * multi-word phrases (``free nitro``) with flexible whitespace.
    """

    def __init__(self, terms: Iterable[str]) -> None:
        self._terms: list[str] = []
        self._pattern: re.Pattern[str] | None = None
        parts: list[str] = []
        for raw in terms:
            term = normalize(raw).strip()
            if not term or term in self._terms:
                continue
            body = term.strip("*")
            if not body:
                continue
            words = [re.sub(r"(?:[^\W_])", lambda m: re.escape(m.group(0)) + "+", w) if w.isalnum()
                     else re.escape(w) for w in body.split()]
            core = r"\s+".join(words)
            left = "" if term.startswith("*") else r"(?<!\w)"
            right = "" if term.endswith("*") else r"(?!\w)"
            parts.append(f"{left}(?:{core}){right}")
            self._terms.append(term)
        if parts:
            self._pattern = re.compile("|".join(f"({p})" for p in parts))

    def __bool__(self) -> bool:
        return self._pattern is not None

    def match(self, text: str) -> str | None:
        """Return the configured term that matched, else ``None``."""
        if self._pattern is None or not text:
            return None
        base = normalize(text)
        lt = leet(base)
        for variant in (base, lt, join_spaced_letters(base), join_spaced_letters(lt)):
            m = self._pattern.search(variant)
            if m and m.lastindex:
                return self._terms[m.lastindex - 1]
        return None


_FILTER_CACHE: dict[tuple[str, ...], WordFilter] = {}


def word_filter_for(terms: Sequence[str]) -> WordFilter:
    """Compiled filter cached by term tuple (recompiled automatically when config changes)."""
    key = tuple(terms)
    wf = _FILTER_CACHE.get(key)
    if wf is None:
        if len(_FILTER_CACHE) > 256:
            _FILTER_CACHE.clear()
        wf = _FILTER_CACHE[key] = WordFilter(key)
    return wf


# ── invites & links ─────────────────────────────────────────────

_INVITE = re.compile(
    r"(?:discord(?:app)?\.com/invite|discord\.(?:gg|io|me|li|link)|dsc\.gg|invite\.gg)/([\w-]{2,32})",
    re.IGNORECASE,
)
_OBFUSCATED_DOT = re.compile(r"\s*(?:\(\s*\.\s*\)|\[\s*\.\s*\]|\{\s*\.\s*\}|\(dot\)|\[dot\])\s*", re.IGNORECASE)
_AROUND_SEP = re.compile(r"\s*([./])\s*")


def find_invite_codes(text: str) -> list[str]:
    """Invite codes in ``text``, tolerant of ``discord . gg / abc`` style obfuscation."""
    if not text:
        return []
    cleaned = normalize(text)
    cleaned = _OBFUSCATED_DOT.sub(".", cleaned)
    cleaned = _AROUND_SEP.sub(r"\1", cleaned)
    return list(dict.fromkeys(m.group(1) for m in _INVITE.finditer(cleaned)))


_TLDS = (
    "com|net|org|io|gg|xyz|ru|co|me|tv|info|biz|us|uk|de|fr|app|dev|link|ly|to|cc|club|online|site|"
    "shop|top|vip|gift|gifts|click|live|fun|store|tk|ml|ga|cf|gq"
)
_URL = re.compile(
    rf"(?:https?://|www\.)[^\s<>\]\)\"']+|(?<![@\w./-])(?:[a-z0-9-]{{1,63}}\.)+(?:{_TLDS})(?![\w-])(?:/[^\s<>\]\)\"']*)?",
    re.IGNORECASE,
)


def extract_hosts(text: str) -> list[str]:
    """Hostnames of every link in ``text`` (scheme-less ``example.com`` included)."""
    hosts: list[str] = []
    for m in _URL.finditer(text or ""):
        raw = m.group(0).rstrip(".,;:!?")
        if "://" not in raw:
            raw = "http://" + raw
        try:
            host = urlparse(raw).hostname  # strips userinfo (``good.com@evil.com``) and port
        except ValueError:
            continue
        if host:
            hosts.append(host.lower().rstrip("."))
    return hosts


def normalize_domain(entry: str) -> str:
    """Normalise a user-supplied allow-list entry to a bare hostname."""
    entry = (entry or "").strip().lower()
    for prefix in ("https://", "http://"):
        entry = entry.removeprefix(prefix)
    entry = entry.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
    return entry.removeprefix("www.").strip(".")


def host_allowed(host: str, allow: Iterable[str]) -> bool:
    host = host.lower().removeprefix("www.")
    for entry in allow:
        d = normalize_domain(entry)
        if d and (host == d or host.endswith("." + d)):
            return True
    return False


# ── emoji / caps ────────────────────────────────────────────────

_CUSTOM_EMOJI = re.compile(r"<a?:\w{2,32}:\d+>")
_UNICODE_EMOJI = re.compile(
    "[\U0001F300-\U0001FAFF\U0001F000-\U0001F2FF☀-➿⭐⭕⌚-⏿\U0001F1E6-\U0001F1FF]"
)


def count_emojis(text: str) -> int:
    return len(_CUSTOM_EMOJI.findall(text or "")) + len(_UNICODE_EMOJI.findall(text or ""))


_STRIP_FOR_CAPS = re.compile(r"<[@#:][^>]*>|https?://\S+|:\w+:|`[^`]*`")


def caps_ratio(text: str, min_letters: int = 12) -> float | None:
    """Share of upper-case letters (0–1), or ``None`` when too short to judge."""
    letters = [c for c in _STRIP_FOR_CAPS.sub("", text or "") if c.isalpha()]
    if len(letters) < min_letters:
        return None
    return sum(1 for c in letters if c.isupper()) / len(letters)


def content_key(text: str) -> str | None:
    """Canonical form for duplicate detection; ``None`` for empty content."""
    key = " ".join(normalize(text).split())
    return key or None


# ── spam tracking ───────────────────────────────────────────────


class SpamTracker:
    """Per-user message history for velocity and duplicate detection.

    Remembers message refs so the *whole burst* can be deleted, not only the last
    message. Memory is bounded: histories are trimmed by age on every record and idle
    users are dropped by :meth:`prune`.
    """

    HISTORY = 60.0  # seconds of history kept

    def __init__(self, max_users: int = 50_000) -> None:
        self._users: dict[tuple[int, int], deque[tuple[float, int, int, str | None]]] = {}
        self.max_users = max_users

    def __len__(self) -> int:
        return len(self._users)

    def record(
        self, guild_id: int, user_id: int, channel_id: int, message_id: int, key: str | None,
        now: float | None = None,
    ) -> None:
        now = time.monotonic() if now is None else now
        uk = (guild_id, user_id)
        dq = self._users.get(uk)
        if dq is None:
            if len(self._users) >= self.max_users:
                self.prune(now)
                if len(self._users) >= self.max_users:
                    self._users.pop(next(iter(self._users)))
            dq = self._users[uk] = deque()
        dq.append((now, channel_id, message_id, key))
        cutoff = now - self.HISTORY
        while dq and dq[0][0] < cutoff:
            dq.popleft()

    def velocity(self, guild_id: int, user_id: int, window: float, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        dq = self._users.get((guild_id, user_id))
        return sum(1 for t, *_ in dq if t >= now - window) if dq else 0

    def duplicates(self, guild_id: int, user_id: int, key: str | None, within: float = 10.0,
                   now: float | None = None) -> int:
        if key is None:
            return 0
        now = time.monotonic() if now is None else now
        dq = self._users.get((guild_id, user_id))
        return sum(1 for t, _c, _m, k in dq if k == key and t >= now - within) if dq else 0

    def recent(self, guild_id: int, user_id: int, within: float, now: float | None = None) -> list[tuple[int, int]]:
        """``[(channel_id, message_id), …]`` posted by the user in the last ``within`` seconds."""
        now = time.monotonic() if now is None else now
        dq = self._users.get((guild_id, user_id))
        return [(c, m) for t, c, m, _k in dq if t >= now - within] if dq else []

    def clear(self, guild_id: int, user_id: int) -> None:
        self._users.pop((guild_id, user_id), None)

    def prune(self, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        cutoff = now - self.HISTORY
        dead = [k for k, dq in self._users.items() if not dq or dq[-1][0] < cutoff]
        for k in dead:
            del self._users[k]
        return len(dead)


# ── raid-name heuristics ────────────────────────────────────────

_STEM_STRIP = re.compile(r"[\d_\-.\s]+")


def name_stem(name: str) -> str:
    """Pattern stem of a username: ``user_1234`` and ``user_1235`` share the stem ``user``."""
    return _STEM_STRIP.sub("", normalize(name))
