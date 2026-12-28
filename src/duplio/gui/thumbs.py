"""Real thumbnails for the window: fetched cheaply in the background, upright, and sized for the tile.

``PreviewService`` already knows how to get a small picture of a file as cheaply as the drive allows (see
``duplio.preview``). This module turns that picture into pixels Tk can draw, on worker threads so the window never waits
for a drive, and hands the finished image back on the window's own thread (Tk is not thread-safe).

What is on screen is served in reading order, from the top; what has been scrolled out of sight is not served at all. A
picture that could not be read is tried again by itself a few times (a cloud drive has its moments), and an image that is
being shown is never thrown away to make room for another.
"""

from __future__ import annotations

import io
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from duplio.errors import CancelledError
from duplio.events import CancelToken
from duplio.gui.memory import LOWEST_BUDGET, MIB, available_memory, default_image_budget
from duplio.gui.model import PICTURE, VIDEO, Tile
from duplio.preview import render
from duplio.preview.service import PreviewService, Unavailable
from duplio.preview.store import StoredThumb

# EXIF orientation -> the Pillow transpose that makes the picture upright
_ORIENT = {2: "FLIP_LEFT_RIGHT", 3: "ROTATE_180", 4: "FLIP_TOP_BOTTOM", 5: "TRANSPOSE", 6: "ROTATE_270", 7: "TRANSVERSE", 8: "ROTATE_90"}


def make_ppm(thumb: StoredThumb, box: int) -> tuple[bytes, int, int]:
    """``(PPM image data, width, height)``: the thumbnail made upright and shrunk to fit a ``box`` x ``box`` square.

    PPM is a format Tk reads natively, so no image library is needed on the window's side. Pillow is used when installed
    (faster); otherwise the decoders in ``duplio.preview`` are.
    """
    try:
        from PIL import Image
    except ImportError:
        raster = render.decode_raster(thumb.data).oriented(thumb.orientation).fit(box, box)
        rgb, w, h = raster.rgb, raster.width, raster.height
    else:
        with Image.open(io.BytesIO(thumb.data)) as img:
            img.draft("RGB", (box * 2, box * 2))
            rgb_img = img.convert("RGB")
            op = _ORIENT.get(thumb.orientation)
            if op:
                rgb_img = rgb_img.transpose(getattr(Image.Transpose, op))
            rgb_img.thumbnail((box, box))
            w, h, rgb = rgb_img.width, rgb_img.height, rgb_img.tobytes()
    return b"P6\n%d %d\n255\n" % (w, h) + rgb, w, h


Ready = Callable[[str, Any, str], None]  # (the tile's picture key, tk.PhotoImage or None, why there is none)
Place = tuple[int, int]  # how soon a row's pictures are needed: (0 on screen, 1 just ahead, 2 just behind; then row by row)
ON_SCREEN, AHEAD, BEHIND = 0, 1, 2
RETRYING = "the drive did not answer; trying again"  # what a tile says between two tries


@dataclass(eq=False)
class _Request:
    tile: Tile
    box: int
    ready: Ready
    wanted: Callable[[], bool] | None
    place: Callable[[], Place] | None
    allow_download: bool | None
    allow_online_only: bool
    background: bool
    number: int  # in the order they were asked for
    token: CancelToken = field(default_factory=CancelToken)

    @property
    def cache_key(self) -> tuple[str, int]:
        return (self.tile.picture_key, self.box)

    def still_wanted(self) -> bool:
        return self.wanted is None or self.wanted()


@dataclass(frozen=True)
class _Answer:
    request: _Request
    ppm: tuple[bytes, int, int] | None = None
    reason: str = ""
    dropped: bool = False  # nobody wants it any more: nothing to show and nothing to say
    try_again: bool = False  # the drive failed, which may pass


