"""Step 17.4: the worker runs the real pipeline in its own process.

Fast tests run a real `python -m pipeline` that stops early (bad input), so no Docker or network.
The full run (clone -> scan -> locate on a small HTML site, stopped at "fix" by an invalid Claude
key, so it costs nothing) needs Docker: ABLEO_DOCKER_TEST=1.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from api import worker
from verifier.sandbox import docker_available

ROOT = Path(__file__).resolve().parent.parent
NO_CLAUDE = {"ANTHROPIC_API_KEY": "sk-invalid-test-key"}  # any Claude call fails: never a cost


class WorkerPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._data = os.environ.get("ABLEO_DATA_DIR")
        os.environ["ABLEO_DATA_DIR"] = self.tmp.name

    def tearDown(self):
        if self._data is None:
            os.environ.pop("ABLEO_DATA_DIR", None)
        else:
            os.environ["ABLEO_DATA_DIR"] = self._data
        self.tmp.cleanup()

    def run_pipeline(self, run: dict, *extra: str) -> dict:
        return asyncio.run(worker.pipeline_work(run, list(extra), env=NO_CLAUDE))

    def test_command(self):
        dirs = worker.run_dirs("r1")
        self.assertEqual(dirs.base, Path(self.tmp.name) / "runs" / "r1")
        cmd = worker.pipeline_command({"id": "r1", "repo": "acme/shop", "dry_run": True}, dirs)
        self.assertEqual(cmd[1:4], ["-m", "pipeline", "acme/shop"])
        for flag in ("--dry-run", "--cleanup", "--summary", "--max-cost"):
            self.assertIn(flag, cmd)
        cmd = worker.pipeline_command({"id": "r1", "repo": "acme/shop", "dry_run": False}, dirs)
        self.assertNotIn("--dry-run", cmd)  # a real run may open the PR

    def test_a_stopped_pipeline_becomes_RunFailed_with_its_reason(self):
        with self.assertRaises(worker.RunFailed) as ctx:
            self.run_pipeline({"id": "r2", "repo": "not a repo", "dry_run": True}, "--sandbox", "local")
        self.assertIn("not a GitHub repo", str(ctx.exception))
        dirs = worker.run_dirs("r2")
        self.assertTrue(dirs.log.is_file() and dirs.summary.is_file())  # kept for the user
        self.assertFalse(dirs.work.exists())  # the clone folder is always removed

    def test_source_needs_dry_run(self):
        with self.assertRaises(worker.RunFailed) as ctx:
            self.run_pipeline({"id": "r3", "repo": "acme/shop", "dry_run": False},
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
        with self.assertRaises(worker.RunFailed) as ctx:
            self.run_pipeline({"id": "r4", "repo": "demo/site", "dry_run": True}, "--source", str(src))
        self.assertIn("Claude credentials", str(ctx.exception))
        self.assertEqual(ctx.exception.cost_usd, 0.0)
        results = worker.run_dirs("r4").results
        self.assertTrue((results / "scan.json").is_file() and (results / "located.json").is_file())
        self.assertFalse(worker.run_dirs("r4").work.exists())


if __name__ == "__main__":
    unittest.main()
