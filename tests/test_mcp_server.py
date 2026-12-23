"""Step 10.5: the MCP server. Real scans on a small page (needs Chromium), no Claude call."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from mcp_server import server
from verifier.sandbox import serve_static

ROOT = Path(__file__).resolve().parent.parent
PAGE = """<!doctype html>
<html lang="en"><head><title>Shop</title><style>
.pale { color: #bbbbbb; background: #ffffff }
</style></head>
<body><main><h1>Shop</h1>
<img src="cat.png">
<p class="pale">Pale text</p>
</main></body></html>
"""


def chromium_ready() -> bool:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        return Path(p.chromium.executable_path).exists()


def issue(id, rule="image-alt", pages=("p1",)):
    return {"id": id, "rule": rule, "pages": list(pages)}


def report(issues, ok=("p1", "p2")):
    return {"issues": issues, "pages": [{"final_url": p, "ok": p in ok} for p in ("p1", "p2")]}


class CompareTests(unittest.TestCase):
    def ids(self, before, after):
        return {k: [i["id"] for i in v] for k, v in server.compare(before, after).items() if v}

    def test_fixed_open_new(self):
        before = report([issue("a"), issue("b", "label")])
        self.assertEqual(self.ids(before, report([issue("b", "label"), issue("c", "list")])),
                         {"fixed": ["a"], "still_open": ["b"], "new": ["c"]})

    def test_a_changed_element_that_still_fails_is_not_fixed(self):
        before = report([issue("a"), issue("b")])
        self.assertEqual(self.ids(before, report([issue("a2")])), {"fixed": ["b"], "changed_but_still_failing": ["a2"]})
        other_page = report([issue("x", pages=["p2"])])
        self.assertEqual(self.ids(report([issue("a")]), other_page), {"fixed": ["a"], "new": ["x"]})

    def test_a_page_that_did_not_load_proves_nothing(self):
        before = report([issue("a", pages=["p1", "p2"]), issue("b")])
        self.assertEqual(self.ids(before, report([], ok=["p1"])), {"fixed": ["b"], "not_checked": ["a"]})


class ServerTests(unittest.TestCase):
    def call(self, *calls):
        """Call tools through the MCP protocol, in this process. Returns (is_error, text) for each."""
        async def go():
            async with Client(server.mcp) as c:
                return [await c.call_tool(name, args) for name, args in calls]
        return [(r.is_error, r.content[0].text) for r in asyncio.run(go())]

    def test_the_ai_sees_three_clear_tools(self):
        async def go():
            async with Client(server.mcp) as c:
                return (await c.list_tools()).tools
        tools = {t.name: t for t in asyncio.run(go())}
        self.assertEqual(set(tools), {"scan", "locate", "verify"})
        for t in tools.values():
            self.assertGreater(len(t.description), 60)
            self.assertTrue(t.annotations.read_only_hint)
        self.assertEqual(tools["scan"].input_schema["required"], ["url"])

    def test_errors_say_what_to_do(self):
        sid = server._remember(report([]))
        with tempfile.TemporaryDirectory() as empty:
            results = self.call(("scan", {"url": "file:///C:/secret.txt"}), ("locate", {"scan_id": "nope", "repo": "."}),
                                ("verify", {"scan_id": "nope"}), ("locate", {"scan_id": sid, "repo": empty + "/x"}),
                                ("locate", {"scan_id": sid, "repo": empty}), ("scan", {"url": "http://a", "limit": 999}))
        for (error, text), words in zip(results, ("Not a valid http", "Run `scan` again", "Run `scan` again",
                                                  "Folder not found", "does not look like a web project", "limit")):
            self.assertTrue(error)
            self.assertIn(words, text)

    def test_old_scans_are_forgotten(self):
        first = server._remember({})
        for _ in range(server.MAX_SCANS):
            server._remember({})
        self.assertNotIn(first, server._scans)
        self.assertEqual(len(server._scans), server.MAX_SCANS)


@unittest.skipUnless(chromium_ready(), "Chromium not installed: playwright install chromium")
class RealTests(unittest.TestCase):
    def test_scan_locate_edit_verify(self):
        """The whole workflow, like an AI app does it: own process, stdio, started from another folder."""
        async def go(site: Path, url: str):
            params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "mcp_server")], cwd=str(site))
            async with Client(stdio_client(params)) as c:
                async def call(name, **args):
                    r = await c.call_tool(name, args)
                    self.assertFalse(r.is_error, r.content)
                    return json.loads(r.content[0].text)

                found = await call("scan", url=url)
                self.assertEqual(found["by_rule"], {"color-contrast": 1, "image-alt": 1})
                self.assertEqual(found["issues"][0]["rule"], "image-alt")  # critical first
                sid = found["scan_id"]

                places = (await call("locate", scan_id=sid, repo=str(site)))["places"]
                img = places[0]
                line = PAGE.splitlines().index('<img src="cat.png">') + 1
                self.assertEqual((img["file"], img["line"], img["rules"][0]["rule"]), ("index.html", line, "image-alt"))
                self.assertTrue(img["rules"][0]["how_to_fix"])

                same = await call("verify", scan_id=sid)
                self.assertEqual((same["fixed"], same["still_open_total"], same["all_clear"]), (0, 2, False))

                (site / "index.html").write_text(PAGE.replace("<img ", '<img class="x" '), encoding="utf-8")
                fake = await call("verify", scan_id=sid)  # the element changed, the problem did not
                self.assertEqual((fake["fixed"], fake["changed_but_still_failing_total"]), (0, 1))

                good = PAGE.replace("<img ", '<img alt="A cat" ').replace("#bbbbbb", "#333333")
                (site / "index.html").write_text(good, encoding="utf-8")
                done = await call("verify", scan_id=sid)
                self.assertEqual((done["fixed"], done["all_clear"]), (2, True))

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "index.html").write_text(PAGE, encoding="utf-8")
            with serve_static(Path(d)) as url:
                asyncio.run(go(Path(d), url))

    def test_site_not_running(self):
        async def go():
            async with Client(server.mcp) as c:
                return await c.call_tool("scan", {"url": "http://127.0.0.1:9"})
        r = asyncio.run(go())
        self.assertTrue(r.is_error)
        self.assertIn("Is the site running?", r.content[0].text)


if __name__ == "__main__":
    unittest.main()
