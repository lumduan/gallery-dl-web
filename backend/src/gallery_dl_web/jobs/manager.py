"""JobManager — the asyncio orchestrator.

Responsibilities:
  * keep an in-memory registry of jobs (``JobState``);
  * spawn one isolated gallery-dl worker subprocess per job, throttled by a semaphore;
  * read the worker's JSON-lines stdout and fan each event out to SSE subscribers
    (and append to a bounded history deque for late joiners / reconnects);
  * always reach a terminal state, synthesizing a ``failed`` event if the worker dies silently;
  * periodically garbage-collect terminal jobs older than an hour.

State is in-memory and lost on restart — by design. Cross-run de-duplication is handled by
gallery-dl's SQLite ``archive``, not by this registry.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import sys
import time
from collections import deque
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from gallery_dl_web.config import Settings, merge_pacing, normalize_pacing
from gallery_dl_web.cookies.store import CookieStore
from gallery_dl_web.gallerydl.errors import (
    EMPTY_PROFILE_MESSAGE,
    LOGIN_WALL_MESSAGE,
    SESSION_LOGGED_OUT_MESSAGE,
    detect_empty_profile,
    detect_login_wall,
    detect_rate_limit,
    detect_session_logged_out,
    is_evidence,
)
from gallery_dl_web.jobs.models import JobState, JobStatus
from gallery_dl_web.jobs.worker_runner import spawn_worker
from gallery_dl_web.pacing.store import PacingStore
from gallery_dl_web.profiles.store import ProfileStore
from gallery_dl_web.profiles.urls import extract_username

logger = logging.getLogger(__name__)

_GC_INTERVAL_SECONDS = 300
_GC_MAX_AGE_SECONDS = 3600
_TERMINAL_EVENTS = frozenset({"completed", "failed", "cancelled"})
# POSIX-only. Resolved via getattr so importing the module never fails on a non-POSIX host; pause()
# reports "unsupported" there instead of raising.
_SIGSTOP: signal.Signals | None = getattr(signal, "SIGSTOP", None)
_SIGCONT: signal.Signals | None = getattr(signal, "SIGCONT", None)
# How much worker stderr to keep for the failure message (gallery-dl can be very chatty).
_STDERR_TAIL_LINES = 50
_STDERR_TAIL_CHARS = 2000
# Let the concurrent stderr drain catch up before quoting it in a failure message.
_STDERR_SETTLE_SECONDS = 0.25
# How long to keep reading a killed worker's stdout for its parting telemetry flush. Well under
# stall_kill_grace_seconds so it can never delay the SIGKILL escalation.
_FLUSH_DRAIN_SECONDS = 3.0


def _new_job_id() -> str:
    """Time-prefixed hex id — sortable, URL-safe, no extra dependency."""
    return f"{int(time.time()):x}{_token()}"


def _token() -> str:
    # secrets would do, but os.urandom is plenty here.
    return os.urandom(6).hex()


# gallery-dl logs Instagram's session-bound GraphQL tokens at debug level
# (`Found 'lsd=%s' & 'fb_dtsg=%s'`, instagram.py:1144), and that debug record reaches stderr like
# the rest. Since 1.32.19 they are fetched BEFORE the profile lookup, so on the commonest failure
# the line sits inside the tail the failure message shows. They are not cookies, but `fb_dtsg`
# authorises requests for the session it was issued to, so it gets the same treatment: masked
# before the tail or the log ever sees it. Two shapes: gallery-dl's own `lsd=…` / `fb_dtsg=…`, and
# the `"lsd":"…"` / `"dtsg":{"token":"…"` JSON it scrapes them from, should a fragment of the
# profile page ever land here.
_TOKEN_RE = re.compile(
    r"""(\b(?:lsd|fb_dtsg)=)[^'"\s&,]+"""
    r"""|("(?:lsd|dtsg|fb_dtsg)":(?:\{"token":)?")[^"]+""",
    re.I,
)


def _redact_tokens(line: str) -> str:
    return _TOKEN_RE.sub(lambda m: (m.group(1) or m.group(2)) + "<redacted>", line)


_STDERR_EVIDENCE_LINES = 5


class StderrTail(deque[str]):
    """The worker's last ``_STDERR_TAIL_LINES`` stderr lines plus every early EVIDENCE line.

    The rolling window is right for quoting a failure, and wrong for a clue that comes first.
    OBSERVED 2026-11-19: a logged-out Instagram session is announced on line 6 of 111 (the
    ``session_watch`` marker, on the run's first reply), and then each child extractor logs a
    ~45-line debug traceback for its own ``HTTP redirect to home page``. By the time the job failed
    the marker was 60 lines back, so ``_annotate_failure`` saw only the redirect wording and said
    "rate-limited, wait hours" to a session that waiting could never revive.

    ``evidence`` keeps a line ``errors.is_evidence`` recognises, out of reach of the rolling
    window. It is a separate, small buffer rather than a bigger window on purpose: the window is
    what the failure message quotes, and a bigger one would only quote more traceback.
    """

    def __init__(self, maxlen: int = _STDERR_TAIL_LINES) -> None:
        super().__init__(maxlen=maxlen)
        self.evidence: deque[str] = deque(maxlen=_STDERR_EVIDENCE_LINES)

    def append(self, line: str) -> None:
        super().append(line)
        if is_evidence(line):
            self.evidence.append(line)


def _tail_text(lines: deque[str]) -> str:
    """Render captured worker stderr for a failure message, newest-biased and length-bounded."""
    if not lines:
        return ""
    text = "\n".join(lines)
    if len(text) > _STDERR_TAIL_CHARS:
        text = "…" + text[-_STDERR_TAIL_CHARS:]
    return f"worker output:\n{text}"


