"""Step 17: the API, called in-process with FastAPI's TestClient, on a real Postgres.

Uses its own database (ableo_test) in the local Postgres from docker-compose.yml, emptied before
each test. Skipped when that Postgres is not running (docker compose up -d).
"""

from __future__ import annotations

import os
import unittest

import psycopg

from api import db

ADMIN_URL = os.environ.get("ABLEO_TEST_ADMIN_URL", db.LOCAL_URL)
TEST_URL = ADMIN_URL.rsplit("/", 1)[0] + "/ableo_test"


def postgres_ready() -> bool:
    try:
        with psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3) as conn:
            if not conn.execute("SELECT 1 FROM pg_database WHERE datname = 'ableo_test'").fetchone():
                conn.execute("CREATE DATABASE ableo_test")
        return True
    except psycopg.OperationalError:
        return False


@unittest.skipUnless(postgres_ready(), "local Postgres not running: docker compose up -d")
class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["DATABASE_URL"] = TEST_URL
        from fastapi.testclient import TestClient

        from api.app import app
        cls.client_cm = TestClient(app)
        cls.client = cls.client_cm.__enter__()  # runs the startup: pool + tables

    @classmethod
    def tearDownClass(cls):
        cls.client_cm.__exit__(None, None, None)
        os.environ.pop("DATABASE_URL", None)

    def setUp(self):
        with psycopg.connect(TEST_URL) as conn:
            conn.execute("TRUNCATE runs")

    def test_health(self):
        r = self.client.get("/health")
        self.assertEqual((r.status_code, r.json()), (200, {"ok": True}))

    def test_create_and_read_a_run(self):
        r = self.client.post("/runs", json={"repo": "https://github.com/acme/shop.git"})
        self.assertEqual(r.status_code, 202)  # accepted: it runs later
        run = r.json()
        self.assertEqual((run["repo"], run["status"], run["dry_run"]), ("acme/shop", "queued", True))
        self.assertIsNone(run["pr_url"])
        self.assertEqual(self.client.get(f"/runs/{run['id']}").json(), run)
        self.assertEqual([x["id"] for x in self.client.get("/runs").json()], [run["id"]])

    def test_runs_are_really_in_postgres(self):
        run = self.client.post("/runs", json={"repo": "acme/shop", "dry_run": False}).json()
        with psycopg.connect(TEST_URL) as conn:
            row = conn.execute("SELECT repo, dry_run, status FROM runs WHERE id = %s", (run["id"],)).fetchone()
        self.assertEqual(row, ("acme/shop", False, "queued"))

    def test_newest_first(self):
        ids = [self.client.post("/runs", json={"repo": f"acme/app{i}"}).json()["id"] for i in range(3)]
        self.assertEqual([x["id"] for x in self.client.get("/runs").json()], ids[::-1])
        self.assertEqual(len(self.client.get("/runs?limit=2").json()), 2)

    def test_bad_requests(self):
        self.assertEqual(self.client.post("/runs", json={"repo": "not a repo"}).status_code, 422)
        self.assertEqual(self.client.post("/runs", json={}).status_code, 422)  # repo missing
        self.assertEqual(self.client.get("/runs/nope").status_code, 404)
        self.assertEqual(self.client.get("/runs/00000000-0000-0000-0000-000000000000").status_code, 404)
        self.assertEqual(self.client.get("/runs").json(), [])  # nothing was saved

    def test_sql_injection_is_just_text(self):
        evil = "acme/x'); DROP TABLE runs; --"
        self.assertEqual(self.client.post("/runs", json={"repo": evil}).status_code, 422)  # not a repo
        with psycopg.connect(TEST_URL) as conn:  # and even if it reached SQL, it is a %s value
            conn.execute("INSERT INTO runs (repo) VALUES (%s)", (evil,))
            self.assertEqual(conn.execute("SELECT count(*) FROM runs").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
