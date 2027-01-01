"""What a run found and did, read from the files the pipeline wrote.

    data/runs/<id>/results/scan.json        pages + issues found (scanner)
                           located.json     each issue's file and line, and what .ableo.yml skipped
                           fixes/fixes.json what the fixers did (reviewed.json after the Reviewer)
                           verified.json    which fixes passed verification
                           pr.md            the pull request text
    data/runs/<id>/pipeline.log             everything the pipeline printed

A run that stopped early has only some of these files: every function here works with what exists.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .worker import RunDirs

# The pipeline's steps, in order, and the file that proves each one finished.
STAGES = [("scan", "scan.json"), ("locate", "located.json"), ("fix", "fixes/fixes.json"),
          ("review", "fixes/reviewed.json"), ("verify", "verified.json"), ("pr", "pr.md")]

# What happened to one issue, as the dashboard will show it.
OUTCOMES = {
    "fixed": "fixed and verified: in the pull request",
    "fix_failed": "a fix was tried but did not pass verification",
    "needs_human": "Ableo can't fix this in code: a person has to decide",
    "not_located": "the code that makes this element was not found (third-party widget or CMS content?)",
    "ignored": "skipped because of the repo's .ableo.yml",
    "open": "not handled in this run (the run stopped early, or --limit)",
}


def stage_reached(dirs: RunDirs) -> str | None:
    """The last pipeline step that finished (None = not even the scan)."""
    reached = None
    for name, file in STAGES:
        if (dirs.results / file).is_file():
            reached = name
    return reached


def run_results(dirs: RunDirs) -> dict[str, Any]:
    """The numbers of a run: pages, issues, fixes, verification."""
    scan = _json(dirs.results / "scan.json")
    located = _json(dirs.results / "located.json")
    fixes = _fixes(dirs)
    verified = _json(dirs.results / "verified.json")
    out: dict[str, Any] = {"stage": stage_reached(dirs), "pages": None, "issues": None, "fixes": None,
                           "verification": None, "pr_text": (dirs.results / "pr.md").is_file()}
    if scan:
        pages = scan.get("pages", [])
        s = scan.get("summary", {})
        out["pages"] = {"scanned": s.get("pages_scanned", 0), "failed": s.get("pages_failed", 0),
                        "paths": [_path(p.get("url", "")) for p in pages if p.get("ok")][:100]}
        out["issues"] = {"found": s.get("issues", 0), "instances": s.get("instances", 0),
                         "by_impact": s.get("by_impact", {}), "by_rule": s.get("by_rule", {}),
                         "dark_mode": s.get("dark_mode")}
    if located and out["issues"] is not None:
        loc = located.get("locator", {})
        out["issues"].update(located=loc.get("found"), not_located=loc.get("not_found"),
                             ignored=len(located.get("ignored", [])),
                             source_lines=len(located.get("locations", [])))
    if fixes:
        s = fixes.get("summary", {})
        out["fixes"] = {k: s.get(k) for k in ("fixed", "flagged", "failed", "cost_usd")}
        out["fixes"]["reviewed"] = (dirs.results / "fixes" / "reviewed.json").is_file()
    if verified:
        s = verified.get("summary", {})
        out["verification"] = {k: s.get(k) for k in ("verified", "failed", "not_fixed")}
    if out["issues"] is not None:
        counts: dict[str, int] = {}
        for issue in run_issues(dirs):
            counts[issue["outcome"]] = counts.get(issue["outcome"], 0) + 1
        out["outcomes"] = counts
    return out


def run_issues(dirs: RunDirs) -> list[dict[str, Any]]:
    """Every issue of the run with where it is in the code and what happened to it."""
    scan = _json(dirs.results / "scan.json")
    located = _json(dirs.results / "located.json")
    if not located and not scan:
        return []
    outcome = _outcomes(dirs)
    issues = (located.get("issues", []) + located.get("ignored", [])) if located else \
        [i for i in scan.get("issues", []) if i.get("kind", "violation") == "violation"]
    out = []
    for i in issues:
        src = i.get("source") or {}
        if i.get("ignored"):
            what = "ignored"
        elif i["id"] in outcome:
            what = outcome[i["id"]]
        elif src and src.get("status") != "found":
            what = "not_located"
        else:
            what = "open"
        out.append({
            "id": i["id"], "rule": i.get("rule"), "theme": i.get("theme", "light"), "impact": i.get("impact"), "help": i.get("help"),
            "pages": [_path(p) for p in i.get("pages", [])],
            "html": (i.get("html") or "")[:300],
            "file": src.get("file") if src.get("status") == "found" else None,
            "line": src.get("line") if src.get("status") == "found" else None,
            "confidence": src.get("confidence"),
            "outcome": what, "outcome_text": OUTCOMES[what],
            "reason": i.get("ignored") or (src.get("reason") if what == "not_located" else None),
        })
    rank = {"critical": 0, "serious": 1, "moderate": 2, "minor": 3}
    return sorted(out, key=lambda x: (rank.get(x["impact"] or "", 4), x["rule"] or "", x["id"]))


def log_tail(dirs: RunDirs, lines: int) -> str | None:
    try:
        text = dirs.log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return "\n".join(text.splitlines()[-lines:]) + "\n"


def pr_text(dirs: RunDirs) -> str | None:
    try:
        return (dirs.results / "pr.md").read_text(encoding="utf-8")
    except OSError:
        return None


# ---------------------------------------------------------------- helpers


def _outcomes(dirs: RunDirs) -> dict[str, str]:
    """issue id -> outcome, from verification (best) or else from the fixers' report."""
    out: dict[str, str] = {}
    verified = _json(dirs.results / "verified.json")
    if verified:
        for r in verified.get("results", []):
            for iid in r.get("issue_ids", []):
                out[iid] = "fixed" if r.get("status") == "verified" else "fix_failed"
            for iid in r.get("open_issue_ids") or []:  # partly fixed: these were tried and are still there
                out[iid] = "fix_failed"
        for r in verified.get("not_fixed", []):
            for iid in r.get("issue_ids") or []:
                out.setdefault(iid, "needs_human" if r.get("status") == "flagged" else "fix_failed")
        return out
    for r in (_fixes(dirs) or {}).get("results", []):  # no verification yet: only "needs a human" is final
        if r.get("status") == "flagged":
            for iid in r.get("issue_ids", []):
                out[iid] = "needs_human"
    return out


def _fixes(dirs: RunDirs) -> dict:
    for name in ("reviewed.json", "fixes.json"):
        data = _json(dirs.results / "fixes" / name)
        if data:
            return data
    return {}


def _json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _path(url: str) -> str:
    return urlsplit(url).path or "/"
