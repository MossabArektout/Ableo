"""The fixer agent: one Claude conversation per source location.

The loop (same as in the lesson):
    send task + tools -> Claude asks for a tool -> we run it -> send the result
    -> ... until Claude stops asking (end_turn).
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .budget import BUDGET
from .contrast import check_contrast
from .prompts import EDITOR_TOOL, SYSTEM_PROMPT, TOOLS, build_task
from .workspace import ToolError, Workspace

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"
MAX_TOKENS = 16000
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# USD per 1M tokens: (input, output, cache read). Cache writes cost 1.25x input.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    requests: int = 0

    def add(self, u: Any) -> None:
        self.requests += 1
        self.input_tokens += getattr(u, "input_tokens", 0) or 0
        self.output_tokens += getattr(u, "output_tokens", 0) or 0
        self.cache_read_tokens += getattr(u, "cache_read_input_tokens", 0) or 0
        self.cache_write_tokens += getattr(u, "cache_creation_input_tokens", 0) or 0

    def cost(self, model: str) -> float:
        p_in, p_out, p_cache = PRICES.get(model, PRICES[DEFAULT_MODEL])
        return (self.input_tokens * p_in + self.output_tokens * p_out
                + self.cache_read_tokens * p_cache + self.cache_write_tokens * p_in * 1.25) / 1e6

    def merge(self, other: "Usage") -> None:
        for k in asdict(self):
            setattr(self, k, getattr(self, k) + getattr(other, k))


@dataclass
class FixResult:
    location: str  # "file:line" (the main one)
    file: str | None
    line: int | None
    rules: list[str]
    issue_ids: list[str]
    status: str  # fixed | flagged | failed
    summary: str = ""
    review: bool = False  # fix changes the look: PR asks for a visual check
    diff: str = ""
    files_changed: list[str] = field(default_factory=list)
    flag: dict | None = None
    tool_calls: list[dict] = field(default_factory=list)
    turns: int = 0
    usage: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    seconds: float = 0.0
    model: str | None = None
    error: str | None = None
    locations: list[str] = field(default_factory=list)  # all file:line covered (groups have several)
    group: str | None = None  # the Orchestrator's group name


# ---------------------------------------------------------------- planning


@dataclass
class Task:
    location: dict  # the main location (the first one, for a group)
    issues: list[dict]  # all issues; in a group they can sit at different locations
    review: bool
    note: str = ""  # e.g. the Orchestrator's reason for grouping these issues

    @property
    def locations(self) -> list[str]:
        """Every file:line this task covers, in order."""
        out = [f"{self.location['file']}:{self.location['line']}"]
        for i in self.issues:
            src = i.get("source", {})
            if src.get("file"):
                loc = f"{src['file']}:{src.get('line')}"
                if loc not in out:
                    out.append(loc)
        return out


def plan(located: dict, policy: dict[str, dict], families: set[str] | None = None,
         rules: set[str] | None = None) -> tuple[list[Task], list[FixResult]]:
    """Split the work: tasks for Claude, and issues flagged without calling Claude."""
    by_id = {i["id"]: i for i in located.get("issues", [])}
    tasks: list[Task] = []
    flagged: list[FixResult] = []

    def wanted(rule: str) -> bool:
        p = policy.get(rule, {})
        if rules and rule not in rules:
            return False
        if families and p.get("action") == "fix" and p.get("family") not in families:
            return False
        return True

    for loc in located.get("locations", []):
        issues = [by_id[i] for i in loc["issues"] if i in by_id and wanted(by_id[i]["rule"])]
        fixable = [i for i in issues if policy.get(i["rule"], {}).get("action") == "fix"]
        for i in issues:
            if policy.get(i["rule"], {}).get("action") != "fix":
                flagged.append(_flag(i, "rule", policy.get(i["rule"], {}).get("reason")
                                     or "This rule is flagged in fixer/rules.json."))
        if fixable:
            review = any(policy[i["rule"]].get("review") for i in fixable)
            tasks.append(Task(loc, fixable, review))

    for issue in located.get("issues", []):
        if issue.get("source", {}).get("status") != "found" and wanted(issue["rule"]):
            reason = issue.get("source", {}).get("reason") or "The locator could not find this element in the code."
            flagged.append(_flag(issue, "not_in_code", reason))
    return tasks, flagged


def _flag(issue: dict, kind: str, reason: str) -> FixResult:
    src = issue.get("source", {})
    return FixResult(
        location=f"{src.get('file')}:{src.get('line')}" if src.get("file") else "-",
        file=src.get("file"), line=src.get("line"), rules=[issue["rule"]], issue_ids=[issue["id"]],
        status="flagged", summary=reason, flag={"kind": kind, "reason": reason},
    )


# ---------------------------------------------------------------- the agent loop


class Fixer:
    def __init__(self, client: Any, workspace: Workspace, policy: dict[str, dict], *,
                 model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT, max_turns: int = 12,
                 fallbacks: bool = True, log: Callable[[str], None] | None = None) -> None:
        self.client = client
        self.ws = workspace
        self.policy = policy
        self.model = model
        self.effort = effort
        self.max_turns = max_turns
        self.fallbacks = fallbacks
        self.log = log or (lambda _msg: None)

    def _call(self, messages: list[dict]) -> Any:
        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=MAX_TOKENS,
            system=SYSTEM_PROMPT,
            tools=TOOLS,
            messages=messages,
            output_config={"effort": self.effort},
            # The system prompt and tools are the same for every task: cache them.
            cache_control={"type": "ephemeral"},
        )
        if self.fallbacks:
            # If the model declines a request, the API retries it on a fallback model.
            kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")
        # stop before spending more than the run's limit
        response = BUDGET.call(self.model, lambda: self.client.beta.messages.create(**kwargs))
        return response

    def fix(self, task: Task, feedback: str | None = None) -> FixResult:
        """Fix one location. `feedback` = why the last fix failed verification (for a retry)."""
        loc = task.location
        t0 = time.monotonic()
        before = self.ws.snapshot()
        usage = Usage()
        result = FixResult(
            location=f"{loc['file']}:{loc['line']}", file=loc["file"], line=loc["line"],
            rules=sorted({i["rule"] for i in task.issues}), issue_ids=[i["id"] for i in task.issues],
            status="failed", review=task.review, locations=task.locations,
        )
        prompt = build_task(loc, task.issues, self.policy, note=task.note)
        if feedback:
            prompt += "\n\n" + feedback
        messages: list[dict] = [{"role": "user", "content": prompt}]
        flag: dict | None = None
        final_text = ""

        try:
            for turn in range(1, self.max_turns + 1):
                result.turns = turn
                response = self._call(messages)
                usage.add(response.usage)
                result.model = getattr(response, "model", self.model)

                if response.stop_reason == "refusal":
                    raise _Stop("Claude declined this request (refusal).")
                if response.stop_reason == "max_tokens":
                    raise _Stop("Claude's answer was cut off (max_tokens).")

                # Keep Claude's whole message (text, thinking and tool requests) in the history.
                messages.append({"role": "assistant", "content": response.content})
                tool_uses = [b for b in response.content if b.type == "tool_use"]
                if response.stop_reason != "tool_use" or not tool_uses:
                    final_text = " ".join(b.text for b in response.content if b.type == "text").strip()
                    break

                results = []
                for block in tool_uses:
                    output, is_error = self._run_tool(block.name, block.input)
                    result.tool_calls.append({"tool": block.name, "input": _short_input(block.input),
                                              "error": is_error})
                    self.log(f"      {'x' if is_error else '-'} {block.name}({_short_input(block.input)})")
                    if block.name == "flag_issue" and not is_error:
                        flag = dict(block.input)
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": output, **({"is_error": True} if is_error else {})})
                # All results go back in ONE message.
                messages.append({"role": "user", "content": results})
            else:
                raise _Stop(f"Stopped after {self.max_turns} turns without finishing.")

            if flag:
                self.ws.restore(before)  # a flagged issue keeps no half-done changes
                result.status = "flagged"
                result.flag = {"kind": "agent", **flag}
                result.summary = flag.get("reason", "")
            else:
                result.diff = self.ws.diff(since=before)
                result.files_changed = sorted(
                    f for f in self.ws.changes
                    if self.ws.changes[f] != before["changes"].get(f, self.ws.original(f)))
                if result.diff:
                    result.status = "fixed"
                    result.summary = final_text or "Fixed."
                else:
                    result.status = "failed"
                    result.error = "Claude finished without changing anything."
                    result.summary = final_text
        except _Stop as stop:
            self.ws.restore(before)
            result.status = "failed"
            result.error = str(stop)
        except Exception as exc:  # API or network problems: record, keep going
            self.ws.restore(before)
            result.status = "failed"
            result.error = f"{type(exc).__name__}: {exc}"
            if _is_auth_error(exc):
                raise
        result.usage = asdict(usage)
        result.cost_usd = round(usage.cost(self.model), 5)
        result.seconds = round(time.monotonic() - t0, 2)
        return result

    def _run_tool(self, name: str, args: dict) -> tuple[str, bool]:
        """Run one tool. Problems go back to Claude as errors, so it can try again."""
        try:
            if name == EDITOR_TOOL:  # Anthropic's text editor: view / str_replace / insert / create
                return self.ws.editor(args), False
            if name == "search_code":
                return self.ws.search_code(args["query"], bool(args.get("regex")), args.get("path_glob")), False
            if name == "check_contrast":
                return check_contrast(args, self.ws), False
            if name == "flag_issue":
                return "Flagged. Finish with one short sentence.", False
            return f"Unknown tool: {name}", True
        except ToolError as exc:
            return f"Error: {exc}", True
        except (KeyError, TypeError, ValueError) as exc:
            return f"Error: bad input for {name}: {exc}", True


class _Stop(Exception):
    pass


def _is_auth_error(exc: Exception) -> bool:
    """Problems that will hit every location the same way: stop instead of failing them all."""
    name = type(exc).__name__
    msg = str(exc).lower()
    return (name in ("AuthenticationError", "PermissionDeniedError")
            or "credit balance" in msg
            or "could not resolve authentication" in msg)  # no key / no sign-in at all


def _short_input(data: dict) -> str:
    text = json.dumps(data, ensure_ascii=False)
    return text if len(text) <= 120 else text[:117] + "..."


def load_policy(path: Path) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {r["rule"]: r for r in data["rules"]}
