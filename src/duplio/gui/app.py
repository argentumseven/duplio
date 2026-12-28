"""The Duplio window: a sidebar of things to do, and a page for each."""

from __future__ import annotations

import logging
import queue
import threading
import tkinter as tk
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from duplio import __version__
from duplio.assets.logo import TAGLINE, WORDMARK
from duplio.config import Settings, load_settings
from duplio.favorites import Favorites
from duplio.gui import style
from duplio.gui.dialogs import ConfirmDialog, MessageDialog, PasswordDialog, ProgressDialog
from duplio.gui.jobs import Job, explain
from duplio.gui.listing import BrowseCache
from duplio.gui.places import PlacesService
from duplio.gui.prefetch import FolderPrefetcher
from duplio.gui.state import GuiState
from duplio.gui.style import PALETTE, Fonts
from duplio.gui.thumbs import Thumbnailer
from duplio.gui.widgets import FlowFrame, Tooltip, VirtualList, attach_tooltip, autowrap, bind_to
from duplio.hashing.cache import HashCache, NullCache
from duplio.preview.service import PreviewService
from duplio.util.appdirs import AppDirs, get_app_dirs
from duplio.util.fmt import human_size
from duplio.vfs.listing import ListingCache
from duplio.vfs.location import BackendRegistry

log = logging.getLogger("duplio.gui")

# Emptying a buffer is a key chord, never a click: it cannot be done by accident, and the key bar says what each one is. They
# only ever empty Duplio's own small copies of pictures (never anyone's files), and are independent: one for the memory
# buffer (M), one for the disk buffer (D). (Letters, not Delete or BackSpace: the pages already use BackSpace to go up.)
CLEAR_MEMORY_KEYS = "ctrl+shift+m"
CLEAR_DISK_KEYS = "ctrl+shift+d"


@dataclass
class Context:
    """What every page shares: the drives, the picture cache, the settings, and ways to talk to the person."""

    window: DuplioWindow
    fonts: Fonts
    dirs: AppDirs
    settings: Settings
    registry: BackendRegistry
    previews: PreviewService
    thumbs: Thumbnailer
    listings: ListingCache
    state: GuiState
    tooltip: Tooltip
    prefetcher: FolderPrefetcher
    browse_cache: BrowseCache
    places: PlacesService
    favorites: Favorites

    @property
    def cache(self) -> HashCache | NullCache:
        """Remembered digests, for finding duplicates (the removal step always re-reads the files, so this can never cause a loss)."""
        if self.window.hash_cache is None:
            try:
                self.window.hash_cache = HashCache(self.dirs.hash_cache) if self.settings.cache else NullCache()
            except Exception:
                self.window.hash_cache = NullCache()
        return self.window.hash_cache

    @property
    def fresh_cache(self) -> NullCache:
        """No remembered digests: "is it safe elsewhere?" must reflect what is on the disks now."""
        return NullCache()

    # ---- background work --------------------------------------------------
    def run_job(self, title: str, fn: Callable[[Any, Any], Any], on_done: Callable[[Any], None], *,
                on_error: Callable[[BaseException], None] | None = None, on_cancel: Callable[[], None] | None = None) -> Job:
        job = Job(title, fn)
        job.start()
        ProgressDialog(self, job, on_done, on_error or self.show_error, on_cancel)
        return job

    def call_in_ui(self, fn: Callable[[], Any]) -> Any:
        """Run ``fn`` on the window's thread and wait for its result (for worker threads that need to ask something)."""
        if threading.current_thread() is threading.main_thread():
            return fn()
        done = threading.Event()
        box: list[Any] = []
        self.window.ui_calls.put((fn, done, box))
        done.wait(timeout=900)
        return box[0] if box else None

    def password_provider(self, server: str, username: str | None) -> str | None:
        return self.call_in_ui(lambda: PasswordDialog(self, server, username).show())

    # ---- talking to the person ----------------------------------------------
    def show_error(self, error: BaseException | str, title: str = "Duplio could not do that") -> None:
        text = error if isinstance(error, str) else explain(error)
        MessageDialog(self, title, text, kind="error")

    def info(self, title: str, headline: str, lines: tuple[str, ...] | list[str] = (), kind: str = "info", buttons=()) -> None:  # type: ignore[no-untyped-def]
        MessageDialog(self, title, headline, list(lines), kind=kind, buttons=buttons)

    def confirm(self, title: str, headline: str, details: list[str] | tuple[str, ...] = (), rows=(), confirm: str = "Continue",  # type: ignore[no-untyped-def]
                danger: bool = False, columns: tuple[str, str] = ("File", "What happens")) -> bool:
        return ConfirmDialog(self, title, headline, details, rows, confirm, danger, columns).show()


