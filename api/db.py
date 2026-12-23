"""Ableo's database: Postgres, through plain SQL (psycopg 3).

    docker compose up -d          # start the local Postgres (docker-compose.yml)

DATABASE_URL picks the database (default: the local one from docker-compose.yml).
Every value goes into SQL as a %s parameter, never pasted into the SQL text:
that is what stops SQL injection.
"""

from __future__ import annotations

import os
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

LOCAL_URL = "postgresql://ableo:ableo@127.0.0.1:5433/ableo"
SCHEMA = Path(__file__).with_name("schema.sql")
_COLUMNS = ("id::text, repo, dry_run, status, created_at, started_at, finished_at, cost_usd::float, pr_url, "
            "error, attempts, installation_id")
STUCK_AFTER = "35 minutes"  # a run "running" this long has lost its worker (the job limit is 30 minutes)


def database_url() -> str:
    return os.environ.get("DATABASE_URL", LOCAL_URL)


def open_pool(url: str | None = None) -> ConnectionPool:
    """A few connections kept open and shared by all requests (opening one per request is slow)."""
    pool = ConnectionPool(url or database_url(), min_size=1, max_size=5,
                          kwargs={"row_factory": dict_row}, open=False)
    pool.open(wait=True, timeout=10)
    return pool


def create_schema(pool: ConnectionPool) -> None:
    with pool.connection() as conn:
        conn.execute(SCHEMA.read_text(encoding="utf-8"))


def insert_run(pool: ConnectionPool, repo: str, dry_run: bool, installation_id: int | None = None) -> dict:
    with pool.connection() as conn:
        return conn.execute(
            f"INSERT INTO runs (repo, dry_run, installation_id) VALUES (%s, %s, %s) RETURNING {_COLUMNS}",
            (repo, dry_run, installation_id)).fetchone()


def get_run(pool: ConnectionPool, run_id: str) -> dict | None:
    with pool.connection() as conn:
        return conn.execute(f"SELECT {_COLUMNS} FROM runs WHERE id = %s", (run_id,)).fetchone()


def list_runs(pool: ConnectionPool, limit: int = 50) -> list[dict]:
    with pool.connection() as conn:
        return conn.execute(f"SELECT {_COLUMNS} FROM runs ORDER BY created_at DESC LIMIT %s",
                            (limit,)).fetchall()


# ---------------------------------------------------------------- GitHub App installations (16.4)


def save_installation(pool: ConnectionPool, id: int, account: str, account_type: str, status: str = "active",
                      *, revive: bool = True) -> None:
    """Add it, or update it if we know it already (renamed account, suspended...).

    revive=False (webhook): "removed" is final. Messages can come late or twice, and an old "created"
    must not bring back a customer who left. A new install always has a new id.
    """
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO installations (id, account, account_type, status) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET account = EXCLUDED.account, account_type = EXCLUDED.account_type, "
            "status = EXCLUDED.status, updated_at = now() WHERE %s OR installations.status <> 'removed'",
            (id, account, account_type, status, revive))


def remove_missing_installations(pool: ConnectionPool, known_ids: list[int]) -> int:
    """GitHub does not list them any more = uninstalled. Returns how many changed."""
    with pool.connection() as conn:
        return conn.execute(
            "UPDATE installations SET status = 'removed', updated_at = now() "
            "WHERE status <> 'removed' AND NOT (id = ANY(%s::bigint[]))", (known_ids,)).rowcount


def installation_for(pool: ConnectionPool, owner: str) -> int | None:
    """The active installation of this GitHub account (names ignore upper/lower case), or None."""
    with pool.connection() as conn:
        row = conn.execute("SELECT id FROM installations WHERE lower(account) = lower(%s) AND status = 'active' "
                           "ORDER BY id DESC LIMIT 1", (owner,)).fetchone()
    return row["id"] if row else None


# ---------------------------------------------------------------- used by the worker (17.3)


def start_run(pool: ConnectionPool, run_id: str) -> dict | None:
    """queued -> running. None if the run is not queued (already taken by another worker, or done).

    One UPDATE with "AND status = 'queued'" is atomic: two workers can't both start the same run.
    """
    with pool.connection() as conn:
        return conn.execute(
            f"UPDATE runs SET status = 'running', started_at = now() "
            f"WHERE id = %s AND status = 'queued' RETURNING {_COLUMNS}", (run_id,)).fetchone()


def finish_run(pool: ConnectionPool, run_id: str, status: str, *, cost_usd: float | None = None,
               pr_url: str | None = None, error: str | None = None) -> dict | None:
    """running -> done / failed, with what the run produced. The cost ADDS to earlier attempts'."""
    if status not in ("done", "failed"):
        raise ValueError(f"a finished run is done or failed, not {status!r}")
    with pool.connection() as conn:
        return conn.execute(
            f"UPDATE runs SET status = %s, finished_at = now(), pr_url = %s, error = %s, "
            f"cost_usd = CASE WHEN %s::numeric IS NULL THEN cost_usd ELSE COALESCE(cost_usd, 0) + %s::numeric END "
            f"WHERE id = %s RETURNING {_COLUMNS}",
            (status, pr_url, error, cost_usd, cost_usd, run_id)).fetchone()


def requeue_run(pool: ConnectionPool, run_id: str) -> dict | None:
    """failed (or stuck "running" after its worker died) -> queued again, to resume. None = not allowed."""
    with pool.connection() as conn:
        return conn.execute(
            f"UPDATE runs SET status = 'queued', error = NULL, finished_at = NULL, attempts = attempts + 1 "
            f"WHERE id = %s AND (status = 'failed' OR "
            f"(status = 'running' AND started_at < now() - interval '{STUCK_AFTER}')) "
            f"RETURNING {_COLUMNS}", (run_id,)).fetchone()
