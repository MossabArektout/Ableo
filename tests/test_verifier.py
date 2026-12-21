"""Verifier tests. A fake build+scan and a fake Claude: fast, no API, no npm.

The real build + scan is covered by running `python -m verifier` on the test site.
"""

from __future__ import annotations

import difflib
import unittest
from types import SimpleNamespace

from verifier.patch import PatchError, apply, apply_all, parse
from verifier.sandbox import clean_log
from verifier.verify import Check, Verifier, page_paths

ORIGINAL = """<header>
  <img src="/logo.svg" />
  <span>Bloom</span>
  <a href="https://instagram.com"><svg /></a>
</header>
"""


def diff_of(old: str, new: str, rel: str = "x.tsx") -> str:
    after = ORIGINAL.replace(old, new)
    assert after != ORIGINAL
    return "".join(difflib.unified_diff(ORIGINAL.splitlines(True), after.splitlines(True),
                                        f"a/{rel}", f"b/{rel}"))


GOOD_IMG = diff_of('<img src="/logo.svg" />', '<img src="/logo.svg" alt="" />')
GOOD_LINK = diff_of('<a href="https://instagram.com">', '<a href="https://instagram.com" aria-label="Instagram">')
EMPTY_LINK = diff_of('<a href="https://instagram.com">', '<a href="https://instagram.com" aria-label="">')
BROKEN = diff_of("</header>", "</header")

IMG = {"id": "img1", "rule": "image-alt", "selector": "img", "html": "<img>", "help": "Images need alt"}
LINK = {"id": "link1", "rule": "link-name", "selector": "a", "html": "<a>", "help": "Links need text"}


class FakeSite:
    """Pretends to build and scan the page made from x.tsx."""

    def __init__(self):
        self.calls = 0

    def __call__(self, contents: dict[str, str]) -> Check:
        self.calls += 1
        text = contents.get("x.tsx", ORIGINAL)
        if "</header\n" in text or text.endswith("</header"):
            return Check(False, "Error: Expression expected at x.tsx:5")
        issues = {}
        if 'alt=""' not in text:
            issues["img1"] = IMG
        if 'aria-label=""' in text:
            issues["link2"] = {**LINK, "id": "link2", "html": '<a aria-label="">'}  # same element, changed
        elif 'aria-label="Instagram"' not in text:
            issues["link1"] = LINK
        if "NEWBUG" in text:
            issues["new1"] = {"id": "new1", "rule": "region", "selector": "div", "html": "<div>", "help": "x"}
        return Check(True, "ok", issues)


class ClashSite(FakeSite):
    """data-a and data-b are fine alone, but break the build together."""

    def __call__(self, contents):
        text = contents.get("x.tsx", ORIGINAL)
        if "data-a" in text and "data-b" in text:
            return Check(False, "Error: duplicate thing")
        return super().__call__(contents)


def fix(rule_issue: dict, diff: str) -> dict:
    return {"location": f"x.tsx:{2 if rule_issue is IMG else 4}", "file": "x.tsx",
            "line": 2 if rule_issue is IMG else 4, "rules": [rule_issue["rule"]],
            "issue_ids": [rule_issue["id"]], "status": "fixed", "summary": "", "diff": diff}


LOCATED = {"issues": [IMG, LINK], "locations": [
    {"file": "x.tsx", "line": 2, "issues": ["img1"], "rules": ["image-alt"]},
    {"file": "x.tsx", "line": 4, "issues": ["link1"], "rules": ["link-name"]}]}


class FakeClaude:
    """Retry fixer: returns the scripted diffs in order, and records the feedback."""

    def __init__(self, *diffs):
        self.diffs = list(diffs)
        self.feedback = []

    def __call__(self, task, feedback, base_contents=None):
        self.feedback.append(feedback)
        self.bases = getattr(self, "bases", []) + [base_contents]
        d = self.diffs.pop(0)
        if isinstance(d, Exception):
            raise d
        return SimpleNamespace(status="fixed", diff=d, summary="retried", cost_usd=0.01, error=None)


def verifier(site, claude=None, retries=2):
    return Verifier(site, lambda rel: ORIGINAL, LOCATED, retry_fixer=claude, max_retries=retries)


