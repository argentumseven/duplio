"""The pictures held in memory: finished thumbnails of remote drives, up to a limit.

A thumbnail fetched from a remote drive is held here, where it costs nothing to show again, and is saved to the disk buffer
(``store.py``) by the preview service. When memory is full the ones looked at longest ago leave; those already saved are
simply dropped, the others are handed back to be written first. Pictures of the folder on screen are never pushed out to make
room for each other: when memory is full of them the next one goes to disk only, so the part nearest the viewer (which is
fetched first) stays in memory.

Nothing here touches the disk or Tk.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Iterable
from typing import NamedTuple

from duplio.preview.store import StoredThumb, ThumbStore

OVERHEAD = 200  # bytes counted for each held picture besides its data (the bookkeeping around it)


class Spilled(NamedTuple):
    """A picture that left memory without having been saved: the caller writes it to the disk buffer."""

    key: str
    drive: str
    thumb: StoredThumb


class _Held(NamedTuple):
    thumb: StoredThumb
    drive: str
    cost: int


class MemoryTier:
    """Thumbnails in memory, up to a byte limit, least recently used first out (the folder on screen last)."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(0, max_bytes)
        self._lock = threading.Lock()
        self._items: OrderedDict[str, _Held] = OrderedDict()  # oldest first
        self._bytes = 0
        self._unsaved: OrderedDict[str, None] = OrderedDict()  # held here and not yet in the disk buffer, oldest first
        self._unsaved_bytes = 0
        self._pinned: frozenset[str] = frozenset()

    # ------------------------------------------------------------------ access
    def get(self, key: str) -> StoredThumb | None:
        with self._lock:
            held = self._items.get(key)
            if held is None:
                return None
            self._items.move_to_end(key)
            return held.thumb

    def has(self, key: str) -> bool:
        with self._lock:
            return key in self._items

    def put(self, key: str, drive: str, thumb: StoredThumb) -> list[Spilled]:
        """Hold a picture that was just fetched. Returns the ones that no longer fit and were never saved (possibly this one)."""
        with self._lock:
            self._forget(key)
            self._insert(key, drive, thumb)
            self._unsaved[key] = None
            self._unsaved_bytes += len(thumb.data)
            if self._bytes <= self.max_bytes:
                return []
            return self._make_room(newcomer=key, allow_pinned=False)

    def offer(self, key: str, drive: str, thumb: StoredThumb) -> bool:
        """Hold a copy of a picture that is in the disk buffer, if there is room to spare: nothing is pushed out for it."""
        with self._lock:
            if key in self._items:
                return True
            if self._bytes + len(thumb.data) + OVERHEAD > self.max_bytes:
                return False
            self._insert(key, drive, thumb)
            return True

    def _insert(self, key: str, drive: str, thumb: StoredThumb) -> None:
        cost = len(thumb.data) + OVERHEAD
        self._items[key] = _Held(thumb, drive, cost)
        self._bytes += cost

    def _forget(self, key: str) -> _Held | None:
        """Take a picture out (caller holds the lock)."""
        held = self._items.pop(key, None)
        if held is not None:
            self._bytes -= held.cost
            self._mark_saved(key, held)
        return held

    def _mark_saved(self, key: str, held: _Held) -> bool:
        if key not in self._unsaved:
            return False
        del self._unsaved[key]
        self._unsaved_bytes -= len(held.thumb.data)
        return True

    def _drop(self, key: str, out: list[Spilled]) -> None:
        unsaved = key in self._unsaved
        held = self._forget(key)
        if unsaved and held is not None:
            out.append(Spilled(key, held.drive, held.thumb))

    def _make_room(self, *, newcomer: str | None, allow_pinned: bool) -> list[Spilled]:
        """Let pictures go until the tier is a little under its limit (caller holds the lock).

        The ones not on screen go first, least recently used first. A picture of the folder on screen is only ever let go
        when ``allow_pinned`` (the limit itself was lowered); otherwise, if nothing else is left to go, the newcomer is the one
        that moves on, so what is already here stays."""
        target = int(self.max_bytes * 0.9)
        out: list[Spilled] = []
        pinned = self._pinned
        for key in [k for k in self._items if k != newcomer and k not in pinned]:
            if self._bytes <= target:
                break
            self._drop(key, out)
        if self._bytes > self.max_bytes and newcomer is not None:
            self._drop(newcomer, out)  # nothing else could go: this one does not fit
        if allow_pinned and self._bytes > self.max_bytes:
            for key in list(self._items):
                if self._bytes <= target:
                    break
                self._drop(key, out)
        return out

    # ------------------------------------------------------------------ saving
    def unsaved(self, limit: int) -> list[Spilled]:
        """Up to ``limit`` pictures that are not in the disk buffer yet, the longest-waiting first. They stay held."""
        with self._lock:
            out: list[Spilled] = []
            for key in self._unsaved:
                if len(out) >= limit:
                    break
                held = self._items[key]
                out.append(Spilled(key, held.drive, held.thumb))
            return out

    def mark_saved(self, keys: Iterable[str] | None = None) -> None:
        """These (or, with ``None``, all) need no saving any more."""
        with self._lock:
            if keys is None:
                self._unsaved.clear()
                self._unsaved_bytes = 0
                return
            for key in keys:
                held = self._items.get(key)
                if held is not None:
                    self._mark_saved(key, held)

    # ------------------------------------------------------------------ housekeeping
    def set_limit(self, max_bytes: int) -> list[Spilled]:
        """Change the limit; a lower one pushes out what no longer fits (the folder on screen last of all)."""
        with self._lock:
            self.max_bytes = max(0, max_bytes)
            if self._bytes <= self.max_bytes:
                return []
            return self._make_room(newcomer=None, allow_pinned=True)

    def pin(self, keys: set[str] | frozenset[str]) -> None:
        """The pictures of the folder on screen: kept while anything else can go instead."""
        with self._lock:
            self._pinned = frozenset(keys)

    def pinned_bytes(self, *, unsaved_only: bool = False) -> int:
        with self._lock:
            pinned = self._pinned
            if unsaved_only:
                return sum(len(self._items[key].thumb.data) for key in self._unsaved if key in pinned)
            return sum(held.cost for key, held in self._items.items() if key in pinned)

    def clear(self) -> int:
        with self._lock:
            removed = len(self._items)
            self._items.clear()
            self._unsaved.clear()
            self._bytes = self._unsaved_bytes = 0
            return removed

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._items)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._bytes

    @property
    def unsaved_count(self) -> int:
        with self._lock:
            return len(self._unsaved)

    @property
    def unsaved_bytes(self) -> int:
        with self._lock:
            return self._unsaved_bytes


