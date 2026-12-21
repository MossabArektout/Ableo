"""Locator tests.

- Unit tests: the small parts (HTML/JSX/CSS readers, routes, imports).
- Fixture tests: tests/fixtures/locator_app has the hard cases of real apps
  (shared components, Tailwind, CSS modules, SCSS, CSS variables, @/ imports,
  same markup on two pages, test files, node_modules, CMS content).
- Test-site test: scan + locate the test site and compare with known_issues.json
  (needs the site running on localhost:3000).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path

from locator import RepoIndex, locate
from locator.css import axe_colors, colors_in, parse_css
from locator.htmlinfo import parse_element
from locator.jsx import extract_elements
from locator.repo import ImportResolver, route_files

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "locator_app"
TEST_SITE = ROOT / "test-site"
BASE = "http://localhost:3000"


def line_of(path: Path, needle: str) -> int:
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if needle in line:
            return i
    raise AssertionError(f"{needle!r} not in {path}")


# ---------------------------------------------------------------- unit


class HtmlTests(unittest.TestCase):
    def test_parse_element(self):
        el = parse_element('<p class="a b" data-x="1">Hi &amp; <b>bye</b></p>')
        self.assertEqual(el.tag, "p")
        self.assertEqual(el.classes, ["a", "b"])
        self.assertEqual(el.attrs["data-x"], "1")
        self.assertEqual(el.texts, ["Hi &", "bye"])


class JsxTests(unittest.TestCase):
    def test_attributes(self):
        src = ('const x = useState<string>("");\n'
               'return <img src={image} width={40} alt="" className="a b" {...rest} />;')
        [el] = extract_elements(src, "f.tsx")
        self.assertEqual((el.tag, el.line), ("img", 2))
        self.assertEqual(el.attrs["src"], ("expr", "image"))
        self.assertEqual(el.attrs["width"], ("static", "40"))
        self.assertEqual(el.attrs["alt"], ("static", ""))
        self.assertTrue(el.spread and el.self_closing)

    def test_braces_and_arrows_do_not_end_tag(self):
        src = '<button onClick={() => a > b && go(`x ${y}`)} disabled>\n  Save\n</button>'
        [el] = extract_elements(src, "f.tsx")
        self.assertEqual(el.attrs["disabled"], ("bool", ""))
        self.assertEqual(el.children_text, "Save")

    def test_generics_are_not_elements(self):
        self.assertEqual(extract_elements("let a: Array<string> = f<T>(x);", "f.ts"), [])


class CssTests(unittest.TestCase):
    def test_scss_nesting_and_lines(self):
        rules = parse_css(".a {\n  color: red;\n  .b {\n    color: #abc;\n  }\n}\n", "x.scss")
        by_sel = {r.selector: r for r in rules}
        self.assertEqual(by_sel[".a .b"].decls[0].line, 4)
        self.assertEqual(by_sel[".a"].decls[0].line, 2)

    def test_colors(self):
        self.assertEqual(colors_in("#ABC"), {"#aabbcc"})
        self.assertEqual(colors_in("rgb(170, 170, 170)"), {"#aaaaaa"})
        fg, bg = axe_colors("contrast of 2.3 (foreground color: #aaaaaa, background color: #ffffff, ...)")
        self.assertEqual((fg, bg), ("#aaaaaa", "#ffffff"))

    def test_oklch_colors(self):  # Tailwind v4 pink-500 / pink-600
        self.assertEqual(colors_in("oklch(0.656 0.241 354.308)"), {"#f6339a"})
        self.assertEqual(colors_in("oklch(59.2% 0.249 0.584)"), {"#e60076"})

    def test_tailwind_theme_variables_are_read(self):
        rules = parse_css("@import 'tailwindcss';\n@theme {\n  --color-primary-500: oklch(0.656 0.241 354.308);\n}\n"
                          ".prose a {\n  color: var(--color-primary-500);\n}\n", "t.css")
        theme = next(r for r in rules if r.selector.startswith("@theme"))
        self.assertEqual((theme.decls[0].prop, theme.decls[0].line), ("--color-primary-500", 3))
        self.assertIn(".prose a", {r.selector for r in rules})  # not nested under @theme


class ContentColorTests(unittest.TestCase):
    """Color issues on Markdown/CMS content: the element is not in the code, the CSS rule is."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        (root / "css").mkdir()
        (root / "css" / "site.css").write_text(
            "@theme {\n  --color-primary-500: oklch(0.656 0.241 354.308);\n}\n"
            ".prose a {\n  color: var(--color-primary-500);\n}\n"
            ".token.comment {\n  color: #637777;\n}\n"
            "a {\n  color: #123456;\n}\n", encoding="utf-8")
        (root / "Header.tsx").write_text(
            'export function Header() {\n  return <nav><a href="/">Home</a></nav>\n}\n', encoding="utf-8")
        report = {"issues": [
            _issue(1, "color-contrast", '<a href="#line-numbers">Line numbers</a>', "/blog/x",
                   "foreground color: #f6339a, background color: #ffffff"),
            _issue(2, "color-contrast", '<span class="token comment"># or</span>', "/blog/x",
                   "foreground color: #637777, background color: #f8f8f8"),
            _issue(3, "color-contrast", '<em>quote</em>', "/blog/x",
                   "foreground color: #999999, background color: #ffffff"),
        ]}
        cls.src = {i["id"]: i["source"] for i in locate(report, root)["issues"]}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_link_color_from_a_variable_points_at_the_css_rule(self):
        s = self.src["i1"]
        self.assertEqual((s["status"], s["file"], s["line"]), ("found", "css/site.css", 5))
        self.assertTrue(s["css_only"])
        self.assertEqual(s["confidence"], "low")  # only the tag matches the selector

    def test_class_and_color_match_is_medium(self):
        s = self.src["i2"]
        self.assertEqual((s["status"], s["file"], s["line"], s["confidence"]), ("found", "css/site.css", 8, "medium"))

    def test_no_rule_with_that_color_stays_not_found(self):
        self.assertEqual(self.src["i3"]["status"], "not_found")


