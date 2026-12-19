"""Ableo API (step 17.1): ask for a run, see it in the list.

    python -m uvicorn api.app:app --reload      # then open http://127.0.0.1:8000/docs

Runs are kept in memory for now: a restart forgets them (17.2 stores them in Postgres),
and nothing runs them yet (17.3 adds the job queue and a worker).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator

from reporter.github import ReportError, parse_repo

app = FastAPI(title="Ableo API", version="0.1.0",
              description="Find and fix accessibility issues in a GitHub repo, then open a pull request.")

RUNS: dict[str, "Run"] = {}  # run id -> run (in memory until 17.2)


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


# ---------------------------------------------------------------- endpoints


@app.get("/health")
def health() -> dict:
    """Is the server alive? (used by hosting platforms and monitoring)"""
    return {"ok": True}


@app.post("/runs", status_code=202, response_model=Run)
def create_run(req: RunRequest) -> Run:
    """Ask Ableo to fix a repo. 202 = accepted: the run happens later, not during this request."""
    run = Run(id=str(uuid.uuid4()), repo=req.repo, dry_run=req.dry_run, status="queued",
              created_at=datetime.now(timezone.utc))
    RUNS[run.id] = run
    return run


@app.get("/runs", response_model=list[Run])
def list_runs() -> list[Run]:
    """Every run, newest first."""
    return sorted(RUNS.values(), key=lambda r: r.created_at, reverse=True)


@app.get("/runs/{run_id}", response_model=Run)
def get_run(run_id: str) -> Run:
    if run_id not in RUNS:
        raise HTTPException(status_code=404, detail="no run with this id")
    return RUNS[run_id]