class Page(tk.Frame):
    """A screen of the window. Subclasses build their widgets in ``__init__`` and may react to ``on_show``."""

    title = ""
    subtitle = ""
    about = ""  # like ``subtitle``, for a page that needs its height for something else: behind a "?" beside the title
    hints: tuple[tuple[str, str], ...] = ()  # (key, what it does) shown in the key bar while this page is open

    def __init__(self, master: tk.Misc, ctx: Context) -> None:
        super().__init__(master, bg=PALETTE["bg"])
        self.ctx = ctx
        head = tk.Frame(self, bg=PALETTE["bg"])
        head.pack(fill="x", padx=28, pady=(16, 4))
        self.title_row = tk.Frame(head, bg=PALETTE["bg"])  # (a page may put something small at its right end)
        self.title_row.pack(fill="x")
        tk.Label(self.title_row, text=self.title, font=ctx.fonts.title, bg=PALETTE["bg"], fg=PALETTE["title"], anchor="w").pack(side="left")
        if self.about:
            self.about_mark = tk.Label(self.title_row, text="?", font=ctx.fonts.bold, bg=PALETTE["panel"], fg=PALETTE["key"], padx=7, pady=1,
                                       cursor="hand2", highlightthickness=1, highlightbackground=PALETTE["line"])
            self.about_mark.pack(side="left", padx=(12, 0))
            attach_tooltip(self.about_mark, ctx.tooltip, self.about)
            bind_to(self.about_mark, "<Button-1>", self._explain)
        if self.subtitle:
            sub = tk.Label(head, text=self.subtitle, font=ctx.fonts.base, bg=PALETTE["bg"], fg=PALETTE["muted"], anchor="w",
                           justify="left", wraplength=900)
            sub.pack(fill="x", pady=(2, 0))
            autowrap(sub, margin=10, minimum=300)

    def _explain(self) -> None:
        self.ctx.tooltip.hide()
        self.ctx.info(self.title, "What this page does", [self.about])

    def on_show(self) -> None:
        """Called each time the page is brought to the front."""

    def on_hide(self) -> None:
        """Called when another page is brought to the front."""

    buffers_stale = False  # a buffer was emptied while this page was out of sight: tell it when it is shown again

    def buffers_changed(self) -> None:
        """Called when the memory or the disk buffer was emptied, so a page that shows how many pictures there are can say so.

        Emptying the memory buffer also takes away the images of the pictures on screen (Tk blanks a picture whose image is
        gone), so every list on the page is drawn again: its pictures come back from the disk buffer or their drive."""
        redraw_lists(self)


def redraw_lists(widget: tk.Misc) -> None:
    """Draw every list inside ``widget`` again (only the rows on screen are drawn)."""
    for child in widget.winfo_children():
        if isinstance(child, VirtualList):
            child.redraw_all()
        else:
            redraw_lists(child)


NAV = (  # (page, shortcut number or "", name)
    ("home", "", "Home"),
    ("browse", "1", "Browse a folder"),
    ("favorites", "2", "Favorites"),
    ("compare", "3", "Compare two folders"),
    ("backup", "4", "Is it backed up?"),
    ("dupes", "5", "Find duplicates"),
    ("sync", "6", "Keep in sync"),
    ("import", "7", "Import from phone"),
    ("history", "8", "History & undo"),
    ("settings", "9", "Settings"),
)


def _page_classes() -> dict[str, type[Page]]:
    from duplio.gui.pages.backedup import BackedUpPage
    from duplio.gui.pages.browse import BrowsePage
    from duplio.gui.pages.compare import ComparePage
    from duplio.gui.pages.dupes import DuplicatesPage
    from duplio.gui.pages.favorites import FavoritesPage
    from duplio.gui.pages.history import HistoryPage
    from duplio.gui.pages.home import HomePage
    from duplio.gui.pages.ingest import ImportPage
    from duplio.gui.pages.settings import SettingsPage
    from duplio.gui.pages.sync import SyncPage

    return {"home": HomePage, "browse": BrowsePage, "favorites": FavoritesPage, "compare": ComparePage, "backup": BackedUpPage, "dupes": DuplicatesPage, "sync": SyncPage,
            "import": ImportPage, "history": HistoryPage, "settings": SettingsPage}


