"""Find the CSS line behind a color bug.

axe says e.g. "foreground color: #aaaaaa, background color: #ffffff". We look for
style rules that apply to the element (by class / id / tag) and pick the
declaration that sets that exact color. CSS variables are followed one step.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class Decl:
    prop: str
    value: str
    line: int


@dataclass
class Rule:
    file: str
    selector: str
    line: int
    decls: list[Decl]


def parse_css(text: str, file: str) -> list[Rule]:
    """A small CSS/SCSS/LESS parser: rules, nesting (&), @media blocks."""
    rules: list[Rule] = []
    stack: list[tuple[str, Rule | None]] = []  # (full selector or "@...", rule)
    buf: list[str] = []
    has_content = False  # buf holds non-space text (cheaper than joining it each time)
    buf_line = 1
    line = 1
    i, n = 0, len(text)

    def flush_decl() -> None:
        nonlocal buf, has_content
        raw = "".join(buf).strip()
        buf, has_content = [], False
        if not raw or not stack or stack[-1][1] is None:
            return
        if ":" in raw:
            prop, value = raw.split(":", 1)
            stack[-1][1].decls.append(Decl(prop.strip().lower(), value.strip(), buf_line))

    while i < n:
        c = text[i]
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            line += text.count("\n", i, j)
            i = j
            continue
        if text.startswith("//", i) and (i == 0 or text[i - 1] != ":"):  # scss comment, not url(http://)
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if c in "\"'":
            j = text.find(c, i + 1)
            j = n if j < 0 else j + 1
            if not has_content:
                buf_line, has_content = line, True
            buf.append(text[i:j])
            line += text.count("\n", i, j)
            i = j
            continue
        if c == "{":
            sel = " ".join("".join(buf).split())
            buf, has_content = [], False
            if sel.startswith("@"):
                stack.append((sel, None))
            else:
                parent = next((s for s, r in reversed(stack) if r is not None), None)
                full = _nest(parent, sel)
                rule = Rule(file, full, buf_line, [])
                rules.append(rule)
                stack.append((full, rule))
        elif c == ";":
            flush_decl()
        elif c == "}":
            flush_decl()
            if stack:
                stack.pop()
        else:
            if not c.isspace() and not has_content:
                buf_line, has_content = line, True
            buf.append(c)
        if c == "\n":
            line += 1
        i += 1
    return rules


def _nest(parent: str | None, sel: str) -> str:
    if not parent:
        return sel
    parts = []
    for p in parent.split(","):
        for s in sel.split(","):
            s = s.strip()
            parts.append(s.replace("&", p.strip()) if "&" in s else f"{p.strip()} {s}")
    return ", ".join(parts)


# ---------------------------------------------------------------- colors

_NAMED = {"white": "#ffffff", "black": "#000000", "red": "#ff0000", "gray": "#808080",
          "grey": "#808080", "silver": "#c0c0c0", "lightgray": "#d3d3d3",
          "lightgrey": "#d3d3d3", "darkgray": "#a9a9a9", "darkgrey": "#a9a9a9",
          "gainsboro": "#dcdcdc", "whitesmoke": "#f5f5f5", "dimgray": "#696969"}
_HEX = re.compile(r"#([0-9a-fA-F]{3,8})\b")
_RGB = re.compile(r"rgba?\(\s*(\d+)[\s,]+(\d+)[\s,]+(\d+)")
_VAR = re.compile(r"var\(\s*(--[\w-]+)")


def colors_in(value: str) -> set[str]:
    """All colors in a CSS value, as lowercase #rrggbb."""
    out = set()
    for m in _HEX.finditer(value):
        h = m.group(1).lower()
        if len(h) in (3, 4):
            h = "".join(ch * 2 for ch in h[:3])
        out.add("#" + h[:6])
    for m in _RGB.finditer(value):
        out.add("#" + "".join(f"{int(x):02x}" for x in m.groups()))
    for word in re.findall(r"[a-z]+", value.lower()):
        if word in _NAMED:
            out.add(_NAMED[word])
    return out


def axe_colors(failure_summary: str) -> tuple[str | None, str | None]:
    """Read the foreground and background colors axe measured."""
    fg = re.search(r"foreground color:\s*(#[0-9a-fA-F]{3,8})", failure_summary)
    bg = re.search(r"background color:\s*(#[0-9a-fA-F]{3,8})", failure_summary)
    norm = lambda m: next(iter(colors_in(m.group(1))), None) if m else None  # noqa: E731
    return norm(fg), norm(bg)


# ---------------------------------------------------------------- matching

_COMPOUND = re.compile(r"([#.]?[\w-]+)")


def _last_compound(selector: str) -> str:
    s = re.sub(r"::?[\w-]+(\([^)]*\))?", "", selector)  # drop :hover, ::before, :not(...)
    s = re.sub(r"\[[^\]]*\]", "", s)
    parts = re.split(r"[\s>+~]+", s.strip())
    return parts[-1] if parts else ""


def _compound_matches(compound: str, tag: str, classes: set[str], el_id: str | None) -> int:
    """0 = no match, otherwise a strength score."""
    if not compound or compound == "*":
        return 0
    score = 0
    for token in _COMPOUND.findall(compound):
        if token.startswith("."):
            if token[1:] not in classes:
                return 0
            score += 3
        elif token.startswith("#"):
            if token[1:] != el_id:
                return 0
            score += 4
        else:
            if token.lower() != tag:
                return 0
            score += 1
    return score


def find_color_decl(rules: list[Rule], tag: str, classes: set[str], el_id: str | None,
                    fg: str | None, bg: str | None, prefer_files: set[str]) -> dict | None:
    best: tuple[float, Rule, Decl, str] | None = None
    variables = {d.prop: (r, d) for r in rules for d in r.decls if d.prop.startswith("--")}
    for rule in rules:
        match = max((_compound_matches(_last_compound(s), tag, classes, el_id)
                     for s in rule.selector.split(",")), default=0)
        if not match:
            continue
        for d in rule.decls:
            if d.prop not in ("color", "background", "background-color", "opacity"):
                continue
            values = colors_in(d.value)
            score = float(match)
            kind = d.prop
            if d.prop == "color":
                score += 1
                if fg and fg in values:
                    score += 6
            elif bg and bg in values:
                score += 4
            if rule.file in prefer_files:
                score += 1
            if best is None or score > best[0]:
                best = (score, rule, d, kind)
    if best is None:
        return None
    score, rule, d, kind = best
    result = {"file": rule.file, "line": d.line, "selector": rule.selector,
              "property": d.prop, "value": d.value}
    # color: var(--muted)  ->  also point at "--muted: #aaa"
    m = _VAR.search(d.value)
    if m and m.group(1) in variables:
        vrule, vdecl = variables[m.group(1)]
        result["variable"] = {"file": vrule.file, "line": vdecl.line,
                              "name": m.group(1), "value": vdecl.value}
    return result
