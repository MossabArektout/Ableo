"""Orchestrator tests with a fake Claude: planning, plan checks, lanes, parallel runs."""

from __future__ import annotations

import time
import unittest
from pathlib import Path

from fixer.agent import Fixer, Task
from orchestrator.agent import (MAX_GROUP, Group, Planner, lanes, merge, run_plan, simple_plan, task_ids,
                                validate_plan)
from tests.test_fixer import POLICY, FakeClient, edit, make_repo, reply, text, tool


def mk_task(file: str, line: int, rule: str = "image-alt", iid: str | None = None) -> Task:
    issue = {"id": iid or f"{file}:{line}", "rule": rule, "impact": "critical", "help": "h", "html": "<img>",
             "pages": ["http://x/"], "source": {"status": "found", "file": file, "line": line, "confidence": "high"}}
    return Task({"file": file, "line": line, "issues": [issue["id"]], "rules": [rule]}, [issue], False)


class PlanChecks(unittest.TestCase):
    def setUp(self):
        self.tasks = task_ids([mk_task("a.tsx", 1), mk_task("a.tsx", 2), mk_task("b.tsx", 1), mk_task("c.tsx", 1)])

    def test_bad_plans_are_corrected(self):
        raw = {"groups": [{"name": "A", "task_ids": ["T1", "T2", "T99"], "reason": "same file"},
                          {"name": "dup", "task_ids": ["T2", "T3"], "reason": ""}],
               "skip": [{"task_id": "T1", "reason": "already grouped"}]}
        plan = validate_plan(raw, self.tasks)
        self.assertEqual([g.task_ids for g in plan.groups], [["T1", "T2"], ["T3"], ["T4"]])  # T4 was missing
        self.assertEqual(plan.skip, [])  # T1 can't be grouped AND skipped
        self.assertTrue(any("T99" in n for n in plan.notes))
        self.assertTrue(any("T4 was missing" in n for n in plan.notes))

    def test_skip_and_big_groups(self):
        many = task_ids([mk_task("a.tsx", n) for n in range(1, 12)])
        raw = {"groups": [{"name": "All", "task_ids": [f"T{n}" for n in range(1, 11)], "reason": "r"}],
               "skip": [{"task_id": "T11", "reason": "CMS content"}]}
        plan = validate_plan(raw, many)
        self.assertEqual([len(g.task_ids) for g in plan.groups], [MAX_GROUP, 10 - MAX_GROUP])
        self.assertEqual(plan.skip, [{"task_id": "T11", "reason": "CMS content"}])

    def test_lanes_never_share_a_file(self):
        groups = [Group("a1", ["T1"]), Group("b", ["T3"]), Group("a2", ["T2"]), Group("c", ["T4"])]
        self.assertEqual([[g.name for g in lane] for lane in lanes(groups, self.tasks)],
                         [["a1", "a2"], ["b"], ["c"]])
        # A group that touches a.tsx AND b.tsx joins their lanes.
        groups = [Group("a1", ["T1"]), Group("b", ["T3"]), Group("ab", ["T2"]), Group("c", ["T4"])]
        tasks = dict(self.tasks)
        t2 = tasks["T2"]
        tasks["T2"] = Task(t2.location, t2.issues + mk_task("b.tsx", 9).issues, False)
        self.assertEqual([[g.name for g in lane] for lane in lanes(groups, tasks)], [["a1", "b", "ab"], ["c"]])

    def test_group_becomes_one_fixer_task(self):
        t = merge(Group("Form", ["T1", "T3"], "same form"), self.tasks)
        self.assertEqual(t.locations, ["a.tsx:1", "b.tsx:1"])
        from fixer.prompts import build_task
        prompt = build_task(t.location, t.issues, POLICY, note=t.note)
        self.assertIn("This task is a GROUP. It also covers: b.tsx:1", prompt)
        self.assertIn("Why these are together: same form", prompt)


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = make_repo()
        self.tasks = task_ids([mk_task("components/Header.tsx", 5), mk_task("components/Crlf.tsx", 2)])

    def tearDown(self):
        self.tmp.cleanup()

    def test_claude_plans(self):
        client = FakeClient(
            reply(edit("v", command="view", path="components/Header.tsx")),
            reply(tool("p", "submit_plan", groups=[{"name": "Images", "task_ids": ["T1", "T2"], "reason": "both img"}],
                       skip=[])),
        )
        plan = Planner(client, Path(self.tmp.name)).plan(self.tasks)
        self.assertEqual(plan.source, "claude")
        self.assertEqual([g.name for g in plan.groups], ["Images"])
        self.assertIn("T1: components/Header.tsx:5", client.requests[0]["messages"][0]["content"])
        self.assertGreater(plan.cost_usd, 0)

    def test_failed_plan_falls_back(self):
        plan = Planner(FakeClient(reply(text("hmm"), stop="end_turn")), Path(self.tmp.name)).plan(self.tasks)
        self.assertEqual(len(plan.groups), 2)
        self.assertIn("used the simple plan", plan.notes[-1])


