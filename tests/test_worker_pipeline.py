"""Step 17.4: the worker runs the real pipeline in its own process.

Fast tests run a real `python -m pipeline` that stops early (bad input), so no Docker or network.
The full run (clone -> scan -> locate on a small HTML site, stopped at "fix" by an invalid Claude
key, so it costs nothing) needs Docker: ABLEO_DOCKER_TEST=1. It is then resumed (17.6).
Checkpoints go to the test database (ableo_test), never the real one.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from api import worker
from verifier.sandbox import docker_available

try:
    from tests.test_api import READY, TEST_URL
except ImportError:
    from test_api import READY, TEST_URL

ROOT = Path(__file__).resolve().parent.parent
NO_CLAUDE = {"ANTHROPIC_API_KEY": "sk-invalid-test-key"}  # any Claude call fails: never a cost


@unittest.skipUnless(READY, "local Postgres not running (checkpoints): docker compose up -d")
class WorkerPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = {k: os.environ.get(k) for k in ("ABLEO_DATA_DIR", "DATABASE_URL")}
        os.environ.update(ABLEO_DATA_DIR=self.tmp.name, DATABASE_URL=TEST_URL)
        self.ids: list[str] = []

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        from langgraph.checkpoint.postgres import PostgresSaver
        with PostgresSaver.from_conn_string(TEST_URL) as saver:
            for rid in self.ids:
                saver.delete_thread(rid)
        self.tmp.cleanup()

    def new_id(self) -> str:
        self.ids.append(str(uuid.uuid4()))  # a fresh checkpoint thread per run
        return self.ids[-1]

    def run_pipeline(self, run: dict, *extra: str) -> dict:
        return asyncio.run(worker.pipeline_work(run, list(extra), env=NO_CLAUDE))

    def test_command(self):
        dirs = worker.run_dirs("r1")
        self.assertEqual(dirs.base, Path(self.tmp.name) / "runs" / "r1")
        cmd = worker.pipeline_command({"id": "r1", "repo": "acme/shop", "dry_run": True, "cost_usd": 1.5}, dirs)
        self.assertEqual(cmd[1:4], ["-m", "pipeline", "acme/shop"])
        for flag in ("--dry-run", "--cleanup", "--summary", "--max-cost", "--thread"):
            self.assertIn(flag, cmd)
        self.assertFalse(any("postgresql://" in a for a in cmd))  # no password in the process list
        self.assertEqual(cmd[cmd.index("--thread") + 1], "r1")  # checkpoints per run
        self.assertEqual(cmd[cmd.index("--spent-before") + 1], "1.5")  # a resumed run's budget shrinks
        cmd = worker.pipeline_command({"id": "r1", "repo": "acme/shop", "dry_run": False}, dirs)
        self.assertNotIn("--dry-run", cmd)  # a real run may open the PR
        self.assertNotIn("--installation", cmd)
        cmd = worker.pipeline_command({"id": "r1", "repo": "a/b", "dry_run": False, "installation_id": 7}, dirs)
        self.assertEqual(cmd[cmd.index("--installation") + 1], "7")  # works as the App for this customer

    def test_a_stopped_pipeline_becomes_RunFailed_with_its_reason(self):
        with self.assertRaises(worker.RunFailed) as ctx:
            rid = self.new_id()
            self.run_pipeline({"id": rid, "repo": "not a repo", "dry_run": True}, "--sandbox", "local")
        self.assertIn("not a GitHub repo", str(ctx.exception))
        dirs = worker.run_dirs(rid)
        self.assertTrue(dirs.log.is_file() and dirs.summary.is_file())  # kept for the user

    def test_source_needs_dry_run(self):
        with self.assertRaises(worker.RunFailed) as ctx:
            self.run_pipeline({"id": self.new_id(), "repo": "acme/shop", "dry_run": False},
                              "--sandbox", "local", "--source", "somewhere")
        self.assertIn("--dry-run", str(ctx.exception))


@unittest.skipUnless(os.environ.get("ABLEO_DOCKER_TEST") == "1" and docker_available()[0],
                     "set ABLEO_DOCKER_TEST=1 and start Docker for the full run")
class FullRunTest(WorkerPipelineTests):
    def test_clone_scan_locate_then_stop_at_fix(self):
        src = Path(self.tmp.name) / "src"
        shutil.copytree(ROOT / "tests" / "fixtures" / "frameworks" / "html_site", src)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "site"]):
            subprocess.run(["git", *cmd] if cmd[0] != "commit" else [*git, *cmd], cwd=src, check=True,
                           capture_output=True)
        run = {"id": self.new_id(), "repo": "demo/site", "dry_run": True}
        with self.assertRaises(worker.RunFailed) as ctx:
            self.run_pipeline(run, "--source", str(src))
        self.assertIn("Claude credentials", str(ctx.exception))
        self.assertEqual(ctx.exception.cost_usd, 0.0)
        dirs = worker.run_dirs(run["id"])
        self.assertTrue((dirs.results / "scan.json").is_file() and (dirs.results / "located.json").is_file())
        self.assertTrue(dirs.work.exists())  # a failed run keeps its clone: it can be resumed
        scanned = (dirs.results / "scan.json").stat().st_mtime

        with self.assertRaises(worker.RunFailed):  # resumed: straight to "fix", which fails again
            self.run_pipeline({**run, "attempts": 2}, "--source", str(src))
        log = dirs.log.read_text(encoding="utf-8")
        self.assertIn("##### attempt 2\n", log)
        self.assertIn("Resuming after prepare, install, scan, locate: next step fix", log)
        self.assertEqual(log.split("##### attempt 2")[1].count("=== "), 1)  # only the fix step ran
        self.assertEqual((dirs.results / "scan.json").stat().st_mtime, scanned)  # not scanned again
        subprocess.run(["docker", "volume", "rm", "-f", worker_volume(dirs)], capture_output=True)


def worker_volume(dirs) -> str:
    from verifier.sandbox import volume_name
    return volume_name(next(dirs.work.iterdir()))


if __name__ == "__main__":
    unittest.main()
