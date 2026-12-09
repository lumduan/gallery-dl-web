"""One log line per finished job (``manager._log_outcome``).

A finished job leaves memory an hour after it ends, which makes this line the only lasting record
of how it ended. Observed 2026-12-08: the log held a 12-05 job's start and nothing more, so it could
only be dated from its profile's reconcile timestamp, and its outcome could not be told at all.
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from gallery_dl_web.config import Settings
from gallery_dl_web.cookies.store import CookieStore
from gallery_dl_web.jobs import manager as mgr_mod
from gallery_dl_web.jobs.manager import JobManager
from gallery_dl_web.jobs.models import JobStatus
from tests.conftest import FakeProc

_LOGGER = "gallery_dl_web.jobs.manager"


def _ev(d: dict) -> str:
    return json.dumps(d)


def _outcome_lines(caplog: pytest.LogCaptureFixture, job_id: str) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == _LOGGER
        and r.getMessage().startswith(f"job {job_id} ")
        and ": reason=" in r.getMessage()
    ]


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached in time")


@pytest.fixture
def paced_settings(tmp_settings: Settings) -> Settings:
    """Deadlines long enough that nothing trips while a test holds a job open."""
    tmp_settings.stall_warmup_seconds = 30.0
    tmp_settings.stall_floor_seconds = 30.0
    tmp_settings.stall_liveness_seconds = 30.0
    tmp_settings.stall_kill_grace_seconds = 0.05
    return tmp_settings


async def test_a_completed_job_logs_one_info_line_with_the_managers_counts(
    job_manager, fake_spawn, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    # The worker's own count (9) is wrong on purpose. The manager replaces it with its own
    # counters before the event reaches _emit, so this asserts that the line shows what the queue
    # and final_summary show. Reading the event's counts instead of state's would also pass:
    # after that replacement the two are equal on every path (sabotage-checked 2026-12-09).
    lines = [
        _ev({"type": "started", "url": "u"}),
        _ev({"type": "file", "event": "downloaded", "path": "/o/a.jpg", "filename": "a.jpg"}),
        _ev({"type": "file", "event": "downloaded", "path": "/o/b.jpg", "filename": "b.jpg"}),
        _ev({"type": "file", "event": "skipped", "path": "/o/c.jpg", "filename": "c.jpg"}),
        _ev({"type": "completed", "exit_status": 0, "reason": "ok", "downloaded": 9}),
    ]
    monkeypatch.setattr(mgr_mod, "spawn_worker", fake_spawn(lines))

    jid = await job_manager.create_job("https://www.instagram.com/someone/", "instagram")
    await job_manager.wait_for(jid)

    (record,) = _outcome_lines(caplog, jid)
    text = record.getMessage()
    assert record.levelno == logging.INFO
    assert text.startswith(f"job {jid} completed (instagram")
    assert "reason=ok" in text
    assert "exit_status=0" in text
    assert "downloaded=2 skipped=1" in text
    summary = job_manager.get(jid).final_summary
    assert (summary["downloaded"], summary["skipped"]) == (2, 1)
    assert "elapsed=" in text and "elapsed=not started" not in text


async def test_a_failed_job_logs_a_warning_without_its_stderr_tail(
    job_manager, fake_spawn, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    marker = "gallery-dl stderr line that belongs in final_summary only"
    monkeypatch.setattr(
        mgr_mod,
        "spawn_worker",
        fake_spawn([_ev({"type": "started", "url": "u"})], stderr_lines=[marker]),
    )

    jid = await job_manager.create_job("https://www.instagram.com/someone/", "instagram")
    await job_manager.wait_for(jid)
    state = job_manager.get(jid)

    # Proves the exclusion below means something: the tail really did reach the message.
    assert state.status is JobStatus.FAILED
    assert marker in state.final_summary["message"]

    (record,) = _outcome_lines(caplog, jid)
    text = record.getMessage()
    assert record.levelno == logging.WARNING
    assert text.startswith(f"job {jid} failed (instagram")
    assert f"reason={state.final_summary['reason']}" in text
    assert marker not in text


async def test_a_cancelled_job_logs_exactly_one_line(
    job_manager, monkeypatch, paced_settings, caplog
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    procs: list[FakeProc] = []
    slow = [
        _ev({"type": "started", "url": "u"}),
        _ev({"type": "heartbeat", "beat": 1, "elapsed": 1}),
        _ev({"type": "heartbeat", "beat": 2, "elapsed": 2}),
        _ev({"type": "completed", "exit_status": 0}),
    ]

    async def _spawn(python: str, payload: dict) -> FakeProc:  # noqa: ARG001
        proc = FakeProc(slow, delay=0.3)
        procs.append(proc)
        return proc

    monkeypatch.setattr(mgr_mod, "spawn_worker", _spawn)

    jid = await job_manager.create_job("https://www.instagram.com/someone/", "instagram")
    await _wait_until(lambda: procs)
    await job_manager.cancel(jid)
    await job_manager.wait_for(jid)

    (record,) = _outcome_lines(caplog, jid)
    assert record.levelno == logging.INFO
    assert record.getMessage().startswith(f"job {jid} cancelled (instagram")
    assert "reason=cancelled" in record.getMessage()


async def test_a_job_cancelled_while_queued_says_it_never_started(
    tmp_settings: Settings, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    tmp_settings.max_concurrent_jobs = 1
    tmp_settings.stall_warmup_seconds = 30.0
    tmp_settings.stall_liveness_seconds = 30.0
    tmp_settings.stall_kill_grace_seconds = 0.05
    store = CookieStore(tmp_settings.cookies_path)
    store.update(ig_sessionid="SID")
    manager = JobManager(tmp_settings, store)
    procs: list[FakeProc] = []

    async def _spawn(python: str, payload: dict) -> FakeProc:  # noqa: ARG001
        proc = FakeProc([_ev({"type": "started", "url": "u"})] * 20, delay=0.3)
        procs.append(proc)
        return proc

    monkeypatch.setattr(mgr_mod, "spawn_worker", _spawn)

    a = await manager.create_job("https://www.instagram.com/a/", "instagram")
    b = await manager.create_job("https://www.instagram.com/b/", "instagram")
    await _wait_until(lambda: len(procs) == 1)
    await manager.cancel(b)
    await manager.cancel(a)

    (record,) = _outcome_lines(caplog, b)
    assert "reason=cancelled" in record.getMessage()
    assert "elapsed=not started" in record.getMessage()


async def test_no_log_record_carries_a_stored_cookie(
    job_manager, cookie_store, fake_spawn, monkeypatch, caplog
) -> None:
    """The repo is public and the logs are shared in reports: a cookie never reaches a log."""
    caplog.set_level(logging.DEBUG)
    secret = "SESSION-VALUE-THAT-MUST-NEVER-BE-LOGGED"
    cookie_store.update(ig_sessionid=secret)
    lines = [
        _ev({"type": "started", "url": "u"}),
        _ev({"type": "completed", "exit_status": 0, "reason": "ok"}),
    ]
    monkeypatch.setattr(mgr_mod, "spawn_worker", fake_spawn(lines))

    jid = await job_manager.create_job("https://www.instagram.com/someone/", "instagram")
    await job_manager.wait_for(jid)

    assert _outcome_lines(caplog, jid), "the outcome line was not written; this checks nothing"
    assert not [r for r in caplog.records if secret in r.getMessage()]
