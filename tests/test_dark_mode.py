"""Dark mode: real scans of small pages (needs Chromium), no Claude call."""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import tempfile
import unittest
from pathlib import Path

from fixer.config import ConfigError, parse_config
from locator.css import find_color_decl, parse_css
from mcp_server.server import compare
from reporter.pr import pr_body
from scanner import ScanOptions, issue_key, scan
from scanner.scan import dark_mode_text
from tests.test_mcp_server import chromium_ready
from verifier.sandbox import serve_static
from verifier.verify import Check, SiteChecker, Verifier

LIGHT = "body { background: #fff; color: #222 } "
DARK_BAD = "{ background: #111; color: #333 }"  # dark grey on black


def page(css: str, body: str = "<p>Some text</p>", script: str = "") -> str:
    return (f'<!doctype html>\n<html lang="en"><head><title>T</title><style>\n{css}\n</style></head>\n'
            f"<body><main><h1>Title</h1>{body}</main><script>{script}</script></body></html>\n")


@contextlib.contextmanager
def site(**pages: str):
    with tempfile.TemporaryDirectory() as d:
        for name, html in pages.items():
            (Path(d) / f"{name}.html").write_text(html, encoding="utf-8")
        with serve_static(Path(d)) as url:
            yield url


def run(html: str, **options) -> dict:
    with site(index=html) as url:
        return asyncio.run(scan([url], ScanOptions(**options)))


def themes(report: dict) -> set[str]:
    return {i["theme"] for i in report["issues"] if i["rule"] == "color-contrast"}


@unittest.skipUnless(chromium_ready(), "Chromium not installed: playwright install chromium")
class ScanTests(unittest.TestCase):
    def test_the_usual_ways_to_turn_dark(self):
        for css in (f".dark body {DARK_BAD}", f'[data-theme="dark"] body {DARK_BAD}',
                    f'[data-bs-theme="dark"] body {DARK_BAD}',
                    f"@media (prefers-color-scheme: dark) {{ body {DARK_BAD} }}"):
            with self.subTest(css):
                report = run(page(LIGHT + css))
                self.assertEqual(themes(report), {"dark"})
                self.assertEqual(dark_mode_text(report), "tested on every page")
                self.assertEqual(report["summary"]["dark_mode"],
                                 {"pages_tested": 1, "issues": report["summary"]["issues"]})

    def test_no_dark_mode_is_not_a_pass(self):
        report = run(page(LIGHT))
        self.assertEqual(report["pages"][0]["dark"], {"tested": False, "reason": "the page did not change"})
        self.assertEqual(dark_mode_text(report), "not tested (the page did not change)")

    def test_turned_off(self):
        report = run(page(LIGHT + f".dark body {DARK_BAD}"), dark=False)
        self.assertEqual((themes(report), report["pages"][0]["dark"]["tested"]), (set(), False))

    def test_other_rules_are_not_reported_twice(self):
        report = run(page(LIGHT + ".dark body { background: #111; color: #eee }", '<img src="a.png">'))
        self.assertEqual([(i["rule"], i["theme"]) for i in report["issues"]], [("image-alt", "light")])

    def test_slow_transitions_do_not_blur_the_colors(self):
        report = run(page(LIGHT + "* { transition: all 5s } .dark body { background: #111; color: #eee }"))
        self.assertTrue(report["pages"][0]["dark"]["tested"])
        self.assertEqual(themes(report), set())

    def test_the_browsers_own_dark_background(self):
        """White text on the browser's dark page: axe alone would call it white on white."""
        report = run(page(":root { color-scheme: light dark }"))
        self.assertTrue(report["pages"][0]["dark"]["tested"])
        self.assertEqual(themes(report), set())

    def test_a_custom_button_that_saves_its_choice(self):
        css = LIGHT + f".night body {DARK_BAD} #t {{ color: #000; background: #fff }} #t:hover {{ color: #00f }}"
        script = ("const r = document.documentElement, on = () => r.classList.add('night');"
                  "if (localStorage.night) on(); addEventListener('storage', on);"
                  "document.querySelector('#t').onclick = () => { localStorage.night = 1; on() }")
        html = page(css, '<p>Some text</p><button id="t">Theme</button>', script)
        with site(index=html, b=html, c=html) as url:
            urls = [url, url + "/b", url + "/c"]
            plain = asyncio.run(scan(urls))
            clicked = asyncio.run(scan(urls, ScanOptions(dark_toggle="#t")))
            one_by_one = asyncio.run(scan(urls, ScanOptions(dark_toggle="#t", concurrency=1)))
        self.assertEqual(dark_mode_text(plain), "not tested (the page did not change)")
        for report in (clicked, one_by_one):
            self.assertEqual(themes(report), {"dark"})  # the saved choice never leaks into a light check
            self.assertEqual(report["summary"]["dark_mode"]["pages_tested"], 3)

    def test_a_button_that_is_missing_or_does_nothing(self):
        html = page(LIGHT, '<button id="t" onclick="this.style.color=\'red\'">Theme</button>')
        self.assertEqual(run(html, dark_toggle="#t")["pages"][0]["dark"]["reason"], "the page did not change")
        self.assertIn("no element matches", run(html, dark_toggle="#no", settle_timeout_s=1)["pages"][0]["dark"]["reason"])
        bad = run(html, dark_toggle="##", retries=0)["pages"][0]
        self.assertTrue(bad["ok"])  # the light check still counts
        self.assertIn("error", bad["dark"]["reason"])

    def test_the_verifier_rejects_a_fix_that_breaks_dark_mode(self):
        """The bug a reader asked about: darker text passes in light mode and disappears in dark mode."""
        before = page("body { background: #fff }\np { color: #999 }\n.dark body { background: #111 } .dark h1 { color: #eee }")

        class Folder:  # a sandbox without a build
            def set_files(self, contents):
                self.html = contents.get("index.html", before)

            def build(self):
                return True, ""

            @contextlib.contextmanager
            def serve(self):
                with site(index=self.html) as url:
                    yield url

        base = run(before)
        self.assertEqual(themes(base), {"light"})  # #999 is fine on black
        found = base["issues"][0]

        def judge(new: str):
            after = before.replace("p { color: #999 }", new)
            diff = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                                "a/index.html", "b/index.html"))
            fix = {"location": "index.html:4", "file": "index.html", "line": 4, "rules": [found["rule"]],
                   "issue_ids": [found["id"]], "diff": diff}
            v = Verifier(SiteChecker(Folder(), ["/"], base["options"]), lambda rel: before, {"issues": [found]})
            return v.run([fix])[0]

        bad = judge("p { color: #444 }")
        self.assertEqual(bad.status, "failed")
        self.assertIn("New issue: color-contrast in DARK mode", bad.reason)
        self.assertEqual(judge("p { color: #444 } .dark p { color: #999 }").status, "verified")


