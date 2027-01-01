"""Money for second attempts: their own share, and never started if it can't be finished. No Claude call."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import reviewer.__main__ as cli
from fixer.agent import FixResult
from fixer.budget import BUDGET, RETRY_SHARE, REVIEW_SHARE, Budget, BudgetExceeded, set_limit
from reviewer.agent import Review

MODEL = "claude-sonnet-5-5"  # $2 per 1M input tokens


def spend(usd: float, calls: int, budget: Budget = BUDGET) -> None:
    for _ in range(calls):
        usage = SimpleNamespace(input_tokens=round(usd / calls / 2e-6), output_tokens=0)
        budget.call(MODEL, lambda: time.sleep(0.002) or SimpleNamespace(usage=usage))


class TicketTests(unittest.TestCase):
    def test_reserved_money_is_safe_from_other_calls(self):
        b = Budget(1.0)
        spend(0.1, 1, b)
        with b.ticket(0.8) as ok:
            self.assertTrue(ok)
            refused = []

            def other():
                try:
                    spend(0.1, 1, b)
                except BudgetExceeded:
                    refused.append(1)
            t = threading.Thread(target=other)
            t.start()
            t.join()
            self.assertEqual(refused, [1])
            spend(0.7, 7, b)  # the owner can use its money
        self.assertAlmostEqual(b.spent_usd, 0.8)
        self.assertAlmostEqual(b.reserved_usd, 0)
        spend(0.05, 1, b)  # what the ticket did not use is free again

    def test_too_expensive_never_starts(self):
        b = Budget(1.0)
        with b.ticket(1.2) as ok:
            self.assertFalse(ok)
        self.assertTrue(b.reached)
        with Budget(None).ticket(100) as ok:
            self.assertTrue(ok)  # no limit

    def test_waits_for_a_running_attempt_that_may_cost_less(self):
        b = Budget(1.0)
        started, go, got = threading.Event(), threading.Event(), []

        def first():
            with b.ticket(0.7):
                started.set()
                go.wait(5)  # finishes without spending

        def second():
            with b.ticket(0.6) as ok:
                got.append(ok)
        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        threads[0].start()
        started.wait(5)
        threads[1].start()
        time.sleep(0.05)
        self.assertEqual(got, [])  # waiting, not refused
        go.set()
        for t in threads:
            t.join(5)
        self.assertEqual(got, [True])

    def test_a_failed_call_gives_the_money_back(self):
        b = Budget(1.0)
        spend(0.1, 1, b)
        with b.ticket(0.5):
            with self.assertRaises(ValueError):
                b.call(MODEL, lambda: int("x"))
            self.assertAlmostEqual(b._tickets[0].left, 0.5)
        self.assertAlmostEqual(b.reserved_usd, 0)
        self.assertEqual(b._tickets, [])


# The first real run ($1, Sonnet): place, issues, cost of the fix, cost of its review, verdict
REAL = [("app/Main.tsx", 30, 0.104, 0.044, "reject"), ("components/Link.tsx", 60, 0.185, 0.100, "reject"),
        ("components/Footer.tsx", 90, 0.060, 0.040, "reject"), ("css/prism.css", 32, 0.048, 0.032, "approve"),
        ("layouts/AuthorLayout.tsx", 1, 0.018, 0.014, "approve")]


class ReviewStepTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(set_limit, None)

    def run_reviewer(self, limit: float, spent: float, *extra, places=REAL, refix_factor=1.1):
        """The real command line, with a fake Reviewer and Fixer that spend like the real ones."""
        set_limit(limit)
        spend(spent, 28)
        by_file = {p[0]: p for p in places}
        events: list[tuple[str, str]] = []

        class FakeReviewer:
            def __init__(self, *a, **k): pass

            def review(self, task, diff, summary):
                name, _, _, cost, verdict = by_file[task.location["file"]]
                before = "2nd" if diff == "new" else "1st"
                try:
                    spend(cost, 3)
                except BudgetExceeded as exc:
                    events.append((f"{before} review refused", name))
                    return Review("error", f"BudgetExceeded: {exc}")
                events.append((f"{before} review", name))
                return Review("approve" if diff == "new" else verdict, "why", cost_usd=cost)

        class FakeFixer:
            def __init__(self, *a, **k): pass

            def fix(self, task, feedback):
                name, _, cost, _, _ = by_file[task.location["file"]]
                r = FixResult(name, name, 1, [], [], "fixed", diff="new", cost_usd=cost * refix_factor)
                events.append(("refix started", name))
                try:
                    spend(cost * refix_factor, 6)
                except BudgetExceeded as exc:
                    events.append(("refix died halfway", name))
                    r.status, r.error, r.diff = "failed", f"BudgetExceeded: {exc}", ""
                return r

        results = [{"location": f"{n}:1", "file": n, "line": 1, "rules": ["r"], "issue_ids": [f"{n}{i}" for i in range(k)],
                    "status": "fixed", "diff": "old", "review": False, "cost_usd": cost} for n, k, cost, _, _ in places]
        with tempfile.TemporaryDirectory() as d:
            fixes, located = Path(d) / "fixes.json", Path(d) / "located.json"
            fixes.write_text(json.dumps({"results": results}), encoding="utf-8")
            located.write_text("{}", encoding="utf-8")
            with mock.patch.object(cli, "Reviewer", FakeReviewer), mock.patch.object(cli, "Fixer", FakeFixer), \
                    mock.patch.object(cli, "Workspace"), mock.patch("anthropic.Anthropic"), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main([str(fixes), "--repo", d, "--located", str(located), *extra]), 0)
            out = json.loads((Path(d) / "reviewed.json").read_text(encoding="utf-8"))["results"]
        return {r["file"]: r for r in out}, events

    def test_replay_of_the_first_real_run(self):
        """Then: 3 second attempts started together and all died halfway. Now: each one that starts ends."""
        out, events = self.run_reviewer(1.0, 0.4288)
        kinds = [k for k, _ in events]
        self.assertNotIn("refix died halfway", kinds)
        self.assertNotIn("2nd review refused", kinds)
        self.assertEqual(kinds[:5], ["1st review"] * 5)  # all first reviews come before any second attempt
        fixed = [n for n, r in out.items() if r["status"] == "fixed"]
        self.assertIn("components/Footer.tsx", fixed)  # most issues: goes first
        self.assertGreaterEqual(len(fixed), 3)  # was 2
        for r in out.values():
            if r["status"] == "rejected":  # never started: say why, with the reviewer's reason
                self.assertIn("Rejected by the reviewer: why", r["error"])
                self.assertIn("the Claude budget ran out", r["error"])
        self.assertLessEqual(BUDGET.spent_usd, 1.0)

    def test_reviews_cannot_use_the_second_attempts_money(self):
        """Expensive reviews stop at 80%; a second attempt still happens, then the late reviews get the rest."""
        places = [("a", 5, 0.02, 0.02, "reject")] + [(f"b{n}", 1, 0.02, 0.09, "approve") for n in range(6)]
        out, events = self.run_reviewer(1.0, 0.5, "--workers", "1", places=places)
        first_refused = events.index(next(e for e in events if e[0] == "1st review refused"))
        self.assertLess(first_refused, events.index(("refix started", "a")))
        self.assertEqual((out["a"]["status"], out["a"]["reviewer"]["verdict"]), ("fixed", "approve"))
        late = [n for k, n in events[events.index(("2nd review", "a")):] if k == "1st review"]
        self.assertTrue(late)  # refused at first, reviewed later
        self.assertEqual(out[late[0]]["reviewer"]["verdict"], "approve")

    def test_no_limit_redoes_everything(self):
        out, _ = self.run_reviewer(None, 0.1)
        self.assertEqual({r["status"] for r in out.values()}, {"fixed"})

    def test_only_judging_never_fixes_again(self):
        out, events = self.run_reviewer(1.0, 0.4, "--no-refix")
        self.assertEqual({k for k, _ in events}, {"1st review"})
        self.assertEqual(sum(r["status"] == "rejected" for r in out.values()), 3)


class PipelineTests(unittest.TestCase):
    def test_the_fixers_share(self):
        from pipeline import graph
        self.addCleanup(set_limit, None)
        for no_review, share in ((False, 1 - REVIEW_SHARE - RETRY_SHARE), (True, 1 - RETRY_SHARE)):
            with tempfile.TemporaryDirectory() as d, mock.patch.object(graph, "run"), \
                    contextlib.redirect_stdout(io.StringIO()):
                set_limit(2.0)
                graph.fix({"options": {"workers": 1, "no_review": no_review}, "results": d, "clone": d})
            self.assertAlmostEqual(BUDGET.cap_usd, 2.0 * share)


if __name__ == "__main__":
    unittest.main()