class Thumbnailer:
    """Asks the preview service for pictures on worker threads and delivers Tk images on the window's thread.

    Memory is bounded three ways. The memory budget is shared by two things: a quarter of it (at most 512 MB) for the
    finished images, which are what is drawn (the least recently shown go first), and the rest for the small compressed
    pictures the preview service holds in memory before they move on to the disk buffer. An image that goes is made again
    from those, never fetched from the drive again. If the computer runs short of memory the budget shrinks by itself and comes
    back when memory does. And the queues are bounded, so scrolling through a huge folder cannot pile up work faster than it
    can be done."""

    STACK_LIMIT = 6000  # requests waiting for a worker; the oldest (scrolled past long ago) are dropped beyond this
    FINISHED_LIMIT = 256  # pictures made but not yet turned into images; workers wait beyond this
    LOW_MEMORY = 400 * MIB  # shrink the image budget when the computer has less than this free ...
    MEMORY_OK = 800 * MIB  # ... and restore it when it has more than this
    TRY_AGAIN = (3.0, 10.0, 30.0, 90.0)  # seconds to wait before a picture the drive failed to give is asked for again

    def __init__(self, master: Any, previews: PreviewService, *, workers: int = 4, image_budget: int | None = None,
                 memory: Callable[[], int | None] = available_memory) -> None:
        self._master = master
        self._previews = previews
        self._cond = threading.Condition()
        self._waiting: dict[int, _Request] = {}  # for the screen, by number
        self._background: deque[_Request] = deque()  # read-ahead: served in order when nothing on screen is waiting
        self._running: dict[int, _Request] = {}  # with a worker now
        self._numbers = 0
        self._finished: list[_Answer] = []
        self._outstanding = 0  # requests made and not yet delivered or dropped (window thread only)
        self._later: list[tuple[float, _Request]] = []  # failed ones to ask for again, and when (window thread only)
        self._tries: dict[str, int] = {}  # how often a picture was asked for again (window thread only)
        self._ahead: set[tuple[str, int]] = set()  # read-ahead that was asked for and not answered yet (window thread only)
        self._finished_lock = threading.Lock()
        self._room = threading.Condition(self._finished_lock)
        self._images: OrderedDict[tuple[str, int], tuple[Any, int]] = OrderedDict()  # key -> (image, bytes it takes)
        self._image_bytes = 0
        self._reasons: dict[str, str] = {}
        self.base_budget = image_budget or default_image_budget()
        self._budget = self.base_budget
        self._image_budget = self._share(self._budget)
        self._memory = memory
        self._last_memory_check = 0.0
        self.low_memory = False
        self.dropped = 0  # requests thrown away because too many were waiting
        self._closing = False
        self._pump_scheduled = False
        self._workers = [threading.Thread(target=self._work, name=f"duplio-thumb-{n}", daemon=True) for n in range(workers)]
        self._apply_budget()
        for w in self._workers:
            w.start()

    # ---- the budget -----------------------------------------------------
    @property
    def budget(self) -> int:
        """The memory pictures may use altogether (images drawn and pictures held), as it stands now."""
        return self._budget

    @staticmethod
    def _share(budget: int) -> int:
        """The part of the memory budget for finished images: a quarter, at most 512 MB, never more than there is."""
        return min(budget, max(LOWEST_BUDGET, min(budget // 4, 512 * MIB)))

    def _apply_budget(self) -> None:
        """Divide the budget between the finished images and the pictures the preview service holds in memory."""
        self._image_budget = self._share(self._budget)
        setter = getattr(self._previews, "set_memory_limit", None)
        if setter is not None:
            setter(self._budget - self._image_budget)  # what no longer fits there moves on to the disk buffer
        self._evict()

    def set_budget(self, nbytes: int | None) -> None:
        """Choose how much memory pictures may use altogether (``None``: automatic)."""
        self.base_budget = nbytes or default_image_budget()
        self._budget = max(LOWEST_BUDGET, self.base_budget // 4) if self.low_memory else self.base_budget
        self._apply_budget()

    def stats(self) -> dict[str, Any]:
        held, held_bytes = self._previews.held() if hasattr(self._previews, "held") else (0, 0)
        return {"images": len(self._images), "image_bytes": self._image_bytes, "held": held, "held_bytes": held_bytes,
                "bytes": self._image_bytes + held_bytes, "budget": self._budget, "base_budget": self.base_budget,
                "low_memory": self.low_memory, "dropped": self.dropped}

    def check_memory(self, *, force: bool = False) -> bool:
        """Shrink the budget when the computer is short of memory, restore it when it is not. Returns ``low_memory``."""
        now = time.monotonic()
        if not force and now - self._last_memory_check < 3.0:
            return self.low_memory
        self._last_memory_check = now
        free = self._memory()
        if free is None:
            return self.low_memory
        if not self.low_memory and free < self.LOW_MEMORY:
            self.low_memory = True
            self._budget = max(LOWEST_BUDGET, self.base_budget // 4)
            self._apply_budget()
        elif self.low_memory and free > self.MEMORY_OK:
            self.low_memory = False
            self._budget = self.base_budget
            self._apply_budget()
        return self.low_memory

    def _evict(self) -> None:
        """Let the images go that were shown longest ago, but never one that is on a canvas at this moment: Tk would blank it."""
        if self._image_bytes <= self._image_budget:
            return
        for key in list(self._images):
            if self._image_bytes <= self._image_budget:
                break
            image, cost = self._images[key]
            if not self._in_use(image):
                del self._images[key]
                self._image_bytes -= cost

    def _in_use(self, image: Any) -> bool:
        """Is this image shown anywhere right now?"""
        try:
            return bool(self._master.tk.getboolean(self._master.tk.call("image", "inuse", image)))
        except Exception:
            return False

    def clear_images(self) -> None:
        self._images.clear()
        self._image_bytes = 0

    def clear_memory(self) -> int:
        """Empty the memory: the finished images and the pictures held in memory (nothing moves to the disk buffer). Returns
        how many pictures were held. Pictures on screen are drawn again, from the disk buffer or the drive."""
        self.clear_images()
        clear = getattr(self._previews, "clear_memory", None)
        return int(clear()) if clear is not None else 0

    # ---- asking ---------------------------------------------------------
    def peek(self, tile: Tile, box: int) -> Any | None:
        """The finished image, if there is one (window thread only)."""
        found = self._images.get((tile.picture_key, box))
        if found is None:
            return None
        self._images.move_to_end((tile.picture_key, box))
        return found[0]

    def reason(self, tile: Tile) -> str:
        return self._reasons.get(tile.picture_key, "")

    def request(self, tile: Tile, box: int, ready: Ready, wanted: Callable[[], bool] | None = None, *,
                place: Callable[[], Place] | None = None, allow_download: bool | None = None, allow_online_only: bool = False,
                background: bool = False) -> None:
        """Deliver a picture of ``tile`` through ``ready`` (at once when it is already at hand). ``wanted`` says whether anybody
        still wants it, ``place`` how soon (both are asked again each time a worker looks for something to do).
        ``background`` marks read-ahead: it is served only when nothing that is on screen is waiting."""
        if tile.kind not in (PICTURE, VIDEO):
            ready(tile.picture_key, None, "")
            return
        image = self.peek(tile, box)
        if image is not None:
            ready(tile.picture_key, image, "")
            return
        key = tile.picture_key
        self._numbers += 1
        req = _Request(tile, box, ready, wanted, place, allow_download, allow_online_only, background, self._numbers)
        known = self._reasons.get(key)
        if known is not None and not (allow_download or (allow_online_only and known == "online-only")):
            if known == RETRYING and not background:  # its next try is due in a moment: this asker gets the answer too
                self._later.append((min((due for due, old in self._later if old.tile.picture_key == key), default=0.0), req))
                self._ensure_pump()
            ready(key, None, known)  # asked before and could not be shown: do not ask the drive again
            return
        if not background or req.cache_key not in self._ahead:
            self._enqueue(req)

    def _enqueue(self, req: _Request) -> None:
        self._outstanding += 1
        if req.background:
            self._ahead.add(req.cache_key)
        with self._cond:
            if req.background:
                self._background.append(req)
                while len(self._background) > self.STACK_LIMIT:
                    self._ahead.discard(self._background.popleft().cache_key)
                    self._forget_one()
            else:
                self._waiting[req.number] = req
                while len(self._waiting) > self.STACK_LIMIT:
                    del self._waiting[next(iter(self._waiting))]  # long out of sight by now
                    self._forget_one()
            self._cond.notify()
        self._ensure_pump()

    def _forget_one(self) -> None:
        self._outstanding -= 1
        self.dropped += 1

    def forget_reason(self, tile: Tile) -> None:
        self._reasons.pop(tile.picture_key, None)
        self._tries.pop(tile.picture_key, None)

    # ---- the workers ------------------------------------------------------
    def _work(self) -> None:
        while True:
            req, stale = self._next()
            for old in stale:
                self._deliver(_Answer(old, dropped=True))  # scrolled out of sight while waiting
            if req is None:
                if self._closing:
                    return
                continue
            try:
                answer = self._make(req)
            finally:
                with self._cond:
                    self._running.pop(req.number, None)
            self._deliver(answer)

    def _next(self) -> tuple[_Request | None, list[_Request]]:
        """``(what to do now, what nobody wants any more)``. What is on screen comes first, from the top; then what is just
        ahead; then the read-ahead. The rows just behind the viewer wait until they come into view, unless they cost nothing: on
        a slow drive the pictures ahead matter more."""
        with self._cond:
            while not self._waiting and not self._background and not self._closing:
                self._cond.wait()
            if self._closing:
                return None, []
            waiting = list(self._waiting.values())
        # (the questions below may take the buffer's own locks, so they are asked without holding this one)
        stale: list[_Request] = []
        best: _Request | None = None
        best_place: tuple[Place, int] | None = None
        for req in waiting:
            if not req.still_wanted():
                stale.append(req)
                continue
            place = req.place() if req.place is not None else (ON_SCREEN, 0)
            if best_place is not None and (place, req.number) >= best_place:
                continue
            if place[0] == BEHIND and not self._quick(req):
                continue
            best, best_place = req, (place, req.number)
        with self._cond:
            stale = [req for req in stale if self._waiting.pop(req.number, None) is not None]
            if best is not None:
                if self._waiting.pop(best.number, None) is None:
                    return None, stale  # another worker was quicker: look again
            else:
                while self._background and best is None:
                    ahead = self._background.popleft()
                    if ahead.still_wanted():
                        best = ahead
                    else:
                        stale.append(ahead)
                if best is None and not stale and not self._closing:
                    self._cond.wait(0.2)  # only rows behind the viewer are left: look again when something may have changed
            if best is not None:
                self._running[best.number] = best
            return best, stale

    def _quick(self, req: _Request) -> bool:
        item = req.tile.preview_item
        ask = getattr(self._previews, "quick", None)
        return item is None or ask is None or bool(ask(item))

    def _make(self, req: _Request) -> _Answer:
        item = req.tile.preview_item
        if item is None:
            return _Answer(req)
        try:
            preview = self._previews.get(item, cancel=req.token, allow_download=req.allow_download,
                                         allow_online_only=req.allow_online_only, background=req.background)
            return _Answer(req, make_ppm(preview.thumb, req.box))
        except CancelledError:
            return _Answer(req, dropped=True)
        except Unavailable as exc:
            return _Answer(req, reason=exc.reason if exc.code != "online-only" else "online-only")
        except OSError as exc:
            return _Answer(req, reason=f"the picture could not be read ({exc})", try_again=True)
        except (render.CannotDecode, ValueError, KeyError, IndexError) as exc:
            return _Answer(req, reason=f"the picture could not be read ({exc})")
        except Exception as exc:  # a broken file must never take a worker down
            return _Answer(req, reason=f"the picture could not be shown ({type(exc).__name__})")

    def _deliver(self, answer: _Answer) -> None:
        """Hand a finished picture to the window's thread. A worker waits here while that thread is far behind, so the pile of
        finished pictures (each one is pixels) stays bounded."""
        with self._room:
            while len(self._finished) >= self.FINISHED_LIMIT and not self._closing:
                self._room.wait(0.05)
            self._finished.append(answer)

    # ---- on the window's thread (workers never touch Tk) ---------------------
    def _ensure_pump(self, delay: int = 25) -> None:
        if not self._pump_scheduled:
            self._pump_scheduled = True
            self._master.after(delay, self.pump)

    def pump(self) -> None:
        self._pump_scheduled = False
        self.check_memory()
        with self._room:
            batch, self._finished = self._finished[:24], self._finished[24:]
            self._room.notify_all()
        for answer in batch:
            self._outstanding -= 1
            if answer.request.background:
                self._ahead.discard(answer.request.cache_key)
            if not answer.dropped:
                self._show(answer)
        self._evict()  # (after they were handed over: an image that is on a canvas by now is not the one to go)
        self._ask_again()
        self._let_go()
        if self._outstanding > 0:
            self._ensure_pump(25 if batch or self._running else 80)
        elif self._later:
            self._ensure_pump(250)

    def _show(self, answer: _Answer) -> None:
        req, key = answer.request, answer.request.tile.picture_key
        image = None
        if answer.ppm is not None:
            have = self._images.get(req.cache_key)
            if have is not None:
                # The same picture was asked for twice and the first answer is already an image: keep that one. A new image
                # in its place would delete it, and every card already showing it would go blank.
                image = have[0]
                self._images.move_to_end(req.cache_key)
            else:
                image = self._make_image(*answer.ppm)
                if image is not None:
                    cost = answer.ppm[1] * answer.ppm[2] * 4 + 512  # Tk keeps four bytes per pixel
                    self._images[req.cache_key] = (image, cost)
                    self._image_bytes += cost
        if image is not None:
            self._reasons.pop(key, None)
            self._tries.pop(key, None)
        elif answer.try_again and self._tries.get(key, 0) < len(self.TRY_AGAIN):
            tries = self._tries.get(key, 0)
            self._tries[key] = tries + 1
            self._reasons[key] = RETRYING
            self._later.append((time.monotonic() + self.TRY_AGAIN[tries], req))
        else:
            self._reasons[key] = answer.reason or "no picture"
        try:
            req.ready(key, image, "" if image is not None else self._reasons.get(key, ""))
        except Exception:
            pass

    def _ask_again(self) -> None:
        """Ask again for the pictures the drive failed to give, when their time has come and they are still wanted."""
        now = time.monotonic()
        if not self._later or not any(due <= now for due, _req in self._later):
            return
        due_now = [req for due, req in self._later if due <= now]
        self._later = [(due, req) for due, req in self._later if due > now]
        for req in due_now:
            key = req.tile.picture_key
            if self._reasons.get(key) == RETRYING:
                del self._reasons[key]
            if req.still_wanted():
                req.token = CancelToken()
                self._enqueue(req)

    def _let_go(self) -> None:
        """Tell the workers to stop reading for places that have been scrolled out of sight while others are waiting. (Only a
        long read notices; a small picture is finished first.)"""
        with self._cond:
            if not self._waiting:
                return
            running = list(self._running.values())
        for req in running:
            if not req.background and not req.still_wanted():
                req.token.cancel("scrolled out of sight")

    def _make_image(self, ppm: bytes, width: int, height: int) -> Any | None:
        import tkinter

        try:
            # An empty image that is then filled takes the four bytes per pixel it is counted as. Made from its data in one go, Tk
            # keeps that data as well, in two forms: three times the memory, which would make a lie of the limit that was chosen.
            image = tkinter.PhotoImage(master=self._master, width=width, height=height)
            image.tk.call(image, "put", ppm, "-format", "ppm")
            return image
        except tkinter.TclError:
            return None

    def close(self) -> None:
        with self._cond:
            self._closing = True
            self._cond.notify_all()
        with self._room:
            self._room.notify_all()
        self.clear_images()  # on the window's thread, while Tk is still there to free them
