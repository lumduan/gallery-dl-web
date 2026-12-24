"""A saved index of the downloads tree, so the listing never waits for the NAS.

``GET /api/files`` used to answer from a complete walk that stats every file, because "newest
first" needs every mtime. The cost is the per-file stat: measured 2026-12-24 over NFS, ~417k files
took ~9 s to list by name and more than 5 minutes to stat. Next's proxy gives up after 300 s, so
the page ended in a 502 while the backend was still walking, and a reload only started again.

What makes it fast is a property of the filesystem: **a folder's mtime moves whenever an entry is
added, removed or renamed in it.** So a refresh stats the folders (264 of them in 0.14 s, on that
same tree) and re-reads only those whose mtime moved. A file rewritten in place under its old name
moves no folder mtime and is missed; gallery-dl writes ``x.part`` and renames it, which does.

* **The index is SQLite in ``data_dir``**, saved after every folder. The first build still costs
  the full walk, but it happens once and carries on where it stopped after a restart.
* **A request never waits longer than ``REFRESH_WAIT_SECONDS``.** It gets what is known so far,
  with ``refreshing`` set while there is more to come, and the page asks again.
* **Off the event loop, one refresh at a time.** A blocking walk on the loop is a global outage
  (2026-09-05: `/health` timed out and Docker marked a working backend unhealthy), and without
  single-flight five page loads would be five walks.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from gallery_dl_web.schemas.files import FileEntry

logger = logging.getLogger(__name__)

# How long a finished refresh counts as current. A running job adds files continuously, so the
# listing is a moving target whatever this is.
REFRESH_INTERVAL_SECONDS = 30.0

# Long enough that a warm index or a small tree is refreshed within the request, short enough that
# the page never looks stuck.
REFRESH_WAIT_SECONDS = 2.0

# A folder that changed this recently may change again within the same mtime tick, which would be
# invisible later. It is saved as ``UNREAD``, so the next refresh reads it again.
RACY_SECONDS = 2.0

# Stored in place of a folder's mtime. No real folder has it, so the folder is always read.
UNREAD = -1

# gallery-dl's own bookkeeping, never the operator's media.
HIDDEN_SUFFIXES = (".sqlite", ".sqlite-journal", ".sqlite-wal", ".sqlite-shm", ".db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS folders (path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    folder TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL,
    PRIMARY KEY (folder, name)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS files_newest ON files (mtime DESC);
"""


@dataclass(frozen=True)
class Listing:
    """The newest files, how many there are in total, and whether the index is still catching up."""

    files: list[FileEntry]
    total: int
    refreshing: bool


class _Stopped(Exception):
    """The app is shutting down; what is already saved stays."""