class BufferView:
    """The memory and the disk buffer of a remote drive's pictures seen as one: what the background fetch (is there room?) and
    the status line (how much is in each?) ask about. A picture that is both in memory and saved on disk counts once."""

    def __init__(self, hot: MemoryTier, warm: ThumbStore) -> None:
        self.hot = hot
        self.warm = warm

    @property
    def count(self) -> int:
        return self.hot.unsaved_count + self.warm.count

    @property
    def total_bytes(self) -> int:
        return self.hot.unsaved_bytes + self.warm.total_bytes

    @property
    def max_bytes(self) -> int:
        """Room for pictures. When they are kept between runs each one ends up on disk, so the disk limit is what counts;
        otherwise the disk only takes what memory has no room for, and the two add up."""
        return self.warm.limit if self.warm.persistent else self.hot.max_bytes + self.warm.limit

    @property
    def fullness(self) -> float:
        """How much of the room is used (1.0 = full)."""
        return 1.0 if self.max_bytes <= 0 else min(self.total_bytes / self.max_bytes, 9.99)

    @property
    def persistent(self) -> bool:
        return self.warm.persistent

    def pinned_bytes(self) -> int:
        """How much of the room the folder on screen takes."""
        return self.warm.pinned_bytes() + self.hot.pinned_bytes(unsaved_only=self.warm.persistent)

    def free_disk(self) -> int | None:
        return self.warm.free_disk()
