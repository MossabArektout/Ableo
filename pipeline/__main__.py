"""Ableo in one command: GitHub repo in, pull request out.

    python -m pipeline https://github.com/you/your-app
    python -m pipeline you/your-app --family name --limit 5      # try it small
    python -m pipeline you/your-app --dry-run                   # everything except the PR
    python -m pipeline you/your-app --env-file work/app.env     # build settings (public keys...)
    python -m pipeline you/your-app --max-cost 2                # spend at most $2 on Claude (0 = no limit)
    python -m pipeline you/your-app --sandbox local             # no Docker: only for repos you trust

Steps: clone -> install -> build + serve -> scan -> locate -> plan + fix in parallel (Claude)
       -> review (Claude) -> verify -> PR.  They are the nodes of a LangGraph graph (pipeline/graph.py).

With --checkpoint and --thread (the worker passes both), the state is saved in Postgres after
every step. Running the same thread again resumes after the last finished step.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    p = argparse.ArgumentParser(prog="python -m pipeline", description="Repo in, accessibility PR out.")
    p.add_argument("repo", help="owner/name or https://github.com/owner/name")
    p.add_argument("--work", type=Path, default=ROOT / "work", help="where clones go (default: work/)")
    p.add_argument("--results", type=Path, help="output folder (default: results/<repo name>)")
    p.add_argument("--env-file", type=Path, help="settings the build needs (KEY=value lines)")
    p.add_argument("--max-pages", type=int, default=30, help="pages to crawl (default: 30)")
    p.add_argument("--family", action="append", default=[], help="only fix these families")
    p.add_argument("--limit", type=int, help="fix at most N locations")
    p.add_argument("--fixes", type=Path, help="use this fixes.json instead of calling Claude")
    p.add_argument("--workers", type=int, default=4, help="fixers/reviewers at the same time (default: 4)")
    p.add_argument("--no-ai-plan", action="store_true", help="skip the Orchestrator's AI planning")
    p.add_argument("--no-review", action="store_true", help="skip the Reviewer agent")
    p.add_argument("--dry-run", action="store_true", help="do everything except push and open the PR")
    p.add_argument("--draft", action="store_true", help="open the PR as a draft")
    p.add_argument("--sandbox", choices=["docker", "local"], default="docker",
                   help="where the repo's install/build/start run: docker (default, safe) or local (trusted repos only)")
    p.add_argument("--model", help="Claude model for the agents, e.g. claude-sonnet-5-5 (default: the agents' own, Opus 5.5)")
    p.add_argument("--max-cost", type=float, default=5.0,
                   help="most USD to spend on Claude in this run, 0 = no limit (default: 5)")
    p.add_argument("--installation", type=int,
                   help="work as the Ableo GitHub App, with this installation id (default: your GITHUB_TOKEN)")
    p.add_argument("--summary", type=Path, help="write the outcome here as JSON (for the worker)")
    p.add_argument("--cleanup", action="store_true", help="remove the run's Docker packages volume at the end")
    p.add_argument("--source", help="clone from this git URL or folder instead of GitHub (development, --dry-run only)")
    p.add_argument("--checkpoint", default=os.environ.get("ABLEO_CHECKPOINT_URL"),
                   help="Postgres URL: save the state after every step (LangGraph). "
                        "Default: $ABLEO_CHECKPOINT_URL (an env var keeps the password out of the process list)")
    p.add_argument("--thread", help="checkpoint thread id (the run id): the same thread resumes")
    p.add_argument("--spent-before", type=float, default=0.0,
                   help="USD this run already spent in earlier attempts (lowers the budget when resuming)")
    args = p.parse_args(argv)
    if args.checkpoint and not args.thread:
        p.error("--checkpoint needs --thread")
    summary = {"ok": False, "pr_url": None, "cost_usd": 0.0, "budget_reached": False, "error": None}
    try:
        return _main(args, summary)
    except BaseException as exc:  # still write the summary, then let it crash as before
        summary["error"] = summary["error"] or f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if args.summary:
            args.summary.parent.mkdir(parents=True, exist_ok=True)
            args.summary.write_text(json.dumps(summary, indent=2), encoding="utf-8")


def _main(args: argparse.Namespace, summary: dict) -> int:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    from fixer.budget import BUDGET, set_limit
    from fixer.config import ConfigError
    from reporter.github import ReportError
    from verifier.sandbox import DockerOptions, docker_available, volume_name

    from .graph import StepFailed, build_graph

    set_limit(args.max_cost or None)
    print(f"Claude budget: {'$%.2f' % args.max_cost if args.max_cost else 'no limit'}")
    if args.sandbox == "docker":
        ok, info = docker_available()
        if not ok:
            print(f"Stopped: {info}. Or pass --sandbox local for a repo you trust.", file=sys.stderr)
            summary["error"] = info
            return 2
        print(f"Sandbox: Docker {info}, image {DockerOptions().image}")
    else:
        print("Sandbox: LOCAL. The repo's code runs on this computer (without our API keys).")

    options = {"repo": args.repo, "work": str(args.work), "results": str(args.results) if args.results else None,
               "env_file": str(args.env_file) if args.env_file else None, "max_pages": args.max_pages,
               "family": args.family, "limit": args.limit, "fixes": str(args.fixes) if args.fixes else None,
               "workers": args.workers, "no_ai_plan": args.no_ai_plan, "no_review": args.no_review,
               "dry_run": args.dry_run, "draft": args.draft, "sandbox": args.sandbox,
               "max_cost": args.max_cost, "source": args.source, "model": args.model,
               "installation": args.installation}
    t0 = time.monotonic()
    state: dict = {}
    try:
        with _checkpointer(args.checkpoint) as saver:
            app = build_graph().compile(checkpointer=saver)
            config = {"configurable": {"thread_id": args.thread or "local"}}
            saved = app.get_state(config) if saver else None
            if saved and saved.next:  # an earlier attempt stopped here: go on from there
                state = saved.values
                print(f"Resuming after {', '.join(state.get('steps_done', [])) or 'nothing'}: "
                      f"next step {saved.next[0]}")
                if state.get("max_cost"):  # what is left of the budget after the earlier attempts
                    set_limit(max(state["max_cost"] - args.spent_before, 0.0001))
                state = app.invoke(None, config)
            elif saved and saved.values:  # it already finished: nothing to do again
                state = saved.values
                print("This run already finished: nothing to do.")
            else:
                state = app.invoke({"options": options}, config)
    except (ReportError, StepFailed, RuntimeError, ConfigError) as exc:
        print(f"\nStopped: {exc}", file=sys.stderr)
        summary.update(error=str(exc), cost_usd=round(BUDGET.spent_usd, 4), budget_reached=BUDGET.reached)
        return 2
    if args.cleanup and args.sandbox == "docker" and state.get("clone"):  # only when the run is done:
        subprocess.run(["docker", "volume", "rm", "-f", volume_name(Path(state["clone"]))],  # a failed run
                       capture_output=True)  # keeps its packages, so resuming it needs no reinstall
    pr = state.get("pr_url")
    summary.update(ok=True, pr_url=pr, cost_usd=round(BUDGET.spent_usd, 4), budget_reached=BUDGET.reached)
    print(f"\nDone in {time.monotonic() - t0:.0f}s.  Claude cost ${BUDGET.spent_usd:.4f}."
          + (f"  PR: {pr}" if pr else ""))
    if BUDGET.reached:
        print(f"Budget of ${BUDGET.limit_usd:.2f} reached: some locations were not fixed. "
              "Run again with a higher --max-cost to fix the rest.")
    return 0


class _NoSaver:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def _checkpointer(url: str | None):
    """LangGraph's Postgres checkpointer (creates its tables once), or none."""
    if not url:
        return _NoSaver()
    from contextlib import contextmanager

    from langgraph.checkpoint.postgres import PostgresSaver

    @contextmanager
    def saver():
        with PostgresSaver.from_conn_string(url) as s:
            s.setup()
            yield s
    return saver()


if __name__ == "__main__":
    sys.exit(main())
