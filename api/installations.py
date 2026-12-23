"""Copy the GitHub App's installations into Postgres (step 16.4).

    python -m api.installations

GitHub is the source of truth: new installations are added, changed ones updated, and the ones
GitHub does not list any more are marked "removed". The webhook (api/webhooks.py)
does this live; run this command if messages were lost, e.g. while the API was down.
"""

from __future__ import annotations

import sys

from psycopg_pool import ConnectionPool

from reporter.app_auth import app_client
from reporter.github import ReportError

from . import db


def sync(pool: ConnectionPool, gh=None) -> dict[str, int]:
    """Returns how many installations GitHub lists, and how many we marked as removed."""
    gh = gh or app_client()
    # Read the whole list first: if GitHub fails halfway, the database is not touched.
    found = list(gh.rest.paginate(gh.rest.apps.list_installations, per_page=100))
    for i in found:
        account = getattr(i.account, "login", None) or i.account.slug  # enterprises have a slug, no login
        db.save_installation(pool, i.id, account, getattr(i.account, "type", None) or "Enterprise",
                             "suspended" if i.suspended_at else "active")
    return {"found": len(found), "removed": db.remove_missing_installations(pool, [i.id for i in found])}


def main() -> int:
    from dotenv import load_dotenv
    load_dotenv()
    try:
        gh = app_client()
    except ReportError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    pool = db.open_pool()
    try:
        db.create_schema(pool)
        result = sync(pool, gh)
    finally:
        pool.close()
    print(f"{result['found']} installation(s) on GitHub, {result['removed']} marked as removed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
