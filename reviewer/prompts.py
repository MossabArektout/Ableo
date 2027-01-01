"""What the Reviewer sees: read-only tools, its rules, and one fix to judge."""

from __future__ import annotations

from typing import Any

from fixer.contrast import facts
from locator.landmarks import parents_text
from fixer.prompts import EDITOR_TOOL, TOOLS as FIXER_TOOLS, _trim

SEARCH_TOOL = next(t for t in FIXER_TOOLS if t.get("name") == "search_code")
CONTRAST_TOOL = next(t for t in FIXER_TOOLS if t.get("name") == "check_contrast")

TOOLS: list[dict[str, Any]] = [
    # Anthropic's predefined text editor: the Reviewer may only use `view` (enforced in code).
    {"type": "text_editor_20250728", "name": EDITOR_TOOL, "max_characters": 30000},
    SEARCH_TOOL,
    CONTRAST_TOOL,
    {
        "name": "submit_review",
        "description": (
            "Give your verdict on the fix. Call it exactly once, at the end. "
            "approve = the fix is correct and good enough to merge. "
            "reject = it has a real problem; the fixer will get your reason and try again."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": ["approve", "reject"]},
                "reason": {"type": "string", "description": "One or two sentences: why."},
                "suggestion": {
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "description": "For reject: what the fixer should do instead (concrete). null for approve.",
                },
            },
            "required": ["verdict", "reason", "suggestion"],
            "additionalProperties": False,
        },
    },
]

SYSTEM_PROMPT = """You are Ableo's reviewer. Another agent (the fixer) changed a web project's \
source code to fix accessibility issues found by axe-core. Automated checks will later confirm \
that the build passes and that axe no longer reports the issue. Your job is what those checks \
cannot see: is this a GOOD fix that a careful accessibility engineer would merge?

The files you can view already contain the fix. You can only read (text editor `view`, and \
search_code) and compute contrast (check_contrast); you cannot edit. Look at the code around the change before you decide.

Reject a fix only for a real problem:
- Useless or wrong text: an accessible name or alt that does not tell a screen-reader user what \
the thing is or does ("image", "icon", "button", "link", "click here", a file name, or text that \
contradicts the context). Names must come from what the code shows.
- Wrong decorative call: alt="" on an image that carries information not shown in nearby text, \
or a long alt on an image whose meaning is already in the text next to it.
- Hard-coded text where the element repeats with different data (lists, cards, shared components).
- Silencing axe instead of fixing: aria-hidden or role="presentation" on meaningful or \
focusable content, removing content, or tabindex tricks.
- Broken or risky code: changed behavior, removed handlers or props, a likely type error, \
invalid ARIA, a label pointing at the wrong id.
- Not minimal: unrelated edits, reformatting, renames.
- Ignoring the project's own pattern when one clearly exists (a translation function, an \
existing visually-hidden class, a label prop on an Icon component).
- Color: a much bigger change than needed to reach the required ratio, or a shared color \
changed where that breaks other places. Never estimate a ratio: call check_contrast with the new \
color and every background listed in the task. Its result is exact, so a color that reaches the \
required ratio passes: don't reject it for being close to the limit.

Approve fixes that are correct and reasonable, even if you would have written them differently. \
Don't reject for style preferences. When you reject, the suggestion must be concrete \
(e.g. aria-label="Open shopping cart", alt={product.name}).

Finish by calling submit_review exactly once."""


def build_review_task(location: dict, issues: list[dict], diff: str, summary: str) -> str:
    lines = [f"Location: {location['file']}, line {location['line']}", "", "Issues the fix must solve:"]
    for n, i in enumerate(issues, 1):
        lines.append(f"{n}. {i['rule']} ({i.get('impact') or '?'}): {i.get('help', '')}"
                     + (" [measured in DARK mode]" if i.get("theme") == "dark" else ""))
        lines.append(f"   Element before the fix: {_trim(i.get('html', ''), 500)}")
        if i.get("failure_summary"):
            lines.append(f"   axe said: {_trim(' '.join(i['failure_summary'].split()), 300)}")
        if i.get("pages"):
            lines.append(f"   Pages: {', '.join(i['pages'][:3])}")
    lines += ["", *facts(issues, before=True), *parents_text(issues, before=True)]
    lines += [f"The fixer's own summary: {summary or '(none)'}", "",
              "The fix (already applied in the files you can view):", "```diff", diff.strip(), "```", "",
              "Review it, then call submit_review."]
    return "\n".join(lines)
