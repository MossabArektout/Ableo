"""The contrast calculator. The numbers are compared with axe-core itself; no Claude call."""

from __future__ import annotations

import json
import random
import tempfile
import unittest
from pathlib import Path

from fixer import Fixer, Workspace
from fixer.agent import Task
from fixer.contrast import _hex, _palettes, _to_oklch, check_contrast, facts, nearest, ratio, read_color, shown
from fixer.workspace import ToolError
from locator.css import note_shared_colors
from reviewer.agent import Reviewer
from scanner.scan import AXE_PATH
from tests.test_fixer import POLICY, FakeClient, edit, reply, text, tool
from tests.test_mcp_server import chromium_ready

CSS = """@theme {
  --color-brand-500: oklch(0.656 0.241 354.308);
}
:root { --ink: #333; --page: #ffffff; --link: var(--ink); --hsl: 330 80% 40%; }
/* --ink: #ff0000; */
.dark { --page: #111111; }
p { color: #f6339a; }
"""


def issue(id, fg, bg, theme="light", need="4.5"):
    return {"id": id, "rule": "color-contrast", "help": "Contrast", "html": "<p>x</p>", "theme": theme, "pages": ["/"],
            "source": {"status": "found", "file": "app.css", "line": 7},
            "failure_summary": f"insufficient color contrast of 1 (foreground color: {fg}, background color: {bg}, "
                               f"font size: 12.0pt (16px), font weight: normal). Expected contrast ratio of {need}:1"}


class RepoCase(unittest.TestCase):
    tailwind = "^4.1.0"
    config = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "app.css").write_text(CSS, encoding="utf-8")
        self.use(self.tailwind)

    def use(self, version, config=None):
        deps = {"tailwindcss": version} if version else {}
        (self.root / "package.json").write_text(json.dumps({"devDependencies": deps}), encoding="utf-8")
        if config:
            (self.root / "tailwind.config.js").write_text(config, encoding="utf-8")
        self.ws = Workspace(self.root)

    def color(self, value):
        c = read_color(value, self.ws)
        return _hex(c) if c[3] == 1 else (_hex(c), round(c[3], 2))

    def refused(self, value, words):
        with self.assertRaises(ToolError) as e:
            read_color(value, self.ws)
        self.assertIn(words, str(e.exception))


class ReadColorTests(RepoCase):
    def test_css_colors(self):
        for value, want in {"#FFF": "#ffffff", "#aabbcc": "#aabbcc", "#00000080": ("#000000", 0.5), "white": "#ffffff",
                            "rgb(99, 119, 119)": "#637777", "rgb(51 51 51 / 60%)": ("#333333", 0.6),
                            "rgba(0,0,0,.5)": ("#000000", 0.5), "hsl(0 100% 50%)": "#ff0000",
                            "hsl(210deg, 50%, 40%)": "#336699", "oklch(65.6% 0.241 354.308)": "#f6339a",
                            "#333 !important;": "#333333", "transparent": ("#000000", 0.0)}.items():
            with self.subTest(value):
                self.assertEqual(self.color(value), want)

    def test_css_variables(self):
        self.assertEqual(self.color("--ink"), "#333333")  # the value in the comment does not count
        self.assertEqual(self.color("var(--link)"), "#333333")
        self.assertEqual(self.color("hsl(var(--hsl) / 0.5)"), ("#b81466", 0.5))
        self.ws.str_replace("app.css", "--ink: #333", "--ink: #444")
        self.assertEqual(self.color("--ink"), "#444444")  # with Claude's edit

    def test_a_variable_with_one_value_per_theme_is_never_guessed(self):
        self.refused("--page", "#111111 (app.css:6)")

    def test_tailwind(self):
        self.assertEqual(self.color("dark:hover:text-pink-600"), "#e60076")
        self.assertEqual(self.color("bg-black/50"), ("#000000", 0.5))
        self.assertEqual(self.color("text-[#d6006c]"), "#d6006c")
        self.assertEqual(self.color("text-brand-500"), "#f6339a")  # the project's @theme
        self.use("^3.4.0")
        self.assertEqual(self.color("text-pink-600"), "#db2777")  # another pink in version 3
        self.use("^3.4.0", "module.exports = { theme: { extend: { colors: { pink: { 600: '#123456' } } } } }")
        self.refused("text-pink-600", "changed in tailwind.config.js")
        self.assertEqual(self.color("text-gray-500"), "#6b7280")

    def test_unsure_means_an_error(self):
        for value in ("text-nope-600", "currentColor", "color-mix(in srgb, red, blue)", "#12345", "rgb(a b c)", "--nope", ""):
            with self.subTest(value), self.assertRaises(ToolError):
                read_color(value, self.ws)
        self.use(None)
        self.refused("text-pink-600", "can't read the color")  # no Tailwind here

    def test_the_tool(self):
        def call(color, *backs, need=4.5):
            return check_contrast({"text_color": color, "backgrounds": list(backs), "required_ratio": need}, self.ws)
        out = call("text-pink-600", "#fff", "gray-50")  # the real blog: fine on white, not on light grey
        self.assertIn("FAILS 4.5:1", out)
        self.assertIn("on #fff = #ffffff: 4.53:1 PASS", out)
        self.assertIn("4.34:1 FAIL", out)
        self.assertIn("PASSES 4.5:1 on every background", call(out.split("no opacity: ")[1][:7], "#fff", "gray-50"))
        self.assertIn("(seen as #808080)", call("rgb(0 0 0 / 50%)", "#ffffff"))  # see-through text is mixed first
        with self.assertRaises(ToolError):
            call("#000", "rgb(0 0 0 / 50%)")
        self.assertIn("No text color of this hue", call("#777777", "#000000", "#ffffff", need=7))
        self.assertIn("NOT checked", call("#000", *["#fff"] * 21))


