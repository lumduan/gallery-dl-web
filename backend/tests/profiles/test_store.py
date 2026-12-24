from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from gallery_dl_web.config import Settings
from gallery_dl_web.profiles.store import ProfileStore


def _settings(tmp_path: Path) -> Settings:
    data = tmp_path / "data"
    return Settings(
        data_dir=data,
        downloads_dir=data / "downloads",
        cookies_path=data / "c.json",
        cors_origins=["http://x"],
        max_concurrent_jobs=1,
    )


def _make_profile(tmp_path: Path, platform: str, name: str, files: list[tuple[str, bytes]]) -> Path:
    d = tmp_path / "data" / "downloads" / platform / name
    d.mkdir(parents=True)
    for fn, content in files:
        (d / fn).write_bytes(content)
    return d


def test_reconcile_classifies_and_counts(tmp_path: Path) -> None:
    _make_profile(
        tmp_path,
        "facebook",
        "susan",
        [("a.jpg", b"xx"), ("b.png", b"yyy"), ("v.mp4", b"zzzz")],
    )
    store = ProfileStore(_settings(tmp_path))
    meta = asyncio.run(store.reconcile("facebook", "susan"))
    assert meta is not None
    assert meta["image_count"] == 2
    assert meta["video_count"] == 1
    assert meta["total_bytes"] == 2 + 3 + 4
    assert meta["avatar"] is not None


def test_avatar_hint_preferred(tmp_path: Path) -> None:
    _make_profile(tmp_path, "facebook", "susan", [("pic.jpg", b"x"), ("avatar.jpg", b"yy")])
    store = ProfileStore(_settings(tmp_path))
    meta = asyncio.run(store.reconcile("facebook", "susan"))
    assert meta is not None
    assert "avatar" in meta["avatar"]


def test_load_and_list_all(tmp_path: Path) -> None:
    _make_profile(tmp_path, "facebook", "susan", [("a.jpg", b"x")])
    _make_profile(tmp_path, "instagram", "mike", [("b.jpg", b"y")])
    store = ProfileStore(_settings(tmp_path))
    asyncio.run(store.reconcile("facebook", "susan"))
    all_profiles = asyncio.run(store.list_all())
    names = sorted(p["name"] for p in all_profiles)
    # mike has files but no metadata yet -> list_all rebuilds it
    assert "susan" in names and "mike" in names
    assert store.load("facebook", "susan") is not None


def test_delete_removes_files_archive_metadata(tmp_path: Path) -> None:
    _make_profile(tmp_path, "facebook", "susan", [("a.jpg", b"x")])
    archive = tmp_path / "data" / "archive" / "facebook"
    archive.mkdir(parents=True)
    (archive / "susan.sqlite").write_text("x")
    store = ProfileStore(_settings(tmp_path))
    asyncio.run(store.reconcile("facebook", "susan"))
    removed = asyncio.run(store.delete("facebook", "susan"))
    assert removed
    assert not (tmp_path / "data" / "downloads" / "facebook" / "susan").exists()
    assert not (archive / "susan.sqlite").exists()
    assert store.load("facebook", "susan") is None


def test_reconcile_missing_dir(tmp_path: Path) -> None:
    store = ProfileStore(_settings(tmp_path))
    assert asyncio.run(store.reconcile("facebook", "nobody")) is None


def test_empty_profile_not_listed(tmp_path: Path) -> None:
    _make_profile(tmp_path, "facebook", "empty", [])
    store = ProfileStore(_settings(tmp_path))
    asyncio.run(store.reconcile("facebook", "empty"))
    all_profiles = asyncio.run(store.list_all())
    assert all_profiles == []


def test_reconcile_stores_archive_path(tmp_path: Path) -> None:
    _make_profile(tmp_path, "facebook", "susan", [("a.jpg", b"x")])
    store = ProfileStore(_settings(tmp_path))
    meta = asyncio.run(
        store.reconcile("facebook", "susan", archive_path="/data/archive/facebook/url_user.sqlite")
    )
    assert meta is not None
    assert meta["archive_path"] == "/data/archive/facebook/url_user.sqlite"


