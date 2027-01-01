"""Landmark issues: the cause is often a PARENT of the reported element, in another file.

Example from a real run: axe reports a <div> in the footer as "not inside a landmark". There is a <footer>
around it, but a <section> around that, and a <footer> inside a <section> is not a landmark. The scanner saves
the element's parents as the browser sees them ("parents", the element itself first, with axe's own roles).
Here we find the parent that causes the problem, its place in the code, and say it in words.
"""

from __future__ import annotations

from typing import Callable

LANDMARKS = {"banner", "complementary", "contentinfo", "form", "main", "navigation", "region", "search"}
# A <header> or <footer> inside one of these is not a landmark (same list as axe and the HTML standard).
_BLOCK_TAGS = {"article", "aside", "main", "nav", "section"}
_BLOCK_ROLES = {"article", "complementary", "main", "navigation", "region"}


def lost_landmark(parents: list[dict]) -> tuple[dict, list[dict]] | None:
    """(the <header>/<footer> around the issue that is not a landmark, the parents that cause it, nearest first)."""
    for n, el in enumerate(parents):
        if el["tag"] not in ("header", "footer") or el.get("role_attr") or el.get("role") in LANDMARKS:
            continue
        blockers = [p for p in parents[n + 1:] if p.get("role_attr") in _BLOCK_ROLES
                    or (not p.get("role_attr") and p["tag"] in _BLOCK_TAGS)]
        if blockers:
            return el, blockers
    return None


def note_landmarks(issues: list[dict], find: Callable[[dict, str], dict | None]) -> None:
    """Add "lost_landmark" to the issues it explains. find(issue, html) -> where that element is in the code."""
    for issue in issues:
        # Only for "region" (content outside every landmark): elsewhere, such as in an <article>, a plain
        # header or footer is normal.
        lost = lost_landmark(issue.get("parents") or []) if issue["rule"] == "region" else None
        if not lost:
            continue
        el, (parent, *more) = lost
        issue["lost_landmark"] = {"tag": el["tag"], "inside": parent["tag"], "inside_html": parent["html"],
                                  "inside_role": parent.get("role"), "source": find(issue, parent["html"]),
                                  "also_inside": [p["tag"] for p in more]}


def cause(issue: dict) -> str | None:
    """One sentence: why the landmark around this element does not count."""
    lost = issue.get("lost_landmark")
    if not lost:
        return None
    src = lost.get("source")
    where = f" (probably {src['file']}:{src['line']}, {src['confidence']} confidence)" if src else ""
    return f"<{lost['tag']}> is not a landmark here, because it is inside a <{lost['inside']}>{where}"


def parents_text(issues: list[dict], before: bool = False) -> list[str]:
    """The part of a task that shows the parents. Empty if no issue is about landmarks."""
    chains: dict[str, None] = {}
    causes: dict[str, dict] = {}
    for issue in issues:
        if issue.get("parents"):
            chains[_chain(issue["parents"])] = None
        why = cause(issue)
        if why:
            causes[why] = issue["lost_landmark"]
    if not chains:
        return []
    lines = ["## Parents in the browser" + (" before the fix" if before else "") + " (outermost first)"]
    lines += [f"- {c}" for c in list(chains)[:5]]
    if len(chains) > 5:
        lines.append(f"- ...and {len(chains) - 5} more")
    for why, lost in causes.items():
        lines.append(f"Cause: {why}.")
        fix = f"  Fix the cause, don't add another landmark: move the <{lost['tag']}> out of the <{lost['inside']}>"
        if lost["inside"] == "section" and lost.get("inside_role") not in LANDMARKS:
            fix += (", or, if that <section> is only a wrapper, make it a <div> (a <section> without a name has no "
                    "role, so nothing is lost; check that no CSS or code selects it by its tag)")
        if lost.get("also_inside"):
            fix += (". It is also inside " + ", ".join(f"<{t}>" for t in lost["also_inside"])
                    + ": that must be solved too")
        lines.append(fix + ".")
    return [*lines, ""]


def _chain(parents: list[dict]) -> str:
    out = []
    for n, el in reversed(list(enumerate(parents))):
        role = el.get("role")
        # Plain wrappers far from the element say nothing: show the near ones and everything with a meaning.
        plain = el["tag"] in ("div", "span") and not el.get("role_attr")
        if plain and n > 3:
            if out and out[-1] != "...":
                out.append("...")
            continue
        text = f"<{el['tag']}" + (f" role={el['role_attr']}" if el.get("role_attr") else "") + ">"
        out.append(text + (f" [landmark: {role}]" if role in LANDMARKS else ""))
    return " > ".join(out)
