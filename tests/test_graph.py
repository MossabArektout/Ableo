"""Step 17.6: the pipeline as a LangGraph graph, checkpoints in Postgres, and resuming a failed run.

The real steps (clone, Docker, Claude) are swapped for fakes that only record they ran, so these
tests check the graph and the resume logic in seconds. Needs the local Postgres (docker compose up -d).
"""

from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import pipeline.__main__ as cli
import pipeline.graph as g

try:
    from tests.test_api import READY, TEST_URL, ServiceTest
except ImportError:
    from test_api import READY, TEST_URL, ServiceTest

STEPS = ["prepare", "install", "scan", "locate", "fix", "review", "verify", "report"]


class GraphShapeTests(unittest.TestCase):
    def test_nodes_and_arrows(self):
        drawn = g.graph.get_graph()
        self.assertEqual([n for n in drawn.nodes if not n.startswith("__")], STEPS)
        arrows = {(e.source, e.target) for e in drawn.edges}
        self.assertTrue({("fix", "review"), ("fix", "verify"), ("review", "verify")} <= arrows)

    def test_review_is_skipped_with_no_review(self):
        self.assertEqual(g.after_fix({"options": {"no_review": True}}), "verify")
        self.assertEqual(g.after_fix({"options": {}}), "review")

    def test_checkpoint_needs_a_thread(self):
        with self.assertRaises(SystemExit):
            cli.main(["acme/shop", "--checkpoint", "postgresql://x"])


@unittest.skipUnless(READY, "local Postgres not running: docker compose up -d")
class ResumeTests(unittest.TestCase):
    """A run fails in `verify`; started again with the same thread, it goes on from `verify`."""

    def setUp(self):
        self.ran: list[str] = []
        self.fail_in: str | None = None
        self.tmp = tempfile.TemporaryDirectory()
        self.thread = str(uuid.uuid4())

        def fake(name):
            def node(state):
                self.ran.append(name)
                if name == self.fail_in:
                    raise g.StepFailed(f"{name} broke")
                return {"steps_done": g._done(state, name), **({"pr_url": None} if name == "report" else {})}
            node.__name__ = name
            return node
        self.patches = [mock.patch.object(g, n, fake(n)) for n in STEPS]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_cli(self, *extra) -> dict:
        summary = Path(self.tmp.name) / "summary.json"
        cli.main(["acme/shop", "--dry-run", "--sandbox", "local", "--summary", str(summary),
                  "--checkpoint", TEST_URL, "--thread", self.thread, *extra])
        return json.loads(summary.read_text(encoding="utf-8"))

    def test_resume_after_a_failure(self):
        self.fail_in = "verify"
        first = self.run_cli()
        self.assertFalse(first["ok"])
        self.assertEqual(first["error"], "verify broke")
        self.assertEqual(self.ran, STEPS[:7])

        self.fail_in, self.ran = None, []
        second = self.run_cli()
        self.assertTrue(second["ok"])
        self.assertEqual(self.ran, ["verify", "report"])  # nothing before verify ran again

        self.ran = []
        self.assertTrue(self.run_cli()["ok"])  # a finished run: nothing runs again
        self.assertEqual(self.ran, [])

    def test_no_review_skips_the_reviewer(self):
        self.assertTrue(self.run_cli("--no-review")["ok"])
        self.assertNotIn("review", self.ran)

    def test_without_checkpoints_every_run_starts_over(self):
        summary = Path(self.tmp.name) / "s.json"
        for _ in range(2):
            cli.main(["acme/shop", "--dry-run", "--sandbox", "local", "--summary", str(summary)])
        self.assertEqual(self.ran.count("prepare"), 2)


@unittest.skipUnless(READY, "local Postgres + Redis not running: docker compose up -d")
class ResumeEndpointTests(ServiceTest):
    def make(self, status: str, cost: float | None = None, minutes_ago: int = 0) -> str:
        import psycopg
        rid = self.client.post("/runs", json={"repo": "acme/shop"}).json()["id"]
        with psycopg.connect(TEST_URL) as conn:
            conn.execute("UPDATE runs SET status = %s, cost_usd = %s, "
                         "started_at = now() - make_interval(mins => %s) WHERE id = %s",
                         (status, cost, minutes_ago, rid))
        return rid

    def test_a_failed_run_is_queued_again(self):
        rid = self.make("failed", cost=1.25)
        r = self.client.post(f"/runs/{rid}/resume")
        self.assertEqual(r.status_code, 202)
        self.assertEqual((r.json()["status"], r.json()["attempts"], r.json()["error"]), ("queued", 2, None))
        self.assertEqual(r.json()["cost_usd"], 1.25)  # what it already spent is kept

    def test_cost_of_attempts_adds_up(self):
        from api import db
        rid = self.make("running", cost=1.25)
        pool = db.open_pool(TEST_URL)
        try:
            self.assertEqual(db.finish_run(pool, rid, "done", cost_usd=0.5)["cost_usd"], 1.75)
        finally:
            pool.close()

    def test_only_failed_or_stuck_runs_resume(self):
        for status in ("done", "queued"):
            self.assertEqual(self.client.post(f"/runs/{self.make(status)}/resume").status_code, 409)
        self.assertEqual(self.client.post(f"/runs/{self.make('running', minutes_ago=5)}/resume").status_code, 409)
        self.assertEqual(self.client.post(f"/runs/{self.make('running', minutes_ago=60)}/resume").status_code, 202)
        self.assertEqual(self.client.post("/runs/nope/resume").status_code, 404)


if __name__ == "__main__":
    unittest.main()