def test_delete_removes_url_username_archive(tmp_path: Path) -> None:
    # Folder name "susan" differs from the URL-username archive key; delete must use metadata.
    _make_profile(tmp_path, "facebook", "susan", [("a.jpg", b"x")])
    ap = tmp_path / "data" / "archive" / "facebook" / "url_user.sqlite"
    ap.parent.mkdir(parents=True)
    ap.write_text("x")
    store = ProfileStore(_settings(tmp_path))
    asyncio.run(store.reconcile("facebook", "susan", archive_path=str(ap)))
    asyncio.run(store.delete("facebook", "susan"))
    assert not ap.exists()


# --- the list reads a record once, not on every visit ---------------------------------------------


@pytest.fixture
def parsed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every record that was read and parsed, in order."""
    names: list[str] = []
    real = ProfileStore.load

    def spy(self: ProfileStore, platform: str, name: str):  # noqa: ANN202
        names.append(name)
        return real(self, platform, name)

    monkeypatch.setattr(ProfileStore, "load", spy)
    return names


async def _two_profiles(tmp_path: Path) -> ProfileStore:
    _make_profile(tmp_path, "facebook", "susan", [("a.jpg", b"x")])
    _make_profile(tmp_path, "instagram", "mike", [("b.jpg", b"y")])
    store = ProfileStore(_settings(tmp_path))
    await store.reconcile("facebook", "susan")
    await store.reconcile("instagram", "mike")
    return store


async def test_only_a_changed_record_is_read_again(tmp_path: Path, parsed: list[str]) -> None:
    store = await _two_profiles(tmp_path)
    first = await store.list_all()
    assert sorted(parsed) == ["mike", "susan"]
    assert "images" not in first[0], "the file lists are what makes the records large"

    parsed.clear()
    assert await store.list_all() == first
    assert parsed == []

    (tmp_path / "data" / "downloads" / "facebook" / "susan" / "new.jpg").write_bytes(b"xx")
    await store.reconcile("facebook", "susan")
    counts = {p["name"]: p["image_count"] for p in await store.list_all()}
    assert counts == {"susan": 2, "mike": 1}
    assert parsed == ["susan"]


async def test_lists_requested_together_read_each_record_once(
    tmp_path: Path, parsed: list[str]
) -> None:
    store = await _two_profiles(tmp_path)
    results = await asyncio.gather(*(store.list_all() for _ in range(5)))
    assert sorted(parsed) == ["mike", "susan"]
    assert all(r == results[0] and len(r) == 2 for r in results)


async def test_a_deleted_profile_leaves_the_list(tmp_path: Path) -> None:
    store = await _two_profiles(tmp_path)
    await store.list_all()
    await store.delete("facebook", "susan")
    assert [p["name"] for p in await store.list_all()] == ["mike"]


async def test_a_damaged_record_is_rebuilt_for_the_list(tmp_path: Path) -> None:
    store = await _two_profiles(tmp_path)
    store._meta_path("facebook", "susan").write_text("{not json")
    assert sorted(p["name"] for p in await store.list_all()) == ["mike", "susan"]


async def test_delete_waits_for_a_running_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise the reconcile, already past its walk, saves the deleted profile's record back."""
    store = await _two_profiles(tmp_path)
    walked, go_on = threading.Event(), threading.Event()
    real = ProfileStore._save_atomic

    def save(path: Path, data: dict[str, object]) -> None:
        walked.set()
        go_on.wait(10)
        real(path, data)

    monkeypatch.setattr(ProfileStore, "_save_atomic", staticmethod(save))
    reconcile = asyncio.create_task(store.reconcile("facebook", "susan"))
    await asyncio.to_thread(walked.wait, 10)
    delete = asyncio.create_task(store.delete("facebook", "susan"))
    await asyncio.wait({delete}, timeout=0.2)
    go_on.set()
    await asyncio.gather(reconcile, delete)
    assert store.load("facebook", "susan") is None
