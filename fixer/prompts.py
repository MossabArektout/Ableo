"""What Claude sees: the tool definitions, the system prompt, and one task per source line."""

from __future__ import annotations

import json
from typing import Any

from locator.landmarks import parents_text

from .contrast import facts

EDITOR_TOOL = "str_replace_based_edit_tool"

# 1. Anthropic's predefined text editor tool: declared by type + name only (no
#    schema). Claude is trained on it, so it views and edits files reliably.
#    Our code behind it (workspace.py) keeps the edits safe and in memory.
# 2. Three Ableo tools with our own schemas. strict=True: the API guarantees
#    Claude's inputs match them.
TOOLS: list[dict[str, Any]] = [
    {"type": "text_editor_20250728", "name": EDITOR_TOOL, "max_characters": 30000},
    {
        "name": "search_code",
        "description": (
            "Search all source files for text and return matching lines as path:line: text. "
            "Use it to find where a component is used, where a prop comes from, how the project "
            "names things (e.g. an existing translation function), or the real location when "
            "the reported one looks wrong."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Text to find (or a regex if regex=true)."},
                "regex": {"type": "boolean", "description": "Treat query as a Python regex."},
                "path_glob": {"anyOf": [{"type": "string"}, {"type": "null"}], "description": "Only search paths matching this glob, e.g. components/*. null = all."},
            },
            "required": ["query", "regex", "path_glob"],
            "additionalProperties": False,
        },
    },
    {
        "name": "check_contrast",
        "description": (
            "Compute the exact WCAG contrast ratio of a text color on one or more backgrounds, with the same "
            "math as axe. If it is too low, it also returns the closest color that passes on ALL the "
            "backgrounds. Call it for every color you choose or judge, never estimate a ratio. Colors can be "
            "#hex, rgb(), hsl(), oklch(), a basic CSS name, a CSS variable of this repo (--primary or var(--primary)) or a "
            "Tailwind color or class (pink-600, text-pink-600/80). If the element or a parent has an opacity, "
            "include it in the text color: rgb(51 51 51 / 0.6)."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "text_color": {"type": "string", "description": "The color of the text."},
                "backgrounds": {"type": "array", "items": {"type": "string"},
                                "description": "Every background this text appears on (see the measured ones in the task)."},
                "required_ratio": {"type": "number", "enum": [3, 4.5, 7],
                                   "description": "The ratio axe expects, given in the task."},
            },
            "required": ["text_color", "backgrounds", "required_ratio"],
            "additionalProperties": False,
        },
    },
    {
        "name": "flag_issue",
        "description": (
            "Use ONLY when this issue truly cannot be fixed by changing the code in this repo: "
            "e.g. the element comes from a third-party script or CMS content, or the fix needs "
            "information nobody can get from the code (what is said in a video). Do not use it "
            "because a fix is hard or changes the look. Explain the reason so a human can act."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Why it can't be fixed in the code, in one or two sentences."},
                "suggestion": {"type": "string", "description": "What a human should do instead."},
            },
            "required": ["reason", "suggestion"],
            "additionalProperties": False,
        },
    },
]

SYSTEM_PROMPT = """You are Ableo's fixer. You fix web accessibility issues found by axe-core in a \
web project's source code (Next.js, React, Nuxt, Vue or plain HTML). Each task is one place in the \
code, with one or more issues that the scanner found and the locator traced back to that line.

How to work:
1. View the reported file around the reported line with the text editor tool. The location comes from a matching step and \
has a confidence level; check that the code really produces the reported element. If it doesn't, \
use search_code to find the right place.
2. Fix the issue with the smallest change that makes the element accessible. Follow the fix \
strategy given for the rule.
3. Edit with the text editor's str_replace command (old_str copied exactly from the view, \
without line numbers, unique in the file). Edits go to a working copy that is verified before \
anyone merges it. Create a new file only if the fix really needs one.
4. When you are done, reply with one short sentence saying what you changed and why. \
Do not mention testing, scanning or verifying: another step does that after you.

Rules for good fixes:
- Change only what the issue needs. Keep the code style, quotes, indentation and formatting. \
Don't refactor, rename, reorder or reformat anything else.
- Never break behavior: keep handlers, props, types and imports working. The project must still build.
- Accessible names and alt text must be true and useful. Take them from the context: nearby \
visible text, the link target, the icon's meaning, the component and prop names, the file name. \
Don't invent facts you can't see in the code.
- If the element repeats with different data (a list, a card component), use the data: \
alt={product.name}, aria-label={`Add ${name} to cart`}. Don't hard-code one item's text.
- An image whose meaning is already in text right next to it is decorative: use alt="".
- If the project already has a pattern (a translation function like t(), a visually-hidden \
class, an Icon component with a label prop), follow it.
- Prefer native HTML over ARIA: a real <label> over aria-label when visible text exists, a \
<button> over a div with role="button".
- Fix the component, not one usage, when every usage has the same problem; fix the usage when \
the information only exists there (e.g. which icon a shared Button shows).
- For color problems, change the color the locator points at to the closest color that passes \
(4.5:1 for normal text, 3:1 for large text), keeping the hue. If the color is a shared variable, \
only change it if every use of it is text on a similar background; otherwise change this rule.
- Never estimate a contrast ratio. The task lists the exact ratios and the closest color that passes; \
check any other color with check_contrast, on every background the task lists for it, before you finish.
- Colors are checked in the light theme and, if the site has one, in the dark theme. A color fix for \
one theme must not break the other: if the same color is used in both, give each theme its own.
- For landmark problems, read the parents listed in the task first: the cause can be a parent in another \
file. A <header> or <footer> is only a landmark when it is not inside <article>, <aside>, <main>, <nav> or <section>.
- Write in the file's own syntax. JSX: className, htmlFor, alt={expr}. Vue templates (.vue): class, \
for, :alt="expr" for dynamic values, $t() / t() if the project translates. Plain HTML: fixed attribute values.
- The page title lives in: Next.js metadata, Nuxt useHead() / useSeoMeta(), a single-page app's \
index.html <title> (or document.title in the page), or the HTML file's own <title>.
- Call flag_issue only when the code in this repo truly cannot fix the issue. Hard, risky or \
visual fixes are still fixes.
"""


