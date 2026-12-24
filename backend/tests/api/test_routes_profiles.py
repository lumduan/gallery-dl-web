from __future__ import annotations

import asyncio
import builtins
import io
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from gallery_dl_web.api import routes_profiles
from gallery_dl_web.api.app import THUMBNAIL_SLOTS
from gallery_dl_web.config import Settings
from gallery_dl_web.schemas.profiles import ProfileMetadata


async def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def _seed(tmp_settings: Settings, platform: str, name: str, files: list[str]) -> Path:
    pdir = tmp_settings.downloads_dir / platform / name
    pdir.mkdir(parents=True, exist_ok=True)
    for fn in files:
        Image.new("RGB", (40, 40), "red").save(pdir / fn)
    return pdir


async def test_list_and_get(app: FastAPI, tmp_settings: Settings) -> None:
    _seed(tmp_settings, "facebook", "susan", ["pic.jpg"])
    await app.state.profile_store.reconcile("facebook", "susan")
    async with await _client(app) as c:
        r = await c.get("/api/profiles")
        assert r.status_code == 200
        assert "susan" in [p["name"] for p in r.json()]
        r2 = await c.get("/api/profiles/facebook/susan")
        assert r2.status_code == 200
        body = r2.json()
        assert body["image_count"] == 1
        assert body["images"][0]["thumb_url"].endswith("/thumb/pic.jpg")
        assert body["avatar_url"] is not None


async def test_file_and_thumbnail(app: FastAPI, tmp_settings: Settings) -> None:
    _seed(tmp_settings, "facebook", "susan", ["pic.jpg"])
    await app.state.profile_store.reconcile("facebook", "susan")
    async with await _client(app) as c:
        rf = await c.get("/api/profiles/facebook/susan/file/pic.jpg")
        assert rf.status_code == 200
        assert rf.content[:3] == b"\xff\xd8\xff"
        rt = await c.get("/api/profiles/facebook/susan/thumb/pic.jpg")
        assert rt.status_code == 200
        assert rt.headers["content-type"] == "image/jpeg"
        rne = await c.get("/api/profiles/facebook/susan/thumb/foo.mp4")
        assert rne.status_code == 404


async def test_zip_then_delete(app: FastAPI, tmp_settings: Settings) -> None:
    _seed(tmp_settings, "instagram", "mike", ["a.jpg", "b.jpg"])
    await app.state.profile_store.reconcile("instagram", "mike")
    async with await _client(app) as c:
        rz = await c.get("/api/profiles/instagram/mike/zip")
        assert rz.status_code == 200
        assert rz.headers["content-type"] == "application/zip"
        assert (tmp_settings.data_dir / "zips" / "instagram_mike.zip").exists()
        rd = await c.delete("/api/profiles/instagram/mike")
        assert rd.status_code == 204
    assert not (tmp_settings.downloads_dir / "instagram" / "mike").exists()
    assert not (tmp_settings.data_dir / "zips" / "instagram_mike.zip").exists()


async def test_invalid_platform_404(app: FastAPI) -> None:
    async with await _client(app) as c:
        assert (await c.get("/api/profiles/twitter/someone")).status_code == 404


async def test_missing_profile_404(app: FastAPI) -> None:
    async with await _client(app) as c:
        assert (await c.get("/api/profiles/facebook/nobody")).status_code == 404


async def test_traversal_rejected(app: FastAPI, tmp_settings: Settings) -> None:
    _seed(tmp_settings, "facebook", "susan", ["pic.jpg"])
    await app.state.profile_store.reconcile("facebook", "susan")
    async with await _client(app) as c:
        r = await c.get("/api/profiles/facebook/susan/file/../../../etc/passwd")
    assert r.status_code in (400, 404)


async def test_spaced_display_name_urls_are_encoded(app: FastAPI, tmp_settings: Settings) -> None:
    # gallery-dl uses the profile's display name (with spaces) as the {username} folder.
    _seed(tmp_settings, "facebook", "Jane Q Public", ["pic.jpg"])
    await app.state.profile_store.reconcile("facebook", "Jane Q Public")
    async with await _client(app) as c:
        r = await c.get("/api/profiles/facebook/Jane%20Q%20Public")
        assert r.status_code == 200
        thumb_url = r.json()["images"][0]["thumb_url"]
        assert "%20" in thumb_url and " " not in thumb_url
        rt = await c.get(thumb_url)
        assert rt.status_code == 200