class DuplioWindow(tk.Tk):
    def __init__(self, dirs: AppDirs | None = None) -> None:
        style.enable_hidpi()
        super().__init__()
        self.title(f"Duplio {__version__}")
        self.minsize(1040, 660)
        self.ui_calls: queue.SimpleQueue[tuple[Callable[[], Any], threading.Event, list[Any]]] = queue.SimpleQueue()
        self._purging = False  # the disk buffer is being emptied
        dirs = (dirs or get_app_dirs()).ensure()
        self.fonts = style.apply_style(self)
        settings = load_settings(dirs)
        registry = BackendRegistry()
        previews = PreviewService(dirs, settings.previews)
        thumbs = Thumbnailer(self, previews, image_budget=settings.previews.memory_bytes or None)
        self.ctx = Context(self, self.fonts, dirs, settings, registry, previews, thumbs, ListingCache(),
                           GuiState(dirs.state / "window.json"), Tooltip(self, self.fonts), FolderPrefetcher(previews), BrowseCache(),
                           PlacesService(), Favorites(dirs.state / "favorites.json"))
        registry.credential_provider = self.ctx.password_provider
        self.hash_cache: HashCache | NullCache | None = None
        self.pages: dict[str, Page] = {}
        self._classes = _page_classes()
        self.current = ""
        self._build()
        width = min(1440, max(1100, int(self.winfo_screenwidth() * 0.86)))
        height = min(960, max(700, int(self.winfo_screenheight() * 0.9)))
        self.geometry(self.ctx.state.get("geometry") or f"{width}x{height}+{(self.winfo_screenwidth() - width) // 2}+"
                      f"{max((self.winfo_screenheight() - height) // 3, 0)}")
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.after(50, self._drain_ui_calls)
        self.show("home")

    # ---- layout ---------------------------------------------------------------
    def _build(self) -> None:
        f = self.fonts
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)
        side = tk.Frame(self, bg=PALETTE["sidebar"], width=262)
        side.grid(row=0, column=0, sticky="ns")
        side.grid_propagate(False)
        self._logo = self.make_logo(2, PALETTE["sidebar"])
        if self._logo is not None:
            tk.Label(side, image=self._logo, bg=PALETTE["sidebar"]).pack(pady=(18, 4))
            try:
                self.iconphoto(True, self._logo)
            except tk.TclError:
                pass
        tk.Label(side, text=WORDMARK, font=f.bold, bg=PALETTE["sidebar"], fg=PALETTE["sidebar_text"]).pack()
        tk.Label(side, text=TAGLINE.replace(". ", ".\n"), font=f.small, bg=PALETTE["sidebar"], fg=PALETTE["sidebar_muted"],
                 justify="center").pack(pady=(2, 16))
        self._nav: dict[str, tuple[tk.Frame, tk.Frame, tk.Label]] = {}
        for key, number, label in NAV:
            row = tk.Frame(side, bg=PALETTE["sidebar"], cursor="hand2")
            row.pack(fill="x")
            bar = tk.Frame(row, bg=PALETTE["sidebar"], width=3)  # lights up on the page that is open
            bar.pack(side="left", fill="y")
            item = tk.Label(row, text=f" {number or '⌂'}  {label}", font=f.base, bg=PALETTE["sidebar"], fg=PALETTE["sidebar_text"],
                            anchor="w", padx=12, pady=9, cursor="hand2")
            item.pack(side="left", fill="x", expand=True)
            for widget in (row, bar, item):
                bind_to(widget, "<Button-1>", partial(self.show, key))
                bind_to(widget, "<Enter>", partial(self._hover, key, True))
                bind_to(widget, "<Leave>", partial(self._hover, key, False))
            self._nav[key] = (row, bar, item)
        tk.Label(side, text="Nothing is removed without\nyour OK, and everything\nis undoable.", font=f.small, bg=PALETTE["sidebar"],
                 fg=PALETTE["sidebar_muted"], justify="left").pack(side="bottom", anchor="w", padx=18, pady=16)
        right = tk.Frame(self, bg=PALETTE["bg"])
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        tk.Label(right, text=f"Duplio — safe duplicate finder & backup · v{__version__}", font=f.small, bg=PALETTE["bg"],
                 fg=PALETTE["muted"], pady=5).grid(row=0, column=0, sticky="ew")
        self.content = tk.Frame(right, bg=PALETTE["bg"])
        self.content.grid(row=1, column=0, sticky="nsew")
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(0, weight=1)
        self._keybar = FlowFrame(right, PALETTE["sidebar"], hgap=0, vgap=0)  # wraps onto a second line rather than cut a hint off
        self._keybar.grid(row=2, column=0, sticky="ew")
        self.bind_all("<Control-q>", lambda _e: self.close())
        for letter in ("M", "m"):  # (the lower case one is for when Caps Lock is on)
            self.bind_all(f"<Control-Shift-Key-{letter}>", self._clear_memory_chord)
        for letter in ("D", "d"):
            self.bind_all(f"<Control-Shift-Key-{letter}>", self._clear_disk_chord)
        for key, number, _label in NAV:
            if number:
                self.bind_all(f"<Control-Key-{number}>", partial(self._jump, key))

    def _jump(self, key: str, _event: tk.Event) -> str:
        self.show(key)
        return "break"

    def set_hints(self, hints: tuple[tuple[str, str], ...]) -> None:
        """The key bar along the bottom: what the keys do here (a key in purple, then what it does)."""
        for child in list(self._keybar.winfo_children()):
            if isinstance(child, tk.Widget):
                self._keybar.remove(child)
            child.destroy()
        f = self.fonts
        everywhere = (("ctrl+1-9", "Pages"), (CLEAR_MEMORY_KEYS, "Clear memory buffer"), (CLEAR_DISK_KEYS, "Clear disk buffer"),
                      ("ctrl+q", "Quit"))
        for key, what in (*hints, *everywhere):
            box = tk.Frame(self._keybar, bg=PALETTE["sidebar"])
            tk.Label(box, text=key, font=f.bold, bg=PALETTE["sidebar"], fg=PALETTE["key"], padx=0, pady=4).pack(side="left", padx=(12, 4))
            tk.Label(box, text=what, font=f.small, bg=PALETTE["sidebar"], fg=PALETTE["sidebar_text"]).pack(side="left")
            self._keybar.add(box)

    # ---- emptying the buffers ---------------------------------------------------
    def _clear_memory_chord(self, _event: tk.Event) -> str:
        self.clear_memory_buffer()
        return "break"

    def _clear_disk_chord(self, _event: tk.Event) -> str:
        self.clear_disk_buffer()
        return "break"

    def clear_memory_buffer(self) -> None:
        """Empty the pictures held in memory, after asking. Only the key chord reaches this (see :data:`CLEAR_MEMORY_KEYS`)."""
        ctx = self.ctx
        stats = ctx.thumbs.stats()
        what = f"{stats['held']:,} pictures ({human_size(stats['bytes'])})" if stats["held"] or stats["images"] else "no pictures"
        if not ctx.confirm("Clear memory buffer", "Empty the picture buffer in memory?",
                           [f"Duplio is holding {what} in memory (small copies, so pictures appear quickly).",
                            "Only these copies are emptied. Your own files and folders are not touched.",
                            "Those that are saved on disk come back from there; the others are fetched from their drive again."],
                           confirm="Clear memory buffer"):
            return
        ctx.prefetcher.reset()  # what it had filled is gone; it does not start again by itself
        removed = ctx.thumbs.clear_memory()
        self._buffers_changed()
        ctx.info("Clear memory buffer", f"Emptied the memory buffer ({removed:,} pictures).", [], "ok")

    def clear_disk_buffer(self) -> None:
        """Empty the pictures kept on disk, after asking. Only the key chord reaches this (see :data:`CLEAR_DISK_KEYS`)."""
        ctx = self.ctx
        if self._purging:
            return
        count, size = ctx.previews.stored()
        what = f"{count:,} pictures ({human_size(size)})" if count else "no pictures"
        if not ctx.confirm("Clear disk buffer", "Empty the picture buffer on disk?",
                           [f"Duplio is keeping {what} on disk (small copies of pictures from USB, network, phone and cloud drives).",
                            "Only these copies are emptied. Your own files and folders are not touched.",
                            "Pictures you look at again are fetched from their drive again."],
                           confirm="Clear disk buffer"):
            return
        self._purging = True
        ctx.prefetcher.reset()  # what it had filled is about to be gone; it does not start again by itself

        def done(removed: int) -> None:
            self._purging = False
            self._buffers_changed()
            ctx.info("Clear disk buffer", f"Emptied the disk buffer ({removed:,} pictures).", [], "ok")

        def failed(error: BaseException) -> None:
            self._purging = False
            ctx.show_error(error)

        ctx.run_job("Emptying the disk buffer", lambda _progress, _cancel: ctx.previews.clear_disk(), done, on_error=failed,
                    on_cancel=lambda: setattr(self, "_purging", False))

    def _buffers_changed(self) -> None:
        """A buffer was emptied: the page on screen hears of it now, the others when they are next shown (a page out of sight
        is not drawn, so it would only fetch pictures nobody is looking at)."""
        for key, page in self.pages.items():
            if key == self.current:
                page.buffers_changed()
            else:
                page.buffers_stale = True

    def make_logo(self, scale: int, background: str) -> tk.PhotoImage | None:
        """The pixel mark, ``scale`` screen pixels per pixel, laid on ``background`` (it fades into it)."""
        try:
            from duplio.assets.logo import composite, rgb_of

            bg = rgb_of(background)
            pixels = bytearray()
            grid = composite(background)  # the glow fades into the colour it is shown on
            for row in grid:
                line = bytearray()
                for rgb in row:
                    line += bytes(rgb or bg) * scale
                pixels += bytes(line) * scale
            width, height = len(grid[0]) * scale, len(grid) * scale
            return tk.PhotoImage(master=self, data=b"P6\n%d %d\n255\n" % (width, height) + bytes(pixels), format="ppm")
        except Exception:
            return None

    def _hover(self, key: str, inside: bool) -> None:
        if key != self.current:
            row, bar, item = self._nav[key]
            color = PALETTE["sidebar_hover"] if inside else PALETTE["sidebar"]
            for widget in (row, bar, item):
                widget.configure(bg=color)

    # ---- pages ----------------------------------------------------------------
    def show(self, key: str) -> None:
        previous = self.pages.get(self.current)
        if previous is not None and self.current != key:
            previous.on_hide()
        if key not in self.pages:
            self.pages[key] = self._classes[key](self.content, self.ctx)
            self.pages[key].grid(row=0, column=0, sticky="nsew")
        self.pages[key].tkraise()
        self.current = key
        for name, (row, bar, item) in self._nav.items():
            active = name == key
            for widget in (row, item):
                widget.configure(bg=PALETTE["sidebar_active"] if active else PALETTE["sidebar"])
            bar.configure(bg=PALETTE["primary"] if active else PALETTE["sidebar"])
        page = self.pages[key]
        self.set_hints(page.hints)
        page.on_show()
        if page.buffers_stale:  # a buffer was emptied while it was away: its pictures on screen may be blank
            page.buffers_stale = False
            page.buffers_changed()

    def _drain_ui_calls(self) -> None:
        try:
            while True:
                fn, done, box = self.ui_calls.get_nowait()
                try:
                    box.append(fn())
                except Exception:
                    log.exception("a request from a background task failed")
                finally:
                    done.set()
        except queue.Empty:
            pass
        self.after(50, self._drain_ui_calls)

    def close(self) -> None:
        try:
            self.ctx.state.set("geometry", self.geometry())
            self.ctx.state.save()
            self.withdraw()  # gone from the screen at once; a drive that is slow to let go is nobody's concern any more
            self.ctx.prefetcher.close()
            self.ctx.thumbs.close()
            self.ctx.previews.close()
            if self.hash_cache is not None:
                self.hash_cache.close()
            self.ctx.registry.close()
        finally:
            self._cancel_timers()
            self.destroy()

    def _cancel_timers(self) -> None:
        """Stop the window's own timers so none fires after the window is gone."""
        try:
            for ident in self.tk.splitlist(self.tk.call("after", "info")):
                self.tk.call("after", "cancel", ident)  # (not after_cancel: that also deletes commands the widgets delete again)
        except tk.TclError:
            pass



def run(dirs: AppDirs | None = None) -> str | None:
    """Open the window and keep it open until it is closed. Returns why it could not open, or ``None``."""
    try:
        window = DuplioWindow(dirs)
    except tk.TclError as exc:
        return f"The window could not open: {exc}"
    window.mainloop()
    return None
