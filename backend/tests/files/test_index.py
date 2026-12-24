"""``FileIndex``: the listing answers at once, and only folders that changed are read again.

Two production failures shape these tests. On 2026-09-05 the walk ran on the event loop and took
`/health` down with it. On 2026-12-24 the same walk, by then in a thread, took more than 5 minutes
over NFS, and the page got a 502 every time.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from gallery_dl_web.files.index import FileIndex, Listing, _Stopped


def _settle(root: Path) -> None:
    """Age every folder's mtime, as on a tree nobody is writing to."""
    for folder, _dirs, _files in os.walk(root):
        os.utime(folder, (1_000_000, 1_000_000))


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "downloads"
    for p, profile in enumerate(("instagram/a", "instagram/b", "facebook/c")):
        d = root / profile
        d.mkdir(parents=True)
        for i in range(3):
            f = d / f"{p}{i}.jpg"
            f.write_bytes(b"x" * (i + 1))
            os.utime(f, (1_000_000 + p * 100 + i, 1_000_000 + p * 100 + i))
    (root / "instagram" / "archive.sqlite").write_bytes(b"x")
    _settle(root)
    return root


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "files-index.sqlite"


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every folder whose files were read, in order. This is the cost the index exists to avoid."""
    folders: list[str] = []
    real = FileIndex._list

    def spy(self: FileIndex, folder: str):  # noqa: ANN202
        folders.append(folder)
        return real(self, folder)

    monkeypatch.setattr(FileIndex, "_list", spy)
    return folders


def _names(listing: Listing) -> list[str]:
    return [f.name for f in listing.files]


# --- what a request sees --------------------------------------------------------------------------


async def test_the_listing_is_newest_first_and_hides_the_archive(tree: Path, db: Path) -> None:
    listing = await FileIndex(tree, db).newest(4)
    assert _names(listing) == ["22.jpg", "21.jpg", "20.jpg", "12.jpg"]
    assert listing.total == 9, "the archive must not be counted"
    assert listing.refreshing is False
    first = listing.files[0]
    assert (first.path, first.platform, first.size) == ("facebook/c/22.jpg", "facebook", 3)


async def test_a_missing_tree_is_empty_not_an_error(tmp_path: Path, db: Path) -> None:
    assert await FileIndex(tmp_path / "nope", db).newest(10) == Listing([], 0, False)


async def test_a_slow_refresh_does_not_hold_the_request(
    tree: Path, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE 502 regression test: the answer comes now, and says that more is coming."""
    real = FileIndex._list
    nas_answers = threading.Event()
    profiles = 0

    def stuck_on_the_second_profile(self: FileIndex, folder: str):  # noqa: ANN202
        nonlocal profiles
        if folder.count("/") == 1:
            profiles += 1
            if profiles == 2:
                nas_answers.wait(30)
        return real(self, folder)

    async def poll(index: FileIndex, until: Callable[[Listing], bool]) -> Listing:
        while not until(listing := await index.newest(100)):
            pass
        return listing

    monkeypatch.setattr(FileIndex, "_list", stuck_on_the_second_profile)
    index = FileIndex(tree, db, wait=0.05)
    try:
        partial = await asyncio.wait_for(poll(index, lambda found: found.total > 0), 10)
        assert (partial.total, partial.refreshing) == (3, True)
    finally:
        nas_answers.set()
    done = await asyncio.wait_for(poll(index, lambda found: not found.refreshing), 10)
    assert done.total == 9