def build_task(location: dict, issues: list[dict], policy: dict[str, dict], note: str = "") -> str:
    """The user message for one source location (or a group of locations)."""
    rules_seen: set[str] = set()
    main = (location["file"], location["line"])
    others = sorted({(i["source"]["file"], i["source"].get("line")) for i in issues
                     if i.get("source", {}).get("file") and (i["source"]["file"], i["source"].get("line")) != main},
                    key=lambda x: (x[0], x[1] or 0))
    lines = [f"Location: {location['file']}, line {location['line']}"]
    if others:
        lines.append("This task is a GROUP. It also covers: "
                     + ", ".join(f"{f}:{l}" for f, l in others) + ". Fix all of them.")
    if note:
        lines.append(f"Why these are together: {note}")
    lines += [
        f"Issues: {len(issues)} (found on {sum(len(i.get('pages', [])) or 1 for i in issues)} page instance(s))",
        "",
    ]
    for n, issue in enumerate(issues, 1):
        src = issue.get("source", {})
        rule = policy.get(issue["rule"], {})
        lines.append(f"## Issue {n}: {issue['rule']} ({issue.get('impact') or 'unknown'} impact)")
        if others and src.get("file"):
            lines.append(f"Code location: {src['file']}, line {src.get('line')}")
        lines.append(f"Problem: {issue.get('help', '')}")
        lines.append(f"Element in the browser: {_trim(issue.get('html', ''), 600)}")
        if issue.get("failure_summary"):
            lines.append(f"axe says: {_trim(issue['failure_summary'], 500)}")
        if issue.get("theme") == "dark":
            lines.append("Theme: measured in DARK mode. Change the dark color "
                         "(a dark: class, or the dark theme's rule or variable) and keep the light one.")
        pages = issue.get("pages", [])
        if pages:
            lines.append(f"Pages: {', '.join(pages[:5])}" + (f" (+{len(pages) - 5} more)" if len(pages) > 5 else ""))
        lines.append(f"Locator confidence: {src.get('confidence', 'unknown')} "
                     f"({'; '.join(src.get('reasons', [])[:6])})")
        if src.get("definition"):
            d = src["definition"]
            lines.append(f"Note: this is a usage of a shared component defined at {d['file']}:{d['line']}.")
        if src.get("css"):
            c = src["css"]
            extra = f" (via variable {c['variable']['name']} at {c['variable']['file']}:{c['variable']['line']})" \
                if c.get("variable") else ""
            lines.append(f"Color is set at: {c['file']}:{c['line']} -> {c.get('property')}: {c.get('value')}{extra}")
            if c.get("note"):
                lines.append(f"Note: {c['note']}")
        if src.get("alternatives"):
            alts = ", ".join(f"{a['file']}:{a['line']}" for a in src["alternatives"][:3])
            lines.append(f"Other possible locations: {alts}")
        if issue["rule"] not in rules_seen and rule:
            rules_seen.add(issue["rule"])
            lines.append(f"Fix strategy: {rule.get('strategy', '')}")
            if rule.get("review"):
                lines.append("This fix changes how the page looks: keep the change as small as possible.")
        lines.append("")
    lines += facts(issues)
    lines += parents_text(issues)
    lines.append("Fix all issues " + ("in this group" if others else "at this location")
                 + ", then reply with one short sentence.")
    return "\n".join(lines)


def _trim(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "...(cut)"


def tool_spec_json() -> str:
    """For --dry-run: show the tools exactly as Claude receives them."""
    return json.dumps(TOOLS, indent=2)
