"""Ableo's pipeline as a LangGraph graph.

    prepare -> install -> scan -> locate -> fix -> review -> verify -> report
                                                \\______________/
                                                 (no review: skip)

Each step is a node: a normal Python function that gets the run's state and returns what it adds.
With a checkpointer (Postgres), LangGraph saves the state after every node. If a run crashes in
`verify`, starting it again with the same thread id resumes at `verify`: no new clone, scan or
Claude fixes, so nothing is paid twice.

The state holds only plain data (text, numbers, paths as text), because it is saved as JSON.
Objects like the Docker sandbox are rebuilt inside each node from that data.

    python -m pipeline.graph        # print the graph as a Mermaid diagram
    langgraph dev                   # open it in LangGraph Studio (langgraph.json)
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

ROOT = Path(__file__).resolve().parent.parent
REVIEW_SHARE = 0.3  # part of the Claude budget kept for the Reviewer and the Verifier's retries


class RunState(TypedDict, total=False):
    """What the nodes pass to each other, and what a checkpoint saves."""
    options: dict[str, Any]  # the command line: repo, dry_run, sandbox, max_cost, ...
    owner: str
    name: str
    results: str  # folder with scan.json, located.json, fixes/, verified.json, pr.md
    clone: str  # the repo's code
    build: str | None  # build and start commands (from package.json or .ableo.yml)
    start: str | None
    max_cost: float | None  # Claude budget after .ableo.yml (which can only lower it)
    max_pages: int
    fixes: str  # the fixes file the next steps use (fixes.json, or reviewed.json after the Reviewer)
    pr_url: str | None
    steps_done: list[str]


class StepFailed(Exception):
    pass


# ---------------------------------------------------------------- the nodes


def prepare(state: RunState) -> dict:
    """1/8: check the request, clone the repo, read its .ableo.yml."""
    from fixer.budget import set_limit
    from fixer.config import load_config
    from reporter.github import parse_repo
    from verifier.sandbox import default_commands

    o = state["options"]
    step("1/8 Clone")
    owner, name = parse_repo(o["repo"])
    if o.get("source") and not o.get("dry_run"):
        raise StepFailed("--source is for development: use it with --dry-run")
    installation = o.get("installation")
    # Safety rules before any heavy work. As the App, a dry run logs in too: the repo may be private.
    gh = _github(owner, name, installation) if not o.get("dry_run") or (installation and not o.get("source")) else None
    if gh:
        print(f"GitHub: {gh.info.full_name} (as {gh.info.user}, push OK), default branch {gh.info.default_branch}")
    results = Path(o["results"]) if o.get("results") else ROOT / "results" / name.lower()
    results.mkdir(parents=True, exist_ok=True)
    clone = prepare_clone(owner, name, Path(o["work"]), gh, source=o.get("source"))
    config = load_config(clone)  # the repo's .ableo.yml: it can only narrow what we do
    build, start = default_commands(clone)
    build, start = config.build_command or build, config.start_command or start
    max_cost = config.limit(o.get("max_cost") or None, config.max_cost)
    max_pages = int(config.limit(o["max_pages"], config.max_pages))
    set_limit(max_cost)
    if config.file:
        print(f"Settings from {config.file}: " + _describe(config, max_cost, max_pages))
    return {"owner": owner, "name": name, "results": str(results), "clone": str(clone), "build": build,
            "start": start, "max_cost": max_cost, "max_pages": max_pages, "steps_done": ["prepare"]}


def install(state: RunState) -> dict:
    """2/8: install the project's packages (in the sandbox)."""
    step("2/8 Install packages")
    ok, log = _site(state).install()
    print(log.splitlines()[-1] if ok and log else "")
    if not ok:
        raise StepFailed("install failed:\n" + log)
    return {"steps_done": _done(state, "install")}


def scan(state: RunState) -> dict:
    """3/8: build the site, serve it, scan its pages with axe-core."""
    from fixer.config import load_config
    from reporter.github import ReportError

    step("3/8 Build, serve and scan")
    site = _site(state)
    ok, log = site.build()
    if not ok:
        raise ReportError("the project does not build:\n" + log)
    config = load_config(Path(state["clone"]))
    results = Path(state["results"])
    with site.serve() as url:
        starts = [url + p for p in config.pages] or [url]
        limits = [a for p in config.pages if p != "/" for a in ("--include-path", p)]
        limits += [a for p in config.exclude_pages for a in ("--exclude-path", p)]
        limits += [f"--dark-toggle={config.dark_toggle}"] if config.dark_toggle else []
        run("scanner", [*starts, "--crawl", "--max-pages", str(state["max_pages"]), *limits,
                        "--out", str(results / "scan.json")])
    _rewrite_urls(results / "scan.json", url)
    return {"steps_done": _done(state, "scan")}


def locate(state: RunState) -> dict:
    """4/8: find the file and line behind each issue."""
    step("4/8 Locate in the code")
    results = Path(state["results"])
    run("locator", [str(results / "scan.json"), "--repo", state["clone"], "--out", str(results / "located.json")])
    return {"steps_done": _done(state, "locate")}


