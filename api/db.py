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
_COLUMNS = "id::text, repo, dry_run, status, created_at, started_at, finished_at, cost_usd::float, pr_url, error"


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


def insert_run(pool: ConnectionPool, repo: str, dry_run: bool) -> dict:
    with pool.connection() as conn:
        return conn.execute(
            f"INSERT INTO runs (repo, dry_run) VALUES (%s, %s) RETURNING {_COLUMNS}",
            (repo, dry_run)).fetchone()


def get_run(pool: ConnectionPool, run_id: str) -> dict | None:
    with pool.connection() as conn:
        return conn.execute(f"SELECT {_COLUMNS} FROM runs WHERE id = %s", (run_id,)).fetchone()


def list_runs(pool: ConnectionPool, limit: int = 50) -> list[dict]:
    with pool.connection() as conn:
        return conn.execute(f"SELECT {_COLUMNS} FROM runs ORDER BY created_at DESC LIMIT %s",
                            (limit,)).fetchall()