class NoBrowserTests(unittest.TestCase):
    def test_light_ids_did_not_change(self):
        key = issue_key("violation", "color-contrast", "<p>", 0)
        self.assertEqual(key, issue_key("violation", "color-contrast", "<p>", 0, "light"))
        self.assertNotEqual(key, issue_key("violation", "color-contrast", "<p>", 0, "dark"))

    def test_breaking_dark_is_never_a_partial_fix(self):
        """5 of 5 light issues gone, 1 new dark issue on one of the same elements: not "80% fixed"."""
        light = {f"l{n}": {"id": f"l{n}", "rule": "color-contrast", "selector": f"p{n}"} for n in range(5)}
        dark = {"d0": {"id": "d0", "rule": "color-contrast", "selector": "p0", "theme": "dark"}}
        r = self.verify(lambda c: Check(True, issues=dark if c else light), light)
        self.assertEqual(r.status, "failed")

    def test_dark_mode_must_still_work_after_the_fix(self):
        light = {"l": {"id": "l", "rule": "color-contrast", "selector": "p"}}
        r = self.verify(lambda c: Check(True) if c else Check(True, issues=light, dark_pages={"/a"}), light)
        self.assertEqual(r.status, "failed")
        self.assertIn("dark mode no longer works on /a", r.reason)

    def verify(self, check, issues):
        diff = "--- a/x.css\n+++ b/x.css\n@@ -1 +1 @@\n-a\n+b\n"
        v = Verifier(check, lambda rel: "a\n", {"issues": list(issues.values())})
        return v.run([{"location": "x.css:1", "rules": ["color-contrast"], "issue_ids": list(issues), "diff": diff}])[0]

    def test_mcp_compare_keeps_the_themes_apart(self):
        def rep(issues, dark):
            return {"issues": issues, "pages": [{"final_url": "p", "ok": True, "dark": {"tested": dark}}]}
        light = {"id": "l", "rule": "color-contrast", "pages": ["p"], "theme": "light"}
        dark = {**light, "id": "d", "theme": "dark"}
        broke = compare(rep([light], True), rep([dark], True))
        self.assertEqual((broke["fixed"], broke["new"]), ([light], [dark]))
        self.assertEqual(compare(rep([dark], True), rep([], False))["not_checked"], [dark])

    def test_the_css_variable_of_the_right_theme(self):
        rules = parse_css(":root {\n --t: #999999;\n}\n.dark {\n --t: #333333;\n}\np { color: var(--t) }", "a.css")
        for fg, line in (("#999999", 2), ("#333333", 5)):
            css = find_color_decl(rules, "p", set(), None, fg, "#000000", set())
            self.assertEqual(css["variable"]["line"], line)

    def test_config(self):
        self.assertEqual(parse_config({"dark_mode": {"toggle": " #t "}}, "x", {}).dark_toggle, "#t")
        self.assertIsNone(parse_config({}, "x", {}).dark_toggle)
        for bad in ({"dark_mode": {"toggle": 3}}, {"dark_mode": {"toggle": ""}}, {"dark_mode": "#t"},
                    {"dark_mode": {"button": "#t"}}):
            with self.assertRaises(ConfigError):
                parse_config(bad, "x", {})

    def test_the_pr_never_claims_an_untested_dark_mode(self):
        def body(*pages):
            return pr_body({"results": []}, {}, {"pages": [{"url": "http://x/", "ok": True, **p} for p in pages]}, {})
        yes, no = {"dark": {"tested": True}}, {"dark": {"tested": False, "reason": "the page did not change"}}
        self.assertIn("| Dark mode | tested on every page |", body(yes))
        self.assertIn("| Dark mode | tested on 1 of 2 pages (the page did not change) |", body(yes, no))
        self.assertIn("| Dark mode | not tested (the page did not change) |", body(no))
        self.assertIn("| Dark mode | not tested (older scan) |", body({}))


if __name__ == "__main__":
    unittest.main()
