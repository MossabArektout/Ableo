"""The worker: takes runs from the Redis queue and does them (step 17.3).

    docker compose up -d                        # Postgres + Redis
    arq api.worker.WorkerSettings               # start a worker (start more for more at once)

The API only writes the run in Postgres and puts its id in the queue, then answers at once.
This program does the slow part in the background:  queued -> running -> done / failed.

17.4: each run is the real pipeline (python -m pipeline), in its OWN process, with its own folder:
    data/runs/<run id>/pipeline.log     everything the pipeline printed
    data/runs/<run id>/results/         scan.json, located.json, fixes/, verified.json ...
    data/runs/<run id>/summary.json     the outcome (ok, PR link, cost, error)
17.6: the pipeline is a LangGraph graph with checkpoints in Postgres (thread = run id). A failed
run keeps its clone and packages; POST /runs/{id}/resume puts it back in the queue and it goes on
after its last finished step. The clone and packages volume are deleted once a run is done.

Settings (environment): ABLEO_DATA_DIR (default data/), ABLEO_RUN_MAX_COST (USD, default 5),
ABLEO_FAKE_JOB=1 (a 3-second fake run instead of the pipeline, to try the queue without Docker).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from arq.connections import RedisSettings

from . import db

log = logging.getLogger("ableo.worker")
LOCAL_REDIS = "redis://127.0.0.1:6379"
ROOT = Path(__file__).resolve().parent.parent


def redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(os.environ.get("REDIS_URL", LOCAL_REDIS))


async def fake_work(run: dict) -> dict:
    """A 3-second pretend run (ABLEO_FAKE_JOB=1): to try the queue without Docker or Claude."""
    await asyncio.sleep(float(os.environ.get("ABLEO_FAKE_JOB_SECONDS", "3")))
    return {"cost_usd": 0.0, "pr_url": None}


# ---------------------------------------------------------------- the real run (17.4)


class RunFailed(Exception):
    """The pipeline stopped. Carries what it still cost."""

    def __init__(self, message: str, cost_usd: float | None = None) -> None:
        super().__init__(message)
        self.cost_usd = cost_usd


@dataclass
class RunDirs:
    base: Path

    @property
    def results(self) -> Path: return self.base / "results"

    @property
    def work(self) -> Path: return self.base / "work"  # the clone: deleted at the end

    @property
    def log(self) -> Path: return self.base / "pipeline.log"

    @property
    def summary(self) -> Path: return self.base / "summary.json"


def run_dirs(run_id: str) -> RunDirs:
    return RunDirs(Path(os.environ.get("ABLEO_DATA_DIR", ROOT / "data")) / "runs" / run_id)


def pipeline_command(run: dict, dirs: RunDirs, extra: list[str] | tuple = ()) -> list[str]:
    """The pipeline for this run. Checkpoints (LangGraph, in Postgres) use the run id as thread:
    a resumed run goes on after its last finished step, with what is left of its budget."""
    return [sys.executable, "-m", "pipeline", run["repo"],
            "--results", str(dirs.results), "--work", str(dirs.work), "--summary", str(dirs.summary),
            "--cleanup", "--max-cost", os.environ.get("ABLEO_RUN_MAX_COST", "5"),
            "--thread", run["id"],  # the checkpoint database comes in ABLEO_CHECKPOINT_URL
            "--spent-before", str(run.get("cost_usd") or 0),
            *(["--installation", str(run["installation_id"])] if run.get("installation_id") else []),
            *(["--dry-run"] if run["dry_run"] else []), *extra]


async def pipeline_work(run: dict, extra_args: list[str] | tuple = (), env: dict | None = None) -> dict:
    """Run the pipeline for one run, in its own process. Returns {"cost_usd", "pr_url"}.

    Why a separate process, not a function call: each run gets its own Claude budget (the budget
    is one per process), its own output (the log file), and can be stopped completely on timeout.
    A crash in one run can't take the worker or the other run down.
    """
    dirs = run_dirs(run["id"])
    dirs.base.mkdir(parents=True, exist_ok=True)
    cmd = pipeline_command(run, dirs, extra_args)
    proc_env = {**os.environ, **(env or {}), "ABLEO_RUN_ID": run["id"], "PYTHONIOENCODING": "utf-8",
                "ABLEO_CHECKPOINT_URL": db.database_url()}  # not in the command: it has the password
    dirs.summary.unlink(missing_ok=True)  # an earlier attempt's outcome must not be read as this one's
    with open(dirs.log, "ab") as out:  # append: a resumed run keeps the log of its earlier attempts
        out.write(f"\n##### attempt {run.get('attempts', 1)}\n".encode())
        out.flush()
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, env=proc_env,
            start_new_session=sys.platform != "win32")
        try:
            code = await proc.wait()
        except asyncio.CancelledError:  # timeout or shutdown: stop the pipeline and its containers
            await asyncio.to_thread(_stop_run, proc.pid, run["id"])
            raise
    summary = _read_json(dirs.summary)
    if code != 0 or not summary.get("ok"):
        # The clone and its packages stay: resuming the run needs them (POST /runs/{id}/resume).
        raise RunFailed(summary.get("error") or _tail(dirs.log) or f"the pipeline exited with code {code}",
                        summary.get("cost_usd"))
    await asyncio.to_thread(_remove_folder, dirs.work)  # done: the clone is not needed any more
    return {"cost_usd": summary.get("cost_usd"), "pr_url": summary.get("pr_url")}


def _stop_run(pid: int, run_id: str) -> None:
    """Kill the pipeline and everything it started, including its Docker containers.
    The clone and its packages volume stay, so the run can be resumed."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        import signal
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    ids = subprocess.run(["docker", "ps", "-aq", "--filter", f"label=ableo.run={run_id}"],
                         capture_output=True, text=True).stdout.split()
    if ids:
        subprocess.run(["docker", "rm", "-f", *ids], capture_output=True)


def _remove_folder(path: Path) -> None:
    def make_writable(func, p, _exc):  # git marks some files read-only on Windows
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if path.exists():
        shutil.rmtree(path, onexc=make_writable)


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _tail(path: Path, n: int = 15) -> str:
    try:
        lines = [l for l in path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    except OSError:
        return ""
    return "\n".join(lines[-n:])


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
    work = ctx.get("work") or (fake_work if os.environ.get("ABLEO_FAKE_JOB") == "1" else pipeline_work)
    try:
        result = await work(run)
    except asyncio.CancelledError:  # job_timeout reached, or the worker is stopping
        await asyncio.to_thread(db.finish_run, pool, run_id, "failed", error="stopped: took too long or worker shut down")
        raise
    except RunFailed as exc:  # the pipeline stopped (does not build, no credits...): a normal outcome
        log.info("run %s failed: %s", run_id, str(exc).splitlines()[0] if str(exc) else "")
        await asyncio.to_thread(db.finish_run, pool, run_id, "failed", error=str(exc)[-4000:],
                                cost_usd=exc.cost_usd)
        return "failed"
    except Exception as exc:  # a bug: record it, don't crash the worker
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