class VerifyTests(unittest.TestCase):
    def test_all_good_in_one_build(self):
        site = FakeSite()
        v = verifier(site)
        results = v.run([fix(IMG, GOOD_IMG), fix(LINK, GOOD_LINK)])
        self.assertEqual([r.status for r in results], ["verified", "verified"])
        self.assertEqual(site.calls, 2)  # baseline + one combined check: the fast path
        patch = v.combined_patch(results)
        self.assertIn('alt=""', patch)
        self.assertIn('aria-label="Instagram"', patch)

    def test_bad_fix_fails_good_fix_kept(self):
        results = verifier(FakeSite()).run([fix(IMG, GOOD_IMG), fix(LINK, EMPTY_LINK)])
        self.assertEqual([r.status for r in results], ["verified", "failed"])
        self.assertIn("still there", results[1].reason)
        self.assertEqual(results[1].diff, "")  # a failed fix is never in the patch

    def test_build_failure(self):
        results = verifier(FakeSite()).run([fix(IMG, BROKEN)])
        self.assertEqual(results[0].status, "failed")
        self.assertIn("Expression expected", results[0].reason)

    def test_retry_fixes_it_with_feedback(self):
        claude = FakeClaude(GOOD_LINK)
        results = verifier(FakeSite(), claude).run([fix(LINK, EMPTY_LINK)])
        r = results[0]
        self.assertEqual(r.status, "verified")
        self.assertEqual([a["source"] for a in r.attempts], ["fixer", "retry"])
        self.assertIn('aria-label=""', claude.feedback[0])  # Claude sees its previous diff...
        self.assertIn("still there", claude.feedback[0])  # ...and why it failed
        self.assertIn("Instagram", r.diff)
        self.assertEqual(r.retry_cost_usd, 0.01)

    def test_max_two_retries_then_reason(self):
        claude = FakeClaude(BROKEN, EMPTY_LINK, GOOD_LINK)
        r = verifier(FakeSite(), claude).run([fix(LINK, EMPTY_LINK)])[0]
        self.assertEqual(r.status, "failed")
        self.assertEqual(len(r.attempts), 3)  # first try + 2 retries
        self.assertIn("still there", r.reason)
        self.assertEqual(len(claude.diffs), 1)  # the third retry was never asked for

    def test_no_credentials_stops_retrying(self):
        claude = FakeClaude(RuntimeError("Could not resolve authentication method"))
        results = verifier(FakeSite(), claude).run([fix(IMG, BROKEN), fix(LINK, EMPTY_LINK)])
        self.assertEqual([r.status for r in results], ["failed", "failed"])
        self.assertIn("Claude is not available", results[1].reason)
        self.assertEqual(len(claude.feedback), 1)  # asked once, then stopped asking

    def test_fixes_that_clash_together(self):
        # Each fix passes alone, but together they produce a bug: the second one is the conflict.
        site = ClashSite()
        img_bad = diff_of('<img src="/logo.svg" />', '<img src="/logo.svg" alt="" data-a />')
        link_bad = diff_of('<a href="https://instagram.com">',
                           '<a href="https://instagram.com" aria-label="Instagram" data-b>')
        both = ORIGINAL.replace('<img src="/logo.svg" />', '<img src="/logo.svg" alt="" data-a />')
        merged = "".join(difflib.unified_diff(
            both.splitlines(True),
            both.replace('<a href="https://instagram.com">', '<a href="https://instagram.com" aria-label="Instagram">')
            .splitlines(True), "a/x.tsx", "b/x.tsx"))
        claude = FakeClaude(merged)
        v = verifier(site, claude)
        results = v.run([fix(IMG, img_bad), fix(LINK, link_bad)])
        self.assertEqual([r.status for r in results], ["verified", "verified"])
        self.assertEqual(v.final_check["ok"], False)
        self.assertEqual(v.final_check["conflicts"], [])  # the retry solved it
        self.assertIn("Together with the fixes at x.tsx:2", claude.feedback[0])
        self.assertIn("data-a", claude.bases[0]["x.tsx"])  # Claude starts from the kept fix
        patch = v.combined_patch(results)
        self.assertIn("data-a", patch)
        self.assertNotIn("data-b", patch)
        self.assertIn('aria-label="Instagram"', patch)

    def test_clash_without_claude_drops_the_second_fix(self):
        img_bad = diff_of('<img src="/logo.svg" />', '<img src="/logo.svg" alt="" data-a />')
        link_bad = diff_of('<a href="https://instagram.com">',
                           '<a href="https://instagram.com" aria-label="Instagram" data-b>')
        v = verifier(ClashSite())
        results = v.run([fix(IMG, img_bad), fix(LINK, link_bad)])
        self.assertEqual([r.status for r in results], ["verified", "failed"])
        self.assertIn("Together with the fixes at x.tsx:2", results[1].reason)
        self.assertEqual(v.final_check["conflicts"], ["x.tsx:4"])
        self.assertNotIn("data-b", v.combined_patch(results))

    def test_new_issue_fails_the_fix(self):
        bad = diff_of("<span>Bloom</span>", "<span>Bloom</span><div>NEWBUG</div>")
        r = verifier(FakeSite()).run([{**fix(IMG, GOOD_IMG), "diff": GOOD_IMG + bad.replace("--- a/x.tsx\n+++ b/x.tsx\n", "")}])[0]
        self.assertEqual(r.status, "failed")
        self.assertIn("New issue: region", r.reason)

    def test_project_that_does_not_build_stops(self):
        site = lambda contents: Check(False, "boom")
        with self.assertRaises(RuntimeError):
            verifier(site).run([fix(IMG, GOOD_IMG)])


    def test_same_failure_twice_stops_retrying(self):
        claude = FakeClaude(EMPTY_LINK, GOOD_LINK)
        r = verifier(FakeSite(), claude).run([fix(LINK, EMPTY_LINK)])[0]
        self.assertEqual(r.status, "failed")
        self.assertEqual(len(r.attempts), 2)  # first try + 1 retry that failed the same way
        self.assertEqual(len(claude.diffs), 1)  # the 2nd retry was never asked for


