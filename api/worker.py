"""The worker: takes runs from the Redis queue and does them (step 17.3).

    docker compose up -d                        # Postgres + Redis
    arq api.worker.WorkerSettings               # start a worker (start more for more at once)

The API only writes the run in Postgres and puts its id in the queue, then answers at once.
This program does the slow part in the background:  queued -> running -> done / failed.
For now the work is fake (a short wait); 17.4 runs the real pipeline.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from arq.connections import RedisSettings

from . import db

log = logging.getLogger("ableo.worker")
LOCAL_REDIS = "redis://127.0.0.1:6379"


def redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(os.environ.get("REDIS_URL", LOCAL_REDIS))


async def fake_work(run: dict) -> dict:
    """Stands in for the pipeline until 17.4."""
    await asyncio.sleep(float(os.environ.get("ABLEO_FAKE_JOB_SECONDS", "3")))
    return {"cost_usd": 0.0, "pr_url": None}


async def run_job(ctx: dict[str, Any], run_id: str) -> str:
    """One run. Returns its final status (arq keeps it as the job's result for a while)."""
    pool = ctx["pool"]
    # The database calls are normal (blocking) functions: run them in a thread so the
    # worker's event loop stays free for its other jobs.
    run = await asyncio.to_thread(db.start_run, pool, run_id)
    if run is None:
        log.info("run %s is not queued any more: skipped", run_id)
        return "skipped"
    log.info("run %s started: %s", run_id, run["repo"])
    work = ctx.get("work", fake_work)
    try:
        result = await work(run)
    except asyncio.CancelledError:  # job_timeout reached, or the worker is stopping
        await asyncio.to_thread(db.finish_run, pool, run_id, "failed", error="stopped: took too long or worker shut down")
        raise
    except Exception as exc:  # a failed run is a normal outcome: record it, don't crash the worker
        log.exception("run %s failed", run_id)
        await asyncio.to_thread(db.finish_run, pool, run_id, "failed", error=f"{type(exc).__name__}: {exc}")
        return "failed"
    await asyncio.to_thread(db.finish_run, pool, run_id, "done",
                            cost_usd=result.get("cost_usd"), pr_url=result.get("pr_url"))
    log.info("run %s done", run_id)
    return "done"


async def startup(ctx: dict[str, Any]) -> None:
    ctx["pool"] = db.open_pool()
    db.create_schema(ctx["pool"])


async def shutdown(ctx: dict[str, Any]) -> None:
    ctx["pool"].close()


class WorkerSettings:
    """What `arq api.worker.WorkerSettings` reads."""
    functions = [run_job]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = redis_settings()
    max_jobs = 2  # runs at the same time in one worker (each builds a whole site)
    job_timeout = 30 * 60  # a run that takes longer than 30 minutes is stopped
    max_tries = 1  # never repeat a run by itself: it could open a second PR