def _annotate_failure(
    event: dict[str, Any], stderr_tail: deque[str], anonymous: bool = False
) -> None:
    """Enrich a terminal ``failed`` event from the worker's stderr, in place.

    A platform rate limit is promoted to its own ``reason`` with a plain-language message: it is
    not an application error, the operator's only useful action is to wait, and retrying makes it
    worse. A login wall is promoted next — it is what an anonymous job hits on private or
    session-walled content, and the operator's action is to add cookies. Everything else keeps its
    gallery-dl reason and gets the raw tail appended, which is where the real cause (permission
    denied, 404) shows up.

    Order matters: a rate limit is checked before the login walls because Facebook's block page is
    also served with login-ish wording, and "wait it out" is the correct advice there — "add
    cookies" is not. The unreadable-profile case is checked before the generic wall for the
    mirror-image reason: its text matches both, and only its message names the wrong-URL
    possibility.

    The one thing that outranks the rate limit is a session the platform DELETED. Instagram logs a
    session out with a 302 to its home page, which gallery-dl reports in the block's exact words
    (``HTTP redirect to home page``). OBSERVED 2026-11-19, when this ordering was the other way
    round: the operator was told to wait hours for a session that waiting could never bring back.
    The deleted cookie is direct evidence; the redirect wording is only inference.
    """
    # A plain deque (every caller but the drain's StderrTail) simply has no pinned evidence.
    evidence: Iterable[str] = getattr(stderr_tail, "evidence", ())
    if detect_session_logged_out([*evidence, *stderr_tail]):
        event["reason"] = "login-required"
        event["message"] = SESSION_LOGGED_OUT_MESSAGE
        return
    limit = detect_rate_limit(stderr_tail)
    if limit is not None:
        event["reason"] = "rate-limited"
        event["message"] = limit.message
        if limit.resume_url:
            event["resume_url"] = limit.resume_url
        return
    if detect_empty_profile(stderr_tail):
        # Same reason as the generic wall — no new vocabulary for the frontend or the contract —
        # but a message that also covers "the URL is wrong", which Facebook serves identically.
        event["reason"] = "login-required"
        event["message"] = EMPTY_PROFILE_MESSAGE
        return
    if detect_login_wall(stderr_tail, anonymous=anonymous):
        event["reason"] = "login-required"
        event["message"] = LOGIN_WALL_MESSAGE
        return
    tail = _tail_text(stderr_tail)
    if tail:
        existing = str(event.get("message") or "").strip()
        event["message"] = f"{existing}\n{tail}" if existing else tail


def _log_outcome(state: JobState, event: dict[str, Any]) -> None:
    """Log one line per finished job: how it ended and what it fetched.

    A finished job leaves memory ``_GC_MAX_AGE_SECONDS`` after it ends. Before this line, only an
    operator's cancel was logged, so once the record was gone nothing could say whether a job had
    completed or failed. ``_emit`` calls this for every terminal event, and there is exactly one
    per job, so each job gets exactly one line. A failure logs at WARNING so it can be grepped.

    The counts come from ``state``, which the manager owns across retries. Today every terminal
    event already carries those same counts, but not every one carries counts at all (a failure
    before spawning has none), and reading ``state`` keeps the line right if that ever changes.
    ``elapsed`` runs from the first slot, so it includes time spent paused. ``message`` is left
    out on purpose: on a failure it carries up to 50 lines of the worker's stderr, and the job's
    ``final_summary`` already keeps it.
    """
    status = str(event.get("type"))
    elapsed = (
        f"{time.time() - state.started_at:.0f}s" if state.started_at is not None else "not started"
    )
    logger.log(
        logging.WARNING if status == "failed" else logging.INFO,
        "job %s %s (%s%s): reason=%s exit_status=%s downloaded=%d skipped=%d elapsed=%s profile=%r",
        state.id,
        status,
        state.platform,
        ", anonymous" if state.anonymous else "",
        event.get("reason"),
        event.get("exit_status"),
        state.downloaded,
        state.skipped,
        elapsed,
        state.profile,
    )


class JobControlError(Exception):
    """A pause/resume/cancel request that does not apply to the job's current state."""


