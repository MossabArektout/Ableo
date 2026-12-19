"""Ableo API: ask for a run, see it in the list.

    docker compose up -d                        # Postgres + Redis
    python -m uvicorn api.app:app --reload      # then open http://127.0.0.1:8000/docs
    arq api.worker.WorkerSettings               # in another terminal: the worker that does the runs

17.1: the endpoints.  17.2: runs are stored in Postgres (api/db.py), so a restart keeps them.
17.3: each new run goes into the Redis queue; the worker (api/worker.py) picks it up.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal

from arq import create_pool
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from reporter.github import ReportError, parse_repo

from . import db
from .worker import redis_settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    """At startup: connect to Postgres (tables created if needed) and Redis. At shutdown: disconnect."""
    app.state.pool = db.open_pool()
    db.create_schema(app.state.pool)
    app.state.queue = await create_pool(redis_settings())
    yield
    await app.state.queue.aclose()
    app.state.pool.close()


app = FastAPI(title="Ableo API", version="0.2.0", lifespan=lifespan,
              description="Find and fix accessibility issues in a GitHub repo, then open a pull request.")


# ---------------------------------------------------------------- data shapes (Pydantic)


class RunRequest(BaseModel):
    """What the caller sends to start a run."""
    repo: str = Field(examples=["you/your-app"], description="owner/name or https://github.com/owner/name")
    dry_run: bool = Field(True, description="do everything except push and open the PR")

    @field_validator("repo")
    @classmethod
    def valid_repo(cls, value: str) -> str:
        try:
            owner, name = parse_repo(value)
        except ReportError as exc:
            raise ValueError(str(exc)) from None
        return f"{owner}/{name}"  # one spelling: "https://github.com/a/b.git" -> "a/b"


class Run(BaseModel):
    """What the API answers: one run and where it is."""
    id: str
    repo: str
    dry_run: bool
    status: Literal["queued", "running", "done", "failed"]
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    cost_usd: float | None = None
    pr_url: str | None = None
    error: str | None = None


# ---------------------------------------------------------------- endpoints


@app.get("/health")
def health() -> dict:
    """Is the server alive? (used by hosting platforms and monitoring)"""
    return {"ok": True}


@app.post("/runs", status_code=202, response_model=Run)
async def create_run(req: RunRequest, request: Request) -> Run:
    """Ask Ableo to fix a repo. 202 = accepted: a worker does the run later, not this request."""
    pool = request.app.state.pool
    row = await asyncio.to_thread(db.insert_run, pool, req.repo, req.dry_run)  # 1. remember it (Postgres)
    try:
        # 2. put it in the line (Redis). _job_id = the run id: the same run can't be queued twice.
        await request.app.state.queue.enqueue_job("run_job", row["id"], _job_id=row["id"])
    except Exception as exc:  # Redis is down: say so now, instead of a run that stays "queued" forever
        await asyncio.to_thread(db.finish_run, pool, row["id"], "failed", error=f"queue unavailable: {exc}")
        raise HTTPException(status_code=503, detail="the job queue is not available, try again later") from None
    return Run(**row)


@app.get("/runs", response_model=list[Run])
def list_runs(request: Request, limit: int = 50) -> list[Run]:
    """The latest runs, newest first."""
    return [Run(**row) for row in db.list_runs(request.app.state.pool, min(max(limit, 1), 200))]


@app.get("/runs/{run_id}", response_model=Run)
def get_run(run_id: str, request: Request) -> Run:
    try:
        uuid.UUID(run_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="no run with this id") from None
    row = db.get_run(request.app.state.pool, run_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no run with this id")
    return Run(**row)
