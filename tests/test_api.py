"""Step 17.1: the API, called in-process with FastAPI's TestClient (no server, no network)."""

from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from api.app import RUNS, app


class ApiTests(unittest.TestCase):
    def setUp(self):
        RUNS.clear()
        self.client = TestClient(app)

    def test_health(self):
        r = self.client.get("/health")
        self.assertEqual((r.status_code, r.json()), (200, {"ok": True}))

    def test_create_and_read_a_run(self):
        r = self.client.post("/runs", json={"repo": "https://github.com/acme/shop.git"})
        self.assertEqual(r.status_code, 202)  # accepted: it runs later
        run = r.json()
        self.assertEqual((run["repo"], run["status"], run["dry_run"]), ("acme/shop", "queued", True))
        self.assertEqual(self.client.get(f"/runs/{run['id']}").json(), run)
        self.assertEqual([x["id"] for x in self.client.get("/runs").json()], [run["id"]])

    def test_bad_requests(self):
        self.assertEqual(self.client.post("/runs", json={"repo": "not a repo"}).status_code, 422)
        self.assertEqual(self.client.post("/runs", json={}).status_code, 422)  # repo missing
        self.assertEqual(self.client.get("/runs/nope").status_code, 404)
        self.assertEqual(RUNS, {})  # nothing was saved


if __name__ == "__main__":
    unittest.main()
