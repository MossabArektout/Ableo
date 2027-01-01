"""What the Orchestrator sees: all the work, read-only tools, and submit_plan."""

from __future__ import annotations

from typing import Any

from fixer.agent import Task
from fixer.prompts import EDITOR_TOOL, _trim
from locator.landmarks import cause
from reviewer.prompts import SEARCH_TOOL

TOOLS: list[dict[str, Any]] = [
    {"type": "text_editor_20250728", "name": EDITOR_TOOL, "max_characters": 30000},  # view only
    SEARCH_TOOL,
    {
        "name": "submit_plan",
        "description": "Submit the plan. Call it exactly once, at the end. Every task id must appear "
                       "exactly once: in one group, or in skip.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "groups": {
                    "type": "array",
                    "description": "Work units, most important first. One fixer handles one group.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "Short name, e.g. 'Header icons'."},
                            "task_ids": {"type": "array", "items": {"type": "string"}},
                            "reason": {"type": "string", "description": "Why these belong together (one sentence)."},
                        },
                        "required": ["name", "task_ids", "reason"],
                        "additionalProperties": False,
                    },
                },
                "skip": {
                    "type": "array",
                    "description": "Tasks no code change in this repo can fix. Usually empty.",
                    "items": {
                        "type": "object",
                        "properties": {"task_id": {"type": "string"}, "reason": {"type": "string"}},
                        "required": ["task_id", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["groups", "skip"],
            "additionalProperties": False,
        },
    },
]

SYSTEM_PROMPT = """You are Ableo's orchestrator. Accessibility issues were found in a web project \
and traced to source locations. Each task below is one source location. Fixer agents will fix \
them; several fixers work at the same time. Your job is the plan: how to group the tasks.

Group tasks when one fixer should see them together:
- the same root cause (e.g. a shared component, and the places that use it). Tasks whose "cause" line \
names the same parent element must be in one group: one change fixes them all,
- the same component or the same small feature (e.g. all fields of one form),
- fixes that must agree (e.g. labels in one form, or the same icon button used in several places).
Keep unrelated tasks in separate groups: small groups finish faster and fail alone. Aim for \
groups of 1 to 6 tasks.

Order groups by importance: shared components and root causes first (fixing them can fix many \
pages), then critical and serious issues.

Skip a task ONLY when no change to this repo's code can fix it (e.g. the element is injected by a \
third-party script, or the content comes from a CMS). Hard or visual fixes are not a reason to \
skip. When unsure, group it, don't skip it.

You can view files and search the code (read-only) if a task is unclear. Be quick: usually the \
task list is enough. Finish by calling submit_plan exactly once."""


def build_plan_task(tasks: dict[str, Task]) -> str:
    lines = [f"{len(tasks)} task(s):", ""]
    for tid, t in tasks.items():
        rules = ", ".join(sorted({i["rule"] for i in t.issues}))
        impact = max((i.get("impact") or "" for i in t.issues), key=_rank)
        src = t.issues[0].get("source", {}) if t.issues else {}
        lines.append(f"{tid}: {t.location['file']}:{t.location['line']}  [{rules}] {impact}  "
                     f"locator {src.get('confidence', '?')}")
        lines.append(f"    element: {_trim(' '.join(t.issues[0].get('html', '').split()), 160)}")
        pages = {p for i in t.issues for p in i.get("pages", [])}
        if len(pages) > 1:
            lines.append(f"    on {len(pages)} pages")
        for why in list(dict.fromkeys(filter(None, map(cause, t.issues))))[:3]:
            lines.append(f"    cause: {why}")
        if src.get("definition"):
            d = src["definition"]
            lines.append(f"    usage of shared component {d['file']}:{d['line']}")
    lines += ["", "Make the plan and call submit_plan."]
    return "\n".join(lines)


def _rank(impact: str) -> int:
    return {"critical": 4, "serious": 3, "moderate": 2, "minor": 1}.get(impact, 0)
