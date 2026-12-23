"""Step 17: the API and the worker, on a real Postgres and Redis (docker compose up -d).

The tests never touch real data: Postgres database ableo_test and Redis database 1, both emptied
before each test. Skipped when the services are not running.
The API is called in-process with FastAPI's TestClient; the worker runs in "burst" mode
(does every queued job, then stops).
"""

from __future__ import annotations

import asyncio
import os
import unittest

import psycopg
import redis

from api import db
from api.worker import LOCAL_REDIS

ADMIN_URL = os.environ.get("ABLEO_TEST_ADMIN_URL", db.LOCAL_URL)
TEST_URL = ADMIN_URL.rsplit("/", 1)[0] + "/ableo_test"
TEST_REDIS = os.environ.get("ABLEO_TEST_REDIS_URL", LOCAL_REDIS + "/1")  # not database 0 (the real queue)


def services_ready() -> bool:
    try:
        with psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3) as conn:
            if not conn.execute("SELECT 1 FROM pg_database WHERE datname = 'ableo_test'").fetchone():
                conn.execute("CREATE DATABASE ableo_test")
        redis.Redis.from_url(TEST_REDIS, socket_connect_timeout=3).ping()
        return True
    except (psycopg.OperationalError, redis.exceptions.ConnectionError):
        return False


READY = services_ready()


class ServiceTest(unittest.TestCase):
    """Starts the API (TestClient) on the test database and test Redis."""

    @classmethod
    def setUpClass(cls):
        cls._env = {k: os.environ.get(k) for k in ("DATABASE_URL", "REDIS_URL")}
        os.environ.update(DATABASE_URL=TEST_URL, REDIS_URL=TEST_REDIS)
        from fastapi.testclient import TestClient

        from api.app import app
        cls.app = app
        cls.client_cm = TestClient(app)
        cls.client = cls.client_cm.__enter__()  # runs the startup: pools + tables

    @classmethod
    def tearDownClass(cls):
        cls.client_cm.__exit__(None, None, None)
        for k, v in cls._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def setUp(self):
        with psycopg.connect(TEST_URL) as conn:
            conn.execute("TRUNCATE runs, installations")
        redis.Redis.from_url(TEST_REDIS).flushdb()

    def status(self, run_id: str) -> dict:
        return self.client.get(f"/runs/{run_id}").json()


@unittest.skipUnless(READY, "local Postgres + Redis not running: docker compose up -d")
class ApiTests(ServiceTest):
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
        db.save_installation(self.app.state.pool, 7, "acme", "Organization")
        run = self.client.post("/runs", json={"repo": "acme/shop", "dry_run": False}).json()
        with psycopg.connect(TEST_URL) as conn:
            row = conn.execute("SELECT repo, dry_run, status FROM runs WHERE id = %s", (run["id"],)).fetchone()
        self.assertEqual(row, ("acme/shop", False, "queued"))

    def test_run_is_linked_to_the_installation(self):
        pool = self.app.state.pool
        real = {"repo": "acme/shop", "dry_run": False}
        self.assertEqual(self.client.post("/runs", json=real).status_code, 409)  # App not installed
        self.assertEqual(self.client.get("/runs").json(), [])
        self.assertIsNone(self.client.post("/runs", json={"repo": "acme/shop"}).json()["installation_id"])  # dry run
        db.save_installation(pool, 7, "Acme", "Organization")
        run = self.client.post("/runs", json=real).json()  # "acme" finds "Acme"
        self.assertEqual(run["installation_id"], 7)
        db.save_installation(pool, 7, "Acme", "Organization", "suspended")
        self.assertEqual(self.client.post("/runs", json=real).status_code, 409)
        self.assertEqual(self.client.post("/runs", json={**real, "repo": "other/shop"}).status_code, 409)

    def test_sync_installations(self):
        from types import SimpleNamespace as NS
        from unittest import mock

        from api.installations import sync
        pool = self.app.state.pool

        def github(*items):
            gh = mock.MagicMock()
            gh.rest.paginate.return_value = iter(items)
            return gh
        a = NS(id=1, account=NS(login="ann", type="User"), suspended_at=None)
        b = NS(id=2, account=NS(login="bob", type="User"), suspended_at="2026-12-01")
        self.assertEqual(sync(pool, github(a, b)), {"found": 2, "removed": 0})
        self.assertEqual((db.installation_for(pool, "ann"), db.installation_for(pool, "bob")), (1, None))
        run = self.client.post("/runs", json={"repo": "ann/site"}).json()
        a.account.login = "anna"  # renamed on GitHub
        sync(pool, github(a))
        self.assertEqual((db.installation_for(pool, "ann"), db.installation_for(pool, "anna")), (None, 1))
        self.assertEqual(sync(pool, github()), {"found": 0, "removed": 1})  # bob was already removed
        self.assertIsNone(db.installation_for(pool, "anna"))
        self.assertEqual(self.status(run["id"])["installation_id"], 1)  # the old run still knows its customer
        broken = mock.MagicMock()
        broken.rest.paginate.side_effect = ConnectionError
        sync(pool, github(a))
        with self.assertRaises(ConnectionError):
            sync(pool, broken)
        self.assertEqual(db.installation_for(pool, "anna"), 1)  # GitHub down: nobody is removed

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


