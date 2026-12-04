"""Web-service hosted poller for durable invitation draft generation."""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from contextlib import contextmanager

from starlette.concurrency import run_in_threadpool

log = logging.getLogger(__name__)
_local_locks_guard=threading.Lock()
_local_locks={}


@contextmanager
def _sqlite_test_lock(db):
    key=str(db.engine.url)
    with _local_locks_guard:
        lock=_local_locks.setdefault(key,threading.Lock())
    acquired=lock.acquire(blocking=False)
    try:yield acquired
    finally:
        if acquired:lock.release()


def enabled() -> bool:
    return os.environ.get('OUTREACH_INVITATION_GENERATION_ENABLED', 'false').strip().casefold() in {
        '1', 'true', 'yes', 'on'
    }


def interval_seconds() -> int:
    try:
        interval = int(os.environ.get('OUTREACH_INVITATION_GENERATION_POLL_SECONDS', '15'))
    except (TypeError, ValueError) as exc:
        raise ValueError('Invitation generation polling interval must be an integer') from exc
    if not 5 <= interval <= 60:
        raise ValueError('Invitation generation polling interval must be between 5 and 60 seconds')
    return interval


def available(db) -> bool:
    if not db.postgres or not enabled():
        return False
    try:
        interval_seconds()
    except ValueError:
        return False
    return True


def ensure_started(app,db) -> str:
    """Start or restore the lifespan poller if it was not running."""
    if not enabled():return 'DISABLED'
    if not db.postgres:return 'UNAVAILABLE_DATABASE_LOCKING'
    task=getattr(app.state,'invitation_generation_runner_task',None)
    if task is not None and not task.done():return 'RUNNING'
    try:delay=interval_seconds()
    except ValueError:return 'INVALID_CONFIGURATION'
    stop=asyncio.Event()
    app.state.invitation_generation_runner_stop=stop
    app.state.invitation_generation_runner_task=asyncio.create_task(poll_loop(db,stop,interval=delay))
    return 'RUNNING'


def run_once(db, *, allow_sqlite=False):
    """Claim and process durable work using the same PostgreSQL lock as API ticks."""
    if not enabled() or (not db.postgres and not allow_sqlite):
        return None
    from . import invitation_generation

    if not invitation_generation.has_due_work(db):
        return None
    lock = db.worker_lock() if db.postgres else (_sqlite_test_lock(db) if allow_sqlite else None)
    if lock is None:return None
    with lock as acquired:
        if not acquired or not invitation_generation.has_due_work(db):
            return None
        result=invitation_generation.tick(db)
        if result is not None:
            log.info('Invitation generation poll tick finished: worker_run_id=%s status=%s processed_chunks=%d error_present=%s',
                result.get('worker_run_id'),result.get('status'),result.get('processed_chunks',0),
                bool(result.get('error')))
        return result


async def poll_loop(db, stop: asyncio.Event, *, interval: int | None = None, allow_sqlite=False):
    """Drain due work in bounded ticks; persisted checkpoints survive restarts."""
    delay = interval if interval is not None else interval_seconds()
    while not stop.is_set():
        try:
            from . import invitation_generation

            result=await run_in_threadpool(run_once,db,allow_sqlite=allow_sqlite)
            # One durable tick is intentionally bounded to four chunks. If it
            # leaves work due (for example, after 100 items at 4x25), continue
            # with another tick immediately instead of relying on a later
            # timer wake-up to rediscover the same batch. Yield between ticks
            # so health checks and other ASGI work remain responsive.
            while (result and result.get('status')=='COMPLETED' and not stop.is_set()
                    and await run_in_threadpool(invitation_generation.has_due_work,db)):
                await asyncio.sleep(0)
                result=await run_in_threadpool(run_once,db,allow_sqlite=allow_sqlite)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Do not log SQL parameters, recipient data, or credentials.
            log.exception('Invitation generation poll failed; persisted batch remains recoverable')
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
