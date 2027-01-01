"""The Reviewer agent, and the fix -> review -> fix again loop.

Reviewer loop (same shape as the fixer's):
    send fix + read-only tools -> Claude views code -> ... -> submit_review(verdict, reason)
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from fixer.agent import (DEFAULT_EFFORT, DEFAULT_MODEL, FALLBACK_BETA, MAX_TOKENS, FixResult, Task,
                         Usage, _is_auth_error, _short_input)
from fixer.budget import BUDGET
from fixer.contrast import check_contrast
from fixer.prompts import EDITOR_TOOL
from fixer.workspace import ToolError, Workspace
from verifier.patch import PatchError, apply_all

from .prompts import SYSTEM_PROMPT, TOOLS, build_review_task


@dataclass
class Review:
    verdict: str  # approve | reject | error
    reason: str = ""
    suggestion: str | None = None
    turns: int = 0
    tool_calls: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    seconds: float = 0.0


class Reviewer:
    def __init__(self, client: Any, repo: Path, *, model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT,
                 max_turns: int = 10, fallbacks: bool = True, log: Callable[[str], None] | None = None) -> None:
        self.client = client
        self.repo = repo
        self.model = model
        self.effort = effort
        self.max_turns = max_turns
        self.fallbacks = fallbacks
        self.log = log or (lambda _m: None)

    def workspace_with(self, diff: str) -> Workspace:
        """A read-only view of the repo with this fix applied."""
        ws = Workspace(self.repo)

        class Originals(dict):
            def __missing__(self, rel):
                return ws.original(rel)

        ws.changes = apply_all(Originals(), [diff])
        ws.new_files = {rel for rel in ws.changes if not (self.repo / rel).exists()}
        return ws

    def review(self, task: Task, diff: str, summary: str) -> Review:
        t0 = time.monotonic()
        usage = Usage()
        out = Review(verdict="error")
        try:
            ws = self.workspace_with(diff)
        except (PatchError, KeyError) as exc:
            out.reason = f"The fix does not apply to the files: {exc}"
            return out
        messages: list[dict] = [{"role": "user", "content": build_review_task(task.location, task.issues, diff, summary)}]
        try:
            for turn in range(1, self.max_turns + 1):
                out.turns = turn
                response = self._call(messages)
                usage.add(response.usage)
                if response.stop_reason in ("refusal", "max_tokens"):
                    out.reason = f"The review stopped early ({response.stop_reason})."
                    break
                messages.append({"role": "assistant", "content": response.content})
                tool_uses = [b for b in response.content if b.type == "tool_use"]
                if not tool_uses:
                    out.reason = "The reviewer finished without calling submit_review."
                    break
                results, done = [], False
                for block in tool_uses:
                    if block.name == "submit_review":
                        v = block.input.get("verdict")
                        if v in ("approve", "reject"):
                            out.verdict, out.reason = v, block.input.get("reason", "")
                            out.suggestion = block.input.get("suggestion")
                            done = True
                        text, err = "Review recorded.", False
                    else:
                        text, err = self._run_tool(ws, block.name, block.input)
                    out.tool_calls.append({"tool": block.name, "input": _short_input(block.input), "error": err})
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": text,
                                    **({"is_error": True} if err else {})})
                if done:
                    break
                messages.append({"role": "user", "content": results})
            else:
                out.reason = f"No verdict after {self.max_turns} turns."
        except Exception as exc:
            if _is_auth_error(exc):
                raise
            out.verdict, out.reason = "error", f"{type(exc).__name__}: {exc}"
        out.usage = asdict(usage)
        out.cost_usd = round(usage.cost(self.model), 5)
        out.seconds = round(time.monotonic() - t0, 2)
        return out

    def _call(self, messages: list[dict]) -> Any:
        kwargs: dict[str, Any] = dict(model=self.model, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT, tools=TOOLS,
                                      messages=messages, output_config={"effort": self.effort},
                                      cache_control={"type": "ephemeral"})
        if self.fallbacks:
            kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")
        # stop before spending more than the run's limit
        response = BUDGET.call(self.model, lambda: self.client.beta.messages.create(**kwargs))
        return response

    @staticmethod
    def _run_tool(ws: Workspace, name: str, args: dict) -> tuple[str, bool]:
        try:
            if name == EDITOR_TOOL:
                if args.get("command") != "view":
                    return "Error: the reviewer is read-only. Use view, then submit_review.", True
                return ws.editor(args), False
            if name == "search_code":
                return ws.search_code(args["query"], bool(args.get("regex")), args.get("path_glob")), False
            if name == "check_contrast":  # variables are read from the files WITH the fix
                return check_contrast(args, ws), False
            return f"Unknown tool: {name}", True
        except ToolError as exc:
            return f"Error: {exc}", True
        except (KeyError, TypeError, ValueError) as exc:
            return f"Error: bad input for {name}: {exc}", True


# ---------------------------------------------------------------- fix <-> review loop


def second_attempt_cost(fix_usd: float, review_usd: float) -> float:
    """What a new fix and its review will cost: like the first ones, plus 25% for the longer task.
    The price of the first fix can be unknown (a ready fixes file): then count it like a review."""
    return 1.25 * (max(fix_usd, review_usd) + review_usd) + BUDGET.estimate()  # + room for its last call


def review_loop(task: Task, fix: FixResult | dict, reviewer: Reviewer,
                refix: Callable[[Task, str], FixResult] | None, max_rounds: int = 2,
                log: Callable[[str], None] | None = None, first: Review | None = None) -> dict:
    """Review a fix; on reject, ask the fixer again (max_rounds times). Returns the final fix as a dict.
    `first` = the first review, if it was already made.

    A second attempt (new fix + its review) only starts if the budget can pay for all of it.

    The dict gets "reviewer" (last verdict) and "review_rounds" (history). A fix still rejected at the
    end gets status "rejected", so it never reaches the PR.
    """
    log = log or (lambda _m: None)
    current = asdict(fix) if isinstance(fix, FixResult) else dict(fix)
    rounds: list[dict] = []
    extra_cost = 0.0
    r = first or reviewer.review(task, current["diff"], current.get("summary", ""))
    for n in range(max_rounds + 1):
        extra_cost += r.cost_usd
        rounds.append({"round": n + 1, "verdict": r.verdict, "reason": r.reason, "suggestion": r.suggestion,
                       "diff": current["diff"], "cost_usd": r.cost_usd})
        log(f"      review {n + 1}: {r.verdict.upper()} - {r.reason}")
        if r.verdict != "reject" or refix is None or n == max_rounds:
            break
        feedback = ("## The reviewer rejected your previous fix\n"
                    f"Previous fix:\n```diff\n{current['diff'].strip()}\n```\n"
                    f"Reason: {r.reason}\n" + (f"Suggestion: {r.suggestion}\n" if r.suggestion else "")
                    + "The files are back to their original state. Make a better fix.")
        needed = second_attempt_cost(current.get("cost_usd") or 0, r.cost_usd)
        with BUDGET.ticket(needed) as paid:
            if not paid:
                reason = f"BudgetExceeded: not started, a second attempt costs about ${needed:.2f} and less is left"
                log(f"      second attempt {reason.removeprefix('BudgetExceeded: ')}")
                rounds.append({"round": n + 2, "verdict": "fixer_failed", "reason": reason, "diff": "", "cost_usd": 0.0})
                break
            new = refix(task, feedback)
            extra_cost += new.cost_usd or 0
            if new.status != "fixed":
                rounds.append({"round": n + 2, "verdict": "fixer_" + new.status,
                               "reason": new.error or new.summary, "diff": "", "cost_usd": new.cost_usd})
                break
            keep = {k: current[k] for k in ("location", "file", "line", "rules", "issue_ids", "review")}
            current = {**asdict(new), **keep}
            r = reviewer.review(task, current["diff"], current.get("summary", ""))
    last = rounds[-1]
    # The reviewer's own words. If the fixer's new attempt then failed (e.g. the budget ran out),
    # that is the LAST round, but the reason the user needs is still the reviewer's.
    verdicts = [x for x in rounds if x["verdict"] in ("approve", "reject")]
    judged = verdicts[-1] if verdicts and last["verdict"] != "error" else last
    current["reviewer"] = {"verdict": judged["verdict"],
                           "reason": judged["reason"], "suggestion": judged.get("suggestion"),
                           "rounds": len(verdicts)}
    current["review_rounds"] = rounds
    current["review_cost_usd"] = round(extra_cost, 5)
    if last["verdict"] != "approve" and last["verdict"] != "error":
        current["status"] = "rejected"
        current["error"] = f"Rejected by the reviewer: {judged['reason']}"
        if last["verdict"].startswith("fixer_"):
            why = (last.get("reason") or "").split(":")[0]  # e.g. "BudgetExceeded"
            budget = "budget" in (last.get("reason") or "").lower()
            current["error"] += (" (Ableo did not make a new fix: the Claude budget ran out.)" if budget
                                 else f" (Ableo's new fix did not work: {why}.)")
        current["diff"] = ""
    return current