class RouteTests(unittest.TestCase):
    def test_app_router_groups_and_dynamic(self):
        app = FIXTURE
        pricing = [p.name for p in route_files(app, "/pricing")]
        self.assertEqual(pricing, ["page.tsx", "layout.tsx"])
        blog = route_files(app, "/blog/hello-world")
        self.assertIn("[slug]", blog[0].parts)

    def test_pages_router(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "pages" / "blog").mkdir(parents=True)
            for f in ["pages/_app.tsx", "pages/index.tsx", "pages/blog/[id].tsx"]:
                (root / f).write_text("export default 1", encoding="utf-8")
            self.assertEqual(route_files(root, "/")[0].name, "index.tsx")
            self.assertEqual(route_files(root, "/blog/7")[0].name, "[id].tsx")
            self.assertIn("_app.tsx", [p.name for p in route_files(root, "/blog/7")])

    def test_alias_imports(self):
        r = ImportResolver(FIXTURE)
        hit = r.resolve("@/components/Nav", FIXTURE / "src" / "app" / "layout.tsx")
        self.assertEqual(hit, (FIXTURE / "src" / "components" / "Nav.tsx").resolve())


# ---------------------------------------------------------------- fixture


def _issue(i: int, rule: str, html: str, page: str, summary: str = "", selector: str = "x") -> dict:
    return {"id": f"i{i}", "kind": "violation", "rule": rule, "html": html,
            "selector": selector, "pages": [f"{BASE}{page}"], "failure_summary": summary}