class FileIndex:
    """One per app, on ``app.state``."""

    def __init__(
        self,
        downloads: Path,
        db_path: Path,
        interval: float = REFRESH_INTERVAL_SECONDS,
        wait: float = REFRESH_WAIT_SECONDS,
    ) -> None:
        self._downloads = downloads
        self._db_path = db_path
        self._interval = interval
        self._wait = wait
        self._task: asyncio.Task[None] | None = None
        self._refreshed_at: float | None = None
        self._stop = threading.Event()

    async def newest(self, limit: int) -> Listing:
        """The newest ``limit`` files known now. Starts a refresh if the last one is too old."""
        if self._task is None and not self._current():
            self._task = asyncio.create_task(self._refresh_in_thread())
        if self._task is not None:
            # wait(), not wait_for(): a timeout must leave the refresh running for the next caller.
            await asyncio.wait({self._task}, timeout=self._wait)
        # Read before the query: a refresh that ends in between then costs one extra poll, where
        # the other order would report an old listing as final.
        refreshing = self._task is not None
        files, total = await asyncio.to_thread(self._read, limit)
        return Listing(files, total, refreshing)

    def close(self) -> None:
        """Make a running refresh stop at its next file, so shutdown does not wait for a walk."""
        self._stop.set()

    def _current(self) -> bool:
        return (
            self._refreshed_at is not None
            and time.monotonic() - self._refreshed_at < self._interval
        )

    async def _refresh_in_thread(self) -> None:
        try:
            await asyncio.to_thread(self.refresh)
        except _Stopped:
            pass
        except Exception:
            # The listing keeps answering from what is saved; the next interval tries again.
            logger.exception("downloads index refresh failed")
        finally:
            self._refreshed_at = time.monotonic()
            self._task = None

    # --- everything below blocks: call it in a thread ---------------------------------------------

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self._db_path, timeout=30)
        try:
            db.executescript(_SCHEMA)
            yield db
        finally:
            db.close()

    def _read(self, limit: int) -> tuple[list[FileEntry], int]:
        with self._connect() as db:
            total: int = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            rows = db.execute(
                "SELECT folder, name, size, mtime FROM files ORDER BY mtime DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            FileEntry(
                path=_join(folder, name),
                name=name,
                size=size,
                mtime=mtime,
                platform=folder.split("/", 1)[0],
            )
            for folder, name, size, mtime in rows
        ], total

    def refresh(self) -> None:
        """Bring the index up to date with the disk."""
        try:
            self._refresh()
        except sqlite3.DatabaseError as exc:
            # Only a damaged file raises the base class itself; "locked", "disk full" and the like
            # are subclasses, and deleting the index would not help with those.
            if type(exc) is not sqlite3.DatabaseError:
                raise
            logger.warning("downloads index is damaged (%s); rebuilding it", exc)
            for path in (self._db_path, Path(f"{self._db_path}-journal")):
                path.unlink(missing_ok=True)
            self._refresh()

    def _refresh(self) -> None:
        with self._connect() as db:
            known: dict[str, int] = dict(db.execute("SELECT path, mtime_ns FROM folders"))
            children: dict[str, list[str]] = {}
            for path in known:
                if path:
                    children.setdefault(path.rpartition("/")[0], []).append(path)

            seen: set[str] = set()
            pending = [""]
            while pending:
                folder = pending.pop()
                try:
                    # Before the listing, so a change made during it still shows as one next time.
                    mtime_ns = (self._downloads / folder).stat().st_mtime_ns
                    if known.get(folder) == mtime_ns:
                        subfolders = children.get(folder, [])
                    else:
                        subfolders, rows = self._list(folder)
                        self._save(db, folder, mtime_ns, subfolders, rows)
                except OSError as exc:
                    if not folder:
                        # A mount problem, not 400k deletions: everything below would look gone.
                        logger.warning(
                            "cannot read %s, index left as it is: %s", self._downloads, exc
                        )
                        return
                    if isinstance(exc, FileNotFoundError | NotADirectoryError):
                        continue  # deleted
                    # Unreadable is not deleted: keep what is known.
                    logger.warning("cannot read %s: %s", self._downloads / folder, exc)
                    subfolders = children.get(folder, [])
                seen.add(folder)
                pending.extend(subfolders)

            gone = [(path,) for path in known.keys() - seen]
            with db:
                db.executemany("DELETE FROM files WHERE folder = ?", gone)
                db.executemany("DELETE FROM folders WHERE path = ?", gone)

    def _list(self, folder: str) -> tuple[list[str], list[tuple[str, str, int, float]]]:
        """One folder's subfolders and files. The stat per file is the slow part."""
        subfolders: list[str] = []
        rows: list[tuple[str, str, int, float]] = []
        with os.scandir(self._downloads / folder) as entries:
            for entry in entries:
                if self._stop.is_set():
                    raise _Stopped
                if not _is_text(entry.name):
                    continue
                if entry.is_dir():
                    if not entry.is_symlink():  # following one could loop
                        subfolders.append(_join(folder, entry.name))
                    continue
                if entry.name.lower().endswith(HIDDEN_SUFFIXES):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue  # vanished since it was listed
                rows.append((folder, entry.name, st.st_size, st.st_mtime))
        return subfolders, rows

    @staticmethod
    def _save(
        db: sqlite3.Connection,
        folder: str,
        mtime_ns: int,
        subfolders: list[str],
        rows: list[tuple[str, str, int, float]],
    ) -> None:
        if time.time() - mtime_ns / 1e9 < RACY_SECONDS:
            mtime_ns = UNREAD
        with db:
            db.execute("DELETE FROM files WHERE folder = ?", (folder,))
            db.executemany("INSERT INTO files VALUES (?, ?, ?, ?)", rows)
            db.execute("INSERT OR REPLACE INTO folders VALUES (?, ?)", (folder, mtime_ns))
            # In the same transaction, because an unchanged folder is never listed again: a build
            # interrupted here would otherwise lose the subfolders it had not reached.
            db.executemany(
                "INSERT OR IGNORE INTO folders VALUES (?, ?)", [(sub, UNREAD) for sub in subfolders]
            )


def _join(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder else name


def _is_text(name: str) -> bool:
    """False for a name that is not valid UTF-8: neither SQLite nor JSON can carry it."""
    try:
        name.encode()
    except UnicodeEncodeError:
        return False
    return True