class JobManager:
    def __init__(
        self,
        settings: Settings,
        cookie_store: CookieStore,
        profile_store: ProfileStore | None = None,
        pacing_store: PacingStore | None = None,
    ) -> None:
        self._settings = settings
        self._cookies = cookie_store
        self._profiles = profile_store
        # Optional so a manager can be constructed bare (tests, direct use); without one the env
        # Settings are the only pacing source, which is the pre-override behaviour.
        self._pacing_store = pacing_store or PacingStore(
            settings.data_dir / "pacing.json", settings
        )
        self._jobs: dict[str, JobState] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # Live worker per job, so pause/resume/cancel can signal it from an HTTP handler. Without
        # this the process is reachable only from inside _spawn_and_stream and a cancelled task
        # would orphan it.
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._semaphore = asyncio.BoundedSemaphore(max(1, settings.max_concurrent_jobs))
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ creation

    async def create_job(
        self,
        url: str,
        platform: str,
        options: dict[str, Any] | None = None,
    ) -> str:
        job_id = _new_job_id()
        state = JobState(id=job_id, url=url, platform=platform, status=JobStatus.QUEUED)
        # Best-effort display name for the queue UI before any file lands. gallery-dl's actual
        # folder is its {username} display name, which usually differs — _record_file upgrades it.
        state.profile = extract_username(url, platform)
        # Record "queued" directly into history (no subscribers yet; SSE replays it on connect).
        state.events.append({"type": "queued", "job_id": job_id, "url": url, "ts": time.time()})
        async with self._lock:
            self._jobs[job_id] = state
        task = asyncio.create_task(self._run_job(state, options or {}))
        self._tasks[job_id] = task
        logger.info("created job %s for %s (%s)", job_id, platform, url)
        return job_id

    async def wait_for(self, job_id: str) -> None:
        """Await a job's background task. Test helper; missing task returns immediately."""
        task = self._tasks.get(job_id)
        if task is not None:
            await task

    # ------------------------------------------------------------------ queries

    def get(self, job_id: str) -> JobState | None:
        return self._jobs.get(job_id)

    def list_jobs(self, active_only: bool = False) -> list[JobState]:
        jobs = [s for s in self._jobs.values() if s.is_active or not active_only]
        return sorted(jobs, key=lambda s: s.created_at, reverse=True)

    def subscribe(self, state: JobState) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        state.subscribers.add(queue)
        return queue

    @staticmethod
    def unsubscribe(state: JobState, queue: asyncio.Queue[dict[str, Any]]) -> None:
        state.subscribers.discard(queue)

    # ------------------------------------------------------------------ operator control

    async def pause(self, job_id: str) -> JobState:
        """Suspend a job's worker and hand its concurrency slot back.

        SIGSTOP freezes gallery-dl exactly where it is, so resuming continues the same profile walk
        instead of re-enumerating it from the top (which for a 2000-file Instagram profile means
        ~30 minutes of paginated requests before a single new file). Releasing the slot is the
        point of the feature: it lets a queued profile start straight away.
        """
        state = self._require(job_id)
        if state.is_terminal:
            raise JobControlError(f"job is already {state.status.value}")
        if state.pause_requested:
            raise JobControlError("job is already paused")
        proc = self._procs.get(job_id)
        if proc is not None:
            if _SIGSTOP is None:
                raise JobControlError("pausing a running worker is not supported on this platform")
            try:
                proc.send_signal(_SIGSTOP)
            except ProcessLookupError:
                raise JobControlError("worker has already exited") from None

        state.pause_requested = True
        state.control_event.set()
        state.resume_event.clear()
        state.paused_at = time.time()
        state.status = JobStatus.PAUSED
        # The slot is handed back by the read loop when it parks (_await_resume), not here — see
        # that method. Releasing it here would break the pause/resume race: a resume arriving
        # before the loop noticed the pause would leave the job running without a slot.
        await self._emit(
            state,
            {
                "type": "paused",
                "job_id": job_id,
                "downloaded": state.downloaded,
                "skipped": state.skipped,
                "ts": time.time(),
            },
        )
        logger.info("job %s paused", job_id)
        return state

    async def resume(self, job_id: str) -> JobState:
        """Clear the pause and let the job's own task re-acquire a slot and SIGCONT the worker.

        Deliberately does not wait for a free slot — that would block the HTTP request for as long
        as another download takes. The job shows as ``queued`` (with ``started_at`` already set)
        until a slot frees, then emits ``resumed``.
        """
        state = self._require(job_id)
        if state.is_terminal:
            raise JobControlError(f"job is already {state.status.value}")
        if not state.pause_requested:
            raise JobControlError("job is not paused")
        state.pause_requested = False
        state.status = JobStatus.QUEUED
        state.control_event.set()
        state.resume_event.set()
        logger.info("job %s resume requested", job_id)
        return state

    async def cancel(self, job_id: str, message: str | None = None) -> JobState:
        """Stop a job for good, keeping whatever it already downloaded.

        Terminal state is ``cancelled``, not ``failed`` — the operator asked for this. The files
        fetched so far stay on disk and ``_run_job``'s finally reconciles that profile's
        metadata.json, so the gallery reflects the partial download immediately.
        """
        state = self._require(job_id)
        if state.is_terminal:
            raise JobControlError(f"job is already {state.status.value}")
        state.cancel_requested = True
        state.control_event.set()
        # Unblock a read loop parked on the pause, and make sure a paused process can actually
        # receive SIGTERM (a stopped process handles nothing until it is continued, and
        # proc.wait() would never return).
        state.resume_event.set()
        proc = self._procs.get(job_id)
        if proc is not None:
            await self._kill_worker(proc, state)
            reason, text = "cancelled", "download stopped by the operator"
        else:
            # Never spawned (queued, or paused before its first slot): nothing to kill, and the
            # task is parked on the semaphore where a flag cannot reach it.
            task = self._tasks.get(job_id)
            if task is not None:
                task.cancel()
            reason, text = "cancelled", "download stopped by the operator before it started"
        if message:
            text = message
        if not state.is_terminal:
            await self._emit(
                state,
                {
                    "type": "cancelled",
                    "job_id": job_id,
                    "exit_status": 0,
                    "reason": reason,
                    "message": text,
                    "downloaded": state.downloaded,
                    "skipped": state.skipped,
                    "ts": time.time(),
                },
            )
        return state

    def _require(self, job_id: str) -> JobState:
        state = self._jobs.get(job_id)
        if state is None:
            raise KeyError(job_id)
        return state

    # ------------------------------------------------------------------ concurrency slots

    async def _enter_slot(self, state: JobState) -> None:
        """Wait for a free concurrency slot, honouring a pause requested while queued.

        Replaces ``async with self._semaphore``: a context manager cannot hand the slot back early,
        which is exactly what pause needs to do.
        """
        while True:
            if state.pause_requested:
                state.status = JobStatus.PAUSED
                await state.resume_event.wait()
                state.resume_event.clear()
            if not state.is_terminal:
                state.status = JobStatus.QUEUED  # waiting for a slot, whether new or resuming
            await self._semaphore.acquire()
            state.holds_slot = True
            if not state.pause_requested:
                state.status = JobStatus.RUNNING
                return
            self._leave_slot(state)  # paused while we waited — give it straight back

    def _leave_slot(self, state: JobState) -> None:
        """Release the concurrency slot. Idempotent — BoundedSemaphore rejects an over-release."""
        if state.holds_slot:
            state.holds_slot = False
            self._semaphore.release()

    # ------------------------------------------------------------------ run loop

    async def _run_job(self, state: JobState, options: dict[str, Any]) -> None:
        try:
            await self._enter_slot(state)
            try:
                state.started_at = time.time()
                # The worker emits the authoritative "started" event (per the event contract);
                # we only flip the internal status here to avoid a duplicate on the wire.

                # Anonymous (logged-out) mode. Either the operator asked for it explicitly — so a
                # public profile does not burn a real session — or no cookies are stored for this
                # platform, in which case attempting it beats refusing: gallery-dl reaches public
                # content logged-out, and if it does hit a wall the failure says so (login-required)
                # instead of pre-judging. `pop` keeps the flag out of payload["options"], where
                # config_builder would ignore it anyway.
                cookies = self._cookies.get_for_platform(state.platform)
                anonymous = bool(options.pop("anonymous", False)) or not cookies
                if anonymous:
                    cookies = None
                state.anonymous = anonymous

                # Same seam as `anonymous`: a top-level worker-payload key, popped out of
                # `options` because config_builder only reads keys it knows about and would
                # silently drop this one.
                pacing = options.pop("pacing", None)

                problem = self._downloads_dir_problem(state.platform)
                if problem is not None:
                    await self._emit(
                        state,
                        {
                            "type": "failed",
                            "job_id": state.id,
                            "exit_status": 0,
                            "reason": "downloads-dir-unwritable",
                            "message": problem,
                            "ts": time.time(),
                        },
                    )
                    return

                await self._spawn_and_stream(state, options, cookies, anonymous, pacing)
            finally:
                self._leave_slot(state)
        except asyncio.CancelledError:
            logger.info("job %s task cancelled", state.id)
            if not state.is_terminal:
                await self._emit(
                    state,
                    {
                        "type": "cancelled",
                        "job_id": state.id,
                        "exit_status": 0,
                        "reason": "cancelled",
                        "message": "download stopped",
                        "downloaded": state.downloaded,
                        "skipped": state.skipped,
                        "ts": time.time(),
                    },
                )
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("runner error for job %s", state.id)
            if not state.is_terminal:
                await self._emit(
                    state,
                    {
                        "type": "failed",
                        "job_id": state.id,
                        "exit_status": 2,
                        "reason": "runner-error",
                        "message": str(exc),
                        "ts": time.time(),
                    },
                )
        finally:
            state.ended_at = time.time()
            self._tasks.pop(state.id, None)
            self._procs.pop(state.id, None)
            if self._profiles is not None and state.is_terminal:
                await self._reconcile_profile(state)

    def _downloads_dir_problem(self, platform: str | None = None) -> str | None:
        """Return a human-readable reason the downloads dir is unusable, or None if it's fine.

        Checked BEFORE spawning: gallery-dl would otherwise fail on every single file, flooding
        stderr and looking like a mysterious stall (that is exactly how this was first hit — a
        DOWNLOADS_DIR pointing at a host path that was never bind-mounted into the container).

        The per-platform subdirectory is checked too. A writable root with an unwritable child is
        the nastier variant: reads succeed, so already-archived files report ``skipped`` and the
        job looks healthy right up until every actual download fails. That happens whenever the
        tree was created by another user — e.g. copied in as root onto an NFS share with
        ``root_squash``, which lands it as ``nobody:nogroup`` mode 0755.
        """
        downloads = self._settings.downloads_dir
        try:
            downloads.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return (
                f"Downloads directory {downloads} cannot be created ({exc.strerror}). "
                "If this is a host path, check that it is bind-mounted into the container "
                "and writable by the app user."
            )
        if not os.access(downloads, os.W_OK):
            return (
                f"Downloads directory {downloads} is not writable by the app user. "
                "Check the bind mount and its permissions."
            )
        if platform:
            target = downloads / platform
            # Only meaningful if it already exists; gallery-dl creates it otherwise.
            if target.is_dir() and not os.access(target, os.W_OK):
                st = target.stat()
                return (
                    f"{target} exists but is not writable by the app user "
                    f"(uid {os.geteuid()}); it is owned by uid {st.st_uid} with mode "
                    f"{oct(st.st_mode)[-4:]}. Existing files can still be read, so downloads "
                    "would fail one-by-one while already-archived files report as skipped. "
                    "Fix the ownership/permissions of that directory."
                )
        return None

    async def _reconcile_profile(self, state: JobState) -> None:
        """After a job, rebuild the affected profile's metadata.json. Never fails the job.

        Uses ``media_paths`` (downloaded *or* skipped) rather than ``downloaded_paths``: a stopped
        job — or any re-run that found everything already archived — has skip events only, and
        would otherwise leave the gallery showing stale counts.
        """
        paths = state.media_paths()
        if not paths or self._profiles is None:
            return
        found = self._profile_of(paths[0])
        if found is None:
            return
        platform, name = found
        try:
            await self._profiles.reconcile(platform, name, archive_path=state.archive_path)
        except Exception:  # noqa: BLE001
            logger.exception("metadata reconcile failed for %s/%s", platform, name)

    def _profile_of(self, path: str | None) -> tuple[str, str] | None:
        """Map a downloaded file path to its ``(platform, profile-folder)``, or None."""
        if not path:
            return None
        try:
            rel = Path(path).resolve().relative_to(self._settings.downloads_dir.resolve())
            platform, name = rel.parts[0], rel.parts[1]
        except (ValueError, IndexError, OSError):
            return None
        if platform not in {"instagram", "facebook"} or not name:
            return None
        return platform, name

    def _profile_folder(self, path: str | None) -> str | None:
        found = self._profile_of(path)
        return found[1] if found else None

    async def _spawn_and_stream(
        self,
        state: JobState,
        options: dict[str, Any],
        cookies: dict[str, Any] | str | None,
        anonymous: bool,
        pacing: Any = None,
    ) -> None:
        """Spawn the worker, stream events with stall deadlines, retry on stall/crash.

        Retry budget depends on how far the job got: a job that has never produced a file timed out
        in *warm-up* (gallery-dl still enumerating), and repeating that just repeats the same slow
        walk from zero — the per-profile archive can only resume what was actually downloaded. So
        warm-up gets ``stall_warmup_max_retries``; once files are flowing, ``stall_max_retries``.
        """
        payload = self._build_payload(state, options, cookies, anonymous, pacing)
        python = self._settings.worker_python or sys.executable

        attempt = 0
        while True:
            if state.cancel_requested:
                return  # cancel() already emitted the terminal event
            logger.info(
                "spawning worker for job %s (%s, attempt %d)", state.id, state.platform, attempt + 1
            )
            proc = await spawn_worker(python, payload)
            # Publish the process so pause/resume/cancel can signal it from an HTTP handler.
            self._procs[state.id] = proc
            stderr_tail: deque[str] = StderrTail(_STDERR_TAIL_LINES)
            drain = asyncio.create_task(self._drain_stderr(state, proc, stderr_tail))
            try:
                outcome = await self._stream_with_stall(state, proc, attempt, stderr_tail)
            finally:
                self._procs.pop(state.id, None)

            # A cancel kills the worker, so the read loop usually sees a plain EOF — check the flag
            # as well, or the retry path would respawn the job we were just asked to stop.
            if outcome == "terminal" or outcome == "cancelled" or state.cancel_requested:
                await self._stop_drain(drain)
                await self._reap(proc)
                return  # on cancel, cancel() owns the terminal event

            stalled = outcome == "stalled"
            warmup = state.file_count == 0
            if stalled:
                await self._kill_worker(proc, state)
            else:  # eof: worker exited without a terminal event
                await self._reap(proc)
            await self._stop_drain(drain)

            max_retries = (
                max(0, self._settings.stall_warmup_max_retries)
                if warmup
                else max(0, self._settings.stall_max_retries)
            )
            if attempt < max_retries:
                if stalled:
                    since = time.time() - state.last_file_ts if state.last_file_ts else None
                    await self._emit(
                        state,
                        {
                            "type": "stalled",
                            "job_id": state.id,
                            "attempt": attempt + 1,
                            "threshold": self._stall_threshold(state, attempt),
                            "since_last_file": since,
                            "phase": "warmup" if warmup else "download",
                            "ts": time.time(),
                        },
                    )
                await self._emit(
                    state,
                    {
                        "type": "retrying",
                        "job_id": state.id,
                        "attempt": attempt + 2,
                        "reason": "stalled" if stalled else "worker-exited",
                        "ts": time.time(),
                    },
                )
                attempt += 1
                continue

            # Retries exhausted -> terminal failure. Surface the worker's stderr tail: it usually
            # carries gallery-dl's real error (auth wall, permission denied, rate limit).
            reason, message = self._failure_reason(stalled, warmup)
            event: dict[str, Any] = {
                "type": "failed",
                "job_id": state.id,
                "exit_status": 0,
                "reason": reason,
                "message": message,
                "downloaded": state.downloaded,
                "skipped": state.skipped,
                "ts": time.time(),
            }
            # A job that ran out of progress *because* the platform blocked it should say so
            # rather than blaming the stall detector.
            _annotate_failure(event, stderr_tail, state.anonymous)
            await self._emit(state, event)
            return

    @staticmethod
    def _failure_reason(stalled: bool, warmup: bool) -> tuple[str, str]:
        if not stalled:
            return "worker-crash", "worker exited without a terminal event"
        if warmup:
            return (
                "no-progress",
                "gallery-dl never produced a file before the warm-up deadline. The profile may be "
                "private or restricted, the session cookies may be stale (or absent, if this ran "
                "anonymously), or the platform may be throttling. See the details below.",
            )
        return "stalled", "download stalled (no progress within threshold); retries exhausted"

    async def _drain_stderr(
        self,
        state: JobState,
        proc: asyncio.subprocess.Process,
        tail: deque[str],
    ) -> None:
        """Continuously read the worker's stderr into ``tail``.

        This MUST run for the lifetime of the process: stderr is a pipe, and once ~64 KB of
        undrained output accumulates the worker BLOCKS on write. Its stdout then goes silent and
        the stall detector misreports a wedged process as a stalled download.

        A line longer than the stream's limit (64 KB) is DISCARDED, never decoded, and the drain
        carries on. gallery-dl 1.32.19 logs a failed lookup's entire profile page as one debug
        record (instagram.py:1018), and ``readline`` answers a line that long with ValueError --
        which this loop used to treat as the end of the stream, wedging the worker on exactly the
        failure it was about to report. Discarding rather than truncating also keeps the page,
        and the session tokens embedded in it, out of the failure message.
        """
        stream = proc.stderr
        if stream is None:
            return
        skipping = False  # inside an overlong line: drop everything up to its newline
        while True:
            try:
                raw = await stream.readuntil(b"\n")
            except asyncio.IncompleteReadError as exc:
                raw = b"" if skipping else exc.partial  # EOF; a last unterminated line, if any
                if not raw:
                    return
            except asyncio.LimitOverrunError as exc:
                # `readuntil` leaves the scanned bytes buffered; consume them without decoding.
                # If the newline was beyond the limit, the next read returns just it; if it has
                # not arrived yet, the next read returns the rest of the line. Either way that
                # next successful read is the line's end, and `skipping` drops it.
                await stream.readexactly(exc.consumed)
                if not skipping:
                    tail.append("[overlong worker stderr line dropped]")
                skipping = True
                continue
            except (asyncio.CancelledError, GeneratorExit):
                raise
            except Exception:  # noqa: BLE001 — draining must never break the job
                logger.debug("job %s: stderr drain ended early", state.id, exc_info=True)
                return
            if skipping:
                skipping = False
                continue
            line = _redact_tokens(raw.decode("utf-8", errors="replace").rstrip())
            if line:
                tail.append(line)
                logger.debug("job %s worker stderr: %s", state.id, line)

    @staticmethod
    async def _stop_drain(task: asyncio.Task[None]) -> None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _stream_with_stall(
        self,
        state: JobState,
        proc: asyncio.subprocess.Process,
        attempt: int,
        stderr_tail: deque[str] | None = None,
    ) -> str:
        """Read worker stdout under two deadlines. Returns 'terminal' | 'stalled' | 'eof' |
        'cancelled'.

        * **liveness** — no line at all (not even a heartbeat) within ``stall_liveness_seconds``
          means the process is wedged, not slow.
        * **progress** — no ``file`` event within ``_stall_threshold``. Heartbeats deliberately do
          NOT reset this clock; only real download progress does.

        Splitting the two is the whole point: gallery-dl is legitimately silent for minutes while
        it enumerates a profile, so a single "any output" deadline killed healthy jobs.

        Operator control (pause/cancel/resume) is checked at the TOP of the loop and the wait wakes
        on ``state.control_event``, so a click takes effect at once rather than at the next
        deadline (up to 60 s away — which a user clicking Resume would experience as a dead button).
        The pending ``readline()`` is held ACROSS iterations and never cancelled: cancelling a
        partially-consumed read would drop whatever the worker had already written.
        """
        stdout = proc.stdout
        assert stdout is not None
        started = time.time()
        liveness = max(1.0, self._settings.stall_liveness_seconds)
        last_line_ts = started
        heartbeat_seen = False
        read: asyncio.Task[bytes] | None = None
        control: asyncio.Task[bool] | None = None
        try:
            while True:
                # Clear BEFORE testing the flags: an action landing between the clear and the wait
                # leaves the event set, so the waiter created below returns immediately. Clearing
                # after the test would let that action be swallowed.
                state.control_event.clear()
                if state.cancel_requested:
                    return "cancelled"
                # `paused_at` (not just `pause_requested`) so a resume that beat the loop here
                # still gets its SIGCONT — see _await_resume.
                if state.pause_requested or state.paused_at is not None:
                    shift = await self._await_resume(state, proc)
                    if shift is None:
                        return "cancelled"
                    # Paused wall-time must not count against any deadline.
                    started += shift
                    last_line_ts += shift
                    continue
                now = time.time()
                progress_deadline = self._stall_threshold(state, attempt)
                since_progress = now - (state.last_activity_ts or started)
                if since_progress >= progress_deadline:
                    return "stalled"
                # Wake at whichever deadline comes first so neither can overshoot.
                until_liveness = liveness - (now - last_line_ts)
                until_progress = progress_deadline - since_progress
                wait = max(0.05, min(until_liveness, until_progress))

                if read is None:
                    read = asyncio.create_task(stdout.readline())
                if control is None or control.done():
                    control = asyncio.create_task(state.control_event.wait())
                waiters: set[asyncio.Task[Any]] = {read, control}
                done, _pending = await asyncio.wait(
                    waiters, timeout=wait, return_when=asyncio.FIRST_COMPLETED
                )
                if read not in done:
                    if control in done:
                        control = None
                        continue  # an operator acted — re-check the flags at the loop top
                    # Only treat silence as a wedge once we know this worker DOES send heartbeats —
                    # otherwise the progress deadline above is the sole authority.
                    if heartbeat_seen and time.time() - last_line_ts >= liveness:
                        logger.warning(
                            "job %s: no worker output for %.0fs despite heartbeats; assuming "
                            "wedged",
                            state.id,
                            liveness,
                        )
                        return "stalled"
                    continue
                raw = read.result()
                read = None
                if not raw:  # EOF
                    return "eof"
                last_line_ts = time.time()
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("job %s: worker emitted non-JSON line: %s", state.id, line[:200])
                    continue
                if not isinstance(event, dict) or "type" not in event:
                    continue
                etype = event.get("type")
                if etype == "progress":
                    continue  # the manager owns job-level progress (monotonic across retries)
                if etype == "heartbeat":
                    heartbeat_seen = True
                    # Liveness only — does NOT reset the progress clock.
                    await self._emit(state, event)
                    continue
                if etype == "prepare":
                    # Real work: gallery-dl resolved a file. Counts as progress even if no `file`
                    # event follows (filtered items, or a phase yielding nothing downloadable).
                    state.last_activity_ts = time.time()
                    await self._emit(state, event)
                    continue
                if etype == "file":
                    self._record_file(state, event)
                    await self._emit(state, event)
                    await self._emit(state, self._job_progress(state))
                    continue
                if etype in ("completed", "failed"):
                    event["downloaded"] = state.downloaded
                    event["skipped"] = state.skipped
                    if etype == "failed" and stderr_tail is not None:
                        # gallery-dl reports *what* failed via its exit-status bitmask but the
                        # *why* (auth wall, 404, rate limit) only ever reaches stderr. Yield
                        # briefly first: the drain runs concurrently and may still have buffered.
                        await asyncio.sleep(_STDERR_SETTLE_SECONDS)
                        _annotate_failure(event, stderr_tail, state.anonymous)
                    await self._emit(state, event)
                    return "terminal"
                await self._emit(state, event)
        finally:
            for task in (read, control):
                if task is not None:
                    task.cancel()
                    # AWAIT the cancellation, do not just request it. `task.cancel()` only
                    # schedules a CancelledError; until the task actually runs again the
                    # StreamReader still has `_waiter` set and refuses the next reader with
                    # "readuntil() called while another coroutine is already waiting for incoming
                    # data". That is what silently defeated `_drain_parting_telemetry`: the
                    # worker's parting flush was written to a pipe the manager could no longer
                    # read from.
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task

    async def _await_resume(
        self, state: JobState, proc: asyncio.subprocess.Process
    ) -> float | None:
        """Park the read loop for the duration of a pause, then continue the worker.

        Returns how long the job was paused, or None if it was cancelled meanwhile.

        This method — not ``pause`` — owns the concurrency slot handoff. Releasing in ``pause``
        looks equivalent but is not: a resume arriving before the loop had noticed the pause would
        find the slot already gone and never re-acquire it, so the job would run outside the
        concurrency limit. Entered whenever a pause is *in effect* (``paused_at`` set), even if the
        resume already cleared ``pause_requested`` — otherwise that same race would leave the
        worker SIGSTOPed with nobody left to continue it.
        """
        paused_at = state.paused_at or time.time()
        if state.pause_requested:
            # The loop has genuinely parked: hand the slot to whoever is waiting for one.
            self._leave_slot(state)
            await state.resume_event.wait()
            state.resume_event.clear()
            if state.cancel_requested:
                return None
        if not state.holds_slot:
            await self._enter_slot(state)
        if state.cancel_requested:
            return None
        if _SIGCONT is not None:
            with contextlib.suppress(ProcessLookupError):
                proc.send_signal(_SIGCONT)

        shift = max(0.0, time.time() - paused_at)
        state.paused_at = None
        state.status = JobStatus.RUNNING
        # Shift first_file_ts AND last_file_ts by the same amount so _stall_threshold's
        # avg = (last - first)/(n-1) is unchanged; shifting only `last` would inflate it silently.
        for attr in ("first_file_ts", "last_file_ts", "last_activity_ts"):
            value = getattr(state, attr)
            if value is not None:
                setattr(state, attr, value + shift)
        await self._emit(
            state,
            {
                "type": "resumed",
                "job_id": state.id,
                "paused_for": shift,
                "downloaded": state.downloaded,
                "skipped": state.skipped,
                "ts": time.time(),
            },
        )
        logger.info("job %s resumed after %.0fs", state.id, shift)
        return shift

    def _record_file(self, state: JobState, event: dict[str, Any]) -> None:
        ts = float(event.get("ts") or time.time())
        if state.first_file_ts is None:
            state.first_file_ts = ts
        state.last_file_ts = ts
        state.last_activity_ts = ts
        state.file_count += 1
        if state.profile is None or state.file_count == 1:
            # gallery-dl's folder is the profile's DISPLAY name, which usually differs from the
            # URL-derived key we guessed at creation. Prefer the real one for the queue UI.
            folder = self._profile_folder(event.get("path"))
            if folder:
                state.profile = folder
        if event.get("event") == "skipped":
            state.skipped += 1
        else:
            state.downloaded += 1

    def _job_progress(self, state: JobState) -> dict[str, Any]:
        return {
            "type": "progress",
            "job_id": state.id,
            "downloaded": state.downloaded,
            "skipped": state.skipped,
            "failed": 0,
            "ts": time.time(),
        }

    def _stall_threshold(self, state: JobState, attempt: int) -> float:
        """Deadline for the next ``file`` event.

        Until gallery-dl shows ANY activity (a ``prepare`` or a ``file``) this is the WARM-UP
        budget: it is walking the profile and emits nothing, which for Instagram alone means 6-12s
        of sleep per paginated request. Using the steady-state floor here killed healthy jobs
        before they ever downloaded anything.

        Once activity starts, the adaptive rule applies:
        ``clamp(floor*backoff**attempt, multiplier*avg_inter_file, cap)``.
        """
        s = self._settings
        if state.last_activity_ts is None:
            return min(s.stall_warmup_seconds * (s.stall_backoff**attempt), s.stall_cap_seconds)
        floor = s.stall_floor_seconds * (s.stall_backoff**attempt)
        avg = 0.0
        if (
            state.file_count > 1
            and state.first_file_ts is not None
            and state.last_file_ts is not None
        ):
            avg = (state.last_file_ts - state.first_file_ts) / (state.file_count - 1)
        threshold = max(floor, s.stall_multiplier * avg) if avg > 0 else floor
        return min(threshold, s.stall_cap_seconds)

    async def _drain_parting_telemetry(
        self, state: JobState, proc: asyncio.subprocess.Process
    ) -> None:
        """Forward the ``pacing-telemetry`` the worker flushes on its way out of a SIGTERM.

        **Nothing else is reading by this point, and that is the whole reason this exists.**
        ``cancel`` sets ``cancel_requested`` *before* it signals, and the stall path returns
        ``"stalled"`` before ``_run_job`` kills — so in both cases ``_stream_with_stall`` has
        already returned and its ``finally`` has cancelled the pending ``readline``. Without this
        the worker writes its evidence into a pipe with no reader, which is precisely the case the
        flush was added for: a run killed by the stall detector is exactly when the record of what
        the platform was sending is most worth having.

        Only ``pacing-telemetry`` is forwarded. A terminal event from here would race the one the
        caller emits immediately afterwards and break the contract's exactly-one-terminal rule.
        """
        stdout = proc.stdout
        if stdout is None:
            return
        # Never outlast the SIGKILL escalation this drain sits in front of, and honour a shortened
        # grace: a cancel must stay responsive, and a queued job is waiting on this slot.
        budget = min(_FLUSH_DRAIN_SECONDS, max(0.0, self._settings.stall_kill_grace_seconds))
        deadline = time.monotonic() + budget
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                raw = await asyncio.wait_for(stdout.readline(), timeout=remaining)
            except TimeoutError:
                logger.info("job %s: no parting telemetry within the drain budget", state.id)
                return
            except Exception:  # noqa: BLE001 — a torn-down pipe must not fail a cancel
                # LOGGED, not swallowed. A silent give-up here is indistinguishable from "the
                # worker had nothing to say", and that ambiguity is what made this bug expensive:
                # the read loop's `finally` cancels a pending readline, which can leave the
                # StreamReader unusable for a second reader.
                logger.warning("job %s: parting-telemetry drain failed", state.id, exc_info=True)
                return
            if not raw:
                return  # EOF: the worker is gone
            try:
                event = json.loads(raw.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, ValueError):
                continue  # gallery-dl noise, not ours
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            # Anything still in the pipe was written before the worker died and is real. Forwarding
            # only the telemetry would DISCARD it — and a dropped `file` event is not cosmetic:
            # `media_paths()` reads them back out of the history to build the zip and reconcile the
            # profile, so the file would vanish from the gallery while sitting on disk.
            if etype in _TERMINAL_EVENTS:
                continue  # the caller owns the terminal event; a second would break rule 1
            if etype == "file":
                self._record_file(state, event)
                await self._emit(state, event)
                await self._emit(state, self._job_progress(state))
                continue
            await self._emit(state, event)
            if etype == "pacing-telemetry":
                return  # what we came for; the worker has nothing left to say

    async def _kill_worker(
        self, proc: asyncio.subprocess.Process, state: JobState | None = None
    ) -> None:
        """SIGTERM, escalate to SIGKILL after the grace period.

        Pass ``state`` to capture the worker's parting telemetry flush — see
        ``_drain_parting_telemetry`` for why the ordinary read loop cannot.
        """
        # A SIGSTOPed process handles nothing until it is continued — SIGTERM would sit pending and
        # proc.wait() would never return. Always continue it first when stopping a paused job.
        if _SIGCONT is not None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.send_signal(_SIGCONT)
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        if state is not None:
            await self._drain_parting_telemetry(state, proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=self._settings.stall_kill_grace_seconds)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):  # noqa: BLE001
                await proc.wait()

    async def _reap(self, proc: asyncio.subprocess.Process) -> None:
        with contextlib.suppress(Exception):  # noqa: BLE001
            await proc.wait()

    def _resolve_pacing(self, platform: str, job_override: Any) -> dict[str, Any] | None:
        """The pacing block for one job: per-job option > runtime store > env Settings.

        Each layer returns None when it has nothing valid to say, so a malformed override falls
        through instead of breaking the job.

        The ceiling is then clamped against the stall detector, and that coupling is real: the
        progress deadline is ``min(max(stall_floor, 4 * avg_inter_file), stall_cap)``, so a job
        legitimately backed off to more than about a quarter of ``stall_cap`` would be killed as
        stalled while it is behaving exactly as designed.
        """
        default = self._settings.pacing_for(platform)
        resolved = normalize_pacing(job_override) or self._pacing_store.get(platform) or default
        # `per_file` is independent of mode/min/max, so it back-fills per field rather than losing
        # to whichever layer won the block — otherwise a per-job override, or a `pacing.json`
        # written before the field existed, silently turns the per-image delay off.
        resolved = merge_pacing(resolved, default)
        if resolved is None:
            return None
        ceiling = self._settings.stall_cap_seconds / 4.0
        if resolved["max"] > ceiling:
            resolved = {**resolved, "max": max(resolved["min"], ceiling)}
        # Same deadline, same argument: a per-file delay past a quarter of the cap would make the
        # progress deadline a coin flip on a slow file.
        if (per_file := resolved.get("per_file")) and per_file > ceiling:
            resolved = {**resolved, "per_file": ceiling}
        return resolved

    def _build_payload(
        self,
        state: JobState,
        options: dict[str, Any],
        cookies: dict[str, Any] | str | None,
        anonymous: bool,
        pacing: Any = None,
    ) -> dict[str, Any]:
        merged = dict(options)
        archive_dir = self._settings.data_dir / "archive"
        # Per-profile archive (so a profile can be deleted + re-downloaded cleanly). Falls back to
        # the shared per-platform archive when the URL exposes no username.
        username = extract_username(state.url, state.platform)
        if username:
            archive_subdir = archive_dir / state.platform
            with contextlib.suppress(OSError):
                archive_subdir.mkdir(parents=True, exist_ok=True)
            merged.setdefault("archive", str(archive_subdir / f"{username}.sqlite"))
            # NOT on Instagram. Observed 2026-10-07 on gallery-dl 1.32.15: the avatar's only
            # logged-in source, /api/v1/users/<id>/info/, answers 429 on the FIRST request, for
            # every profile, and upstream has no fix (mikf/gallery-dl#9777). The avatar runs after
            # posts and reels, so a fully downloaded profile then sat ~4 min in sleep-429 retries
            # and ended `failed: rate-limited`. The profile card falls back to the first image
            # (`profiles/store.py:_pick_avatar`). An explicit per-job `include_avatar` still wins.
            if state.platform != "instagram":
                merged.setdefault("include_avatar", True)
        else:
            with contextlib.suppress(OSError):
                archive_dir.mkdir(parents=True, exist_ok=True)
            merged.setdefault("archive", str(archive_dir / f"{state.platform}.sqlite"))
        state.archive_path = merged.get("archive")
        return {
            "job_id": state.id,
            "url": state.url,
            "platform": state.platform,
            "output_dir": str(self._settings.downloads_dir),
            "anonymous": anonymous,
            "pacing": self._resolve_pacing(state.platform, pacing),
            "cookies": cookies,
            "options": merged,
            "http_timeout_seconds": self._settings.http_timeout_seconds,
            "heartbeat_seconds": self._settings.heartbeat_seconds,
            "preview": False,
        }

    async def _emit(self, state: JobState, event: dict[str, Any]) -> None:
        etype = event.get("type")
        state.events.append(event)
        if etype == "completed":
            state.status = JobStatus.COMPLETED
            state.final_summary = event
        elif etype == "failed":
            state.status = JobStatus.FAILED
            state.final_summary = event
        elif etype == "cancelled":
            state.status = JobStatus.CANCELLED
            state.final_summary = event
        if etype in _TERMINAL_EVENTS:
            _log_outcome(state, event)

        for sub in list(state.subscribers):
            try:
                sub.put_nowait(event)
            except asyncio.QueueFull:
                # Slow consumer — drop it so SSE reconnects and replays history.
                state.subscribers.discard(sub)

    # ------------------------------------------------------------------ gc

    async def gc(self) -> int:
        """Reap over-long pauses, then drop old terminal jobs. Returns the number removed."""
        await self._reap_stale_pauses()
        now = time.time()
        cutoff = now - _GC_MAX_AGE_SECONDS
        async with self._lock:
            stale = [
                jid
                for jid, s in self._jobs.items()
                if s.is_terminal and (s.ended_at or s.created_at) < cutoff
            ]
            for jid in stale:
                self._jobs.pop(jid, None)
        return len(stale)

    async def _reap_stale_pauses(self) -> None:
        """Cancel jobs left paused past ``pause_max_seconds``.

        A paused job is not terminal, so GC never touches it — but it keeps a SIGSTOPed gallery-dl
        process, its memory, and an open archive SQLite handle alive indefinitely.
        """
        limit = self._settings.pause_max_seconds
        if limit <= 0:  # explicitly disabled
            return
        cutoff = time.time() - limit
        stale = [
            s.id
            for s in list(self._jobs.values())
            if s.pause_requested and s.paused_at is not None and s.paused_at < cutoff
        ]
        for job_id in stale:
            with contextlib.suppress(KeyError, JobControlError):
                await self.cancel(
                    job_id,
                    message=(
                        f"Stopped automatically after being paused for over "
                        f"{limit / 3600:.1f}h. Files already downloaded were kept; re-run the "
                        "profile to continue (archived files are skipped)."
                    ),
                )
            logger.info("job %s auto-cancelled after a long pause", job_id)