async def test_a_refresh_leaves_the_event_loop_free(
    tree: Path, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counts how often the loop ran during a refresh, which is the property itself.

    Timing `/health` beside it does not work: two versions of that test passed with the walk back
    on the loop.
    """
    monkeypatch.setattr(FileIndex, "refresh", lambda self: time.sleep(0.5))
    index = FileIndex(tree, db)
    ticks = 0
    task = asyncio.create_task(index.newest(10))
    while not task.done():
        await asyncio.sleep(0.01)
        ticks += 1
    assert ticks > 10, f"the loop ran only {ticks} time(s) during a 0.5 s refresh: it is blocked"


async def test_concurrent_requests_share_one_refresh(
    tree: Path, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = 0
    real = FileIndex.refresh

    def slow(self: FileIndex) -> None:
        nonlocal runs
        runs += 1
        time.sleep(0.2)  # wide enough that all five are in flight together
        real(self)

    monkeypatch.setattr(FileIndex, "refresh", slow)
    index = FileIndex(tree, db)
    results = await asyncio.gather(*(index.newest(100) for _ in range(5)))
    assert runs == 1
    assert [r.total for r in results] == [9] * 5


@pytest.mark.parametrize(("interval", "expected"), [(60.0, 1), (0.0, 2)])
async def test_a_refresh_is_repeated_only_after_the_interval(
    tree: Path, db: Path, monkeypatch: pytest.MonkeyPatch, interval: float, expected: int
) -> None:
    runs: list[int] = []
    monkeypatch.setattr(FileIndex, "refresh", lambda self: runs.append(1))
    index = FileIndex(tree, db, interval=interval)
    await index.newest(1)
    await index.newest(1)
    assert len(runs) == expected


async def test_a_failed_refresh_still_serves_the_saved_listing(
    tree: Path, db: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    index = FileIndex(tree, db, interval=0.0)
    await index.newest(1)

    def broken(self: FileIndex) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(FileIndex, "refresh", broken)
    listing = await index.newest(100)
    assert (listing.total, listing.refreshing) == (9, False)
    assert "downloads index refresh failed" in caplog.text


# --- what a refresh costs, and what it must not miss ----------------------------------------------


def _total(db: Path) -> int:
    with sqlite3.connect(db) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])


def test_only_a_changed_folder_is_read_again(tree: Path, db: Path, listed: list[str]) -> None:
    FileIndex(tree, db).refresh()
    assert len(listed) == 6  # the root, two platforms, three profiles

    listed.clear()
    FileIndex(tree, db).refresh()  # a new instance: the index outlives a restart
    assert listed == []

    (tree / "instagram" / "b" / "new.jpg").write_bytes(b"x")
    FileIndex(tree, db).refresh()
    assert listed == ["instagram/b"]
    assert _total(db) == 10


def test_a_build_that_was_interrupted_carries_on(
    tree: Path, db: Path, listed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parents are saved and unchanged by then, so only the UNREAD rows lead to the rest."""
    index = FileIndex(tree, db)
    real = FileIndex._list

    def stop_at_the_second_profile(self: FileIndex, folder: str):  # noqa: ANN202
        if folder.count("/") == 1 and sum(f.count("/") == 1 for f in listed) == 1:
            index.close()
        return real(self, folder)

    monkeypatch.setattr(FileIndex, "_list", stop_at_the_second_profile)
    with pytest.raises(_Stopped):
        index.refresh()
    assert _total(db) == 3, "the finished profile is saved, the interrupted one is not"

    monkeypatch.setattr(FileIndex, "_list", real)
    already_read = [f for f in listed if f.count("/") == 1][0]
    listed.clear()
    FileIndex(tree, db).refresh()
    assert _total(db) == 9
    assert already_read not in listed


def test_a_change_right_after_a_refresh_is_not_missed(tree: Path, db: Path) -> None:
    """Both writes can land in one mtime tick, so a just-changed folder is never trusted."""
    folder = tree / "instagram" / "a"
    (folder / "one.jpg").write_bytes(b"x")
    now = time.time_ns()
    os.utime(folder, ns=(now, now))
    FileIndex(tree, db).refresh()
    (folder / "two.jpg").write_bytes(b"x")
    os.utime(folder, ns=(now, now))
    FileIndex(tree, db).refresh()
    assert _total(db) == 11


def test_deleted_files_and_folders_leave_the_index(tree: Path, db: Path) -> None:
    FileIndex(tree, db).refresh()
    (tree / "instagram" / "a" / "00.jpg").unlink()
    for f in (tree / "facebook" / "c").iterdir():
        f.unlink()
    (tree / "facebook" / "c").rmdir()
    FileIndex(tree, db).refresh()
    assert _total(db) == 5


def test_an_unreadable_folder_keeps_what_is_known(
    tree: Path, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FileIndex(tree, db).refresh()
    (tree / "instagram" / "a" / "new.jpg").write_bytes(b"x")

    def denied(self: FileIndex, folder: str):  # noqa: ANN202
        raise PermissionError(folder)

    monkeypatch.setattr(FileIndex, "_list", denied)
    FileIndex(tree, db).refresh()
    assert _total(db) == 9


def test_a_missing_root_is_a_mount_problem_not_a_mass_deletion(tree: Path, db: Path) -> None:
    FileIndex(tree, db).refresh()
    tree.rename(tree.with_name("unmounted"))
    FileIndex(tree, db).refresh()
    assert _total(db) == 9


def test_a_damaged_index_is_rebuilt(tree: Path, db: Path) -> None:
    db.parent.mkdir(parents=True)
    db.write_bytes(b"this is not a database" * 100)
    FileIndex(tree, db).refresh()
    assert _total(db) == 9


def test_a_name_that_is_not_utf8_is_skipped(tree: Path, db: Path) -> None:
    bad = os.path.join(os.fsencode(tree / "instagram" / "a"), b"\xff.jpg")
    with open(bad, "wb") as f:
        f.write(b"x")
    FileIndex(tree, db).refresh()
    assert _total(db) == 9


def test_a_link_to_a_folder_is_not_followed(tree: Path, db: Path) -> None:
    (tree / "instagram" / "a" / "loop").symlink_to(tree)
    FileIndex(tree, db).refresh()
    assert _total(db) == 9
