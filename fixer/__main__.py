"""Command line for the fixer.

    python -m fixer results/located.json --repo test-site --dry-run      # no API call: see the prompts
    python -m fixer results/located.json --repo test-site --family name  # fix the Name family
    python -m fixer results/located.json --repo test-site                # fix everything fixable
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .agent import (DEFAULT_EFFORT, DEFAULT_MODEL, Fixer, FixResult, Usage, load_policy, plan)
from .prompts import SYSTEM_PROMPT, build_task, tool_spec_json
from .workspace import Workspace

ROOT = Path(__file__).resolve().parent


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    p = argparse.ArgumentParser(prog="python -m fixer", description="Fix located accessibility issues with Claude.")
    p.add_argument("located", type=Path, help="output of the locator (results/located.json)")
    p.add_argument("--repo", type=Path, required=True, help="the project's source folder")
    p.add_argument("--out", type=Path, default=Path("results/fixes"), help="output folder (default: results/fixes)")
    p.add_argument("--rules", type=Path, default=ROOT / "rules.json", help="rule decisions (default: fixer/rules.json)")
    p.add_argument("--family", action="append", default=[], help="only these families (repeatable): name, forms, page, aria, structure, visual, media")
    p.add_argument("--rule", action="append", default=[], help="only these axe rules (repeatable)")
    p.add_argument("--limit", type=int, help="fix at most N locations (to try it cheaply)")
    p.add_argument("--model", default=DEFAULT_MODEL, help=f"Claude model (default: {DEFAULT_MODEL})")
    p.add_argument("--effort", default=DEFAULT_EFFORT, choices=["low", "medium", "high", "xhigh", "max"],
                   help=f"how hard Claude thinks (default: {DEFAULT_EFFORT})")
    p.add_argument("--max-turns", type=int, default=12, help="max Claude calls per location (default: 12)")
    p.add_argument("--no-fallbacks", action="store_true", help="don't retry declined requests on a fallback model")
    p.add_argument("--dry-run", action="store_true", help="show the plan and the first prompt, call nothing")
    args = p.parse_args(argv)

    if not args.located.is_file():
        return _err(f"not found: {args.located}. Run the scanner and the locator first.")
    if not args.repo.is_dir():
        return _err(f"repo folder not found: {args.repo}")

    located = json.loads(args.located.read_text(encoding="utf-8"))
    policy = load_policy(args.rules)
    tasks, flagged = plan(located, policy, set(args.family) or None, set(args.rule) or None)
    if args.limit is not None:
        tasks = tasks[: args.limit]

    print(f"Plan: {len(tasks)} location(s) for Claude, {len(flagged)} issue(s) flagged without Claude.")
    if args.dry_run:
        for t in tasks:
            print(f"  fix   {t.location['file']}:{t.location['line']}  {sorted({i['rule'] for i in t.issues})}")
        for f in flagged:
            print(f"  flag  {f.location}  {f.rules}  ({f.flag['kind']})")
        if tasks:
            print("\n===== SYSTEM PROMPT =====\n" + SYSTEM_PROMPT)
            print("===== TOOLS =====\n" + tool_spec_json())
            print("\n===== FIRST TASK (user message) =====\n"
                  + build_task(tasks[0].location, tasks[0].issues, policy))
        return 0
    if not tasks:
        print("Nothing for Claude to fix.")

    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    import anthropic
    client = anthropic.Anthropic()

    ws = Workspace(args.repo)
    fixer = Fixer(client, ws, policy, model=args.model, effort=args.effort,
                  max_turns=args.max_turns, fallbacks=not args.no_fallbacks, log=print)
    results: list[FixResult] = []
    t0 = time.monotonic()
    for n, task in enumerate(tasks, 1):
        rules = sorted({i["rule"] for i in task.issues})
        print(f"[{n}/{len(tasks)}] {task.location['file']}:{task.location['line']}  {rules}")
        try:
            r = fixer.fix(task)
        except Exception as exc:
            print(f"\nStopped: {type(exc).__name__}: {exc}", file=sys.stderr)
            print("Claude API credentials are missing or not working. Sign in with\n"
                  "    ant auth login\n"
                  "or put ANTHROPIC_API_KEY=... in the .env file, then run this again.", file=sys.stderr)
            return 3
        results.append(r)
        extra = f" ({r.error})" if r.error else ""
        print(f"      => {r.status.upper()}: {r.summary or ''}{extra}   "
              f"[{r.turns} turns, {len(r.tool_calls)} tools, ${r.cost_usd:.4f}, {r.seconds}s]")

    _save(args, located, results + flagged, ws, time.monotonic() - t0)
    return 0


def _save(args, located: dict, results: list[FixResult], ws: Workspace, seconds: float) -> None:
    out: Path = args.out
    (out / "patches").mkdir(parents=True, exist_ok=True)
    for old in (out / "patches").glob("*.patch"):
        old.unlink()
    total = Usage()
    for i, r in enumerate(results, 1):
        u = Usage(**r.usage) if r.usage else Usage()
        total.merge(u)
        if r.diff:
            name = re.sub(r"[^\w.-]+", "_", f"{i:03d}-{r.file}-{r.line}")
            (out / "patches" / f"{name}.patch").write_text(r.diff, encoding="utf-8", newline="\n")
    counts = {s: sum(r.status == s for r in results) for s in ("fixed", "flagged", "failed")}
    report = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repo": str(Path(args.repo).resolve()),
        "model": args.model,
        "effort": args.effort,
        "summary": {
            **counts,
            "fixed_with_visual_check": sum(r.status == "fixed" and r.review for r in results),
            "files_changed": sorted(ws.changes),
            "duration_s": round(seconds, 1),
            "tokens": {k: v for k, v in vars(total).items()},
            "cost_usd": round(sum(r.cost_usd for r in results), 4),
        },
        "results": [vars(r) for r in results],
    }
    (out / "fixes.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    (out / "all.patch").write_text(ws.diff(), encoding="utf-8", newline="\n")
    s = report["summary"]
    print(f"\nFixed {s['fixed']} (of which {s['fixed_with_visual_check']} need a visual check), "
          f"flagged {s['flagged']}, failed {s['failed']}.  Cost ${s['cost_usd']}, {s['duration_s']}s.")
    print(f"Saved {out / 'fixes.json'} and {out / 'all.patch'}. The repo itself was not changed.")


def _err(msg: str) -> int:
    print(f"Error: {msg}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
