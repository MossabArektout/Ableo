"""Landmark issues: the agents see the parents, and the parent that causes the problem. No Claude call."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from fixer.agent import Task
from fixer.prompts import build_task
from locator.landmarks import cause, parents_text
from locator.locate import locate
from mcp_server.server import _place
from orchestrator.prompts import build_plan_task
from reviewer.prompts import build_review_task
from scanner import ScanOptions, scan
from tests.test_dark_mode import site
from tests.test_fixer import POLICY
from tests.test_mcp_server import chromium_ready

WRAPPER = """export default function Wrapper({ children }) {
  return (
    <section className="mx-auto max-w-3xl">{children}</section>
  )
}
"""
FOOTER = """export default function Footer() {
  return (
    <footer>
      <div className="copyright">Made by Ableo</div>
    </footer>
  )
}
"""
LAYOUT = """import Wrapper from '../components/Wrapper'
import Footer from '../components/Footer'
export default function Layout({ children }) {
  return <html lang="en"><body><Wrapper><main>{children}</main><Footer /></Wrapper></body></html>
}
"""
INNER = '<main><h1>Hi</h1></main><footer><div class="copyright">Made by Ableo</div></footer>'


def page(body: str) -> str:
    return f'<!doctype html><html lang="en"><head><title>T</title></head><body>{body}</body></html>'


def issues_of(body: str, **pages: str) -> list[dict]:
    with site(index=page(body), **pages) as url:
        return asyncio.run(scan([url, *(f"{url}/{p}" for p in pages)], ScanOptions(dark=False)))["issues"]


def region(body: str) -> list[dict]:
    return [i for i in issues_of(body) if i["rule"] == "region"]


@unittest.skipUnless(chromium_ready(), "Chromium not installed: playwright install chromium")
class RealScanTests(unittest.TestCase):
    def test_a_footer_inside_a_section(self):
        """The case of the first real run: the cause is in another file than the reported element."""
        with tempfile.TemporaryDirectory() as d:
            for name, text in {"components/Wrapper.tsx": WRAPPER, "components/Footer.tsx": FOOTER,
                               "app/layout.tsx": LAYOUT, "package.json": '{"dependencies": {"next": "16"}}'}.items():
                f = Path(d) / name
                f.parent.mkdir(exist_ok=True)
                f.write_text(text, encoding="utf-8")
            report = {"issues": region(f'<section class="mx-auto max-w-3xl">{INNER}</section>')}
            located = locate(report, Path(d))
        [issue] = located["issues"]
        self.assertEqual(issue["source"]["file"], "components/Footer.tsx")
        lost = issue["lost_landmark"]
        self.assertEqual((lost["source"]["file"], lost["source"]["line"]), ("components/Wrapper.tsx", 3))

        task = Task(located["locations"][0], [issue], review=True)
        for text in (build_task(task.location, [issue], POLICY),
                     build_review_task(task.location, [issue], "-a\n+b\n", ""), build_plan_task({"T1": task})):
            self.assertIn("<footer> is not a landmark here, because it is inside a <section> "
                          "(probably components/Wrapper.tsx:3", text)
        self.assertIn("<body> > <section> > <footer>", build_task(task.location, [issue], POLICY))
        self.assertIn("Wrapper.tsx:3", _place(located["locations"][0], [issue])["cause"][0])

    def test_the_advice_really_fixes_it(self):
        self.assertEqual(len(region(f"<section>{INNER}</section>")), 1)
        self.assertEqual(region(f"<div>{INNER}</div>"), [])  # the wrapper is a <div>
        main, footer = INNER.split("<footer>")
        self.assertEqual(region(f"<section>{main}</section><footer>{footer}"), [])  # the footer moved out

    def test_roles_come_from_axe(self):
        [issue] = region("<main><h1>Hi</h1></main><section><p>Loose</p></section>")
        self.assertNotIn("landmark: region", " ".join(parents_text([issue])))  # a section without a name
        [issue] = [i for i in issues_of("<main><h1>a</h1><footer role='contentinfo'>x</footer></main>")
                   if i["rule"] == "landmark-contentinfo-is-top-level"]
        self.assertIn("<main> [landmark: main] > <footer role=contentinfo> [landmark: contentinfo]",
                      "\n".join(parents_text([issue])))

    def test_shadow_dom_and_iframes(self):
        host = ("<section id='h'></section><script>document.querySelector('#h').attachShadow({mode:'open'})"
                ".innerHTML='<main><h1>Hi</h1></main><footer><p>Shadow text</p></footer>'</script>")
        [issue] = region(host)
        self.assertIsInstance(issue["target"][0], list)  # really inside the shadow DOM
        self.assertEqual([p["tag"] for p in issue["parents"]][-3:], ["footer", "section", "body"])
        framed = issues_of("<main><h1>Hi</h1><iframe title='f' src='/inner'></iframe></main>",
                           inner=page("<main><h1>a</h1></main><main><h1>b</h1></main>"))
        in_frame = [i for i in framed if len(i["target"]) > 1]
        self.assertTrue(in_frame)  # still reported, only without parents
        self.assertTrue(all("parents" not in i for i in in_frame))

    def test_other_issues_carry_nothing_extra(self):
        for issue in issues_of("<main><h1>Hi</h1><img src='a.png'></main>"):
            self.assertNotIn("parents", issue)
            self.assertNotIn("parents", issue["locations"][0])


def el(tag, role=None, role_attr=None):
    return {"tag": tag, "role": role, "role_attr": role_attr, "html": f"<{tag}></{tag}>"}


class WordsTests(unittest.TestCase):
    def located(self, *parents, rule="region"):
        from locator.landmarks import note_landmarks
        issue = {"id": "i", "rule": rule, "html": "<p>", "parents": list(parents)}
        note_landmarks([issue], lambda i, html: None)
        return issue

    def test_every_blocking_parent_is_named(self):
        text = "\n".join(parents_text([self.located(el("p"), el("header"), el("section"), el("article"), el("body"))]))
        self.assertIn("inside a <section>.", text)  # not found in the code: no place is invented
        self.assertIn("It is also inside <article>: that must be solved too", text)

    def test_no_false_cause(self):
        for parents in ([el("p"), el("footer", "contentinfo"), el("body")],  # a real landmark
                        [el("p"), el("footer", None, "presentation"), el("section")],  # removed on purpose
                        [el("p"), el("footer"), el("section", None, "presentation")],  # not a section any more
                        [el("p"), el("div"), el("section")]):
            self.assertIsNone(cause(self.located(*parents)))
        self.assertIsNone(cause(self.located(el("main"), el("footer"), el("section"), rule="landmark-no-duplicate-main")))

    def test_a_section_with_a_name_is_not_called_a_plain_wrapper(self):
        text = "\n".join(parents_text([self.located(el("p"), el("footer"), el("section", "region"))]))
        self.assertNotIn("make it a <div>", text)

    def test_long_chains_stay_short(self):
        text = "\n".join(parents_text([self.located(el("p"), *[el("div")] * 20, el("section"), el("body"))]))
        self.assertIn("<body> > <section> > ... > <div> > <div> > <div> > <p>", text)

    def test_old_scans_without_parents(self):
        self.assertEqual(parents_text([{"rule": "region"}, {"rule": "label", "parents": None}]), [])


if __name__ == "__main__":
    unittest.main()
