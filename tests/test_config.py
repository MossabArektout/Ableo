"""Step 15: the customer's .ableo.yml.

It comes from a repo we don't control, so besides "does each setting work", the tests check that
it can only narrow what Ableo does and that mistakes are errors, not silently ignored.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from fixer.config import Config, ConfigError, load_config
from fixer.workspace import ToolError, Workspace
from locator import locate
from verifier.sandbox import Sandbox, SandboxError

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "tests" / "fixtures" / "frameworks" / "vite_react"
BASE = "http://localhost:3000"

FULL = """
rules:
  ignore: [color-contrast]
  only: [name, forms]          # families
paths:
  ignore: ["legacy/**", "*.min.js"]
pages:
  include: ["/", "/pricing"]
  exclude: [/admin]
  max: 20
max_cost: 2.5
build:
  command: npm run build:web
  start: static:apps/web/dist
"""


def repo_with(yml: str | None) -> tempfile.TemporaryDirectory:
    d = tempfile.TemporaryDirectory()
    if yml is not None:
        (Path(d.name) / ".ableo.yml").write_text(yml, encoding="utf-8")
    return d


def load(yml: str | None) -> Config:
    with repo_with(yml) as d:
        return load_config(Path(d))


class ParseTests(unittest.TestCase):
    def test_no_file_means_defaults(self):
        cfg = load(None)
        self.assertIsNone(cfg.file)
        self.assertIsNone(cfg.skip_reason("image-alt", "src/a.tsx"))

    def test_full_file(self):
        cfg = load(FULL)
        self.assertEqual(cfg.file, ".ableo.yml")
        self.assertEqual(cfg.ignore_rules, {"color-contrast"})
        self.assertIn("image-alt", cfg.only_rules)  # family "name"
        self.assertIn("label", cfg.only_rules)  # family "forms"
        self.assertNotIn("color-contrast", cfg.only_rules)
        self.assertEqual((cfg.pages, cfg.exclude_pages, cfg.max_pages), (["/", "/pricing"], ["/admin"], 20))
        self.assertEqual((cfg.max_cost, cfg.build_command, cfg.start_command),
                         (2.5, "npm run build:web", "static:apps/web/dist"))

    def test_skip_reasons(self):
        cfg = load(FULL)
        self.assertIn("ignored", cfg.skip_reason("color-contrast", "src/a.tsx"))
        self.assertIn("rules.only", cfg.skip_reason("heading-order", "src/a.tsx"))
        self.assertIn("legacy/old/Page.tsx is ignored", cfg.skip_reason("image-alt", "legacy/old/Page.tsx"))
        self.assertIsNone(cfg.skip_reason("image-alt", "src/legacy.tsx"))  # only the folder

    def test_globs(self):
        cfg = Config(ignore_paths=["legacy/**", "*.min.js", "src/vendor/", "src/*/gen.tsx", ".github/**"])
        for yes in ("legacy/a.tsx", "legacy/x/y.tsx", "public/lib.min.js", "src/vendor/a.js",
                    "src/a/gen.tsx", ".github/x.yml", "./legacy/a.tsx"):
            self.assertTrue(cfg.path_ignored(yes), yes)
        for no in ("legacyish/a.tsx", "src/lib.js", "src/gen.tsx", "github/x.yml"):
            self.assertFalse(cfg.path_ignored(no), no)


class MistakeTests(unittest.TestCase):
    def assertConfigError(self, yml: str, *needles: str) -> None:
        with self.assertRaises(ConfigError) as ctx:
            load(yml)
        for n in needles:
            self.assertIn(n, str(ctx.exception))

    def test_typos_are_errors(self):
        self.assertConfigError("rule:\n  ignore: [x]\n", "unknown setting 'rule'")
        self.assertConfigError("rules:\n  ignored: [label]\n", "unknown setting 'rules.ignored'")
        self.assertConfigError("rules:\n  ignore: [image-alts]\n", "'image-alts' is not an axe rule")

    def test_bad_values(self):
        self.assertConfigError("pages:\n  include: [pricing]\n", "must be a path starting with /")
        self.assertConfigError("max_cost: -1\n", "max_cost must be a number above 0")
        self.assertConfigError("max_cost: lots\n", "max_cost must be a number")
        self.assertConfigError("pages:\n  max: true\n", "pages.max")
        self.assertConfigError("- just\n- a list\n", "expected settings")
        self.assertConfigError("rules: [\n", "not valid YAML")

    def test_yaml_cannot_run_code(self):
        # yaml.load would build this object; safe_load refuses
        self.assertConfigError("max_cost: !!python/object/apply:os.system ['echo hacked']\n", "not valid YAML")

    def test_static_folder_must_stay_in_the_repo(self):
        for bad in ("static:../secrets", "static:/etc", "static:C:/Users"):
            self.assertConfigError(f"build:\n  start: '{bad}'\n", "must be a folder inside the repo")


class OnlyNarrowsTests(unittest.TestCase):
    def test_limits_only_go_down(self):
        cfg = Config()
        self.assertEqual(cfg.limit(5.0, 2.0), 2.0)
        self.assertEqual(cfg.limit(5.0, 50.0), 5.0)  # the repo can't raise our budget
        self.assertEqual(cfg.limit(None, 3.0), 3.0)
        self.assertEqual(cfg.limit(5.0, None), 5.0)

    def test_no_sandbox_setting(self):
        with self.assertRaises(ConfigError):
            load("sandbox: local\n")  # a repo must not turn the Docker sandbox off

    def test_static_server_refuses_outside_folders(self):
        # even if a bad value got past the config check
        with tempfile.TemporaryDirectory() as d:
            sb = Sandbox.in_place(Path(d), None, "static:..")
            with self.assertRaises(SandboxError), sb.serve():
                pass


class AppliedTests(unittest.TestCase):
    def test_locator_moves_ignored_issues_out(self):
        report = {"issues": [
            {"id": "a", "rule": "image-alt", "html": '<img src="/logo.svg" width="40" height="40">',
             "selector": "x", "pages": [BASE + "/about"]},
            {"id": "b", "rule": "button-name", "html": '<button class="cta"><svg width="16" height="16"></svg></button>',
             "selector": "x", "pages": [BASE + "/about"]},
            {"id": "c", "rule": "label", "html": '<input type="text" name="qty">',
             "selector": "x", "pages": [BASE + "/products/1"]},
        ]}
        cfg = Config(file=".ableo.yml", ignore_rules={"label"}, ignore_paths=["src/components/**"])
        out = locate(report, APP, config=cfg)
        self.assertEqual([i["id"] for i in out["issues"]], ["b"])
        reasons = {i["id"]: i["ignored"] for i in out["ignored"]}
        self.assertIn("src/components/Header.jsx is ignored", reasons["a"])
        self.assertIn("rule label is ignored", reasons["c"])
        self.assertEqual(out["locator"]["ignored"], 2)
        self.assertEqual({(l["file"]) for l in out["locations"]}, {"src/pages/About.jsx"})

    def test_claude_can_read_but_not_edit_ignored_files(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "app"
            shutil.copytree(APP, repo)
            (repo / ".ableo.yml").write_text('paths:\n  ignore: ["src/components/**"]\n', encoding="utf-8")
            ws = Workspace(repo)
            self.assertIn("Fixture Shop", ws.editor({"command": "view", "path": "src/components/Header.jsx"}))
            with self.assertRaises(ToolError) as ctx:
                ws.editor({"command": "str_replace", "path": "src/components/Header.jsx",
                           "old_str": 'height="40" />', "new_str": 'height="40" alt="" />'})
            self.assertIn("ignored in .ableo.yml", str(ctx.exception))
            with self.assertRaises(ToolError):
                ws.editor({"command": "create", "path": "src/components/New.jsx", "file_text": "x"})
            ws.editor({"command": "str_replace", "path": "src/pages/About.jsx",  # other files: fine
                       "old_str": "<h1>About</h1>", "new_str": "<h1>About us</h1>"})
            self.assertIn("src/pages/About.jsx", ws.changes)


if __name__ == "__main__":
    unittest.main()
