"""Command line for the Reviewer.

    python -m reviewer results/fixes/fixes.json --repo test-site --dry-run   # see the prompt, no API call
    python -m reviewer results/fixes/fixes.json --repo test-site             # writes results/fixes/reviewed.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fixer.agent import DEFAULT_EFFORT, DEFAULT_MODEL, Fixer, Task, load_policy
from fixer.budget import BUDGET, RETRY_SHARE
from fixer.workspace import Workspace

from .agent import Review, Reviewer, review_loop
from .prompts import SYSTEM_PROMPT, build_review_task

ROOT = Path(__file__).resolve().parent.parent


def task_for(located: dict, result: dict) -> Task:
    by_id = {i["id"]: i for i in located.get("issues", [])}
    loc = next((l for l in located.get("locations", [])
                if l["file"] == result.get("file") and l["line"] == result.get("line")),
               {"file": result.get("file"), "line": result.get("line"), "issues": result.get("issue_ids", [])})
    return Task(loc, [by_id[i] for i in result.get("issue_ids", []) if i in by_id], result.get("review", False))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    p = argparse.ArgumentParser(prog="python -m reviewer", description="A second Claude reviews each fix.")
    p.add_argument("fixes", type=Path, help="output of the fixer (fixes.json)")
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--located", type=Path, default=Path("results/located.json"))
    p.add_argument("--out", type=Path, help="default: reviewed.json next to fixes.json")
    p.add_argument("--rounds", type=int, default=2, help="times a rejected fix goes back to the fixer (default: 2)")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--effort", default=DEFAULT_EFFORT, choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument("--workers", type=int, default=4, help="reviews at the same time (default: 4)")
    p.add_argument("--no-refix", action="store_true", help="only judge: never ask the fixer again")
    p.add_argument("--dry-run", action="store_true", help="show the reviewer's prompt and tools, call nothing")
    args = p.parse_args(argv)

    report = json.loads(args.fixes.read_text(encoding="utf-8"))
    located = json.loads(args.located.read_text(encoding="utf-8"))
    fixed = [r for r in report["results"] if r["status"] == "fixed" and r.get("diff")]
    print(f"{len(fixed)} fix(es) to review.")
    if args.dry_run:
        if fixed:
            t = task_for(located, fixed[0])
            print("===== SYSTEM PROMPT =====\n" + SYSTEM_PROMPT)
            print("\n===== FIRST REVIEW TASK =====\n" + build_review_task(t.location, t.issues, fixed[0]["diff"],
                                                                     fixed[0].get("summary", "")))
        return 0

    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    import anthropic
    client = anthropic.Anthropic()
    policy = load_policy(ROOT / "fixer" / "rules.json")
    reviewer = Reviewer(client, args.repo, model=args.model, effort=args.effort)

    def refix(task, feedback):  # a fresh fixer on the untouched repo
        return Fixer(client, Workspace(args.repo), policy, model=report.get("model") or args.model,
                     effort=report.get("effort") or args.effort).fix(task, feedback)

    import threading
    from concurrent.futures import ThreadPoolExecutor
    lock = threading.Lock()

    def first_review(r: dict) -> Review:
        return reviewer.review(task_for(located, r), r["diff"], r.get("summary", ""))

    def finish(r: dict, first: Review) -> dict:
        lines: list[str] = []
        again = first.verdict == "error" and first.reason.startswith("BudgetExceeded")
        res = review_loop(task_for(located, r), r, reviewer, None if args.no_refix else refix,
                          max_rounds=args.rounds, log=lines.append, first=None if again else first)
        if again:  # the unfinished review was paid too
            res["review_cost_usd"] = round(res["review_cost_usd"] + first.cost_usd, 5)
        with lock:  # print each fix's review in one block
            print(f"{r['location']}  {r['rules']}")
            for line in lines:
                print(line)
        return res

    try:
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            # 1. Every fix gets its first review. The money for second attempts stays untouched.
            if not args.no_refix:
                BUDGET.hold_back(RETRY_SHARE)
            try:
                firsts = list(pool.map(first_review, fixed))
            finally:
                BUDGET.release_hold()
            # 2. Second attempts, the fixes that solve the most issues first.
            # 3. Reviews that step 1 had no money for, with what is left.
            order = sorted(zip(fixed, firsts), key=lambda x: (x[1].verdict == "error", -len(x[0]["issue_ids"])))
            reviewed = {}
            for late in (False, True):
                part = [(r, f) for r, f in order if (f.verdict == "error") == late]
                reviewed.update(zip([id(r) for r, _ in part], pool.map(lambda x: finish(*x), part)))
        out = [reviewed.get(id(r), r) for r in report["results"]]
    except Exception as exc:
        print(f"\nStopped: {type(exc).__name__}: {exc}", file=sys.stderr)
        print("Claude API credentials are missing or not working: ant auth login, or ANTHROPIC_API_KEY "
              "in .env. To skip the review, run the pipeline with --no-review.", file=sys.stderr)
        return 3

    verdicts = [x.get("reviewer", {}).get("verdict") for x in out if "reviewer" in x]
    counts = {"approved": verdicts.count("approve"), "rejected": sum(x["status"] == "rejected" for x in out),
              "not_reviewed": verdicts.count("error")}
    report["results"] = out
    report.setdefault("summary", {})["review_cost_usd"] = round(sum(x.get("review_cost_usd", 0) for x in out), 4)
    dest = args.out or args.fixes.with_name("reviewed.json")
    dest.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nApproved {counts['approved']}, rejected {counts['rejected']}, "
          f"not reviewed (reviewer error) {counts['not_reviewed']}. "
          f"Review cost ${report['summary']['review_cost_usd']}. Saved {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
