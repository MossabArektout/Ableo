"""Reviewer tests with a fake Claude: no API, no cost."""

from __future__ import annotations

import unittest
from pathlib import Path

from fixer.agent import FixResult
from fixer.workspace import Workspace
from reporter.pr import pr_body
from reviewer.agent import Reviewer, review_loop
from tests.test_fixer import FakeClient, edit, make_repo, reply, task, text, tool

ALT_EMPTY = ('<img src="/logo.svg" width={40} height={40} />', '<img src="/logo.svg" width={40} height={40} alt="" />')
ALT_BAD = ('<img src="/logo.svg" width={40} height={40} />', '<img src="/logo.svg" width={40} height={40} alt="image" />')


def submit(verdict, reason, suggestion=None):
    return tool("s", "submit_review", verdict=verdict, reason=reason, suggestion=suggestion)


class ReviewerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = make_repo()
        self.repo = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def diff(self, change):
        ws = Workspace(self.repo)
        ws.str_replace("components/Header.tsx", *change)
        return ws.diff()

    def fix(self, change, summary="Added alt."):
        return FixResult(location="components/Header.tsx:5", file="components/Header.tsx", line=5,
                         rules=["image-alt"], issue_ids=["i1"], status="fixed", summary=summary,
                         diff=self.diff(change))

    def test_approve_after_viewing_the_fixed_file(self):
        client = FakeClient(
            reply(edit("v", command="view", path="components/Header.tsx")),
            reply(submit("approve", "The brand name is right next to the logo, so alt=\"\" is correct.")),
        )
        r = Reviewer(client, self.repo).review(task(), self.diff(ALT_EMPTY), "Added alt.")
        self.assertEqual(r.verdict, "approve")
        req = client.requests[0]
        self.assertEqual({t["name"] for t in req["tools"]},
                         {"str_replace_based_edit_tool", "search_code", "check_contrast", "submit_review"})
        self.assertIn('alt=""', req["messages"][0]["content"])  # the diff is in the task
        viewed = client.requests[1]["messages"][-1]["content"][0]["content"]
        self.assertIn('alt=""', viewed)  # the reviewer sees the file WITH the fix
        self.assertNotIn('alt=""', (self.repo / "components/Header.tsx").read_text())  # disk untouched

    def test_reviewer_is_read_only(self):
        client = FakeClient(
            reply(edit("e", command="str_replace", path="components/Header.tsx", old_str="x", new_str="y")),
            reply(submit("approve", "ok")),
        )
        Reviewer(client, self.repo).review(task(), self.diff(ALT_EMPTY), "")
        result = client.requests[1]["messages"][-1]["content"][0]
        self.assertTrue(result["is_error"])
        self.assertIn("read-only", result["content"])

    def test_reject_then_fixer_tries_again_then_approve(self):
        client = FakeClient(
            reply(submit("reject", '"image" says nothing.', 'Use alt="" since the name is next to it.')),
            reply(submit("approve", "Correct now.")),
        )
        feedbacks = []

        def refix(t, feedback):
            feedbacks.append(feedback)
            return self.fix(ALT_EMPTY, "Used alt=\"\".")

        out = review_loop(task(), self.fix(ALT_BAD), Reviewer(client, self.repo), refix, max_rounds=2)
        self.assertEqual(out["status"], "fixed")
        self.assertIn('alt=""', out["diff"])
        self.assertEqual(out["reviewer"]["verdict"], "approve")
        self.assertEqual([x["verdict"] for x in out["review_rounds"]], ["reject", "approve"])
        self.assertIn('"image" says nothing.', feedbacks[0])  # the fixer is told why
        self.assertIn('alt="image"', feedbacks[0])  # and sees its old diff
        self.assertEqual(out["location"], "components/Header.tsx:5")

    def test_still_rejected_never_reaches_the_pr(self):
        client = FakeClient(reply(submit("reject", "bad")), reply(submit("reject", "still bad")))
        out = review_loop(task(), self.fix(ALT_BAD), Reviewer(client, self.repo),
                          lambda t, f: self.fix(ALT_BAD), max_rounds=1)
        self.assertEqual(out["status"], "rejected")
        self.assertEqual(out["diff"], "")
        self.assertIn("still bad", out["error"])

    def test_refix_out_of_budget_keeps_the_reviewers_reason(self):
        from types import SimpleNamespace
        client = FakeClient(reply(submit("reject", "4.5:1 is borderline and dark mode is not checked.")))
        broke = SimpleNamespace(status="failed", error="BudgetExceeded: budget reached: spent $0.98 of $1.00",
                                summary="", cost_usd=0.0, diff="")
        out = review_loop(task(), self.fix(ALT_BAD), Reviewer(client, self.repo), lambda t, f: broke, max_rounds=2)
        self.assertEqual(out["status"], "rejected")
        self.assertIn("4.5:1 is borderline", out["error"])  # the reviewer's words, not the budget error
        self.assertIn("the Claude budget ran out", out["error"])
        self.assertNotIn("BudgetExceeded", out["error"])
        self.assertEqual(out["reviewer"]["verdict"], "reject")

    def test_no_verdict_keeps_fix_but_marks_it(self):
        client = FakeClient(reply(text("Looks fine."), stop="end_turn"))
        out = review_loop(task(), self.fix(ALT_EMPTY), Reviewer(client, self.repo), None)
        self.assertEqual(out["status"], "fixed")
        self.assertEqual(out["reviewer"]["verdict"], "error")

    def test_auth_error_stops(self):
        class NoAuth:
            class beta:
                class messages:
                    @staticmethod
                    def create(**kw):
                        raise TypeError("Could not resolve authentication method")
        with self.assertRaises(TypeError):
            Reviewer(NoAuth, self.repo).review(task(), self.diff(ALT_EMPTY), "")

    def test_pr_shows_the_review(self):
        verify = {"results": [{"location": "a.tsx:1", "rules": ["image-alt"], "issue_ids": [], "status": "verified",
                               "diff": "x", "reviewer": {"verdict": "approve", "reason": "Good alt."}},
                              {"location": "b.tsx:1", "rules": ["label"], "issue_ids": [], "status": "verified",
                               "diff": "y"}], "not_fixed": []}
        body = pr_body(verify, {"issues": []}, {"pages": []}, {})
        self.assertIn("approved by the Reviewer agent: Good alt.", body)
        self.assertIn("no AI review was run", body)


if __name__ == "__main__":
    unittest.main()