def fix(state: RunState) -> dict:
    """5/8: the Orchestrator plans and the Fixers fix (Claude), or a ready fixes file is used."""
    o = state["options"]
    step("5/8 Plan and fix")
    results = Path(state["results"])
    fixes = results / "fixes" / "fixes.json"
    if o.get("fixes"):
        fixes.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(o["fixes"], fixes)
        print(f"Using fixes from {o['fixes']} (no Claude call)")
    else:
        extra = [a for f in o.get("family") or [] for a in ("--family", f)]
        extra += ["--limit", str(o["limit"])] if o.get("limit") else []
        extra += ["--no-ai-plan"] if o.get("no_ai_plan") else []
        extra += ["--model", o["model"]] if o.get("model") else []
        from fixer.budget import BUDGET
        # Keep money for the Reviewer and the Verifier's retries: the fixers spend at most 70%.
        BUDGET.hold_back(REVIEW_SHARE)
        run("orchestrator", [str(results / "located.json"), "--repo", state["clone"],
                             "--out", str(results / "fixes"), "--workers", str(o["workers"]), *extra])
    (results / "fixes" / "reviewed.json").unlink(missing_ok=True)  # never let an old review leak in
    return {"fixes": str(fixes), "steps_done": _done(state, "fix")}


def review(state: RunState) -> dict:
    """6/8: the Reviewer agent (Claude) judges each fix; rejected ones go back to the fixer."""
    step("6/8 Review")
    _release_budget()
    results = Path(state["results"])
    run("reviewer", [state["fixes"], "--repo", state["clone"], "--located", str(results / "located.json"),
                     "--workers", str(state["options"]["workers"]),
                     *(["--model", state["options"]["model"]] if state["options"].get("model") else [])])
    return {"fixes": str(Path(state["fixes"]).with_name("reviewed.json")), "steps_done": _done(state, "review")}


def verify(state: RunState) -> dict:
    """7/8: rebuild with each fix and scan again: only fixes that pass go to the PR."""
    o = state["options"]
    step("7/8 Verify")
    _release_budget()
    if o.get("no_review"):
        print("(no review: the PR will say these fixes had no AI review)")
    results = Path(state["results"])
    run("verifier", [state["fixes"], "--repo", state["clone"], "--located", str(results / "located.json"),
                     "--scan", str(results / "scan.json"), "--out", str(results),
                     *(["--env-file", o["env_file"]] if o.get("env_file") else []),
                     "--sandbox", o["sandbox"], *(["--no-review"] if o.get("no_review") else [])])
    return {"steps_done": _done(state, "verify")}


def report(state: RunState) -> dict:
    """8/8: open the pull request (or, for a dry run, only write its text)."""
    from reporter.__main__ import report as open_pr

    o = state["options"]
    step("8/8 Pull request")
    pr = open_pr(Path(state["results"]), Path(state["clone"]), f"{state['owner']}/{state['name']}",
                 dry_run=o.get("dry_run", False), draft=o.get("draft", False),
                 installation_id=o.get("installation"))
    return {"pr_url": pr, "steps_done": _done(state, "report")}


def after_fix(state: RunState) -> str:
    """The one choice in the graph: review the fixes, or go straight to verification."""
    return "verify" if state["options"].get("no_review") else "review"


# ---------------------------------------------------------------- the graph


def build_graph() -> StateGraph:
    g = StateGraph(RunState)
    for node in (prepare, install, scan, locate, fix, review, verify, report):
        g.add_node(node.__name__, node)
    g.add_edge(START, "prepare")
    g.add_edge("prepare", "install")
    g.add_edge("install", "scan")
    g.add_edge("scan", "locate")
    g.add_edge("locate", "fix")
    g.add_conditional_edges("fix", after_fix, ["review", "verify"])
    g.add_edge("review", "verify")
    g.add_edge("verify", "report")
    g.add_edge("report", END)
    return g


# For LangGraph Studio (langgraph.json): the graph without a checkpointer; Studio brings its own.
graph = build_graph().compile()


# ---------------------------------------------------------------- helpers (unchanged from the pipeline)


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


def _release_budget() -> None:
    from fixer.budget import BUDGET
    BUDGET.release_hold()  # the money held back during fixing is for this step


def _done(state: RunState, name: str) -> list[str]:
    return [*state.get("steps_done", []), name]


def _site(state: RunState):
    """The sandbox for this run, rebuilt from the state (objects are not saved in checkpoints)."""
    from dotenv import dotenv_values

    from verifier.sandbox import DockerOptions, Sandbox
    o = state["options"]
    env = {k: v for k, v in dotenv_values(o["env_file"]).items() if v is not None} if o.get("env_file") else {}
    docker = DockerOptions() if o["sandbox"] == "docker" else None
    return Sandbox.in_place(Path(state["clone"]), state["build"], state["start"], env=env, docker=docker)


def _github(owner: str, name: str, installation_id: int | None = None):
    from reporter.github import connect
    return connect(owner, name, installation_id)


def _describe(config, max_cost: float | None, max_pages: int) -> str:
    parts = []
    if config.ignore_rules:
        parts.append(f"ignore {len(config.ignore_rules)} rule(s)")
    if config.only_rules is not None:
        parts.append(f"only {len(config.only_rules)} rule(s)")
    if config.ignore_paths:
        parts.append("ignore paths " + ", ".join(config.ignore_paths))
    if config.pages or config.exclude_pages:
        parts.append(f"pages {config.pages or ['/']}" + (f" minus {config.exclude_pages}" if config.exclude_pages else ""))
    if config.dark_toggle:
        parts.append(f"dark mode button {config.dark_toggle}")
    parts.append(f"max {max_pages} pages, budget " + (f"${max_cost:.2f}" if max_cost else "no limit"))
    if config.build_command or config.start_command:
        parts.append(f"build {config.build_command or '(default)'}, start {config.start_command or '(default)'}")
    return "; ".join(parts)


def prepare_clone(owner: str, name: str, work: Path, gh, source: str | None = None) -> Path:
    """A clean clone on the default branch, up to date."""
    clone = work / name
    url = source or f"https://github.com/{owner}/{name}"
    if not clone.exists():
        work.mkdir(parents=True, exist_ok=True)
        if gh and not source:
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
    sys.stdout.write(graph.get_graph().draw_mermaid())
