"""Ableo in one command: GitHub repo in, pull request out.

    python -m pipeline https://github.com/you/your-app
    python -m pipeline you/your-app --family name --limit 5      # try it small
    python -m pipeline you/your-app --dry-run                   # everything except the PR
    python -m pipeline you/your-app --env-file work/app.env     # build settings (public keys...)
    python -m pipeline you/your-app --max-cost 2                # spend at most $2 on Claude (0 = no limit)
    python -m pipeline you/your-app --sandbox local             # no Docker: only for repos you trust

Steps: clone -> install -> build + serve -> scan -> locate -> plan + fix in parallel (Claude)
       -> review (Claude) -> verify -> PR.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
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
    p.add_argument("--max-cost", type=float, default=5.0,
                   help="most USD to spend on Claude in this run, 0 = no limit (default: 5)")
    args = p.parse_args(argv)

    from dotenv import dotenv_values, load_dotenv
    load_dotenv(ROOT / ".env")
    from reporter.github import GitHubRepo, ReportError, parse_repo

    from fixer.budget import BUDGET, set_limit
    set_limit(args.max_cost or None)
    print(f"Claude budget: {'$%.2f' % args.max_cost if args.max_cost else 'no limit'}")

    from verifier.sandbox import DockerOptions, Sandbox, default_commands, docker_available
    docker = None
    if args.sandbox == "docker":
        ok, info = docker_available()
        if not ok:
            print(f"Stopped: {info}. Or pass --sandbox local for a repo you trust.", file=sys.stderr)
            return 2
        docker = DockerOptions()
        print(f"Sandbox: Docker {info}, image {docker.image}")
    else:
        print("Sandbox: LOCAL. The repo's code runs on this computer (without our API keys).")

    t0 = time.monotonic()
    try:
        owner, name = parse_repo(args.repo)
        gh = None
        if not args.dry_run:  # check the safety rules before any heavy work
            gh = GitHubRepo(os.environ.get("GITHUB_TOKEN", ""), owner, name)
            print(f"GitHub: {gh.info.full_name} (yours, push OK), default branch {gh.info.default_branch}")
        results = args.results or ROOT / "results" / name.lower()
        results.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in dotenv_values(args.env_file).items() if v is not None} if args.env_file else {}

        step("1/8 Clone")
        clone = prepare_clone(owner, name, args.work, gh)
        build, start = default_commands(clone)
        site = Sandbox.in_place(clone, build, start, env=env, docker=docker)

        step("2/8 Install packages")
        ok, log = site.install()
        print(log.splitlines()[-1] if ok and log else "")
        if not ok:
            raise StepFailed("install failed:\n" + log)

        step("3/8 Build, serve and scan")
        ok, log = site.build()
        if not ok:
            raise ReportError("the project does not build:\n" + log)
        with site.serve() as url:
            run("scanner", [url, "--crawl", "--max-pages", str(args.max_pages),
                            "--out", str(results / "scan.json")])
        _rewrite_urls(results / "scan.json", url)

        step("4/8 Locate in the code")
        run("locator", [str(results / "scan.json"), "--repo", str(clone), "--out", str(results / "located.json")])

        step("5/8 Plan and fix")
        fixes = results / "fixes" / "fixes.json"
        if args.fixes:
            fixes.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(args.fixes, fixes)
            print(f"Using fixes from {args.fixes} (no Claude call)")
        else:
            extra = [a for f in args.family for a in ("--family", f)]
            extra += ["--limit", str(args.limit)] if args.limit else []
            extra += ["--no-ai-plan"] if args.no_ai_plan else []
            run("orchestrator", [str(results / "located.json"), "--repo", str(clone),
                                 "--out", str(results / "fixes"), "--workers", str(args.workers), *extra])

        step("6/8 Review")
        if args.no_review:
            print("Skipped (--no-review): the PR will say these fixes had no AI review.")
        else:
            run("reviewer", [str(fixes), "--repo", str(clone), "--located", str(results / "located.json"),
                             "--workers", str(args.workers)])
            fixes = fixes.with_name("reviewed.json")
        if fixes.with_name("reviewed.json").exists() and args.no_review:
            fixes.with_name("reviewed.json").unlink()  # don't let an old review leak into this PR

        step("7/8 Verify")
        run("verifier", [str(fixes), "--repo", str(clone), "--located", str(results / "located.json"),
                         "--scan", str(results / "scan.json"), "--out", str(results),
                         *(["--env-file", str(args.env_file)] if args.env_file else []),
                         "--sandbox", args.sandbox,
                         *(["--no-review"] if args.no_review else [])])

        step("8/8 Pull request")
        from reporter.__main__ import report
        pr = report(results, clone, f"{owner}/{name}", dry_run=args.dry_run, draft=args.draft)
    except (ReportError, StepFailed, RuntimeError) as exc:
        print(f"\nStopped: {exc}", file=sys.stderr)
        return 2
    print(f"\nDone in {time.monotonic() - t0:.0f}s.  Claude cost ${BUDGET.spent_usd:.4f}."
          + (f"  PR: {pr}" if pr else ""))
    if BUDGET.reached:
        print(f"Budget of ${BUDGET.limit_usd:.2f} reached: some locations were not fixed. "
              "Run again with a higher --max-cost to fix the rest.")
    return 0


class StepFailed(Exception):
    pass


def step(title: str) -> None:
    print(f"\n=== {title} ===", flush=True)


def run(module: str, argv: list[str]) -> None:
    """Run one Ableo step's command line in this process."""
    import importlib
    code = importlib.import_module(f"{module}.__main__").main(argv)
    if code == 3:
        raise StepFailed("Claude credentials are missing (ant auth login, or ANTHROPIC_API_KEY in .env). "
                         "Or pass --fixes to use an existing fixes.json.")
    if code not in (0, None):
        raise StepFailed(f"{module} failed (exit code {code})")


def prepare_clone(owner: str, name: str, work: Path, gh) -> Path:
    """A clean clone on the default branch, up to date."""
    clone = work / name
    url = f"https://github.com/{owner}/{name}"
    if not clone.exists():
        work.mkdir(parents=True, exist_ok=True)
        if gh:
            gh.git(work, "clone", "-q", url, name, auth=True)
        else:
            _git(work, "clone", "-q", url, name)
        return clone
    if _git(clone, "status", "--porcelain"):
        raise StepFailed(f"{clone} has local changes: commit, stash or delete it first")
    branch = gh.info.default_branch if gh else _git(clone, "rev-parse", "--abbrev-ref", "origin/HEAD").split("/")[-1]
    _git(clone, "checkout", "-q", branch)
    if gh:
        gh.git(clone, "pull", "-q", "--ff-only", auth=True)
    else:
        _git(clone, "pull", "-q", "--ff-only")
    return clone


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise StepFailed(f"git {args[0]} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def _rewrite_urls(scan_file: Path, base: str) -> None:
    """The scan ran on a random port: store paths with a neutral base so reports read well."""
    text = scan_file.read_text(encoding="utf-8").replace(base, "http://localhost")
    scan_file.write_text(text, encoding="utf-8")
    json.loads(text)  # still valid


if __name__ == "__main__":
    sys.exit(main())
