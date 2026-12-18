"""Scanner tests.

Run all:            python -m unittest discover -s tests -v
The integration test needs the test site running on localhost:3000:
    cd test-site && npm run build && npm run start
"""

from __future__ import annotations

import asyncio
import json
import unittest
import urllib.request
from collections import Counter
from pathlib import Path

from scanner import ScanOptions, issue_key, scan
from scanner.scan import selector_text, wcag_criteria
from scanner.urls import normalize, same_origin

ROOT = Path(__file__).resolve().parent.parent
KNOWN_ISSUES = ROOT / "test-site" / "known_issues.json"
BASE_URL = "http://localhost:3000"


class UrlTests(unittest.TestCase):
    def test_normalize_drops_fragment_and_trailing_slash(self):
        self.assertEqual(normalize("http://Site.com/about/#team"), "http://site.com/about")

    def test_normalize_keeps_root_and_query(self):
        self.assertEqual(normalize("http://site.com"), "http://site.com/")
        self.assertEqual(normalize("http://site.com/a?page=2"), "http://site.com/a?page=2")

    def test_normalize_resolves_relative_links(self):
        self.assertEqual(normalize("../b", base="http://site.com/a/c"), "http://site.com/b")

    def test_normalize_skips_non_pages(self):
        for url in ["mailto:a@b.com", "javascript:void(0)", "tel:123",
                    "http://site.com/file.pdf", "http://site.com/logo.PNG"]:
            self.assertIsNone(normalize(url), url)

    def test_same_origin(self):
        self.assertTrue(same_origin("http://a.com/x", "http://A.com/y"))
        self.assertFalse(same_origin("http://a.com", "https://a.com"))
        self.assertFalse(same_origin("http://a.com", "http://a.com:8080"))


class HelperTests(unittest.TestCase):
    def test_selector_text_handles_frames_and_shadow_dom(self):
        self.assertEqual(selector_text(["#logo"]), "#logo")
        self.assertEqual(selector_text(["iframe", "p"]), "iframe >>> p")
        self.assertEqual(selector_text([["my-card", "button"]]), "my-card >> button")

    def test_wcag_criteria(self):
        tags = ["cat.color", "wcag2aa", "wcag143", "wcag1410", "TTv5"]
        self.assertEqual(wcag_criteria(tags), ["1.4.3", "1.4.10"])

    def test_issue_key_is_stable(self):
        a = issue_key("violation", "image-alt", "<img>", 0)
        self.assertEqual(a, issue_key("violation", "image-alt", "<img>", 0))
        self.assertNotEqual(a, issue_key("violation", "image-alt", "<img>", 1))
        self.assertNotEqual(a, issue_key("violation", "image-alt", '<img src="x">', 0))


def _site_is_up() -> bool:
    try:
        urllib.request.urlopen(BASE_URL, timeout=3)
        return True
    except Exception:
        return False


@unittest.skipUnless(KNOWN_ISSUES.exists(), "test-site/known_issues.json not found")
@unittest.skipUnless(_site_is_up(), f"test site not running on {BASE_URL}")
class KnownIssuesTest(unittest.TestCase):
    """Step 3 'done when': the scan finds the bugs in known_issues.json."""

    @classmethod
    def setUpClass(cls):
        cls.key = json.loads(KNOWN_ISSUES.read_text(encoding="utf-8"))
        # Crawl from the home page: it must find /contact by itself.
        cls.report = asyncio.run(scan([BASE_URL], ScanOptions(crawl=True, max_pages=10)))

    def test_crawler_finds_both_pages(self):
        scanned = {p["final_url"] for p in self.report["pages"] if p["ok"]}
        self.assertIn(f"{BASE_URL}/", scanned)
        self.assertIn(f"{BASE_URL}/contact", scanned)

    def test_every_known_issue_is_found(self):
        # Count instances per (page, rule) in the scan...
        found: Counter = Counter()
        for issue in self.report["issues"]:
            for page in issue["pages"]:
                path = page.removeprefix(BASE_URL) or "/"
                found[(path, issue["rule"])] += 1
        # ...and what the answer key expects. Header/Footer/layout bugs appear on
        # every page, so they are expected on /contact as well.
        shared = {"app/layout.tsx", "components/Header.tsx", "components/Footer.tsx"}
        expected: Counter = Counter()
        for item in self.key["issues"]:
            pages = {"/", "/contact"} if item["file"] in shared else {item["page"]}
            for page in pages:
                expected[(page, item["rule"])] += item["instances"]

        missing = {k: (n, found[k]) for k, n in expected.items() if found[k] < n}
        extra = {k: n for k, n in found.items() if k not in expected}
        total = sum(expected.values())
        hit = total - sum(n - got for n, got in missing.values())
        print(f"\n  known issues found: {hit}/{total} instances"
              f"  ({100 * hit / total:.0f}%), unexpected rules: {len(extra)}")
        self.assertEqual(missing, {}, "scan missed known issues: page/rule -> (expected, found)")
        self.assertEqual(extra, {}, "scan found rules that are not in the answer key")

    def test_shared_bugs_are_merged_across_pages(self):
        # The Header logo is on both pages: it must be ONE issue with 2 pages.
        logos = [i for i in self.report["issues"]
                 if i["rule"] == "image-alt" and "logo.svg" in i["html"]]
        self.assertEqual(len(logos), 1)
        self.assertEqual(len(logos[0]["pages"]), 2)
        self.assertEqual(len(logos[0]["locations"]), 2)

    def test_identical_elements_on_one_page_stay_separate(self):
        # 3 product cards = 3 identical "add" buttons = 3 issues, not 1.
        adds = [i for i in self.report["issues"]
                if i["rule"] == "button-name" and "add-button" in i["html"]]
        self.assertEqual(len(adds), 3)
        self.assertEqual(len({i["id"] for i in adds}), 3)

    def test_issue_fields(self):
        issue = self.report["issues"][0]
        for field in ["id", "rule", "impact", "html", "selector", "help_url", "pages"]:
            self.assertIn(field, issue)

    def test_missing_page_is_reported_not_crashed(self):
        # The header links to /cart, which does not exist (404).
        cart = [p for p in self.report["pages"] if p["url"].endswith("/cart")]
        self.assertEqual(len(cart), 1)
        self.assertFalse(cart[0]["ok"])
        self.assertEqual(cart[0]["status"], 404)


if __name__ == "__main__":
    unittest.main()
