"""Fetching the pictures of a whole remote folder in the background, so scrolling a folder of thousands is smooth.

This is for folders on drives that are not the computer's own disk (a cloud drive, a network share, a phone, a USB drive): those
are the pictures that are kept. A folder on the internal disk is quick to read as it is looked at, so nothing is fetched ahead
for it and nothing is copied.

The order is the one a person reads in: from the first picture on screen forward to the end of the folder, then round to the
beginning for whatever is still missing. There is one position, and scrolling moves it: the next picture fetched is always the
first missing one at or after the place the viewer is at. A big file that was being read for a place the viewer has left is let
go, and comes back in its turn.

A picture that could not be read is tried again when the rest is done, and a drive that stops answering is waited for, with
longer and longer pauses, instead of being given up on. The fetching stops, saying why, when this folder alone has filled the
buffer (going on would throw away its own pictures, to be fetched again) or when the disk is almost full. Nothing here needs
Tk.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from duplio.errors import CancelledError
from duplio.events import CancelToken
from duplio.preview.service import MEDIA_EXT, PreviewItem, Unavailable, extension

GIB = 1024 * 1024 * 1024


@dataclass(frozen=True)
class PrefetchStatus:
    state: str  # idle | running | waiting (the drive does not answer) | paused | finished | stopped
    total: int = 0  # pictures in the folder
    fetched: int = 0  # taken from the drive during this run
    had: int = 0  # already in the buffer
    skipped: int = 0  # left alone on purpose (cloud-only files, movies without ffmpeg, too large)
    failed: int = 0  # the drive refused or failed
    reason: str = ""  # why it waits or stopped, when it does
    retry_in: float = 0.0  # seconds until the failed ones (or a drive that does not answer) are tried again; 0: they are not

    @property
    def handled(self) -> int:
        return self.fetched + self.had + self.skipped + self.failed

    @property
    def ready(self) -> int:
        """Pictures that are in the buffer now."""
        return self.fetched + self.had


class FolderPrefetcher:
    REACH = 200  # a read for a place more than this many pictures ahead of the viewer (or behind) may be let go when they move

    def __init__(self, previews: Any, *, workers: int = 3, stop_at_fullness: float = 0.97, min_free_disk: int = 2 * GIB,
                 max_failures_in_a_row: int = 25, try_again: Sequence[float] = (4.0, 15.0, 60.0),
                 wait_for_drive: Sequence[float] = (15.0, 30.0, 60.0, 120.0, 300.0)) -> None:
        self._previews = previews
        self._stop_at = stop_at_fullness
        self._min_free = min_free_disk
        self._max_failures = max_failures_in_a_row
        self._try_again = tuple(try_again)
        self._wait_for_drive = tuple(wait_for_drive)
        self._cond = threading.Condition()
        self._generation = 0
        self._allow_online_only = False
        self._closing = False
        self._forget_run()
        self._workers = [threading.Thread(target=self._work, name=f"duplio-folder-fetch-{n}", daemon=True) for n in range(workers)]
        for worker in self._workers:
            worker.start()

    def _forget_run(self, items: Sequence[PreviewItem] = ()) -> None:
        """Everything that belongs to one folder (the caller holds the lock, or nobody else is there yet)."""
        for token in getattr(self, "_active", {}).values():
            token.cancel("a new folder")
        self._generation += 1
        self._items = list(items)
        self._todo = bytearray(b"\x01" * len(self._items))  # one byte per picture: 1 while it still has to be fetched
        self._left = len(self._items)
        self._cursor = 0  # where the viewer is, then just past the last picture that was taken
        self._active: dict[int, CancelToken] = {}
        self._again: set[int] = set()  # the ones that failed and will be tried again
        self._round = 0  # how many times that was done
        self._waits = 0  # how many times the drive was waited for since it last answered
        self._due = 0.0  # when to try again
        self._in_a_row = 0
        self._counts = {"fetched": 0, "had": 0, "skipped": 0, "failed": 0}
        self._reason = ""
        self._state = "running" if self._items else "idle"

    # ---- control --------------------------------------------------------------
    def start(self, items: Sequence[PreviewItem], *, first: int = 0, allow_online_only: bool = False) -> None:
        """Fetch the pictures among ``items``, beginning at position ``first``. Replaces any earlier run."""
        pictures = [i for i in items if extension(i.name) in MEDIA_EXT]
        if pictures and self._previews.buffer_for(pictures[0]) is None:  # a folder lies on one drive: if its pictures are not kept ...
            pictures = []  # ... there is nothing to fill
        start = self._index_near(items, pictures, first)
        with self._cond:
            self._forget_run(pictures)
            self._cursor = start
            self._allow_online_only = allow_online_only
            self._cond.notify_all()

    @staticmethod
    def _index_near(items: Sequence[PreviewItem], pictures: Sequence[PreviewItem], first: int) -> int:
        """Where position ``first`` of the folder falls among its pictures."""
        if not pictures or first <= 0:
            return 0
        seen = sum(1 for item in items[:first] if extension(item.name) in MEDIA_EXT)
        return min(seen, len(pictures) - 1)

    def reset(self) -> None:
        """Forget the run: what it filled may be gone (a buffer was emptied), so nothing is shown as ready and nothing is
        fetched until a new run is started."""
        with self._cond:
            self._forget_run()

    def move_to(self, first: int) -> None:
        """The viewer is at picture ``first`` now: go on from there."""
        with self._cond:
            if not self._items:
                return
            self._cursor = first = max(0, min(first, len(self._items) - 1))
            for index, token in self._active.items():
                if not first <= index < first + self.REACH:
                    token.cancel("the viewer moved on")  # (only a long read notices; it goes back on the list)
            self._cond.notify_all()

    def pause(self) -> None:
        with self._cond:
            if self._state in ("running", "waiting"):
                self._state = "paused"

    def resume(self) -> None:
        """Go on after a pause, or at once when the drive is being waited for."""
        with self._cond:
            if self._state in ("paused", "waiting"):
                self._state = "running"
                self._check_done()
                self._due = 0.0
                self._cond.notify_all()

    def stop(self, reason: str = "stopped") -> None:
        with self._cond:
            self._halt(reason)

    def status(self) -> PrefetchStatus:
        with self._cond:
            again = self._state == "waiting" or (self._state == "running" and bool(self._again) and not self._left)
            return PrefetchStatus(self._state, len(self._items), self._counts["fetched"], self._counts["had"], self._counts["skipped"],
                                  self._counts["failed"], self._reason, max(self._due - time.monotonic(), 0.1) if again else 0.0)

    def close(self) -> None:
        with self._cond:
            self._closing = True
            for token in self._active.values():
                token.cancel("closing")
            self._cond.notify_all()
        for worker in self._workers:
            worker.join(timeout=2)

    # ---- which one is next (all of these are called with the lock held) ---------------
    def _pick(self) -> int | None:
        """The first missing picture at or after the cursor, else the first missing one from the beginning. One that is being
        fetched for the screen this moment is passed over: it will be there when its turn comes round."""
        fetching = getattr(self._previews, "fetching", None)
        at, passed = self._cursor, 0
        while passed < min(self._left, 64):
            index = self._todo.find(1, at)
            if index < 0:
                index = self._todo.find(1)
            if index < 0:
                return None
            if fetching is None or not fetching(self._items[index]):
                return index
            at, passed = index + 1, passed + 1
        return None

    def _requeue_failed(self) -> None:
        for index in self._again:
            self._todo[index] = 1
        self._left += len(self._again)
        self._counts["failed"] -= len(self._again)
        self._again.clear()

    def _halt(self, reason: str) -> None:
        for token in self._active.values():
            token.cancel(reason)
        self._todo = bytearray(len(self._items))
        self._left = 0
        self._again.clear()
        if self._state in ("running", "paused", "waiting"):
            self._state = "stopped"
            self._reason = reason

    def _next(self) -> tuple[int, int, CancelToken] | None:
        """Wait for something to do. ``(which picture, which run, how to be told to let go)``, or ``None`` when closing."""
        while not self._closing:
            now = time.monotonic()
            timeout: float | None = None
            if self._state == "waiting":
                if now >= self._due:
                    self._state, self._reason = "running", ""
                    self._requeue_failed()
                    self._cond.notify_all()
                    continue
                timeout = self._due - now
            elif self._state == "running":
                if not self._left and self._again and not self._active:
                    if now >= self._due:
                        self._requeue_failed()
                        self._cond.notify_all()
                    else:
                        timeout = self._due - now
                if self._left:
                    index = self._pick()
                    if index is not None:
                        self._todo[index] = 0
                        self._left -= 1
                        self._cursor = index + 1
                        token = self._active[index] = CancelToken()
                        return index, self._generation, token
                    timeout = 0.05  # everything that is missing is being fetched for the screen
            self._cond.wait(timeout)
        return None

    def _note(self, index: int, outcome: str, problem: str) -> None:
        """What came of a picture."""
        self._active.pop(index, None)
        if outcome == "let go":
            if self._state != "stopped":
                self._todo[index] = 1
                self._left += 1
        elif outcome == "full":
            self._halt(problem)
        else:
            self._counts[outcome] += 1
            if outcome == "failed":
                self._again.add(index)
                self._in_a_row += 1
                if self._in_a_row >= self._max_failures and self._state == "running":
                    self._lost_the_drive(problem)
            else:
                self._in_a_row = 0
                if outcome == "fetched":
                    self._waits = 0
        self._check_done()
        self._cond.notify_all()

    def _check_done(self) -> None:
        """When everything had its turn: try the failed ones again in a while, or call it finished."""
        if self._state != "running" or self._left or self._active:
            return
        if self._again and self._round < len(self._try_again):
            self._due = time.monotonic() + self._try_again[self._round]
            self._round += 1
        else:
            self._again.clear()
            self._state = "finished"

    def _lost_the_drive(self, problem: str) -> None:
        self._in_a_row = 0
        why = f"the drive stopped answering ({self._max_failures} reads in a row failed: {problem})"
        if self._waits >= len(self._wait_for_drive):
            self._halt(why)
            return
        self._state, self._reason = "waiting", why
        self._due = time.monotonic() + self._wait_for_drive[self._waits]
        self._waits += 1

    # ---- the workers ----------------------------------------------------------------
    def _work(self) -> None:
        while True:
            with self._cond:
                found = self._next()
                if found is None:
                    return
                index, generation, token = found
                item, allow = self._items[index], self._allow_online_only
            outcome, problem = self._one(item, token, allow)
            with self._cond:
                if generation == self._generation:
                    self._note(index, outcome, problem)

    def _one(self, item: PreviewItem, token: CancelToken, allow_online_only: bool) -> tuple[str, str]:
        """``(outcome, why)``: had, fetched, skipped, failed, "let go" (it goes back on the list) or "full" (the run is over)."""
        try:
            if self._previews.cached(item):
                bring = getattr(self._previews, "bring_to_memory", None)
                if bring is not None:
                    bring(item)
                return "had", ""
            store = self._previews.buffer_for(item)
            if store is None:
                return "full", "pictures from this drive are not being kept (see Settings), so there is nothing to fill"
            average = store.total_bytes // max(store.count, 1)  # the next picture is about this big
            full = store.fullness >= self._stop_at or store.total_bytes + average > store.max_bytes
            if full and store.pinned_bytes() >= 0.8 * store.max_bytes:
                # the pictures of this folder alone take most of the buffer: going on would throw its own away
                return "full", ("this folder's pictures fill the picture buffer; fetching more would throw away pictures of this "
                                "folder to be fetched again. Make the buffer larger in Settings.")
            free = store.free_disk()
            if free is not None and free < self._min_free:
                return "full", "the disk of this computer is almost full, so no more pictures are put on it"
            self._previews.get(item, cancel=token, allow_online_only=allow_online_only, background=True)
            return "fetched", ""
        except CancelledError:
            return "let go", ""
        except Unavailable:
            return "skipped", ""  # as ever: cloud-only files, huge movies and the like are not forced
        except Exception as exc:
            return "failed", str(exc) or type(exc).__name__
