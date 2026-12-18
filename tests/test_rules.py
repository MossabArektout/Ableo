"""fixer/rules.json must have exactly one decision for every rule in the bundled axe.

If you update scanner/vendor/axe.min.js and this fails, add the new rules to rules.json.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
RULES = ROOT / "fixer" / "rules.json"
AXE = ROOT / "scanner" / "vendor" / "axe.min.js"


class RulesPolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = json.loads(RULES.read_text(encoding="utf-8"))
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.set_content("<html></html>")
            page.add_script_tag(content=AXE.read_text(encoding="utf-8"))
            cls.axe_version = page.evaluate("axe.version")
            cls.axe_rules = set(page.evaluate(
                "() => axe.getRules().filter(r => !r.tags.includes('deprecated')).map(r => r.ruleId)"
            ))
            browser.close()

    def test_same_axe_version(self):
        self.assertEqual(self.policy["axe_version"], self.axe_version)

    def test_every_axe_rule_has_one_decision(self):
        ids = [r["rule"] for r in self.policy["rules"]]
        self.assertEqual(len(ids), len(set(ids)), "a rule is listed twice")
        self.assertEqual(self.axe_rules - set(ids), set(), "axe rules with no decision")
        self.assertEqual(set(ids) - self.axe_rules, set(), "decisions for rules axe doesn't have")

    def test_each_entry_is_complete(self):
        for r in self.policy["rules"]:
            with self.subTest(rule=r["rule"]):
                self.assertIn(r["action"], ("fix", "flag"))
                if r["action"] == "fix":
                    self.assertTrue(r["strategy"])
                    self.assertIn("review", r)
                    self.assertTrue(r["family"])
                else:
                    self.assertTrue(r["reason"])

    def test_counts_match(self):
        rules = self.policy["rules"]
        counts = self.policy["counts"]
        self.assertEqual(counts["rules"], len(rules))
        self.assertEqual(counts["fix"], sum(r["action"] == "fix" for r in rules))
        self.assertEqual(counts["flag"], sum(r["action"] == "flag" for r in rules))


if __name__ == "__main__":
    unittest.main()
