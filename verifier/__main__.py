"""Command line for the verifier.

    python -m verifier results/fixes/fixes.json --repo test-site
    python -m verifier results/fixes/fixes.json --repo test-site --no-retry   # no Claude calls
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .sandbox import DockerOptions, Sandbox, default_commands, docker_available
from .verify import SiteChecker, Verifier, page_paths


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    p = argparse.ArgumentParser(prog="python -m verifier",
                                description="Check each fix: build passes, issue gone, nothing new broke.")
    p.add_argument("fixes", type=Path, help="output of the fixer (results/fixes/fixes.json)")
    p.add_argument("--repo", type=Path, required=True, help="the project's source folder")
    p.add_argument("--located", type=Path, default=Path("results/located.json"))
    p.add_argument("--scan", type=Path, default=Path("results/scan.json"), help="original scan: which pages to check")
    p.add_argument("--out", type=Path, default=Path("results"), help="writes verified.json and verified.patch here")
    p.add_argument("--build", help="build command (default: from package.json)")
    p.add_argument("--start", help="start command, {port} is filled in (default: from package.json)")
    p.add_argument("--env-file", type=Path, help="settings for the build, e.g. public keys (KEY=value lines)")
    p.add_argument("--retries", type=int, default=2, help="Claude retries per failed fix (default: 2)")
    p.add_argument("--no-retry", action="store_true", help="never call Claude: only judge the fixes")
    p.add_argument("--no-review", action="store_true", help="don't send Claude's retries to the Reviewer agent")
    p.add_argument("--sandbox", choices=["docker", "local"], default="docker",
                   help="build and serve in Docker (default) or locally (trusted repos only)")
    p.add_argument("--keep-sandbox", action="store_true", help="don't delete the sandbox copy (for debugging)")
    args = p.parse_args(argv)

    for f in (args.fixes, args.located, args.scan):
        if not f.is_file():
            return _err(f"not found: {f}")
    fixes_report = json.loads(args.fixes.read_text(encoding="utf-8"))
    located = json.loads(args.located.read_text(encoding="utf-8"))
    scan_report = json.loads(args.scan.read_text(encoding="utf-8"))
    repo = args.repo.resolve()

    fixed = [r for r in fixes_report["results"] if r["status"] == "fixed" and r.get("diff")]
    others = [r for r in fixes_report["results"] if r not in fixed]
    paths = page_paths(scan_report)
    from fixer.config import ConfigError, load_config
    try:
        config = load_config(repo)
    except ConfigError as exc:
        return _err(str(exc))
    build, start = default_commands(repo)
    # command line > the repo's .ableo.yml > guessed from package.json
    build = args.build or config.build_command or build
    start = args.start or config.start_command or start
    print(f"{len(fixed)} fix(es) to verify on {len(paths)} page(s): {', '.join(paths)}")
    print(f"build: {build}   start: {start}")
    if not fixed:
        return _err("no fixed results in the fixes file")

    retry_fixer = None if args.no_retry else _make_retry_fixer(repo, fixes_report, located,
                                                                 review=not args.no_review)
    env = {}
    if args.env_file:
        from dotenv import dotenv_values
        env = {k: v for k, v in dotenv_values(args.env_file).items() if v is not None}
    docker = None
    if args.sandbox == "docker":
        ok, info = docker_available()
        if not ok:
            return _err(f"{info}. Or pass --sandbox local for a repo you trust.")
        docker = DockerOptions()
    sandbox = Sandbox(repo, build, start, env=env, docker=docker)
    t0 = time.monotonic()
    try:
        print(f"Copying the project to {sandbox.dir} ...")
        sandbox.create()
        ok, log = sandbox.install()  # docker: reuses the packages volume; local: the copied node_modules
        if not ok:
            return _err("install failed:\n" + log)
        checker = SiteChecker(sandbox, paths, scan_report.get("options", {}))
        verifier = Verifier(checker, lambda rel: _read(repo, rel), located, retry_fixer=retry_fixer,
                            max_retries=args.retries, log=print)
        results = verifier.run(fixed)
        patch = verifier.combined_patch(results)
    except RuntimeError as exc:
        return _err(str(exc))
    finally:
        if args.keep_sandbox:
            print(f"Sandbox kept at {sandbox.dir}")
        else:
            sandbox.cleanup()

    counts = {s: sum(r.status == s for r in results) for s in ("verified", "failed")}
    report = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repo": str(repo),
        "build": build, "start": start, "pages": paths,
        "summary": {**counts, "not_fixed": len(others),
                    "baseline_issues": len(verifier.baseline.issues),
                    "final_check": verifier.final_check,
                    "retry_cost_usd": round(sum(r.retry_cost_usd for r in results), 4),
                    "duration_s": round(time.monotonic() - t0, 1)},
        "results": [asdict(r) for r in results],
        "not_fixed": [{k: r.get(k) for k in ("location", "rules", "issue_ids", "status", "summary", "flag", "error")}
                      for r in others],
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "verified.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    (args.out / "verified.patch").write_text(patch, encoding="utf-8", newline="\n")
    print(f"\nVerified {counts['verified']}, failed {counts['failed']}"
          f"  ({report['summary']['duration_s']}s, retries ${report['summary']['retry_cost_usd']}).")
    print(f"Saved {args.out / 'verified.json'} and {args.out / 'verified.patch'}. The repo itself was not changed.")
    return 0


def _make_retry_fixer(repo: Path, fixes_report: dict, located: dict, review: bool = True):
    """Claude retries: a fresh fixer on the untouched repo for each try."""
    from fixer.agent import Fixer, load_policy
    from fixer.workspace import Workspace
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    import anthropic
    client = anthropic.Anthropic()
    policy = load_policy(Path(__file__).resolve().parent.parent / "fixer" / "rules.json")
    model = fixes_report.get("model") or "claude-opus-5-5"
    effort = fixes_report.get("effort") or "medium"

    def retry(task, feedback, base_contents):
        """base_contents: other verified fixes already in the files (for a conflict), or {}."""
        ws = Workspace(repo)
        ws.changes = dict(base_contents)
        ws.new_files = {rel for rel in base_contents if not (repo / rel).exists()}
        fix = Fixer(client, ws, policy, model=model, effort=effort).fix(task, feedback)
        if not review or fix.status != "fixed":
            return fix
        # A retry is a new fix: the Reviewer checks it too (one round, no extra refix here).
        from types import SimpleNamespace
        from reviewer.agent import Reviewer, review_loop
        out = review_loop(task, fix, Reviewer(client, repo, model=model, effort=effort), None, max_rounds=0)
        return SimpleNamespace(**{**out, "cost_usd": (fix.cost_usd or 0) + out["review_cost_usd"]})
    return retry


def _read(repo: Path, rel: str) -> str:
    with open(repo / rel, encoding="utf-8", newline="") as f:
        return f.read()


def _err(msg: str) -> int:
    print(f"Error: {msg}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
