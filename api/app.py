"""Ableo API: ask for a run, see it in the list.

    docker compose up -d                        # Postgres + Redis
    python -m uvicorn api.app:app --reload      # then open http://127.0.0.1:8000/docs
    arq api.worker.WorkerSettings               # in another terminal: the worker that does the runs

17.1: the endpoints.  17.2: runs are stored in Postgres (api/db.py), so a restart keeps them.
17.3: each new run goes into the Redis queue; the worker (api/worker.py) picks it up.
17.5: what a run found and did: /results, /issues, /log, /pr (read from data/runs/<id>/).
16.4: each run is linked to the GitHub App installation of the repo's owner.
17.7: POST /webhooks/github: GitHub says who installed or uninstalled the App (api/webhooks.py).
17.6: POST /runs/{id}/resume: a failed run goes on after its last finished step (LangGraph checkpoints).
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal

from arq import create_pool
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, field_validator

from reporter.github import ReportError, parse_repo

from . import db, results, webhooks
from .worker import redis_settings, run_dirs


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
app.include_router(webhooks.router)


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
    attempts: int = 1
    installation_id: int | None = None


# ---------------------------------------------------------------- endpoints


@app.get("/health")
def health() -> dict:
    """Is the server alive? (used by hosting platforms and monitoring)"""
    return {"ok": True}


@app.post("/runs", status_code=202, response_model=Run)
async def create_run(req: RunRequest, request: Request) -> Run:
    """Ask Ableo to fix a repo. 202 = accepted: a worker does the run later, not this request."""
    pool = request.app.state.pool
    # Which customer is it for? A real run needs one: the server never uses a personal token for a PR.
    installation = await asyncio.to_thread(db.installation_for, pool, req.repo.split("/")[0])
    if installation is None and not req.dry_run:
        raise HTTPException(status_code=409, detail="the Ableo GitHub App is not installed on this account: "
                            "install it first, or use dry_run")
    # 1. remember it (Postgres)
    row = await asyncio.to_thread(db.insert_run, pool, req.repo, req.dry_run, installation)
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
    return _run_or_404(run_id, request)


@app.post("/runs/{run_id}/resume", status_code=202, response_model=Run)
async def resume_run(run_id: str, request: Request) -> Run:
    """Try a failed run again. It goes on after its last finished step (the earlier steps and the
    Claude work they paid for are kept), with what is left of its budget. 409 if it can't resume."""
    run = _run_or_404(run_id, request)
    pool = request.app.state.pool
    row = await asyncio.to_thread(db.requeue_run, pool, run.id)
    if row is None:
        raise HTTPException(status_code=409, detail=f"a {run.status} run can't be resumed: only failed runs "
                            f"(or runs stuck in running for over {db.STUCK_AFTER})")
    try:  # a new job id per attempt: arq remembers finished job ids for a while
        await request.app.state.queue.enqueue_job("run_job", row["id"], _job_id=f"{row['id']}:{row['attempts']}")
    except Exception as exc:
        await asyncio.to_thread(db.finish_run, pool, row["id"], "failed", error=f"queue unavailable: {exc}")
        raise HTTPException(status_code=503, detail="the job queue is not available, try again later") from None
    return Run(**row)


# ---------------------------------------------------------------- results of a run (17.5)


class Issue(BaseModel):
    id: str
    rule: str | None
    impact: str | None
    help: str | None = None
    pages: list[str]
    html: str
    file: str | None
    line: int | None
    confidence: str | None = None
    outcome: Literal["fixed", "fix_failed", "needs_human", "not_located", "ignored", "open"]
    outcome_text: str
    reason: str | None = None


class RunResults(BaseModel):
    run: Run
    stage: str | None = Field(description="last pipeline step that finished: scan, locate, fix, review, verify, pr")
    pages: dict | None
    issues: dict | None
    fixes: dict | None
    verification: dict | None
    outcomes: dict[str, int] | None = None
    pr_text: bool


@app.get("/runs/{run_id}/results", response_model=RunResults)
def get_results(run_id: str, request: Request) -> RunResults:
    """The numbers: pages scanned, issues found / located / fixed / verified. Partial while running."""
    run = _run_or_404(run_id, request)
    return RunResults(run=run, **results.run_results(run_dirs(run.id)))


@app.get("/runs/{run_id}/issues", response_model=list[Issue])
def get_issues(run_id: str, request: Request, outcome: str | None = None,
               limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)) -> list[Issue]:
    """Each issue with its file and line and what happened to it, most serious first."""
    run = _run_or_404(run_id, request)
    issues = results.run_issues(run_dirs(run.id))
    if outcome:
        issues = [i for i in issues if i["outcome"] == outcome]
    return [Issue(**i) for i in issues[offset:offset + limit]]


@app.get("/runs/{run_id}/log", response_class=PlainTextResponse)
def get_log(run_id: str, request: Request, lines: int = Query(200, ge=1, le=5000)) -> str:
    """The end of what the pipeline printed: to see what happened, or why it failed."""
    run = _run_or_404(run_id, request)
    text = results.log_tail(run_dirs(run.id), lines)
    if text is None:
        raise HTTPException(status_code=404, detail="no log yet: the run has not started")
    return text


@app.get("/runs/{run_id}/pr", response_class=PlainTextResponse)
def get_pr(run_id: str, request: Request) -> PlainTextResponse:
    """The pull request text (Markdown). Also there for dry runs, which open no PR."""
    run = _run_or_404(run_id, request)
    text = results.pr_text(run_dirs(run.id))
    if text is None:
        raise HTTPException(status_code=404, detail="no PR text: the run did not reach the pull request step")
    return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")


def _run_or_404(run_id: str, request: Request) -> Run:
    """The run, or 404. Checking the id is a real UUID also keeps it safe to use in a folder path."""
    try:
        run_id = str(uuid.UUID(run_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="no run with this id") from None
    row = db.get_run(request.app.state.pool, run_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no run with this id")
    return Run(**row)
