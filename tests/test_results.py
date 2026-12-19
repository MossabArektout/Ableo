"""Step 17.5: reading what a run found and did (api/results.py), and the endpoints that show it.

The result files are written by hand here, shaped like the pipeline's, with one issue for every
outcome. The endpoint tests need the local Postgres + Redis (docker compose up -d).
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from api import results
from api.worker import RunDirs, run_dirs

B = "http://localhost"


def issue(iid, rule, impact, page, status="found", file=None, line=None, **extra):
    src = {"status": status, "confidence": "high" if status == "found" else "none"}
    if status == "found":
        src.update(file=file, line=line)
    else:
        src["reason"] = "no element in the code matches well"
    return {"id": iid, "kind": "violation", "rule": rule, "impact": impact, "help": f"help for {rule}",
            "html": f"<x id={iid}>", "pages": [B + page], "source": src, **extra}


def write_run(dirs: RunDirs, upto: str = "pr") -> None:
    """A run that got as far as `upto`."""
    r = dirs.results
    (r / "fixes").mkdir(parents=True, exist_ok=True)
    dirs.log.write_text("".join(f"line {n}\n" for n in range(1, 301)), encoding="utf-8")
    issues = [issue("i-fixed", "image-alt", "critical", "/", file="src/Hero.tsx", line=4),
              issue("i-failed", "button-name", "critical", "/", file="src/Nav.tsx", line=9),
              issue("i-human", "video-caption", "serious", "/about", file="src/Video.tsx", line=2),
              issue("i-lost", "link-name", "serious", "/blog", status="not_found"),
              issue("i-open", "region", "moderate", "/about", file="src/Page.tsx", line=1)]
    ignored = [issue("i-ignored", "color-contrast", "serious", "/", file="legacy/Old.tsx", line=3,
                     ignored="legacy/Old.tsx is ignored in .ableo.yml")]
    scan = {"summary": {"pages_scanned": 3, "pages_failed": 1, "issues": 6, "instances": 7,
                        "by_impact": {"critical": 2, "serious": 3, "moderate": 1}, "by_rule": {"image-alt": 1}},
            "pages": [{"url": B + "/", "ok": True}, {"url": B + "/about", "ok": True},
                      {"url": B + "/blog", "ok": True}, {"url": B + "/broken", "ok": False}],
            "issues": [{k: v for k, v in i.items() if k not in ("source", "ignored")} for i in issues + ignored]}
    files = {"scan.json": scan}
    if upto in ("locate", "fix", "verify", "pr"):
        files["located.json"] = {"issues": issues, "ignored": ignored, "locations": [{}, {}, {}, {}],
                                 "locator": {"found": 4, "not_found": 1, "config": ".ableo.yml"}}
    if upto in ("fix", "verify", "pr"):
        files["fixes/fixes.json"] = {
            "summary": {"fixed": 2, "flagged": 1, "failed": 0, "cost_usd": 0.31},
            "results": [{"status": "fixed", "issue_ids": ["i-fixed"]}, {"status": "fixed", "issue_ids": ["i-failed"]},
                        {"status": "flagged", "issue_ids": ["i-human"]}]}
    if upto in ("verify", "pr"):
        files["verified.json"] = {
            "summary": {"verified": 1, "failed": 1, "not_fixed": 1},
            "results": [{"status": "verified", "issue_ids": ["i-fixed"]}, {"status": "failed", "issue_ids": ["i-failed"]}],
            "not_fixed": [{"status": "flagged", "issue_ids": ["i-human"]}]}
    if upto == "pr":
        (r / "pr.md").write_text("## Accessibility fixes by Ableo\n", encoding="utf-8")
    for name, data in files.items():
        (r / name).write_text(json.dumps(data), encoding="utf-8")


class ResultsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dirs = RunDirs(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_full_run(self):
        write_run(self.dirs)
        r = results.run_results(self.dirs)
        self.assertEqual(r["stage"], "pr")
        self.assertEqual(r["pages"]["paths"], ["/", "/about", "/blog"])  # the failed page is left out
        self.assertEqual((r["issues"]["found"], r["issues"]["located"], r["issues"]["ignored"]), (6, 4, 1))
        self.assertEqual(r["fixes"]["cost_usd"], 0.31)
        self.assertEqual(r["verification"]["verified"], 1)
        self.assertEqual(r["outcomes"], {"fixed": 1, "fix_failed": 1, "needs_human": 1, "not_located": 1,
                                         "ignored": 1, "open": 1})

    def test_each_issue_gets_its_outcome(self):
        write_run(self.dirs)
        got = {i["id"]: i for i in results.run_issues(self.dirs)}
        self.assertEqual({k: v["outcome"] for k, v in got.items()},
                         {"i-fixed": "fixed", "i-failed": "fix_failed", "i-human": "needs_human",
                          "i-lost": "not_located", "i-ignored": "ignored", "i-open": "open"})
        self.assertEqual((got["i-fixed"]["file"], got["i-fixed"]["line"]), ("src/Hero.tsx", 4))
        self.assertIsNone(got["i-lost"]["file"])
        self.assertIn(".ableo.yml", got["i-ignored"]["reason"])
        self.assertEqual(got["i-human"]["pages"], ["/about"])
        order = [i["impact"] for i in results.run_issues(self.dirs)]
        self.assertEqual(order, sorted(order, key=["critical", "serious", "moderate"].index))  # worst first

    def test_a_run_that_stopped_early(self):
        write_run(self.dirs, upto="locate")
        r = results.run_results(self.dirs)
        self.assertEqual(r["stage"], "locate")
        self.assertIsNone(r["fixes"])
        self.assertIsNone(r["verification"])
        self.assertFalse(r["pr_text"])
        self.assertEqual(r["outcomes"].get("open"), 4)  # the 4 located issues: never fixed
        self.assertIsNone(results.pr_text(self.dirs))

    def test_before_fixes_are_verified_only_flags_are_final(self):
        write_run(self.dirs, upto="fix")
        got = {i["id"]: i["outcome"] for i in results.run_issues(self.dirs)}
        self.assertEqual(got["i-human"], "needs_human")
        self.assertEqual(got["i-fixed"], "open")  # fixed by Claude but not verified yet: not "fixed"

    def test_nothing_yet(self):
        self.assertEqual(results.run_results(self.dirs)["stage"], None)
        self.assertEqual(results.run_issues(self.dirs), [])
        self.assertIsNone(results.log_tail(self.dirs, 10))

    def test_log_tail(self):
        write_run(self.dirs)
        self.assertEqual(results.log_tail(self.dirs, 2), "line 299\nline 300\n")


try:
    from tests.test_api import READY, ServiceTest
except ImportError:  # run on its own from the tests folder
    from test_api import READY, ServiceTest


@unittest.skipUnless(READY, "local Postgres + Redis not running: docker compose up -d")
class ResultsEndpointTests(ServiceTest):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self._data = os.environ.get("ABLEO_DATA_DIR")
        os.environ["ABLEO_DATA_DIR"] = self.tmp.name
        self.run = self.client.post("/runs", json={"repo": "acme/shop"}).json()
        write_run(run_dirs(self.run["id"]))

    def tearDown(self):
        if self._data is None:
            os.environ.pop("ABLEO_DATA_DIR", None)
        else:
            os.environ["ABLEO_DATA_DIR"] = self._data
        self.tmp.cleanup()

    def get(self, path: str):
        return self.client.get(f"/runs/{self.run['id']}{path}")

    def test_results(self):
        r = self.get("/results").json()
        self.assertEqual((r["run"]["id"], r["stage"], r["outcomes"]["fixed"]), (self.run["id"], "pr", 1))

    def test_issues_with_filter_and_paging(self):
        self.assertEqual(len(self.get("/issues").json()), 6)
        [human] = self.get("/issues?outcome=needs_human").json()
        self.assertEqual(human["file"], "src/Video.tsx")
        self.assertEqual(len(self.get("/issues?limit=2&offset=1").json()), 2)
        self.assertEqual(self.get("/issues?limit=0").status_code, 422)

    def test_log_and_pr(self):
        r = self.get("/log?lines=3")
        self.assertEqual((r.status_code, r.text), (200, "line 298\nline 299\nline 300\n"))
        r = self.get("/pr")
        self.assertTrue(r.headers["content-type"].startswith("text/markdown"))
        self.assertIn("Accessibility fixes", r.text)

    def test_unknown_run_and_missing_files(self):
        self.assertEqual(self.client.get("/runs/nope/results").status_code, 404)
        self.assertEqual(self.client.get("/runs/../../etc/issues").status_code, 404)
        other = self.client.post("/runs", json={"repo": "acme/other"}).json()  # no files yet
        self.assertEqual(self.client.get(f"/runs/{other['id']}/results").json()["stage"], None)
        self.assertEqual(self.client.get(f"/runs/{other['id']}/log").status_code, 404)
        self.assertEqual(self.client.get(f"/runs/{other['id']}/pr").status_code, 404)


if __name__ == "__main__":
    unittest.main()
