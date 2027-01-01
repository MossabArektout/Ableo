"""Fixer tests with a fake Claude (scripted responses): no API key, no cost.

They check the agent loop, the tools' safety rules and the planning, exactly as
the real API would drive them.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fixer import Fixer, Workspace, load_policy, plan
from fixer.agent import Task
from fixer.budget import BUDGET, BudgetExceeded, set_limit
from fixer.workspace import ToolError

ROOT = Path(__file__).resolve().parent.parent
POLICY = load_policy(ROOT / "fixer" / "rules.json")

HEADER = """export default function Header() {
  return (
    <header>
      <a href="/">
        <img src="/logo.svg" width={40} height={40} />
        <span>Bloom Coffee</span>
      </a>
    </header>
  );
}
"""


# ---------------------------------------------------------------- fake Claude


def text(t):
    return SimpleNamespace(type="text", text=t)


def tool(id_, name, **inp):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=inp)


def edit(id_, **inp):
    """A call to Anthropic's text editor tool."""
    return tool(id_, "str_replace_based_edit_tool", **inp)


def reply(*content, stop="tool_use"):
    usage = SimpleNamespace(input_tokens=1000, output_tokens=200,
                            cache_read_input_tokens=500, cache_creation_input_tokens=0)
    return SimpleNamespace(content=list(content), stop_reason=stop, usage=usage, model="claude-opus-5-5")


class FakeClient:
    """Answers each call with the next scripted reply and records what was sent."""

    def __init__(self, *script):
        self.script = list(script)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        # copy the messages list: the fixer keeps appending to it after the call
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.script.pop(0)


def make_repo() -> tempfile.TemporaryDirectory:
    d = tempfile.TemporaryDirectory()
    root = Path(d.name)
    (root / "components").mkdir()
    (root / "components" / "Header.tsx").write_text(HEADER, encoding="utf-8")
    (root / ".env").write_text("SECRET=1", encoding="utf-8")
    (root / "components" / "Crlf.tsx").write_bytes(b"<div>\r\n  <img src=\"/a.png\" />\r\n</div>\r\n")
    return d


def task() -> Task:
    loc = {"file": "components/Header.tsx", "line": 5, "issues": ["i1"], "rules": ["image-alt"]}
    issue = {"id": "i1", "rule": "image-alt", "impact": "critical", "help": "Images must have alternative text",
             "html": '<img src="/logo.svg" width="40" height="40">', "pages": ["http://localhost:3000/"],
             "source": {"status": "found", "file": loc["file"], "line": 5, "confidence": "high",
                        "reasons": ["tag <img>"]}}
    return Task(loc, [issue], review=False)