MANY = [{"id": f"p{i}", "rule": "color-contrast", "selector": f"a.p{i}", "html": f"<a class=p{i}>",
         "help": "Contrast", "pages": ["http://localhost/blog"]} for i in range(1, 6)]
MANY_LOCATED = {"issues": MANY, "locations": [{"file": "x.tsx", "line": 3, "issues": [i["id"] for i in MANY],
                                               "rules": ["color-contrast"]}]}
DARKER = diff_of("<span>Bloom</span>", "<span>DARKER</span>")
DARKER_NEWBUG = diff_of("<span>Bloom</span>", "<span>DARKER NEWBUG</span>")


class PartialSite(FakeSite):
    """5 contrast issues; DARKER fixes 4 of them (p5 stays)."""

    def __call__(self, contents):
        self.calls += 1
        text = contents.get("x.tsx", ORIGINAL)
        issues = {i["id"]: i for i in MANY if "DARKER" not in text or i["id"] == "p5"}
        if "NEWBUG" in text:
            issues["new1"] = {"id": "new1", "rule": "region", "selector": "div", "html": "<div>", "help": "x"}
        return Check(True, "ok", issues)


class PartialTests(unittest.TestCase):
    def _run(self, diff):
        v = Verifier(PartialSite(), lambda rel: ORIGINAL, MANY_LOCATED, retry_fixer=None)
        f = {"location": "x.tsx:3", "file": "x.tsx", "line": 3, "rules": ["color-contrast"],
             "issue_ids": [i["id"] for i in MANY], "status": "fixed", "summary": "", "diff": diff}
        return v, v.run([f])[0]

    def test_most_issues_gone_is_kept_as_partly_fixed(self):
        v, r = self._run(DARKER)
        self.assertEqual(r.status, "verified")
        self.assertEqual(r.issue_ids, ["p1", "p2", "p3", "p4"])  # only what is really gone counts
        self.assertEqual(r.open_issue_ids, ["p5"])
        self.assertIn("DARKER", v.combined_patch([r]))
        self.assertIn("Partly fixed", r.reason)

    def test_a_new_issue_is_never_kept(self):
        _, r = self._run(DARKER_NEWBUG)
        self.assertEqual(r.status, "failed")
        self.assertEqual(r.diff, "")

    def test_too_much_left_is_not_kept(self):
        import verifier.verify as vv
        old, vv.PARTIAL_MIN = vv.PARTIAL_MIN, 0.9  # 4 of 5 = 80% < 90%
        try:
            _, r = self._run(DARKER)
        finally:
            vv.PARTIAL_MIN = old
        self.assertEqual(r.status, "failed")


class PatchTests(unittest.TestCase):
    def test_apply_exact_shifted_and_crlf(self):
        fp = parse(GOOD_IMG)[0]
        self.assertEqual(apply(ORIGINAL, fp), ORIGINAL.replace(" />\n  <span", ' alt="" />\n  <span'))
        shifted = "// top\n// top\n" + ORIGINAL
        self.assertIn('alt=""', apply(shifted, fp))
        crlf = apply(ORIGINAL.replace("\n", "\r\n"), fp)
        self.assertIn('alt="" />\r\n', crlf)

    def test_fixes_next_to_each_other(self):
        # Both diffs were made from the original; applied one after the other they still fit (fuzz).
        out = apply_all({"x.tsx": ORIGINAL}, [GOOD_IMG, GOOD_LINK])["x.tsx"]
        self.assertIn('alt=""', out)
        self.assertIn('aria-label="Instagram"', out)

    def test_wrong_patch_is_refused(self):
        with self.assertRaises(PatchError):
            apply("something else entirely\n", parse(GOOD_IMG)[0])

    def test_new_file(self):
        d = "".join(difflib.unified_diff([], ["a\n"], "/dev/null", "b/new.tsx"))
        self.assertEqual(apply_all({}, [d]), {"new.tsx": "a\n"})


class HelperTests(unittest.TestCase):
    def test_page_paths(self):
        report = {"pages": [{"url": "http://localhost:3000/", "ok": True},
                            {"url": "http://localhost:3000/cart", "ok": False},
                            {"url": "http://localhost:3000/contact?x=1", "ok": True}]}
        self.assertEqual(page_paths(report), ["/", "/contact?x=1"])

    def test_clean_log(self):
        from pathlib import Path
        d = Path("C:/tmp/ableo-verify-x")
        log = ("\x1b[32m▲ Next.js\x1b[0m\nCreating build\n> Build error occurred\n"
               f"./components/A.tsx:3 Error: bad\n    at foo ({d}/node_modules/x.js:1)\n")
        out = clean_log(log, d)
        self.assertTrue(out.startswith("> Build error occurred"))
        self.assertNotIn("\x1b", out)
        self.assertNotIn(" at foo", out)


if __name__ == "__main__":
    unittest.main()
