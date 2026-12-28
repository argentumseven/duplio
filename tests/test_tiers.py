"""What happens to the small pictures of a remote drive: they are held in memory up to a limit and saved in the disk buffer as they
arrive, so nothing is lost when the program is killed; the disk buffer keeps to its own limit and to the room the disk has.
Pictures on the computer's own disk are copied nowhere. Nothing here needs Tk."""

from __future__ import annotations

import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from duplio.gui.memory import MIB
from duplio.gui.thumbs import Thumbnailer
from duplio.preview.memory import MemoryTier
from duplio.preview.service import PreviewItem, PreviewService
from duplio.preview.settings import PreviewSettings
from duplio.preview.store import StoredThumb, ThumbStore
from duplio.util.appdirs import AppDirs
from duplio.vfs.base import MediaKind

from .previewkit import photo_with_exif_thumbnail
from .test_preview import CountingBackend, item_for


def thumb(n: int, size: int = 1000) -> StoredThumb:
    return StoredThumb(bytes([n % 256]) * size, "jpg", 10, 10, 1, "embedded", None)


def key(n: int) -> str:
    return f"{n:02d}" + "a" * 30


# --------------------------------------------------------------------------- the memory tier
def test_memory_holds_pictures_and_lets_the_least_recently_used_go_first() -> None:
    tier = MemoryTier(max_bytes=5000)
    for n in range(4):
        assert tier.put(key(n), "d", thumb(n)) == []
    assert tier.get(key(0)) is not None  # looking at the oldest makes it the newest
    out = tier.put(key(4), "d", thumb(4))
    assert [o.key for o in out] == [key(1), key(2)]  # the two nobody looked at, down to a little under the limit
    assert [o.thumb.data[0] for o in out] == [1, 2]  # handed back to be saved: they were nowhere else
    assert tier.has(key(0)) and tier.has(key(4)) and not tier.has(key(1))
    assert tier.total_bytes <= 5000 and tier.count == 3


def test_a_picture_that_was_saved_already_simply_leaves() -> None:
    tier = MemoryTier(max_bytes=2500)
    tier.put(key(0), "d", thumb(0))
    tier.put(key(1), "d", thumb(1))
    assert [p.key for p in tier.unsaved(10)] == [key(0), key(1)] and tier.unsaved_bytes == 2000
    tier.mark_saved([key(0), "not here"])
    assert tier.unsaved_count == 1 and tier.has(key(0))  # saved, and still held
    assert tier.put(key(2), "d", thumb(2)) == [(key(1), "d", thumb(1))]  # the first is on disk, so only the second has to be written
    tier.mark_saved()
    assert tier.unsaved_count == 0 and tier.unsaved_bytes == 0 and tier.put(key(2), "d", thumb(2)) == []


def test_a_copy_from_the_disk_buffer_is_held_only_where_there_is_room_to_spare() -> None:
    tier = MemoryTier(max_bytes=2500)
    assert tier.offer(key(0), "d", thumb(0)) and tier.unsaved_count == 0  # it is on disk already
    tier.put(key(1), "d", thumb(1))
    assert not tier.offer(key(2), "d", thumb(2)) and tier.has(key(0)) and tier.has(key(1))  # nothing is pushed out for it


def test_the_folder_on_screen_stays_and_the_newcomer_moves_on_instead() -> None:
    tier = MemoryTier(max_bytes=3700)  # room for three of these (1000 bytes and a little for the bookkeeping)
    tier.pin({key(n) for n in range(10)})
    held = [tier.put(key(n), "d", thumb(n)) for n in range(3)]
    assert held == [[], [], []]
    out = tier.put(key(3), "d", thumb(3))  # memory is full of the folder on screen
    assert [o.key for o in out] == [key(3)]  # so this one goes on to the disk, and the nearer ones stay in memory
    assert all(tier.has(key(n)) for n in range(3)) and not tier.has(key(3))


def test_a_picture_of_another_folder_is_let_go_before_any_of_the_folder_on_screen() -> None:
    tier = MemoryTier(max_bytes=3700)
    tier.put("zz" + "b" * 30, "other", thumb(9))  # looked at before, not on screen now
    tier.pin({key(n) for n in range(10)})
    tier.put(key(0), "d", thumb(0))
    tier.put(key(1), "d", thumb(1))
    out = tier.put(key(2), "d", thumb(2))
    assert [o.key for o in out] == ["zz" + "b" * 30]  # the old one made room; none of the folder on screen went
    assert all(tier.has(key(n)) for n in range(3))


