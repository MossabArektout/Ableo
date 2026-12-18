"""Every step's command line must at least import (catches syntax and wiring errors)."""

import importlib
import unittest

MODULES = ["scanner", "locator", "fixer", "reviewer", "orchestrator", "verifier", "reporter", "pipeline"]


class CliImportTests(unittest.TestCase):
    def test_all_command_lines_import(self):
        for m in MODULES:
            with self.subTest(module=m):
                mod = importlib.import_module(f"{m}.__main__")
                self.assertTrue(callable(getattr(mod, "main", None)))


if __name__ == "__main__":
    unittest.main()
