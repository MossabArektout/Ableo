"""Reporter tests: PR text and safety rules. No network: GitHub is faked."""

from __future__ import annotations

import contextlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from reporter.github import GitHubRepo, RepoInfo, ReportError, _hide, connect, parse_repo
from reporter.pr import commit_message, pr_body, pr_title

DIFF = "--- a/a.tsx\n+++ b/a.tsx\n@@ -1 +1 @@\n-<img>\n+<img alt=\"\">\n"
LOCATED = {"issues": [{"id": "i1", "rule": "image-alt", "impact": "critical", "help": "Images must have alt",
                       "wcag": ["1.1.1"], "html": "<img src=x>", "pages": ["http://localhost/"]},
                      {"id": "i2", "rule": "label", "impact": "critical", "help": "Labels", "wcag": [],
                       "html": "<input>", "pages": ["http://localhost/c"]}]}
VERIFY = {"results": [
    {"location": "a.tsx:1", "rules": ["image-alt"], "issue_ids": ["i1"], "status": "verified",
     "summary": "Added alt.", "review": False, "diff": DIFF, "attempts": [{}]},
    {"location": "b.tsx:3", "rules": ["label"], "issue_ids": ["i2"], "status": "failed",
     "reason": "The build failed:\nerror", "diff": ""}],
    "not_fixed": [{"location": "-", "rules": ["video-caption"], "status": "flagged",
                   "flag": {"reason": "Needs real captions."}}]}
SCAN = {"pages": [{"url": "http://localhost/", "ok": True}, {"url": "http://localhost/c", "ok": True}]}


class PrTextTests(unittest.TestCase):
    def test_body(self):
        body = pr_body(VERIFY, LOCATED, SCAN, {"by": "Claude", "cost_usd": 0.12})
        self.assertIn("found **2 issues**, and fixed **1**", body)
        self.assertIn("`a.tsx:1`: image-alt (critical, WCAG 1.1.1)", body)
        self.assertIn("```diff\n" + DIFF.strip(), body)
        self.assertIn("### Needs a human", body)
        self.assertIn("Needs real captions.", body)
        self.assertIn("`b.tsx:3` **label**: The build failed:", body)
        self.assertIn("$0.1200", body)

    def test_budget_skips_are_not_failures(self):
        v = {**VERIFY, "not_fixed": VERIFY["not_fixed"] + [
            {"location": "c.css:5", "rules": ["color-contrast"], "status": "failed",
             "error": "BudgetExceeded: budget reached: spent $0.4900 of $0.50"},
            {"location": "h.tsx:2", "rules": ["color-contrast"], "status": "flagged",
             "flag": {"reason": "Same."}},
            {"location": "h.tsx:2", "rules": ["color-contrast"], "status": "flagged",
             "flag": {"reason": "Same."}}]}
        body = pr_body(v, LOCATED, SCAN, {"by": "Claude", "cost_usd": 0.49})
        self.assertIn("| Fix failed verification (not in this PR) | 1 |", body)  # only b.tsx
        self.assertIn("| Not finished: Claude budget reached | 1 |", body)
        self.assertIn("### Not finished: budget reached", body)
        self.assertIn("- `c.css:5` **color-contrast**\n", body)
        self.assertIn("`h.tsx:2` **color-contrast**: Same. (×2)", body)  # duplicates grouped

    def test_partly_fixed_says_what_is_still_open(self):
        part = {**VERIFY["results"][0], "issue_ids": ["i1"], "open_issue_ids": ["i2"]}
        body = pr_body({**VERIFY, "results": [part]}, LOCATED, SCAN, {"by": "Claude", "cost_usd": 0.1})
        self.assertIn("fixed **1**", body)  # the open one is not counted
        self.assertIn("| Partly fixed (some issues still open) | 1 change(s), 1 issue(s) open |", body)
        self.assertIn("**1 still open** (not counted as fixed)", body)
        self.assertIn("  - label: `<input>` on `/c`", body)
        self.assertNotIn("issue gone, no new issues", body)

    def test_rejected_shows_the_reviewers_reason(self):
        v = {**VERIFY, "not_fixed": [{"location": "m.tsx:5", "rules": ["color-contrast"], "status": "rejected",
                                      "error": "Rejected by the reviewer: 4.5:1 is borderline."}]}
        body = pr_body(v, LOCATED, SCAN, {"by": "Claude", "cost_usd": 0.1})
        self.assertIn("| Rejected by the Reviewer (not in this PR) | 1 |", body)
        self.assertIn("### Rejected by the Reviewer", body)
        self.assertIn("- `m.tsx:5` **color-contrast**: 4.5:1 is borderline.", body)
        self.assertIn("| Fix failed verification (not in this PR) | 1 |", body)  # only b.tsx failed verifying

    def test_visual_warning_only_for_visible_changes(self):
        from reporter.pr import changes_look
        h = "--- a/x.tsx\n+++ b/x.tsx\n@@ -1 +1 @@\n-<h3 className=\"a\">{n}</h3>\n+<h2 className=\"a\">{n}</h2>\n"
        alt = "--- a/x.tsx\n+++ b/x.tsx\n@@ -1 +1 @@\n-<img src={a} />\n+<img src={a} alt=\"Logo\" />\n"
        cls = "--- a/x.tsx\n+++ b/x.tsx\n@@ -1 +1 @@\n-<a className=\"text-pink-500\">\n+<a className=\"text-pink-600\">\n"
        css = "--- a/c.css\n+++ b/c.css\n@@ -1 +1 @@\n-a { color: #999 }\n+a { color: #555 }\n"
        bare = "--- a/x.tsx\n+++ b/x.tsx\n@@ -1 +1 @@\n-<h3>{n}</h3>\n+<h2>{n}</h2>\n"  # tag styles may apply
        self.assertEqual([changes_look(d) for d in (h, alt, cls, css, bare)], [False, False, True, True, True])
        r = {**VERIFY["results"][0], "review": True, "diff": h}
        body = pr_body({**VERIFY, "results": [r]}, LOCATED, SCAN, {"by": "Claude", "cost_usd": 0.1})
        self.assertIn("| Please check visually | 0 |", body)
        self.assertNotIn("Please check visually:**", body)

    def test_needs_a_human_says_what_to_do(self):
        located = {"issues": LOCATED["issues"] + [
            {"id": f"s{n}", "rule": "scrollable-region-focusable", "html": "<pre class=\"language-js\">",
             "pages": [f"http://localhost/blog/p{n}"]} for n in (1, 2)]}
        v = {**VERIFY, "not_fixed": [{"location": "-", "rules": ["scrollable-region-focusable"], "issue_ids": [f"s{n}"],
                                      "status": "flagged", "flag": {"kind": "not_in_code",
                                                                    "reason": "no <pre> element in the code"}}
                                     for n in (1, 2)]}
        body = pr_body(v, located, SCAN, {"by": "Claude", "cost_usd": 0.1})
        self.assertIn("**scrollable-region-focusable**: 2 elements", body)
        self.assertIn("`/blog/p1`, `/blog/p2`", body)
        self.assertIn('tabindex=\"0\"', body)
        self.assertNotIn("`-`", body)

    def test_title_and_commit(self):
        self.assertEqual(pr_title(1), "Accessibility: fix 1 issue (verified by Ableo)")
        msg = commit_message([VERIFY["results"][0]])
        self.assertTrue(msg.startswith("fix(a11y): fix 1 accessibility issue\n"))
        self.assertIn("- a.tsx:1: image-alt", msg)