def test_lowering_the_limit_pushes_out_what_no_longer_fits_even_from_the_folder_on_screen() -> None:
    tier = MemoryTier(max_bytes=10_000)
    tier.pin({key(n) for n in range(6)})
    for n in range(6):
        tier.put(key(n), "d", thumb(n))
    out = tier.set_limit(2500)
    assert len(out) >= 3 and tier.total_bytes <= 2500
    assert tier.set_limit(10_000) == []  # raising it again pushes out nothing


def test_clear_forgets_everything() -> None:
    tier = MemoryTier(max_bytes=10_000)
    tier.put(key(5), "d", thumb(5))
    assert tier.clear() == 1 and (tier.count, tier.total_bytes, tier.unsaved_count, tier.unsaved_bytes) == (0, 0, 0, 0)


# --------------------------------------------------------------------------- held in memory, saved on disk
def wait_until(condition: Callable[[], Any], timeout: float = 15.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return bool(condition())


@pytest.fixture
def dirs(tmp_path: Path) -> AppDirs:
    return AppDirs(tmp_path / "cfg", tmp_path / "state", tmp_path / "cache").ensure()


def usb_items(tmp_path: Path, count: int, kind: MediaKind = MediaKind.REMOVABLE) -> list[PreviewItem]:
    pytest.importorskip("PIL")
    backend = CountingBackend(kind)
    for n in range(count):
        photo_with_exif_thumbnail(tmp_path / "d" / f"IMG_{n:03d}.jpg", seed=n, padding=2000)
    return [item_for(backend, tmp_path / "d" / f"IMG_{n:03d}.jpg") for n in range(count)]


def tiers(service: PreviewService, item: PreviewItem) -> tuple[bool, bool]:
    store = service.buffer_for(item)
    assert store is not None
    return store.hot.has(item.key), store.warm.has(item.key)


def test_fetched_pictures_are_saved_a_moment_later_without_waiting_for_the_program_to_close(tmp_path: Path, dirs: AppDirs) -> None:
    items = usb_items(tmp_path, 8)
    service = PreviewService(dirs)
    for item in items:
        service.get(item)
    assert service.held()[0] == 8
    assert wait_until(lambda: service.stored()[0] == 8)  # nobody closed anything
    # the program is killed here: a new one, started on what is on the disk now, has them all and does not ask the drive
    backend = items[0].backend
    reads = backend.bytes_read  # type: ignore[attr-defined]
    after_the_crash = PreviewService(dirs)
    assert all(after_the_crash.get(i).from_cache for i in items) and backend.bytes_read == reads  # type: ignore[attr-defined]
    assert after_the_crash.held()[0] == 8  # and they are in memory again, so scrolling is as quick as before
    after_the_crash.close()
    service.close()


def test_what_was_fetched_just_before_closing_is_saved_too(tmp_path: Path, dirs: AppDirs) -> None:
    items = usb_items(tmp_path, 3)
    service = PreviewService(dirs)
    for item in items:
        service.get(item)
    service.close()  # at once: before the first saving was due
    again = PreviewService(dirs)
    assert again.stored()[0] == 3 and all(again.cached(i) for i in items)
    again.close()


def test_a_disk_that_refuses_is_left_alone_for_a_while_and_then_gets_what_it_missed(tmp_path: Path, dirs: AppDirs,
                                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PreviewService, "SAVE_AFTER", 0.02)
    monkeypatch.setattr(PreviewService, "SAVE_AGAIN", 0.05)
    items = usb_items(tmp_path, 3)
    service = PreviewService(dirs)
    store = service.buffer_for(items[0])
    assert store is not None
    real, full = store.warm.put_many, {"now": True}

    def sometimes(pictures: Any) -> None:
        if full["now"]:
            raise OSError(28, "No space left on device")
        real(pictures)

    store.warm.put_many = sometimes  # type: ignore[method-assign]
    assert all(service.get(i).thumb.data for i in items)
    assert wait_until(lambda: service.stats.not_kept >= 3) and service.stored()[0] == 0 and service.held()[0] == 3
    full["now"] = False  # there is room again
    assert wait_until(lambda: service.stored()[0] == 3)
    service.close()


def test_the_disk_buffer_lets_its_oldest_go_when_it_is_full_and_memory_keeps_to_its_own_limit(tmp_path: Path, dirs: AppDirs) -> None:
    items = usb_items(tmp_path, 30)
    service = PreviewService(dirs, PreviewSettings(max_bytes=12_000))
    each = len(service.get(items[0]).thumb.data) + 200
    service.set_memory_limit(each * 4 + each // 2)  # memory has room for four pictures
    for item in items:
        service.get(item)
        assert service.held()[1] <= each * 4 + each // 2
    service.flush()
    assert 0 < service.stored()[1] <= 12_000
    assert service.cached(items[-1]) and not service.cached(items[0])  # the newest are at hand, the oldest were let go
    service.close()


def test_when_pictures_are_not_kept_between_runs_the_disk_only_takes_what_memory_has_no_room_for(tmp_path: Path, dirs: AppDirs) -> None:
    items = usb_items(tmp_path, 12)
    service = PreviewService(dirs, PreviewSettings(keep="session"))
    each = len(service.get(items[0]).thumb.data) + 200
    service.set_memory_limit(each * 4 + each // 2)
    for item in items[:4]:
        service.get(item)
    assert service.held()[0] == 4 and service.stored() == (0, 0)  # while there is room the disk is not touched
    for item in items[4:]:
        service.get(item)
    assert service.held()[0] <= 4 and service.held()[0] + service.stored()[0] == 12
    assert all(tiers(service, i) in ((True, False), (False, True)) for i in items)  # and nothing is in two places
    view = service.buffer_for(items[0])
    assert view is not None and view.count == 12
    service.close()


def test_the_pictures_nearest_the_viewer_stay_in_memory_when_the_folder_is_larger_than_it(tmp_path: Path, dirs: AppDirs) -> None:
    items = usb_items(tmp_path, 20)
    service = PreviewService(dirs)
    first = len(service.get(items[0]).thumb.data) + 200
    service.clear_memory()
    service.set_memory_limit(first * 5 + first // 2)
    service.pin(items)  # the folder on screen
    for item in items:  # fetched from the viewer onward, as the background fetch does
        service.get(item)
    service.flush()
    in_memory = [tiers(service, i)[0] for i in items]
    assert in_memory[:5] == [True] * 5 and not any(in_memory[5:])  # the first five stay
    assert all(tiers(service, i)[1] for i in items)  # and all of them are on disk
    view = service.buffer_for(items[0])
    assert view is not None and view.count == 20  # a picture in both places counts once
    service.close()


def test_the_disk_buffer_never_takes_more_than_a_quarter_of_the_free_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    free = {"now": 100_000}
    monkeypatch.setattr("duplio.preview.store.shutil.disk_usage", lambda _p: SimpleNamespace(free=free["now"]))
    monkeypatch.setattr(ThumbStore, "FREE_CHECK_SECONDS", 0.0)
    store = ThumbStore(tmp_path / "s", max_bytes=10**9, persistent=True)
    assert store.limit == 25_000 and store.max_bytes == 10**9
    for n in range(20):
        store.put(key(n), "d", thumb(n))
    assert store.count == 20 and store.limit == 30_000
    free["now"] = 10_000  # something else filled the disk
    store.put(key(30), "d", thumb(30))
    assert store.total_bytes <= 7_750 and store.has(key(30))  # it gave room back, the oldest pictures first
    monkeypatch.setattr("duplio.preview.store.shutil.disk_usage", lambda _p: (_ for _ in ()).throw(OSError("no answer")))
    assert store.limit == 10**9  # when the system will not say, the chosen limit is all there is to go by
    store.close()


def test_a_temporary_buffer_is_not_filled_on_close(tmp_path: Path, dirs: AppDirs) -> None:
    items = usb_items(tmp_path, 3)
    service = PreviewService(dirs, PreviewSettings(keep="session"))
    for item in items:
        service.get(item)
    service.close()
    assert not (dirs.cache / "previews").exists()


def test_a_picture_made_after_closing_leaves_no_folder_behind(tmp_path: Path, dirs: AppDirs, monkeypatch: pytest.MonkeyPatch) -> None:
    """The window closes while a worker is still making a picture: what it makes after the close is not written anywhere, so
    no temporary folder is left behind and the buffer folder is not written after it was closed."""
    items = usb_items(tmp_path, 3)
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    service = PreviewService(dirs, PreviewSettings(keep="session"))
    service.set_memory_limit(0)  # every picture goes straight on to the disk buffer
    service.get(items[0])
    assert len(list(temp.iterdir())) == 1  # the temporary buffer
    service.close()
    assert list(temp.iterdir()) == []
    late = service.get(items[1])  # a worker that was still busy when the window closed
    assert late.thumb.data and not service.cached(items[1])  # it gets its picture, but it is kept nowhere
    assert list(temp.iterdir()) == []

    persistent = PreviewService(dirs)
    persistent.set_memory_limit(0)
    persistent.get(items[0])
    persistent.close()
    folder = dirs.cache / "previews"
    files = sorted(p.name for p in folder.rglob("*"))
    persistent.get(items[2])
    assert sorted(p.name for p in folder.rglob("*")) == files  # nothing written after the close


def test_a_store_handed_out_before_it_closed_writes_nothing_after(tmp_path: Path) -> None:
    store = ThumbStore(None, max_bytes=10_000, persistent=False)
    root = store.root
    store.put(key(0), "d", thumb(0))
    store.close()
    assert not root.exists()
    store.put(key(1), "d", thumb(1))  # a worker that held on to the store
    assert not root.exists() and store.get(key(1)) is None and not store.has(key(1))


def test_with_keeping_off_nothing_is_held_anywhere(tmp_path: Path, dirs: AppDirs) -> None:
    items = usb_items(tmp_path, 2)
    service = PreviewService(dirs, PreviewSettings(mode="off"))
    service.get(items[0])
    service.get(items[0])
    assert service.stats.fetched == 2 and service.stats.hits == 0 and service.held() == (0, 0) and not service.cached(items[0])
    service.close()


def test_the_memory_buffer_and_the_disk_buffer_are_emptied_independently(tmp_path: Path, dirs: AppDirs) -> None:
    items = usb_items(tmp_path, 10)
    service = PreviewService(dirs)
    one = len(service.get(items[0]).thumb.data) + 200
    service.clear_memory()
    service.set_memory_limit(one * 3 + one // 2)
    for item in items:
        service.get(item)
    held, _ = service.held()
    stored, _ = service.stored()
    assert held > 0 and stored > 0
    fetched = service.stats.fetched
    assert service.clear_memory() == held and service.held() == (0, 0) and service.stored()[0] == 10  # nothing was lost by it
    for item in items:
        assert service.get(item).from_cache
    assert service.stats.fetched == fetched  # ... so the drive is not asked again
    held, _ = service.held()
    assert service.clear_disk() == 10 and service.stored() == (0, 0) and service.held()[0] == held > 0  # memory was left alone
    time.sleep(0.1)
    service.close()
    assert PreviewService(dirs).stored() == (0, 0)  # what was emptied is not filled again from memory behind the person's back


def test_a_full_disk_buffer_while_memory_overflows_loses_no_picture_that_was_just_fetched(tmp_path: Path, dirs: AppDirs) -> None:
    items = usb_items(tmp_path, 3)
    service = PreviewService(dirs)
    service.set_memory_limit(0)
    store = service.buffer_for(items[0])
    assert store is not None

    def broken(*_a: Any, **_k: Any) -> None:
        raise OSError(28, "No space left on device")

    store.warm.put_many = broken  # type: ignore[method-assign]
    assert all(service.get(i).thumb.data for i in items) and service.stats.not_kept == 3
    service.close()


# --------------------------------------------------------------------------- how the window shares its memory
class Master:
    def after(self, _ms: int, _fn: object) -> None:
        pass


class FakeService:
    def __init__(self) -> None:
        self.limit: int | None = None

    def set_memory_limit(self, nbytes: int) -> None:
        self.limit = nbytes

    def held(self) -> tuple[int, int]:
        return 7, 12345


def test_the_memory_budget_is_shared_between_the_images_drawn_and_the_pictures_held() -> None:
    service = FakeService()
    thumbs = Thumbnailer(Master(), service, workers=1, image_budget=1024 * MIB)  # type: ignore[arg-type]
    try:
        assert thumbs.budget == 1024 * MIB and service.limit == 768 * MIB  # a quarter for images, the rest for pictures held
        thumbs.set_budget(4096 * MIB)
        assert service.limit == 4096 * MIB - 512 * MIB  # images never need more than 512 MB
        stats = thumbs.stats()
        assert stats["budget"] == 4096 * MIB and stats["held"] == 7 and stats["bytes"] == stats["image_bytes"] + 12345
        free = {"now": 100 * MIB}
        thumbs._memory = lambda: free["now"]
        assert thumbs.check_memory(force=True) is True and thumbs.budget == 1024 * MIB  # a quarter of what was chosen
        assert service.limit == 1024 * MIB - 256 * MIB  # and the pictures held shrink with it (they are on the disk)
    finally:
        thumbs.close()


def test_emptying_the_memory_buffer_empties_images_and_held_pictures() -> None:
    class Service(FakeService):
        cleared = 0

        def clear_memory(self) -> int:
            self.cleared += 1
            return 7

    service = Service()
    thumbs = Thumbnailer(Master(), service, workers=1)  # type: ignore[arg-type]
    try:
        thumbs._images[("k", 60)] = ("image", 100)
        thumbs._image_bytes = 100
        assert thumbs.clear_memory() == 7 and service.cleared == 1 and thumbs.stats()["images"] == 0
    finally:
        thumbs.close()


def test_time_is_not_what_decides_which_tier(tmp_path: Path, dirs: AppDirs) -> None:
    """Pictures made long ago in memory are still in memory: only room decides, not age."""
    items = usb_items(tmp_path, 3)
    service = PreviewService(dirs)
    service.get(items[0])
    time.sleep(0.05)
    service.get(items[1])
    assert tiers(service, items[0])[0] and tiers(service, items[1])[0]
    service.close()