@unittest.skipUnless(READY, "local Postgres + Redis not running: docker compose up -d")
class WorkerTests(ServiceTest):
    def run_worker(self, work=None) -> None:
        """Do every queued job, then stop (like `arq api.worker.WorkerSettings --burst`)."""
        from arq import create_pool
        from arq.worker import Worker

        from api.worker import redis_settings, run_job

        async def fast(run):
            return {"cost_usd": 0.12, "pr_url": None}

        async def go():
            queue = await create_pool(redis_settings())
            pool = db.open_pool(TEST_URL)
            worker = Worker(functions=[run_job], redis_pool=queue, burst=True, poll_delay=0.05,
                            ctx={"pool": pool, "work": work or fast})  # handle_signals=False breaks close() on Windows (SIGUSR1)
            try:
                await worker.main()
            finally:
                await worker.close()
                pool.close()

        asyncio.run(go())

    def test_api_puts_the_run_in_the_queue(self):
        run = self.client.post("/runs", json={"repo": "acme/shop"}).json()
        queued = redis.Redis.from_url(TEST_REDIS).zrange("arq:queue", 0, -1)
        self.assertEqual(queued, [run["id"].encode()])  # the job id IS the run id

    def test_queued_running_done(self):
        seen = []

        async def watch(run):
            seen.append(self.status(run["id"])["status"])  # what the API says while the job runs
            return {"cost_usd": 0.12, "pr_url": "https://github.com/acme/shop/pull/1"}

        run = self.client.post("/runs", json={"repo": "acme/shop"}).json()
        self.assertEqual(run["status"], "queued")
        self.run_worker(watch)
        self.assertEqual(seen, ["running"])
        done = self.status(run["id"])
        self.assertEqual((done["status"], done["cost_usd"], done["pr_url"]),
                         ("done", 0.12, "https://github.com/acme/shop/pull/1"))
        self.assertLessEqual(done["created_at"], done["started_at"])
        self.assertLessEqual(done["started_at"], done["finished_at"])

    def test_failed_run_is_recorded_and_the_worker_goes_on(self):
        async def boom(run):
            if run["repo"] == "acme/broken":
                raise RuntimeError("the project does not build")
            return {"cost_usd": 0.0}

        bad = self.client.post("/runs", json={"repo": "acme/broken"}).json()
        good = self.client.post("/runs", json={"repo": "acme/fine"}).json()
        self.run_worker(boom)
        self.assertEqual(self.status(bad["id"])["status"], "failed")
        self.assertIn("does not build", self.status(bad["id"])["error"])
        self.assertEqual(self.status(good["id"])["status"], "done")

    def test_a_run_is_never_done_twice(self):
        run = self.client.post("/runs", json={"repo": "acme/shop"}).json()
        pool = db.open_pool(TEST_URL)
        try:
            self.assertIsNotNone(db.start_run(pool, run["id"]))  # another worker took it first
            self.assertIsNone(db.start_run(pool, run["id"]))  # so nobody else can
        finally:
            pool.close()
        calls = []

        async def count(r):
            calls.append(r)
            return {}

        self.run_worker(count)
        self.assertEqual(calls, [])  # skipped, not run a second time

    def test_queue_down_gives_503_not_a_stuck_run(self):
        real = self.app.state.queue

        class Down:
            async def enqueue_job(self, *a, **k):
                raise ConnectionError("Redis is down")

        self.app.state.queue = Down()
        try:
            r = self.client.post("/runs", json={"repo": "acme/shop"})
        finally:
            self.app.state.queue = real
        self.assertEqual(r.status_code, 503)
        [row] = self.client.get("/runs").json()
        self.assertEqual(row["status"], "failed")  # not "queued" forever
        self.assertIn("queue unavailable", row["error"])