# ---------------------------------------------------------------- workspace / tools


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = make_repo()
        self.ws = Workspace(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_refuses_unsafe_paths(self):
        for bad in [".env", "../outside.txt", "C:/Windows/win.ini", "/etc/passwd", "nope.tsx"]:
            with self.subTest(path=bad), self.assertRaises(ToolError):
                self.ws.view(bad)
        with self.assertRaises(ToolError):
            self.ws.create("../evil.tsx", "x")
        with self.assertRaises(ToolError):
            self.ws.create("notes.txt", "x")  # only source files

    def test_view_has_line_numbers_and_lists_folders(self):
        out = self.ws.view("components/Header.tsx", [5, 5])
        self.assertEqual(out, '     5\t        <img src="/logo.svg" width={40} height={40} />')
        self.assertIn("components/Header.tsx", self.ws.view("components"))
        self.assertIn("components/", self.ws.view("."))

    def test_search(self):
        self.assertIn("components/Header.tsx:5:", self.ws.search_code("logo.svg", False, None))
        self.assertIn("No matches", self.ws.search_code("does-not-exist", False, None))

    def test_str_replace_needs_exactly_one_match(self):
        with self.assertRaises(ToolError):
            self.ws.str_replace("components/Header.tsx", "not in file", "x")
        with self.assertRaises(ToolError):
            self.ws.str_replace("components/Header.tsx", "a", "b")  # many matches

    def test_insert_and_create(self):
        self.ws.insert("components/Header.tsx", 0, "// a11y fixed")
        content = self.ws.changes["components/Header.tsx"]
        eol = "\r\n" if "\r\n" in self.ws.original("components/Header.tsx") else "\n"
        self.assertTrue(content.startswith("// a11y fixed" + eol))  # keeps the file's line endings
        self.ws.create("components/VisuallyHidden.tsx", "export const X = 1;\n")
        self.assertIn("--- /dev/null", self.ws.diff())
        self.assertFalse((Path(self.tmp.name) / "components" / "VisuallyHidden.tsx").exists())

    def test_editor_dispatch(self):
        out = self.ws.editor({"command": "view", "path": "components/Header.tsx", "view_range": [1, 2]})
        self.assertIn("1\texport default", out)
        with self.assertRaises(ToolError):
            self.ws.editor({"command": "undo_edit", "path": "components/Header.tsx"})

    def test_originals_untouched(self):
        self.ws.str_replace("components/Header.tsx", "height={40} />", 'height={40} alt="" />')
        on_disk = (Path(self.tmp.name) / "components" / "Header.tsx").read_text(encoding="utf-8")
        self.assertEqual(on_disk, HEADER)
        self.assertIn('+        <img src="/logo.svg" width={40} height={40} alt="" />', self.ws.diff())

    def test_windows_line_endings_are_kept(self):
        self.ws.str_replace("components/Crlf.tsx", '<img src="/a.png" />', '<img src="/a.png" alt="" />')
        self.assertIn('\r\n  <img src="/a.png" alt="" />\r\n', self.ws.changes["components/Crlf.tsx"])


# ---------------------------------------------------------------- agent loop


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = make_repo()
        self.ws = Workspace(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_patch_done(self):
        client = FakeClient(
            reply(edit("t1", command="view", path="components/Header.tsx")),
            reply(edit("t2", command="str_replace", path="components/Header.tsx",
                       old_str='<img src="/logo.svg" width={40} height={40} />',
                       new_str='<img src="/logo.svg" width={40} height={40} alt="" />')),
            reply(text('Added alt="" because the brand name is next to the logo.'), stop="end_turn"),
        )
        r = Fixer(client, self.ws, POLICY).fix(task())
        self.assertEqual(r.status, "fixed", r.error)
        self.assertIn('alt=""', r.diff)
        self.assertEqual(r.files_changed, ["components/Header.tsx"])
        self.assertEqual(r.turns, 3)
        self.assertEqual([c["tool"] for c in r.tool_calls], ["str_replace_based_edit_tool"] * 2)
        self.assertGreater(r.cost_usd, 0)

        # What was sent: tools, system prompt, caching, fallbacks...
        first = client.requests[0]
        self.assertEqual(first["model"], "claude-opus-5-5")
        self.assertEqual({t["name"] for t in first["tools"]},
                         {"str_replace_based_edit_tool", "search_code", "check_contrast", "flag_issue"})
        editor = next(t for t in first["tools"] if t["name"] == "str_replace_based_edit_tool")
        self.assertEqual(editor["type"], "text_editor_20250728")  # predefined: no input_schema
        self.assertNotIn("input_schema", editor)
        self.assertEqual(first["cache_control"], {"type": "ephemeral"})
        self.assertEqual(first["fallbacks"], "default")
        self.assertIn("components/Header.tsx, line 5", first["messages"][0]["content"])
        # ...and the tool result goes back linked to the request id, in one user message.
        second = client.requests[1]["messages"]
        self.assertEqual(second[-1]["role"], "user")
        self.assertEqual(second[-1]["content"][0]["tool_use_id"], "t1")
        self.assertIn("     5\t", second[-1]["content"][0]["content"])

    def test_retry_feedback_is_in_the_task(self):
        client = FakeClient(reply(text("Nothing."), stop="end_turn"))
        Fixer(client, self.ws, POLICY).fix(task(), feedback="## Your previous fix did not pass verification")
        self.assertIn("did not pass verification", client.requests[0]["messages"][0]["content"])

    def test_tool_error_goes_back_to_claude(self):
        client = FakeClient(
            reply(edit("t1", command="str_replace", path="components/Header.tsx", old_str="WRONG", new_str="x")),
            reply(edit("t2", command="str_replace", path="components/Header.tsx",
                       old_str="height={40} />", new_str='height={40} alt="" />')),
            reply(text("Done."), stop="end_turn"),
        )
        r = Fixer(client, self.ws, POLICY).fix(task())
        err = client.requests[1]["messages"][-1]["content"][0]
        self.assertTrue(err["is_error"])
        self.assertIn("not found", err["content"])
        self.assertEqual(r.status, "fixed")

    def test_several_tools_in_one_turn(self):
        client = FakeClient(
            reply(edit("a", command="view", path="components/Header.tsx"),
                  tool("b", "search_code", query="logo", regex=False, path_glob=None)),
            reply(edit("c", command="str_replace", path="components/Header.tsx",
                       old_str="height={40} />", new_str='height={40} alt="" />')),
            reply(text("Done."), stop="end_turn"),
        )
        Fixer(client, self.ws, POLICY).fix(task())
        results = client.requests[1]["messages"][-1]["content"]
        self.assertEqual([x["tool_use_id"] for x in results], ["a", "b"])  # both in ONE message

    def test_flag_keeps_no_changes(self):
        client = FakeClient(
            reply(edit("t1", command="str_replace", path="components/Header.tsx",
                       old_str="height={40} />", new_str='height={40} alt="x" />')),
            reply(tool("t2", "flag_issue", reason="The image comes from a CMS.", suggestion="Add alt in the CMS.")),
            reply(text("Flagged."), stop="end_turn"),
        )
        r = Fixer(client, self.ws, POLICY).fix(task())
        self.assertEqual(r.status, "flagged")
        self.assertEqual(r.flag["reason"], "The image comes from a CMS.")
        self.assertEqual(self.ws.changes, {})
        self.assertEqual(self.ws.new_files, set())

    def test_turn_limit(self):
        loop = [reply(tool(f"t{i}", "search_code", query="x", regex=False, path_glob=None)) for i in range(3)]
        r = Fixer(FakeClient(*loop), self.ws, POLICY, max_turns=3).fix(task())
        self.assertEqual(r.status, "failed")
        self.assertIn("3 turns", r.error)

    def test_refusal(self):
        r = Fixer(FakeClient(reply(text(""), stop="refusal")), self.ws, POLICY).fix(task())
        self.assertEqual(r.status, "failed")
        self.assertIn("refusal", r.error)

    def test_no_change_is_a_failure(self):
        r = Fixer(FakeClient(reply(text("Looks fine to me."), stop="end_turn")), self.ws, POLICY).fix(task())
        self.assertEqual(r.status, "failed")

    def test_budget_stops_the_run(self):
        # Each fake reply costs $0.0081 (1000 in + 200 out + 500 cache read on Opus 5.5).
        set_limit(0.01)
        try:
            script = [
                reply(edit("t1", command="view", path="components/Header.tsx")),
                reply(edit("t2", command="str_replace", path="components/Header.tsx",
                           old_str="height={40} />", new_str='height={40} alt="" />')),
                reply(text("Done."), stop="end_turn"),
            ]
            client = FakeClient(*script)
            r = Fixer(client, self.ws, POLICY).fix(task())
            # 1 call ($0.0081). The 2nd (about 1.5 x $0.0081) would go over $0.01: never sent.
            self.assertEqual(len(client.requests), 1)
            self.assertEqual(r.status, "failed")
            self.assertIn("budget reached", r.error)
            self.assertEqual(self.ws.changes, {})  # the half-done fix is undone
            self.assertAlmostEqual(BUDGET.spent_usd, 0.0081)
            self.assertLessEqual(BUDGET.spent_usd, 0.01)  # stopped under the limit
            self.assertTrue(BUDGET.reached)

            # The next task fails at once: no API call at all.
            client2 = FakeClient(reply(text("Done."), stop="end_turn"))
            r2 = Fixer(client2, self.ws, POLICY).fix(task())
            self.assertEqual(client2.requests, [])
            self.assertIn("budget reached", r2.error)
        finally:
            set_limit(None)

    def test_running_calls_reserve_their_estimate(self):
        # Parallel fixers: a call that is still running counts, so they can't all start at the last cent.
        from fixer.budget import Budget
        b = Budget(0.03)
        usage = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=500,
                                cache_creation_input_tokens=0)
        resp = SimpleNamespace(usage=usage)
        b.call("claude-opus-5-5", lambda: resp)  # $0.0081 spent; the next call is estimated at ~$0.012

        def while_running():  # a 2nd call is running (~$0.012 reserved): a 3rd would make ~$0.032
            with self.assertRaises(BudgetExceeded):
                b.call("claude-opus-5-5", lambda: resp)
            return resp
        b.call("claude-opus-5-5", while_running)
        self.assertAlmostEqual(b.spent_usd, 0.0162)
        self.assertAlmostEqual(b.reserved_usd, 0.0)
        self.assertTrue(b.reached)

    def test_hold_back_keeps_money_for_the_review(self):
        from fixer.budget import Budget
        b = Budget(1.0)
        b.hold_back(0.3)
        b.spent_usd = 0.7
        with self.assertRaises(BudgetExceeded) as e:
            b.call("claude-opus-5-5", lambda: None)
        self.assertIn("this step's share", str(e.exception))
        b.release_hold()
        b.check()  # the Reviewer may spend the last $0.30
        self.assertFalse(b.stopped)

    def test_no_limit_by_default(self):
        set_limit(None)
        loop = [reply(tool(f"t{i}", "search_code", query="x", regex=False, path_glob=None)) for i in range(5)]
        client = FakeClient(*loop)
        Fixer(client, self.ws, POLICY, max_turns=5).fix(task())
        self.assertEqual(len(client.requests), 5)
        self.assertFalse(BUDGET.reached)


# ---------------------------------------------------------------- planning


class PlanTests(unittest.TestCase):
    def test_plan_splits_fix_and_flag(self):
        def issue(i, rule, status="found"):
            return {"id": i, "rule": rule, "html": "<x>", "pages": [],
                    "source": {"status": status, "file": "a.tsx" if status == "found" else None, "line": 1}}
        located = {
            "issues": [issue("1", "image-alt"), issue("2", "video-caption"),
                       issue("3", "label", status="not_found"), issue("4", "color-contrast")],
            "locations": [{"file": "a.tsx", "line": 1, "issues": ["1", "2", "4"], "rules": []}],
        }
        tasks, flagged = plan(located, POLICY)
        self.assertEqual([i["id"] for i in tasks[0].issues], ["1", "4"])
        self.assertTrue(tasks[0].review)  # color-contrast changes the look
        kinds = {f.issue_ids[0]: f.flag["kind"] for f in flagged}
        self.assertEqual(kinds, {"2": "rule", "3": "not_in_code"})

        tasks, _ = plan(located, POLICY, families={"name"})
        self.assertEqual([i["id"] for i in tasks[0].issues], ["1"])

    def test_tool_schemas_are_strict(self):
        from fixer.prompts import TOOLS
        for t in [t for t in TOOLS if "input_schema" in t]:  # our own tools
            s = t["input_schema"]
            self.assertTrue(t["strict"])
            self.assertFalse(s["additionalProperties"])
            self.assertEqual(set(s["required"]), set(s["properties"]))
        json.dumps(TOOLS)  # must be plain JSON


if __name__ == "__main__":
    unittest.main()
