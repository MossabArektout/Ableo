"""Command line for the locator.

    python -m locator results/scan.json --repo test-site
    python -m locator results/scan.json --repo ../my-app --out results/located.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .locate import locate


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    p = argparse.ArgumentParser(prog="python -m locator",
                                description="Map scanner issues to source file + line.")
    p.add_argument("scan", type=Path, help="scan report from the scanner (JSON)")
    p.add_argument("--repo", type=Path, required=True, help="the project's source folder")
    p.add_argument("--out", type=Path, default=Path("results/located.json"),
                   help="where to save the result (default: results/located.json)")
    p.add_argument("--quiet", action="store_true", help="only print the summary")
    args = p.parse_args(argv)

    if not args.scan.is_file():
        print(f"Error: scan file not found: {args.scan}", file=sys.stderr)
        return 2
    if not args.repo.is_dir():
        print(f"Error: repo folder not found: {args.repo}", file=sys.stderr)
        return 2

    report = json.loads(args.scan.read_text(encoding="utf-8"))
    from fixer.config import ConfigError, load_config
    try:
        config = load_config(args.repo)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    located = locate(report, args.repo, config=config)

    if not args.quiet:
        for issue in located["issues"]:
            src = issue["source"]
            where = f"{src['file']}:{src['line']}" if src["status"] == "found" else "-- not found --"
            css = src.get("css")
            if css:
                where += f"   css {css['file']}:{css['line']}"
            print(f"  {src['confidence']:<7} {issue['rule']:<22} {where}")

    s = located["locator"]
    print()
    print(f"Indexed {s['files_indexed']} files, {s['elements_indexed']} elements, "
          f"{s['css_rules_indexed']} CSS rules in {s['index_seconds']}s")
    print(f"Located {s['found']}/{s['found'] + s['not_found']} issues "
          f"-> {len(located['locations'])} source line(s) to fix   {s['by_confidence']}")
    if located["ignored"]:
        print(f"Ignored {len(located['ignored'])} issue(s) because of {config.file}:")
        for issue in located["ignored"][:10]:
            print(f"  - {issue['rule']}: {issue['ignored']}")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(located, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
