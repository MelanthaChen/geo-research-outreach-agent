"""Optional in-process wake for the existing durable business queue.

The same PostgreSQL worker lock is used by the authenticated scheduler API.
Hosting sleep pauses these wakes; a scheduled request can wake the host.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

from sqlalchemy import or_, select
from starlette.concurrency import run_in_threadpool

from .db import jobs, now
from .worker import BUSINESS_STAGES, tick

log = logging.getLogger(__name__)


def _tick_if_due(db, *, ingest_forms):
    if not ingest_forms:
        with db.transaction() as c:
            due = c.scalar(select(jobs.c.id).where(
                jobs.c.stage.in_(BUSINESS_STAGES),
                jobs.c.status.not_in(('BLOCKED_CONSENT','FAILED','DRAFT_INCOMPLETE')),
                or_(jobs.c.next_attempt_at.is_(None),jobs.c.next_attempt_at<=now()),
                or_(jobs.c.lease_until.is_(None),jobs.c.lease_until<now())).limit(1))
        if not due:
            return False
    with db.worker_lock() as acquired:
        if not acquired:
            return False
        tick(db,max_jobs=1,business_queue=True,ingest_forms=ingest_forms)
        return True


async def _poll(db, stop):
    next_forms_at = 0.0
    try:
        await asyncio.wait_for(stop.wait(),timeout=20)
        return
    except asyncio.TimeoutError:
        pass
    while not stop.is_set():
        read_forms = time.monotonic()>=next_forms_at
        try:
            completed = await run_in_threadpool(_tick_if_due,db,ingest_forms=read_forms)
            if read_forms and completed:
                next_forms_at = time.monotonic()+300
        except Exception as exc:
            # The durable tick has its own sanitized run diagnostics. Don't
            # log database connections or external response bodies here.
            log.warning("Business queue poll failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(),timeout=60)
        except asyncio.TimeoutError:
            pass


def ensure_started(app,db):
    if os.getenv('OUTREACH_BUSINESS_WORKER_ENABLED','false').lower()!='true':
        return 'DISABLED'
    if not db.postgres:
        return 'UNAVAILABLE_DATABASE_LOCKING'
    app.state.business_worker_runner_stop=asyncio.Event()
    app.state.business_worker_runner_task=asyncio.create_task(_poll(db,app.state.business_worker_runner_stop))
    return 'RUNNING'