class SafetyTests(unittest.TestCase):
    def test_parse_repo(self):
        self.assertEqual(parse_repo("https://github.com/a/b.git"), ("a", "b"))
        self.assertEqual(parse_repo("a/b"), ("a", "b"))
        with self.assertRaises(ReportError):
            parse_repo("https://evil.com/a/b")

    def _fake(self, owner="me", push=True):
        repo = SimpleNamespace(owner=SimpleNamespace(login=owner), name="app", default_branch="main",
                               permissions=SimpleNamespace(push=push))
        gh = mock.MagicMock()
        gh.rest.users.get_authenticated.return_value.parsed_data.login = "me"
        gh.rest.users.get_authenticated.return_value.parsed_data.id = 42
        gh.rest.repos.get.return_value.parsed_data = repo
        return mock.patch("githubkit.GitHub", return_value=gh)

    def test_only_own_repos_with_push(self):
        with self._fake(owner="someone-else"), self.assertRaises(ReportError) as e:
            GitHubRepo("tok", "someone-else", "app")
        self.assertIn("only opens PRs on your own repos", str(e.exception))
        with self._fake(push=False), self.assertRaises(ReportError):
            GitHubRepo("tok", "me", "app")
        with self._fake():
            self.assertEqual(GitHubRepo("tok", "me", "app").info.default_branch, "main")

    def _app(self, full_name="acme/app", can_open_pr=True):
        """GitHub as seen by the App: one repo, and the bot's account."""
        from reporter.app_auth import InstallationToken
        owner, name = full_name.split("/")
        gh = mock.MagicMock()
        gh.rest.apps.list_repos_accessible_to_installation.return_value.parsed_data.repositories = [
            SimpleNamespace(full_name=full_name, owner=SimpleNamespace(login=owner), name=name, default_branch="dev")]
        gh.rest.users.get_by_username.return_value.parsed_data = SimpleNamespace(login="ableo[bot]", id=99)
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch("githubkit.GitHub", return_value=gh))
        stack.enter_context(mock.patch("reporter.app_auth.app_slug", return_value="ableo"))
        self.token = stack.enter_context(mock.patch(
            "reporter.app_auth.installation_token", return_value=InstallationToken("ghs_x", None, can_open_pr)))
        return stack

    def test_as_the_app(self):
        with self._app():
            gh = connect("Acme", "app", installation_id=7)
        self.token.assert_called_once_with(7, "app")  # a token for this one repo only
        self.assertEqual((gh.info.full_name, gh.info.default_branch, gh.info.user), ("acme/app", "dev", "ableo[bot]"))
        with self.assertRaises(ReportError):
            gh.push(Path("."), "dev")  # same branch rules as with a personal token
        with self._app("acme/app"), self.assertRaisesRegex(ReportError, "not installed on evil/app"):
            connect("evil", "app", installation_id=7)  # same repo name, other owner
        with self._app(can_open_pr=False), self.assertRaisesRegex(ReportError, "write access"):
            connect("acme", "app", installation_id=7)

    def test_the_app_commits_as_its_bot(self):
        with tempfile.TemporaryDirectory() as d:
            origin, clone = Path(d) / "origin", Path(d) / "clone"
            def git(cwd, *a):
                return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
            origin.mkdir()
            git(origin, "init", "-q", "-b", "dev")
            git(origin, "config", "user.email", "t@t"); git(origin, "config", "user.name", "t")
            (origin / "a.tsx").write_text("<img>\n")
            git(origin, "add", "."); git(origin, "commit", "-qm", "init")
            git(Path(d), "clone", "-q", str(origin), "clone")
            git(clone, "config", "user.email", "dev@pc"); git(clone, "config", "user.name", "dev")  # must not be used
            (Path(d) / "f.patch").write_text(DIFF)
            with self._app():
                gh = connect("acme", "app", installation_id=7)
            gh.commit_patch(clone, Path(d) / "f.patch", "ableo/a11y-test", "fix\n")
            self.assertEqual(git(clone, "log", "-1", "--format=%an %ae"),
                             "ableo[bot] 99+ableo[bot]@users.noreply.github.com")

    def test_never_touches_the_default_branch(self):
        with self._fake():
            gh = GitHubRepo("tok", "me", "app")
        for bad in ["main", "feature/x"]:
            with self.assertRaises(ReportError):
                gh.commit_patch(Path("."), Path("x.patch"), bad, "msg")
            with self.assertRaises(ReportError):
                gh.push(Path("."), bad)

    def test_token_hidden_in_errors(self):
        self.assertEqual(_hide("fatal: https://x:secret123@github.com", "secret123"), "fatal: https://x:***@github.com")

    def test_commit_on_new_branch_in_a_real_git_repo(self):
        with tempfile.TemporaryDirectory() as d:
            origin, clone = Path(d) / "origin", Path(d) / "clone"
            def git(cwd, *a):
                subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)
            origin.mkdir()
            git(origin, "init", "-q", "-b", "main")
            git(origin, "config", "user.email", "t@t"); git(origin, "config", "user.name", "t")
            (origin / "a.tsx").write_text("<img>\n")
            git(origin, "add", "."); git(origin, "commit", "-qm", "init")
            git(Path(d), "clone", "-q", str(origin), "clone")  # no author set: noreply is used
            patch = Path(d) / "f.patch"
            patch.write_text(DIFF)
            with self._fake():
                gh = GitHubRepo("tok", "me", "app")
            sha = gh.commit_patch(clone, patch, "ableo/a11y-test", "fix(a11y): test\n")
            self.assertEqual(len(sha), 40)
            author = subprocess.run(["git", "log", "-1", "--format=%ae"], cwd=clone, capture_output=True, text=True)
            if not subprocess.run(["git", "config", "--global", "user.email"], capture_output=True).stdout:
                self.assertEqual(author.stdout.strip(), "42+me@users.noreply.github.com")
            self.assertEqual((clone / "a.tsx").read_text(), '<img alt="">\n')
            gh.back_to_default(clone)
            self.assertEqual((clone / "a.tsx").read_text(), "<img>\n")  # main untouched

            # A patch that does not apply: error, and the clone is left clean on main.
            patch.write_text(DIFF.replace("<img>", "<video>"))
            with self.assertRaises(ReportError):
                gh.commit_patch(clone, patch, "ableo/a11y-bad", "x\n")
            branch = subprocess.run(["git", "branch", "--show-current"], cwd=clone, capture_output=True, text=True)
            self.assertEqual(branch.stdout.strip(), "main")
            status = subprocess.run(["git", "status", "--porcelain"], cwd=clone, capture_output=True, text=True)
            self.assertEqual(status.stdout, "")


if __name__ == "__main__":
    unittest.main()