class SmartFake:
    """A fake fixer Claude that works in parallel: edits based on the task, then ends. Each call takes 0.2s."""

    EDITS = {"components/Header.tsx, line 5": ("height={40} />", 'height={40} alt="" />'),
             "components/Header.tsx, line 6": ("<span>Bloom Coffee</span>", "<span>Bloom Coffee Co</span>"),
             "components/Crlf.tsx, line 2": ('<img src="/a.png" />', '<img src="/a.png" alt="" />')}

    def __init__(self, fail_auth=False):
        self.fail_auth = fail_auth
        from types import SimpleNamespace
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        time.sleep(0.2)
        if self.fail_auth:
            raise TypeError("Could not resolve authentication method")
        msgs = kw["messages"]
        first = msgs[0]["content"]
        if len(msgs) == 1:
            key = next(k for k in self.EDITS if k in first)
            old, new = self.EDITS[key]
            path = key.split(",")[0]
            return reply(edit("e", command="str_replace", path=path, old_str=old, new_str=new))
        return reply(text("Done."), stop="end_turn")


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = make_repo()
        self.repo = Path(self.tmp.name)
        self.tasks = task_ids([mk_task("components/Header.tsx", 5), mk_task("components/Crlf.tsx", 2),
                               mk_task("components/Header.tsx", 6)])

    def tearDown(self):
        self.tmp.cleanup()

    def test_lanes_run_in_parallel_and_diffs_chain(self):
        client = SmartFake()
        t0 = time.monotonic()
        results = run_plan(simple_plan(self.tasks), self.tasks, lambda ws: Fixer(client, ws, POLICY), self.repo,
                           workers=4, log=lambda m: None)
        took = time.monotonic() - t0
        self.assertEqual([r.status for r in results], ["fixed", "fixed", "fixed"])
        # Header lane: 2 groups x 2 calls = 0.8s; Crlf lane runs at the same time. Sequential would be 1.2s.
        self.assertLess(took, 1.1)
        # Both Header fixes chain: applied in order they give a file with both changes.
        from verifier.patch import apply_all
        header = (self.repo / "components/Header.tsx").read_text()
        out = apply_all({"components/Header.tsx": header}, [r.diff for r in results if r.file.endswith("Header.tsx")])
        self.assertIn('alt=""', out["components/Header.tsx"])
        self.assertIn("Bloom Coffee Co", out["components/Header.tsx"])
        self.assertNotIn('alt=""', header)  # the repo is untouched

    def test_missing_credentials_stop_everything(self):
        with self.assertRaises(TypeError):
            run_plan(simple_plan(self.tasks), self.tasks, lambda ws: Fixer(SmartFake(True), ws, POLICY),
                     self.repo, log=lambda m: None)


if __name__ == "__main__":
    unittest.main()