# --- nothing on this page may hold up the rest of the app -----------------------------------------


@pytest.fixture
def on_the_loop(tmp_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every disk call made on the event loop's thread for the media folder or the saved records.

    This checks the rule itself. Timing another request beside a slow one only shows that nothing
    was slow on the machine that ran the test.
    """
    calls: list[str] = []
    loop_thread = threading.get_ident()
    watched = (str(tmp_settings.downloads_dir), str(tmp_settings.data_dir / "profiles"))

    def watch(module: Any, name: str) -> None:
        real = getattr(module, name)

        def wrapper(path: Any, *args: Any, **kwargs: Any) -> Any:
            if threading.get_ident() == loop_thread and str(path).startswith(watched):
                calls.append(f"{name} {Path(str(path)).name}")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(module, name, wrapper)

    for name in ("stat", "lstat", "scandir", "listdir", "unlink", "rmdir", "open"):
        watch(os, name)
    watch(io, "open")
    watch(builtins, "open")
    return calls


def test_the_loop_watcher_sees_a_call_on_this_thread(
    tmp_settings: Settings, on_the_loop: list[str]
) -> None:
    """Without this, a watcher that never fires would make the tests below pass."""
    folder = tmp_settings.downloads_dir / "facebook"
    folder.mkdir(parents=True)
    on_the_loop.clear()
    folder.is_dir()
    list(folder.iterdir())
    (folder / "x").write_text("x")
    assert len(on_the_loop) >= 3, on_the_loop


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "", 200),
        ("GET", "/facebook/susan", 200),
        ("GET", "/facebook/susan/file/pic.jpg", 200),
        ("GET", "/facebook/susan/thumb/pic.jpg", 200),
        ("GET", "/facebook/susan/zip", 200),
        ("DELETE", "/facebook/susan", 204),
    ],
)
async def test_no_disk_work_on_the_event_loop(
    app: FastAPI,
    tmp_settings: Settings,
    on_the_loop: list[str],
    method: str,
    path: str,
    status: int,
) -> None:
    _seed(tmp_settings, "facebook", "susan", ["pic.jpg"])
    await app.state.profile_store.reconcile("facebook", "susan")
    async with await _client(app) as c:
        on_the_loop.clear()
        r = await c.request(method, f"/api/profiles{path}")
    assert r.status_code == status
    assert on_the_loop == []


async def test_a_profile_is_rendered_off_the_loop_and_matches_its_schema(
    app: FastAPI, tmp_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: list[int] = []
    real = routes_profiles._to_metadata

    def spy(*args: Any) -> ProfileMetadata:
        threads.append(threading.get_ident())
        return real(*args)

    monkeypatch.setattr(routes_profiles, "_to_metadata", spy)
    _seed(tmp_settings, "facebook", "susan", ["pic.jpg"])
    async with await _client(app) as c:
        r = await c.get("/api/profiles/facebook/susan")
    assert threads and threading.get_ident() not in threads
    assert r.headers["content-type"] == "application/json"
    assert ProfileMetadata.model_validate(r.json()).model_dump() == r.json()


async def test_only_a_few_thumbnails_are_made_at_once(
    app: FastAPI, tmp_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"{i}.jpg" for i in range(THUMBNAIL_SLOTS * 3)]
    _seed(tmp_settings, "facebook", "susan", names)
    lock = threading.Lock()
    running = most = 0
    real = routes_profiles.get_or_generate

    def slow(*args: Any) -> Path:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.05)
        try:
            return real(*args)
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(routes_profiles, "get_or_generate", slow)
    async with await _client(app) as c:
        got = await asyncio.gather(
            *(c.get(f"/api/profiles/facebook/susan/thumb/{n}") for n in names)
        )
    assert {r.status_code for r in got} == {200}
    assert most == THUMBNAIL_SLOTS
