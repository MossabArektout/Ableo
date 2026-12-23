"""Command line for the reporter: verified fixes -> branch -> commit -> pull request.

    python -m reporter results/invoiceflow --repo-dir work/InvoiceFlow --github MossabArektout/InvoiceFlow --dry-run
    python -m reporter results/invoiceflow --repo-dir work/InvoiceFlow --github MossabArektout/InvoiceFlow
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from .github import ReportError, connect, parse_repo
from .pr import commit_message, pr_body, pr_title


def report(results_dir: Path, repo_dir: Path, github: str, *, dry_run: bool = False,
           allow_org: bool = False, draft: bool = False,
           installation_id: int | None = None) -> str | None:
    """Open the PR. Returns its URL (None for a dry run). Raises ReportError."""
    verify = _load(results_dir / "verified.json")
    located = _load(results_dir / "located.json")
    scan = _load(results_dir / "scan.json")
    fixes_file = results_dir / "fixes" / "reviewed.json"
    if not fixes_file.is_file():
        fixes_file = results_dir / "fixes" / "fixes.json"
    fixes = _load(fixes_file) if fixes_file.is_file() else {}
    patch = results_dir / "verified.patch"

    verified = [r for r in verify["results"] if r["status"] == "verified"]
    fixer = {"by": fixes.get("fixed_by") or f"Claude ({fixes.get('model', '?')})",
             "cost_usd": (fixes.get("summary", {}).get("cost_usd") or 0)
             + (fixes.get("summary", {}).get("review_cost_usd") or 0)
             + (verify.get("summary", {}).get("retry_cost_usd") or 0)}
    title = pr_title(sum(len(r["issue_ids"]) for r in verified))
    body = pr_body(verify, located, scan, fixer)
    (results_dir / "pr.md").write_text(f"# {title}\n\n{body}", encoding="utf-8")

    if not verified or not patch.is_file() or not patch.read_text(encoding="utf-8").strip():
        raise ReportError("no verified fixes: nothing to put in a PR")
    if dry_run:
        print(f"Dry run: the PR text is in {results_dir / 'pr.md'}. Nothing was pushed.")
        return None

    from dotenv import load_dotenv
    load_dotenv()
    owner, name = parse_repo(github)
    gh = connect(owner, name, installation_id, allow_org)
    branch = f"ableo/a11y-{datetime.now():%Y%m%d-%H%M%S}"
    print(f"Branch {branch} from {gh.info.default_branch} ...")
    sha = gh.commit_patch(repo_dir, patch, branch, commit_message(verified))
    try:
        gh.push(repo_dir, branch)
    finally:
        gh.back_to_default(repo_dir)
    print(f"Pushed commit {sha[:8]}. Opening the pull request ...")
    url = gh.open_pr(branch, title, body, draft=draft)
    print(f"Pull request: {url}")
    return url


def _load(path: Path) -> dict:
    if not path.is_file():
        raise ReportError(f"not found: {path} (run the earlier steps first)")
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    p = argparse.ArgumentParser(prog="python -m reporter", description="Open a PR with the verified fixes.")
    p.add_argument("results", type=Path, help="folder with scan.json, located.json, verified.json, verified.patch")
    p.add_argument("--repo-dir", type=Path, required=True, help="the local clone")
    p.add_argument("--github", required=True, help="owner/name or https://github.com/owner/name")
    p.add_argument("--dry-run", action="store_true", help="write pr.md only, push nothing")
    p.add_argument("--draft", action="store_true", help="open the PR as a draft")
    p.add_argument("--allow-org", action="store_true", help="allow repos owned by an organization you can push to")
    p.add_argument("--installation", type=int, help="open the PR as the Ableo GitHub App, with this installation id")
    args = p.parse_args(argv)
    try:
        report(args.results, args.repo_dir, args.github, dry_run=args.dry_run,
               allow_org=args.allow_org, draft=args.draft, installation_id=args.installation)
    except ReportError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
