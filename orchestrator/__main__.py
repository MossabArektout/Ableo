"""Command line for the Orchestrator (replaces `python -m fixer` in the pipeline).

    python -m orchestrator results/located.json --repo test-site --dry-run       # plan only, no API call
    python -m orchestrator results/located.json --repo test-site                 # Claude plans, fixers run in parallel
    python -m orchestrator results/located.json --repo test-site --no-ai-plan    # simple plan, still parallel
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from fixer.agent import DEFAULT_EFFORT, DEFAULT_MODEL, Fixer, FixResult, Usage, load_policy, plan as make_tasks
from verifier.patch import apply_all

from .agent import Planner, lanes, simple_plan, task_ids, run_plan
from .prompts import SYSTEM_PROMPT, build_plan_task

ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    p = argparse.ArgumentParser(prog="python -m orchestrator", description="Plan the work, run fixers in parallel.")
    p.add_argument("located", type=Path)
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--out", type=Path, default=Path("results/fixes"))
    p.add_argument("--family", action="append", default=[])
    p.add_argument("--rule", action="append", default=[])
    p.add_argument("--limit", type=int, help="at most N locations")
    p.add_argument("--workers", type=int, default=4, help="fixers at the same time (default: 4)")
    p.add_argument("--no-ai-plan", action="store_true", help="skip Claude's planning: one group per location")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--effort", default=DEFAULT_EFFORT, choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument("--max-turns", type=int, default=12)
    p.add_argument("--dry-run", action="store_true", help="show the simple plan and Claude's prompt; call nothing")
    args = p.parse_args(argv)

    located = json.loads(args.located.read_text(encoding="utf-8"))
    policy = load_policy(ROOT / "fixer" / "rules.json")
    task_list, flagged = make_tasks(located, policy, set(args.family) or None, set(args.rule) or None)
    if args.limit is not None:
        task_list = task_list[: args.limit]
    tasks = task_ids(task_list)
    print(f"{len(tasks)} task(s) for the fixers, {len(flagged)} issue(s) flagged without Claude.")

    if args.dry_run:
        sp = simple_plan(tasks)
        print(f"Simple plan: {len(sp.groups)} group(s) in {len(lanes(sp.groups, tasks))} parallel lane(s).")
        for n, lane in enumerate(lanes(sp.groups, tasks), 1):
            print(f"  lane {n}: " + ", ".join(g.name for g in lane))
        print("\n===== ORCHESTRATOR SYSTEM PROMPT =====\n" + SYSTEM_PROMPT)
        print("\n===== ORCHESTRATOR TASK =====\n" + build_plan_task(tasks))
        return 0

    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    import anthropic
    client = anthropic.Anthropic()
    t0 = time.monotonic()
    try:
        if args.no_ai_plan or len(tasks) <= 1:
            plan = simple_plan(tasks)
        else:
            print("Planning with Claude ...")
            plan = Planner(client, args.repo, model=args.model, effort=args.effort).plan(tasks)
        for note in plan.notes:
            print(f"  note: {note}")
        print(f"Plan ({plan.source}): {len(plan.groups)} group(s), {len(plan.skip)} skipped, ${plan.cost_usd:.4f}")
        for g in plan.groups:
            print(f"  - {g.name}: {', '.join(g.task_ids)}" + (f"  ({g.reason})" if g.reason else ""))

        results = run_plan(plan, tasks, lambda ws: Fixer(client, ws, policy, model=args.model, effort=args.effort,
                                                         max_turns=args.max_turns),
                           args.repo, workers=args.workers)
    except Exception as exc:
        print(f"\nStopped: {type(exc).__name__}: {exc}", file=sys.stderr)
        print("Claude API credentials are missing or not working. Sign in with\n    ant auth login\n"
              "or put ANTHROPIC_API_KEY=... in the .env file, then run this again.", file=sys.stderr)
        return 3

    for s in plan.skip:
        t = tasks[s["task_id"]]
        r = FixResult(location=f"{t.location['file']}:{t.location['line']}", file=t.location["file"],
                      line=t.location["line"], rules=sorted({i["rule"] for i in t.issues}),
                      issue_ids=[i["id"] for i in t.issues], status="flagged", summary=s["reason"],
                      flag={"kind": "orchestrator", "reason": s["reason"]}, locations=t.locations)
        flagged.append(r)
    _save(args, plan, results + flagged, time.monotonic() - t0)
    return 0


def _save(args, plan, results: list[FixResult], seconds: float) -> None:
    out: Path = args.out
    (out / "patches").mkdir(parents=True, exist_ok=True)
    for old in (out / "patches").glob("*.patch"):
        old.unlink()
    total = Usage()
    for i, r in enumerate(results, 1):
        total.merge(Usage(**r.usage) if r.usage else Usage())
        if r.diff:
            name = re.sub(r"[^\w.-]+", "_", f"{i:03d}-{r.file}-{r.line}")
            (out / "patches" / f"{name}.patch").write_text(r.diff, encoding="utf-8", newline="\n")
    counts = {s: sum(r.status == s for r in results) for s in ("fixed", "flagged", "failed")}
    cost = round(sum(r.cost_usd for r in results) + plan.cost_usd, 4)
    report = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repo": str(Path(args.repo).resolve()), "model": args.model, "effort": args.effort,
        "plan": {"source": plan.source, "groups": [asdict(g) for g in plan.groups], "skip": plan.skip,
                 "notes": plan.notes, "cost_usd": plan.cost_usd},
        "summary": {**counts, "fixed_with_visual_check": sum(r.status == "fixed" and r.review for r in results),
                    "duration_s": round(seconds, 1), "workers": args.workers,
                    "tokens": vars(total), "cost_usd": cost},
        "results": [vars(r) for r in results],
    }
    (out / "fixes.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    # One combined patch: lanes never share files, and diffs inside a lane are in order.
    try:
        contents = apply_all(_Originals(Path(args.repo)), [r.diff for r in results if r.diff])
        from fixer.workspace import unified_diff
        combined = "".join(unified_diff(rel, _Originals(Path(args.repo))[rel], contents[rel])
                           for rel in sorted(contents))
    except Exception as exc:  # the verifier will sort it out
        combined = f"# could not combine the patches: {exc}\n"
    (out / "all.patch").write_text(combined, encoding="utf-8", newline="\n")
    print(f"\nFixed {counts['fixed']}, flagged {counts['flagged']}, failed {counts['failed']}.  "
          f"Cost ${cost} (plan ${plan.cost_usd}), {seconds:.1f}s.")
    print(f"Saved {out / 'fixes.json'}. The repo itself was not changed.")


class _Originals(dict):
    def __init__(self, repo: Path):
        super().__init__()
        self.repo = repo

    def __missing__(self, rel: str) -> str:
        p = self.repo / rel
        if not p.exists():
            return ""
        with open(p, encoding="utf-8", newline="") as f:
            return f.read()


if __name__ == "__main__":
    sys.exit(main())
