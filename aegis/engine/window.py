"""Sliding-window event tracker — the grid's trip-wire math."""
from __future__ import annotations

import time
from collections import deque
from collections.abc import Hashable

WindowKey = Hashable


class SlidingWindow:
    __slots__ = ("window", "hits", "total")

    def __init__(self, window: float) -> None:
        self.window = window
        self.hits: deque[tuple[float, int]] = deque()
        self.total = 0

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        while self.hits and self.hits[0][0] < cutoff:
            self.total -= self.hits.popleft()[1]

    def record(self, weight: int = 1, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        self._prune(now)
        weight = max(1, int(weight))
        self.hits.append((now, weight))
        self.total += weight
        return self.total

    def count(self, now: float | None = None) -> int:
        self._prune(time.monotonic() if now is None else now)
        return self.total

    def reset(self) -> None:
        self.hits.clear()
        self.total = 0

    @property
    def last_hit(self) -> float:
        return self.hits[-1][0] if self.hits else 0.0


class RateTracker:
    """Per-key sliding windows with bounded memory.

    Keys are tuples like ``(guild_id, "spam", user_id)``. The window length is
    re-tuned live if the config changes between hits. Idle windows are removed by
    :meth:`prune_idle` (called from the bot's maintenance loop) and the table is
    hard-capped so a flood of unique keys can never exhaust memory.
    """

    __slots__ = ("_windows", "max_keys")

    def __init__(self, max_keys: int = 100_000) -> None:
        self._windows: dict[WindowKey, SlidingWindow] = {}
        self.max_keys = max_keys

    def __len__(self) -> int:
        return len(self._windows)

    def hit(self, key: WindowKey, window: float, weight: int = 1) -> int:
        """Record ``weight`` events; returns the weighted count inside the window."""
        win = self._windows.get(key)
        if win is None:
            if len(self._windows) >= self.max_keys:
                self.prune_idle()
                if len(self._windows) >= self.max_keys:
                    self._evict_oldest()
            win = self._windows[key] = SlidingWindow(window)
        elif win.window != window:
            win.window = window
        return win.record(weight)

    def count(self, key: WindowKey) -> int:
        win = self._windows.get(key)
        return win.count() if win else 0

    def reset(self, key: WindowKey) -> None:
        win = self._windows.get(key)
        if win:
            win.reset()

    def prune_idle(self) -> int:
        """Drop windows with no hits inside their window. Returns how many were removed."""
        now = time.monotonic()
        dead = [k for k, w in self._windows.items() if w.count(now) == 0]
        for k in dead:
            del self._windows[k]
        return len(dead)

    def _evict_oldest(self) -> None:
        victims = sorted(self._windows.items(), key=lambda kv: kv[1].last_hit)[: max(1, self.max_keys // 10)]
        for k, _ in victims:
            del self._windows[k]