class FixtureTests(unittest.TestCase):
    """Each case: (issue, expected file, text on the expected line)."""

    @classmethod
    def setUpClass(cls):
        S = "src/components/"
        cls.cases = [
            (_issue(1, "image-alt", '<img src="/_next/static/media/logo.0a1b2c.png" width="32" height="32" '
                    'decoding="async" class="Nav_logo__x1Y2z" loading="lazy" style="color:transparent">', "/pricing"),
             S + "Nav.tsx", "<Image src={logo}"),
            (_issue(2, "button-name", '<button class="inline-flex items-center rounded-md px-3 py-2 close-btn">'
                    '<svg aria-hidden="true" viewBox="0 0 24 24"><path d="M6 6l12 12"></path></svg></button>', "/pricing"),
             S + "Modal.tsx", 'className="close-btn"'),
            (_issue(3, "button-name", '<button class="icon-btn" type="button"><svg aria-hidden="true" '
                    'viewBox="0 0 24 24"><path d="M3 12h18"></path></svg></button>', "/pricing"),
             "src/app/(marketing)/pricing/page.tsx", 'className="icon-btn"'),
            (_issue(4, "button-name", '<button class="icon-btn" type="button"><svg aria-hidden="true" '
                    'viewBox="0 0 24 24"><path d="M3 12h18"></path></svg></button>', "/blog/hello"),
             "src/app/blog/[slug]/page.tsx", 'className="icon-btn"'),
            (_issue(5, "color-contrast", '<p class="text-sm text-gray-400">€9 / month</p>', "/pricing",
                    "foreground color: #9ca3af, background color: #ffffff"),
             S + "PlanCard.tsx", "text-gray-400"),
            (_issue(6, "color-contrast", '<p class="footer-note">© 2026 Acme Inc.</p>', "/pricing",
                    "foreground color: #9ca3af, background color: #ffffff"),
             S + "SiteFooter.tsx", "footer-note"),
            (_issue(7, "color-contrast", '<p class="hint">We send one email a month.</p>', "/blog/hello",
                    "foreground color: #b0b0b0, background color: #ffffff"),
             S + "NewsletterBox.tsx", 'className="hint"'),
            (_issue(8, "label", '<input type="email" name="email">', "/blog/hello"),
             S + "NewsletterBox.tsx", '<input type="email"'),
            (_issue(9, "link-name", '<a href="/signup" class="mt-4 inline-block"><svg aria-hidden="true" '
                    'viewBox="0 0 24 24"><path d="M5 12h14"></path></svg></a>', "/pricing"),
             S + "PlanCard.tsx", 'href="/signup"'),
            (_issue(10, "html-has-lang", "<html>", "/pricing"), "src/app/layout.tsx", "<html>"),
            (_issue(11, "meta-viewport", '<meta name="viewport" content="width=device-width, initial-scale=1, '
                    'user-scalable=no">', "/pricing"), "src/app/layout.tsx", "userScalable"),
            (_issue(12, "document-title", "<html>", "/blog/hello"),
             "src/app/blog/[slug]/page.tsx", "generateMetadata"),
        ]
        cls.cms = _issue(13, "image-alt", '<img src="https://cms.example.com/hero.jpg" class="prose-img">', "/blog/hello")
        report = {"issues": [c[0] for c in cls.cases] + [cls.cms]}
        cls.result = {i["id"]: i["source"] for i in locate(report, FIXTURE)["issues"]}

    def test_each_case_maps_to_the_right_line(self):
        for issue, file, needle in self.cases:
            with self.subTest(rule=issue["rule"], id=issue["id"]):
                src = self.result[issue["id"]]
                self.assertEqual(src["status"], "found", src)
                self.assertEqual(src["file"], file, src)
                self.assertEqual(src["line"], line_of(FIXTURE / file, needle), src)
                self.assertIn(src["confidence"], ("high", "medium"), src)

    def test_shared_component_points_at_usage_and_definition(self):
        src = self.result["i2"]
        self.assertEqual(src["definition"]["file"], "src/components/ui/Button.tsx")

    def test_css_lines(self):
        S = FIXTURE / "src"
        footer = self.result["i6"]["css"]
        self.assertEqual((footer["file"], footer["line"]),
                         ("src/app/globals.css", line_of(S / "app/globals.css", "color: var(--muted)")))
        self.assertEqual(footer["variable"]["line"], line_of(S / "app/globals.css", "--muted:"))
        hint = self.result["i7"]["css"]
        self.assertEqual((hint["file"], hint["line"]),
                         ("src/styles/newsletter.scss", line_of(S / "styles/newsletter.scss", "#b0b0b0")))
        tw = self.result["i5"]["css"]
        self.assertEqual(tw["property"], "class")  # Tailwind: fix the class on the element

    def test_cms_content_is_not_found(self):
        self.assertEqual(self.result["i13"]["status"], "not_found")

    def test_tests_and_node_modules_are_ignored(self):
        idx = RepoIndex(FIXTURE)
        self.assertFalse(any("node_modules" in f or ".test." in f for f in idx.files))


# ---------------------------------------------------------------- test site


def _site_is_up() -> bool:
    try:
        urllib.request.urlopen(BASE, timeout=3)
        return True
    except Exception:
        return False


@unittest.skipUnless((TEST_SITE / "known_issues.json").exists(), "test-site not found")
@unittest.skipUnless(_site_is_up(), f"test site not running on {BASE}")
class TestSiteTest(unittest.TestCase):
    """Step 5 'done when': each test-site issue maps to the right file and line."""

    @classmethod
    def setUpClass(cls):
        from scanner import ScanOptions, scan
        report = asyncio.run(scan([BASE], ScanOptions(crawl=True, max_pages=10)))
        cls.located = locate(report, TEST_SITE)
        cls.key = json.loads((TEST_SITE / "known_issues.json").read_text(encoding="utf-8"))

    def test_every_known_issue_maps_to_its_file_and_line(self):
        got = {}
        for issue in self.located["issues"]:
            src = issue["source"]
            if src["status"] == "found":
                got.setdefault((issue["rule"], src["file"], src["line"]), src)
        hits = 0
        for known in self.key["issues"]:
            with self.subTest(id=known["id"], rule=known["rule"]):
                src = got.get((known["rule"], known["file"], known["line"]))
                self.assertIsNotNone(src, f"not mapped to {known['file']}:{known['line']}")
                if "css" in known:
                    self.assertEqual((src["css"]["file"], src["css"]["line"]),
                                     (known["css"]["file"], known["css"]["line"]))
                hits += 1
        print(f"\n  locator: {hits}/{len(self.key['issues'])} known issues mapped to the right line")

    def test_every_issue_is_found(self):
        missing = [i["rule"] for i in self.located["issues"] if i["source"]["status"] != "found"]
        self.assertEqual(missing, [])

    def test_three_cards_are_one_location(self):
        card = [g for g in self.located["locations"]
                if g["file"] == "components/ProductCard.tsx" and g["line"] == 10]
        self.assertEqual(len(card), 1)
        self.assertEqual(card[0]["instances"], 3)


if __name__ == "__main__":
    unittest.main()