class MathTests(unittest.TestCase):
    def test_known_ratios(self):
        self.assertEqual(shown(ratio("#000000", "#ffffff")), "21.00:1")
        self.assertEqual(shown(ratio("#767676", "#ffffff")), "4.54:1")
        self.assertEqual(shown(ratio("#777777", "#ffffff")), "4.47:1")
        self.assertEqual(shown(4.4999), "4.49:1")  # never rounded up to a pass

    def test_nearest_passes_everywhere_and_keeps_the_hue(self):
        rnd = random.Random(1)
        found = 0
        for _ in range(150):
            color, *backs = (f"#{rnd.randrange(1 << 24):06x}" for _ in range(3))
            new = nearest(color, backs, 4.5)
            if not new:
                continue
            found += 1
            self.assertTrue(all(ratio(new, b) >= 4.5 for b in backs), (color, backs, new))
            (l1, c1, h1), (l2, c2, h2) = _to_oklch(color), _to_oklch(new)
            # Near black or grey, rounding to whole RGB steps alone moves the hue: nothing to compare.
            if min(c1, c2) > 0.05 and min(l1, l2) > 0.25:
                self.assertLess(abs((h1 - h2 + 180) % 360 - 180), 4, (color, new))
        self.assertGreater(found, 50)

    @unittest.skipUnless(chromium_ready(), "Chromium not installed: playwright install chromium")
    def test_same_numbers_as_axe(self):
        from playwright.sync_api import sync_playwright
        rnd = random.Random(2)
        pairs = [[f"#{rnd.randrange(1 << 24):06x}", f"#{rnd.randrange(1 << 24):06x}"] for _ in range(300)]
        oklch = list(_palettes()["4"].values())
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.add_script_tag(content=AXE_PATH.read_text(encoding="utf-8"))
            ratios, colors = page.evaluate("""([pairs, oklch]) => {
                const { Color, getContrast } = axe.commons.color;
                const read = (s) => { const c = new Color(); c.parseString(s); return c; };
                return [pairs.map(([a, b]) => getContrast(read(a), read(b))), oklch.map((s) => read(s).toHexString())];
            }""", [pairs, oklch])
            browser.close()
        for (a, b), theirs in zip(pairs, ratios):
            self.assertAlmostEqual(ratio(a, b), theirs, places=6)
        worst = max(abs(int(_hex(read_color(s))[i:i + 2], 16) - int(t[i:i + 2], 16))
                    for s, t in zip(oklch, colors) for i in (1, 3, 5))
        self.assertLessEqual(worst, 1)  # every Tailwind 4 color


class AgentTests(RepoCase):
    ISSUES = [issue("a", "#f6339a", "#ffffff"), issue("b", "#f6339a", "#f9fafb"), issue("c", "#333333", "#111111", "dark")]

    def task(self):
        return Task({"file": "app.css", "line": 7}, self.ISSUES, review=True)

    def test_facts(self):
        out = "\n".join(facts(self.ISSUES))
        self.assertIn("Text #f6339a (light theme) needs 4.5:1. Measured on: #ffffff 3.58:1, #f9fafb 3.42:1", out)
        self.assertIn("Text #333333 (dark theme) needs 4.5:1. Measured on: #111111", out)
        self.assertEqual(facts([{"failure_summary": "Fix any: no alt"}, {}]), [])

    def test_a_shared_color_lists_the_other_places_too(self):
        """Real blog: the link's task had only white, the same pink also sat on light grey."""
        note_shared_colors(self.ISSUES)
        out = "\n".join(facts(self.ISSUES[:1]))
        self.assertIn("also fails in other places, on: #f9fafb 3.42:1", out)
        self.assertNotIn("#111111", out)  # another color, another theme
        new = out.rsplit("no opacity: ", 1)[1][:7]
        self.assertTrue(all(ratio(new, b) >= 4.5 for b in ("#ffffff", "#f9fafb")), new)

    def test_the_fixer_gets_the_numbers_and_the_tool(self):
        client = FakeClient(
            reply(tool("c", "check_contrast", text_color="text-pink-600", backgrounds=["#ffffff", "#f9fafb"], required_ratio=4.5),
                  tool("d", "check_contrast", text_color="--page", backgrounds=["#fff"], required_ratio=4.5)),
            reply(edit("e", command="str_replace", path="app.css", old_str="p { color: #f6339a", new_str="p { color: #dd0485")),
            reply(text("Darker pink."), stop="end_turn"))
        r = Fixer(client, self.ws, POLICY).fix(self.task())
        self.assertEqual(r.status, "fixed", r.error)
        self.assertIn("## Exact contrast", client.requests[0]["messages"][0]["content"])
        good, unsure = client.requests[1]["messages"][-1]["content"]
        self.assertIn("4.34:1 FAIL", good["content"])
        self.assertTrue(unsure["is_error"])

    def test_the_reviewer_measures_the_fixed_files(self):
        self.ws.str_replace("app.css", "--ink: #333", "--ink: #767676")
        client = FakeClient(
            reply(tool("c", "check_contrast", text_color="--ink", backgrounds=["#ffffff"], required_ratio=4.5)),
            reply(tool("s", "submit_review", verdict="approve", reason="ok", suggestion=None)))
        r = Reviewer(client, self.root).review(self.task(), self.ws.diff(), "")
        self.assertEqual(r.verdict, "approve")
        self.assertIn("## Exact contrast before the fix", client.requests[0]["messages"][0]["content"])
        self.assertIn("#767676: PASSES 4.5:1", client.requests[1]["messages"][-1]["content"][0]["content"])


if __name__ == "__main__":
    unittest.main()
