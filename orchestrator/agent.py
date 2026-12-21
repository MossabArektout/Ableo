"""The Orchestrator: Claude plans the groups, code checks the plan and runs fixers in parallel.

    tasks (from fixer.plan) -> Claude: submit_plan(groups, skip) -> validate (code)
        -> lanes: groups that share a file go in the same lane (never two fixers on one file)
        -> lanes run in parallel; inside a lane, groups run one after another
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from fixer.agent import (DEFAULT_EFFORT, DEFAULT_MODEL, FALLBACK_BETA, MAX_TOKENS, FixResult, Task, Usage,
                         _is_auth_error, _short_input)
from fixer.budget import BUDGET
from fixer.workspace import Workspace
from reviewer.agent import Reviewer

from .prompts import SYSTEM_PROMPT, TOOLS, build_plan_task

MAX_GROUP = 8  # bigger groups are split: one conversation should stay focused


@dataclass
class Group:
    name: str
    task_ids: list[str]
    reason: str = ""


@dataclass
class Plan:
    groups: list[Group]
    skip: list[dict] = field(default_factory=list)  # {task_id, reason}
    source: str = "simple"  # claude | simple
    notes: list[str] = field(default_factory=list)  # what the code corrected
    usage: dict = field(default_factory=dict)
    cost_usd: float = 0.0


# ---------------------------------------------------------------- planning


def task_ids(tasks: list[Task]) -> dict[str, Task]:
    return {f"T{n}": t for n, t in enumerate(tasks, 1)}


def simple_plan(tasks: dict[str, Task]) -> Plan:
    """The fallback: one group per location, in the original order."""
    return Plan([Group(f"{t.location['file']}:{t.location['line']}", [tid]) for tid, t in tasks.items()])


def validate_plan(raw: dict, tasks: dict[str, Task]) -> Plan:
    """Never trust a plan blindly: every task exactly once, no unknown ids, no giant groups."""
    plan = Plan([], source="claude")
    seen: set[str] = set()
    for g in raw.get("groups", []):
        ids = []
        for tid in g.get("task_ids", []):
            if tid not in tasks:
                plan.notes.append(f"unknown task id {tid!r} ignored")
            elif tid in seen:
                plan.notes.append(f"{tid} was in two groups: kept the first")
            else:
                ids.append(tid)
                seen.add(tid)
        for k in range(0, len(ids), MAX_GROUP):
            part = ids[k:k + MAX_GROUP]
            if part:
                suffix = f" ({k // MAX_GROUP + 1})" if len(ids) > MAX_GROUP else ""
                plan.groups.append(Group(g.get("name", "group") + suffix, part, g.get("reason", "")))
    for s in raw.get("skip", []):
        tid = s.get("task_id")
        if tid in tasks and tid not in seen:
            plan.skip.append({"task_id": tid, "reason": s.get("reason", "")})
            seen.add(tid)
    for tid in tasks:
        if tid not in seen:
            plan.notes.append(f"{tid} was missing from the plan: added as its own group")
            t = tasks[tid]
            plan.groups.append(Group(f"{t.location['file']}:{t.location['line']}", [tid]))
    return plan


class Planner:
    """The Orchestrator agent: one short conversation that ends with submit_plan."""

    def __init__(self, client: Any, repo: Path, *, model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT,
                 max_turns: int = 8, fallbacks: bool = True) -> None:
        self.client, self.repo, self.model, self.effort = client, repo, model, effort
        self.max_turns, self.fallbacks = max_turns, fallbacks

    def plan(self, tasks: dict[str, Task]) -> Plan:
        usage = Usage()
        ws = Workspace(self.repo)
        messages: list[dict] = [{"role": "user", "content": build_plan_task(tasks)}]
        raw = None
        problem = ""
        try:
            for _ in range(self.max_turns):
                kwargs: dict[str, Any] = dict(model=self.model, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT,
                                              tools=TOOLS, messages=messages, output_config={"effort": self.effort},
                                              cache_control={"type": "ephemeral"})
                if self.fallbacks:
                    kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")
                # stop before spending more than the run's limit
                response = BUDGET.call(self.model, lambda: self.client.beta.messages.create(**kwargs))
                usage.add(response.usage)
                if response.stop_reason in ("refusal", "max_tokens"):
                    problem = f"stopped early ({response.stop_reason})"
                    break
                messages.append({"role": "assistant", "content": response.content})
                uses = [b for b in response.content if b.type == "tool_use"]
                if not uses:
                    problem = "finished without submit_plan"
                    break
                results = []
                for b in uses:
                    if b.name == "submit_plan":
                        raw = dict(b.input)
                        text, err = "Plan received.", False
                    else:
                        text, err = Reviewer._run_tool(ws, b.name, b.input)
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": text,
                                    **({"is_error": True} if err else {})})
                if raw is not None:
                    break
                messages.append({"role": "user", "content": results})
            else:
                problem = f"no plan after {self.max_turns} turns"
        except Exception as exc:
            if _is_auth_error(exc):
                raise
            problem = f"{type(exc).__name__}: {exc}"
        plan = validate_plan(raw, tasks) if raw is not None else simple_plan(tasks)
        if raw is None:
            plan.notes.append(f"Claude's plan failed ({problem}): used the simple plan")
        plan.usage = asdict(usage)
        plan.cost_usd = round(usage.cost(self.model), 5)
        return plan


# ---------------------------------------------------------------- running the plan


def merge(group: Group, tasks: dict[str, Task]) -> Task:
    """One fixer task for the whole group."""
    ts = [tasks[t] for t in group.task_ids]
    issues = [i for t in ts for i in t.issues]
    return Task(ts[0].location, issues, any(t.review for t in ts), note=group.reason if len(ts) > 1 else "")


def lanes(groups: list[Group], tasks: dict[str, Task]) -> list[list[Group]]:
    """Groups that touch a common file share a lane, so two fixers never edit one file at once."""
    def files(g: Group) -> set[str]:
        return {loc.rsplit(":", 1)[0] for t in g.task_ids for loc in tasks[t].locations}

    out: list[tuple[set[str], list[Group]]] = []
    for g in groups:  # keeps the plan's order inside each lane
        fs = files(g)
        hits = [lane for lane in out if lane[0] & fs]
        if not hits:
            out.append((fs, [g]))
            continue
        first = hits[0]
        for other in hits[1:]:  # this group joins lanes together
            first[0].update(other[0])
            first[1].extend(other[1])
            out.remove(other)
        first[0].update(fs)
        first[1].append(g)
    order = {id(g): n for n, g in enumerate(groups)}
    return [sorted(lane, key=lambda g: order[id(g)]) for _, lane in out]


def run_plan(plan: Plan, tasks: dict[str, Task], make_fixer: Callable[[Workspace], Any], repo: Path, *,
             workers: int = 4, log: Callable[[str], None] = print) -> list[FixResult]:
    """Run the lanes in parallel. Each lane has its own workspace, so its diffs chain correctly."""
    work = lanes(plan.groups, tasks)
    lock = threading.Lock()
    results: list[list[FixResult]] = [[] for _ in work]
    auth_error: list[BaseException] = []
    total = len(plan.groups)
    done = [0]

    def say(msg: str) -> None:
        with lock:
            log(msg)

    def run_lane(n: int) -> None:
        fixer = make_fixer(Workspace(repo))
        for g in work[n]:
            if auth_error:
                return
            try:
                r = fixer.fix(merge(g, tasks))
            except Exception as exc:  # credentials: stop every lane
                auth_error.append(exc)
                return
            r.group = g.name
            results[n].append(r)
            with lock:
                done[0] += 1
                log(f"[{done[0]}/{total}] lane {n + 1}  {g.name}  {sorted(set(r.rules))}  "
                    f"=> {r.status.upper()} {('(' + r.error + ')') if r.error else ''}  "
                    f"[{r.turns} turns, ${r.cost_usd:.4f}, {r.seconds}s]")

    say(f"Running {total} group(s) in {len(work)} lane(s), {min(workers, len(work))} at a time ...")
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(work)))) as pool:
        list(pool.map(run_lane, range(len(work))))
    if auth_error:
        raise auth_error[0]
    return [r for lane in results for r in lane]
