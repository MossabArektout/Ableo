"""The verifier: keep a fix only if the build passes, the issue is gone and nothing new broke.

Plain code judges; Claude (the fixer) only gets a retry, with the reason, when a fix fails.

    1. baseline   build + scan the untouched copy
    2. together   apply all fixes, build + scan once (fast path)
    3. one by one fixes that failed together are checked alone, with up to 2 retries
                  (no 2nd retry if the 1st one fails in exactly the same way)
                  A fix that removes most of its issues (>= 80%) without breaking anything is kept
                  as PARTLY fixed: its open issues move to open_issue_ids and the PR lists them.
    4. final      if step 3 ran, check the verified fixes together once more;
                  if they clash, add them one at a time to find the fix that conflicts,
                  and give it to Claude with the other fixes already in the files
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fixer.workspace import unified_diff

from .patch import PatchError, apply_all

PARTIAL_MIN = 0.8  # a fix that removes at least this share of its issues (and breaks nothing) is kept


@dataclass
class Check:
    """What one build + scan of the copy found."""
    build_ok: bool
    build_log: str = ""
    issues: dict[str, dict] = field(default_factory=dict)  # id -> issue
    error: str | None = None  # the site could not be served or scanned
    dark_pages: set[str] = field(default_factory=set)  # paths where dark mode was tested


@dataclass
class VerifyResult:
    location: str
    file: str | None
    line: int | None
    rules: list[str]
    issue_ids: list[str]
    status: str  # verified | failed | flagged
    reason: str = ""
    summary: str = ""
    review: bool = False
    diff: str = ""
    attempts: list[dict] = field(default_factory=list)
    retry_cost_usd: float = 0.0
    reviewer: dict | None = None  # the Reviewer agent's verdict, if it ran
    open_issue_ids: list[str] = field(default_factory=list)  # partly fixed: these are still there


Checker = Callable[[dict[str, str]], Check]  # file contents -> Check


class Verifier:
    def __init__(self, check: Checker, originals: Callable[[str], str], located: dict, *,
                 retry_fixer: Callable[[Any, str], Any] | None = None, policy: dict | None = None,
                 max_retries: int = 2, log: Callable[[str], None] | None = None) -> None:
        self._check = check
        self._read = originals
        self._originals: dict[str, str] = {}
        self.located = located
        self.retry_fixer = retry_fixer  # (task, feedback) -> FixResult, or None = no Claude
        self.policy = policy or {}
        self.max_retries = max_retries
        self.log = log or (lambda _m: None)
        self.baseline: Check | None = None
        self.final_check: dict | None = None
        self._no_retry_reason: str | None = None if retry_fixer else "no Claude client"

    def check(self, contents: dict[str, str]) -> Check:
        """Build and scan. If dark mode was tested before the fix, it must be tested after it too:
        without that, its issues would look fixed only because nobody looked."""
        check = self._check(contents)
        if self.baseline and check.build_ok and not check.error:
            lost = sorted(self.baseline.dark_pages - check.dark_pages)
            if lost:
                check.error = f"dark mode no longer works on {', '.join(lost[:3])}"
        return check

    # ------------------------------------------------------------ main flow

    def run(self, fixes: list[dict]) -> list[VerifyResult]:
        self.log("Baseline: building and scanning the project without any fix...")
        self.baseline = self.check({})
        if not self.baseline.build_ok or self.baseline.error:
            raise RuntimeError("The project does not build or serve before any fix:\n"
                               + (self.baseline.error or self.baseline.build_log))
        self.log(f"  baseline: build OK, {len(self.baseline.issues)} issue(s)")

        results = [self._new_result(f) for f in fixes]
        todo: list[VerifyResult] = []
        good: list[VerifyResult] = []
        for r, f in zip(results, fixes):
            r.diff = f["diff"]
            try:
                self._contents([r.diff])
                good.append(r)
            except (PatchError, KeyError) as exc:
                r.attempts.append({"n": 1, "source": "fixer", "reason": f"The patch does not apply: {exc}"})
                todo.append(r)

        if good:
            self.log(f"Together: checking {len(good)} fix(es) in one build...")
            check = self.check(self._contents([r.diff for r in good]))
            new = self._new_issues(check)
            for r in good:
                problems = self._problems(check, r, new_issues=[])
                if check.build_ok and not check.error and not new and not problems:
                    self._verified(r, "fixer", check)
                else:
                    todo.append(r)
            if todo:
                why = ("the build failed" if not check.build_ok else check.error if check.error
                       else f"{len(new)} new issue(s)" if new else "some issues are still there")
                self.log(f"  together: {len(good) - len(todo)} verified; checking {len(todo)} alone ({why})")

        for r in todo:
            self._verify_alone(r)

        verified = [r for r in results if r.status == "verified"]
        if todo and len(verified) > 1:
            self.log(f"Final: checking the {len(verified)} verified fix(es) together...")
            check = self.check(self._contents([r.diff for r in verified]))
            new = self._new_issues(check)
            ok = check.build_ok and not check.error and not new
            self.final_check = {"ok": ok, "build_ok": check.build_ok,
                                "new_issues": [_describe(i) for i in new], "error": check.error}
            if not ok:
                self.log("  the verified fixes clash when combined: adding them one at a time...")
                self._resolve_conflicts(verified)
                self.final_check["conflicts"] = [r.location for r in verified if r.status == "failed"]
        return results

    def _resolve_conflicts(self, verified: list["VerifyResult"]) -> None:
        """Keep the fixes that work together. A fix that breaks the set gets a retry on top of them."""
        kept = [verified[0]]  # it passed alone
        for r in verified[1:]:
            self.log(f"  + {r.location} {r.rules}")
            r.status = "failed"
            self._verify_alone(r, base=kept)
            if r.status == "verified":
                kept.append(r)

    # ------------------------------------------------------------ one fix alone (+ retries)

    def _verify_alone(self, r: VerifyResult, base: list[VerifyResult] | None = None) -> None:
        """Check one fix (on top of `base` fixes, if given), with up to max_retries Claude retries."""
        base = base or []
        if not base:
            self.log(f"Alone: {r.location} {r.rules}")
        base_diffs = [b.diff for b in base]
        diff = r.diff
        # If the patch did not even apply, go straight to a retry.
        last = r.attempts[-1] if r.attempts else None
        problems: list[str] = [last["reason"]] if last and not last.get("verified") else []
        retries = 0
        best: tuple[str, list[str], int] | None = None  # (diff, open issue ids, attempt) of the best partial fix
        prev: set[str] | None = None
        while True:
            if problems:  # the last try failed: ask Claude for a new fix
                if retries >= self.max_retries:
                    break
                retries += 1
                diff = self._retry(r, diff, problems, base)
                if diff is None:
                    break
            source = "retry" if retries else "fixer"
            n = len(r.attempts) + 1
            try:
                contents = self._contents(base_diffs + [diff])
            except (PatchError, KeyError) as exc:
                problems = [f"The patch does not apply: {exc}"]
                r.attempts.append({"n": n, "source": source, "diff": diff, "reason": problems[0]})
                continue
            check = self.check(contents)
            new_issues = self._new_issues(check)
            problems = self._problems(check, r, new_issues=new_issues)
            base_problems = ([p for b in base for p in self._problems(check, b, new_issues=[])]
                             if check.build_ok and not check.error else [])
            problems += base_problems  # the other fixes' issues must stay fixed too
            open_ids = self._open_ids(check, r, new_issues) if not base_problems else None
            if open_ids and (best is None or len(open_ids) < len(best[1])):
                best = (diff, open_ids, n)
            if problems and base:
                problems[0] = (f"Together with the fixes at {', '.join(b.location for b in base)}: "
                               + problems[0])
            if not problems:
                r.diff = diff
                self._verified(r, source, check)
                self.log(f"  => VERIFIED (attempt {n})")
                return
            r.attempts.append({"n": n, "source": source, "diff": diff, "build_ok": check.build_ok,
                               "reason": "\n".join(problems)})
            self.log(f"  x attempt {n}: {problems[0].splitlines()[0]}"
                     + (f" ({len(open_ids)} of {len(r.issue_ids)} still open)" if open_ids else ""))
            if source == "retry" and set(problems) == prev:
                self.log("  same failure as the attempt before: no more retries")
                break
            prev = set(problems)
        if best is not None:
            self._partly_verified(r, *best)
            return
        r.status = "failed"
        last = r.attempts[-1]["reason"] if r.attempts else "unknown"
        extra = f" (No retry: {self._no_retry_reason}.)" if self._no_retry_reason else ""
        r.reason = f"{last}{extra}"
        r.diff = ""
        self.log(f"  => FAILED: {r.reason.splitlines()[0]}")

    def _retry(self, r: VerifyResult, diff: str, problems: list[str],
               base: list[VerifyResult] | None = None) -> str | None:
        if self._no_retry_reason:
            return None
        start = ("The files are back to their original state" if not base else
                 "The files now contain other verified fixes (at "
                 + ", ".join(b.location for b in base) + "), but not yours. Keep those fixes")
        feedback = ("## Your previous fix did not pass verification\n"
                    f"Previous fix:\n```diff\n{diff.strip() or '(none)'}\n```\n"
                    "Why it failed:\n" + "\n".join(f"- {p}" for p in problems) + "\n"
                    f"{start}. Make a different fix that avoids this problem.")
        self.log("  -> asking Claude to try again")
        base_contents = self._contents([b.diff for b in base]) if base else {}
        try:
            fix = self.retry_fixer(self._task(r), feedback, base_contents)
        except Exception as exc:  # no credentials, no credit...: stop retrying for every fix
            self._no_retry_reason = f"Claude is not available ({type(exc).__name__})"
            return None
        r.retry_cost_usd = round(r.retry_cost_usd + (fix.cost_usd or 0), 5)
        if fix.status != "fixed":
            r.attempts.append({"n": len(r.attempts) + 1, "source": "retry", "diff": "",
                               "reason": f"Claude's retry ended as {fix.status}: {fix.error or fix.summary}"})
            return None
        r.summary = fix.summary
        if getattr(fix, "reviewer", None):
            r.reviewer = fix.reviewer
        return fix.diff

    def _task(self, r: VerifyResult) -> Any:
        from fixer.agent import Task
        by_id = {i["id"]: i for i in self.located.get("issues", [])}
        loc = next((l for l in self.located.get("locations", [])
                    if l["file"] == r.file and l["line"] == r.line),
                   {"file": r.file, "line": r.line, "issues": r.issue_ids})
        return Task(loc, [by_id[i] for i in r.issue_ids if i in by_id], r.review)

    # ------------------------------------------------------------ judging

    def _problems(self, check: Check, r: VerifyResult, new_issues: list[dict]) -> list[str]:
        if not check.build_ok:
            return ["The build failed:\n" + check.build_log]
        if check.error:
            return [f"The site could not be checked: {check.error}"]
        out = []
        targets = self._targets(r)
        for target in targets:
            if target["id"] in check.issues:
                out.append(f"The issue is still there: {_describe(target)}")
        for issue in new_issues:
            # Same rule on the same element (its HTML changed): the fix did not work.
            same = any(_same_element(t, issue) for t in targets)
            out.append(f"{'The issue is still there (the element changed)' if same else 'New issue'}: "
                       f"{_describe(issue)}")
        return out

    def _open_ids(self, check: Check, r: VerifyResult, new_issues: list[dict]) -> list[str] | None:
        """If this fix is good enough to keep partly: the ids of its issues that are still there.
        None = not keepable (build failed, a new issue, nothing fixed, or too much left)."""
        if not check.build_ok or check.error:
            return None
        pairs = self._target_pairs(r)
        open_ids = [iid for iid, t in pairs if t["id"] in check.issues]
        for issue in new_issues:
            same = [iid for iid, t in pairs if _same_element(t, issue)]
            if not same:
                return None  # a really new issue: never keep
            open_ids += [i for i in same if i not in open_ids]
        total = len(r.issue_ids)
        if not open_ids or not total or (total - len(open_ids)) / total < PARTIAL_MIN:
            return None
        # Issues that could not be matched to the baseline count as open too (never claim more).
        matched = {iid for iid, _ in pairs}
        return open_ids + [i for i in r.issue_ids if i not in matched and i not in open_ids]

    def _partly_verified(self, r: VerifyResult, diff: str, open_ids: list[str], n: int) -> None:
        r.diff = diff
        r.status = "verified"
        r.open_issue_ids = open_ids
        r.issue_ids = [i for i in r.issue_ids if i not in open_ids]
        r.reason = (f"Partly fixed: {len(r.issue_ids)} issue(s) gone, {len(open_ids)} still there. "
                    "Build passes, no new issues.")
        r.attempts.append({"n": len(r.attempts) + 1, "source": "partial", "diff": diff, "build_ok": True,
                           "verified": True, "reason": f"kept attempt {n}: {r.reason}"})
        self.log(f"  => PARTLY VERIFIED (attempt {n}): {len(r.issue_ids)} fixed, {len(open_ids)} still open")

    def _targets(self, r: VerifyResult) -> list[dict]:
        return [t for _, t in self._target_pairs(r)]

    def _target_pairs(self, r: VerifyResult) -> list[tuple[str, dict]]:
        """(issue id, the issue as it appears in the baseline): ids can differ between servers."""
        base = self.baseline.issues if self.baseline else {}
        by_id = {i["id"]: i for i in self.located.get("issues", [])}
        out = []
        for iid in r.issue_ids:
            if iid in base:
                out.append((iid, base[iid]))
                continue
            orig = by_id.get(iid)
            if orig:  # same rule and same CSS selector = same element
                match = next((b for b in base.values() if _same_element(b, orig)), None)
                if match:
                    out.append((iid, match))
        return out

    def _new_issues(self, check: Check) -> list[dict]:
        base = self.baseline.issues if self.baseline else {}
        return [i for iid, i in check.issues.items() if iid not in base]

    # ------------------------------------------------------------ helpers

    def _contents(self, diffs: list[str]) -> dict[str, str]:
        return apply_all(_LazyOriginals(self), diffs)

    def original(self, rel: str) -> str:
        if rel not in self._originals:
            self._originals[rel] = self._read(rel)
        return self._originals[rel]

    def _verified(self, r: VerifyResult, source: str, check: Check) -> None:
        r.status = "verified"
        r.reason = "Build passes, the issue is gone, no new issues."
        r.attempts.append({"n": len(r.attempts) + 1, "source": source, "diff": r.diff,
                           "build_ok": True, "verified": True, "reason": "verified"})

    def _new_result(self, f: dict) -> VerifyResult:
        return VerifyResult(location=f["location"], file=f.get("file"), line=f.get("line"),
                            rules=f.get("rules", []), issue_ids=f.get("issue_ids", []),
                            status="failed", summary=f.get("summary", ""), review=f.get("review", False),
                            reviewer=f.get("reviewer"))

    def combined_patch(self, results: list[VerifyResult]) -> str:
        contents = self._contents([r.diff for r in results if r.status == "verified"])
        return "".join(unified_diff(rel, self.original(rel), contents[rel]) for rel in sorted(contents))


class _LazyOriginals(dict):
    """Reads original files only when a diff needs them."""

    def __init__(self, v: Verifier) -> None:
        super().__init__()
        self.v = v

    def __missing__(self, rel: str) -> str:
        return self.v.original(rel)


def _same_element(a: dict, b: dict) -> bool:
    """The same rule on the same element in the same theme. A fix for the light theme that breaks the
    dark one made a NEW issue: it must not pass as "the old one is still there"."""
    return (a["rule"], a.get("selector"), a.get("theme", "light")) == \
        (b["rule"], b.get("selector"), b.get("theme", "light"))


def _describe(issue: dict) -> str:
    html = issue.get("html", "")
    html = html if len(html) <= 160 else html[:160] + "..."
    dark = " in DARK mode" if issue.get("theme") == "dark" else ""
    return f"{issue['rule']}{dark} ({issue.get('help', '')}) on {html}"


# ---------------------------------------------------------------- the real checker


class SiteChecker:
    """Checker that builds the sandbox, serves it and scans the same pages as the original scan."""

    def __init__(self, sandbox: Any, page_paths: list[str], scan_options: dict) -> None:
        self.sandbox = sandbox
        self.page_paths = page_paths
        self.scan_options = scan_options

    def __call__(self, contents: dict[str, str]) -> Check:
        from scanner.scan import ScanOptions, scan
        from .sandbox import SandboxError

        self.sandbox.set_files(contents)
        ok, log = self.sandbox.build()
        if not ok:
            return Check(False, log)
        try:
            with self.sandbox.serve() as base:
                opts = ScanOptions(tags=self.scan_options.get("tags"),
                                   exclude_selectors=self.scan_options.get("exclude_selectors") or [],
                                   dark=self.scan_options.get("dark", True),
                                   dark_toggle=self.scan_options.get("dark_toggle"))
                report = asyncio.run(scan([base + p for p in self.page_paths], opts))
        except SandboxError as exc:
            return Check(True, log, error=str(exc))
        failed = [p["url"] for p in report.get("pages", []) if p.get("error") and p.get("status") != 404]
        if failed:
            return Check(True, log, error=f"pages failed to load: {', '.join(failed[:3])}")
        dark = {path for p in report["pages"] if p["dark"]["tested"] for path in page_paths({"pages": [p]})}
        return Check(True, log, {i["id"]: i for i in report.get("issues", [])}, dark_pages=dark)


def page_paths(scan_report: dict) -> list[str]:
    """Paths of the pages that loaded in the original scan (e.g. ['/', '/contact'])."""
    from urllib.parse import urlsplit
    out = []
    for p in scan_report.get("pages", []):
        if p.get("ok"):
            u = urlsplit(p.get("final_url") or p["url"])
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            if path not in out:
                out.append(path)
    return out
