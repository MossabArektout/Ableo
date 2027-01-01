"""Find the CSS line behind a color bug.

axe says e.g. "foreground color: #aaaaaa, background color: #ffffff". We look for
style rules that apply to the element (by class / id / tag) and pick the
declaration that sets that exact color. CSS variables are followed one step.
"""

from __future__ import annotations

import math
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
            if sel.startswith("@theme"):
                # Tailwind v4: "@theme { --color-primary-500: ... }" holds the color variables.
                rule = Rule(file, sel, buf_line, [])
                rules.append(rule)
                stack.append((sel, rule))
            elif sel.startswith("@"):
                stack.append((sel, None))
            else:
                parent = next((s for s, r in reversed(stack) if r is not None and not s.startswith("@")), None)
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
    for m in _OKLCH.finditer(value):
        out.add(_oklch_to_hex(*m.groups()))
    for word in re.findall(r"[a-z]+", value.lower()):
        if word in _NAMED:
            out.add(_NAMED[word])
    return out


_OKLCH = re.compile(r"oklch\(\s*([\d.]+)(%?)\s+([\d.]+)\s+([\d.]+)")


def _oklch_to_hex(l: str, pct: str, c: str, h: str) -> str:
    """oklch(0.656 0.241 354.3) -> "#f6339a" (Tailwind v4 colors), clipped to sRGB like browsers show it."""
    return linear_to_hex(oklch_to_linear(float(l) / (100 if pct else 1), float(c), float(h)))


def oklch_to_linear(L: float, c: float, h: float) -> tuple[float, float, float]:
    """Linear-light red, green, blue. Outside 0..1 = a color the screen (sRGB) can't show."""
    a = c * math.cos(math.radians(h))
    b = c * math.sin(math.radians(h))
    l_ = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m_ = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s_ = (L - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
            -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
            -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_)


def linear_to_hex(rgb: tuple[float, float, float]) -> str:
    def channel(x: float) -> int:
        x = min(1.0, max(0.0, x))
        x = 12.92 * x if x <= 0.0031308 else 1.055 * x ** (1 / 2.4) - 0.055
        return round(x * 255)
    return "#" + "".join(f"{channel(x):02x}" for x in rgb)


def same_color(a: str | None, b: str | None, tol: int = 6) -> bool:
    """Equal within a few steps per channel (oklch -> sRGB rounding differs a little between tools)."""
    if not a or not b:
        return False
    return all(abs(int(a[i:i + 2], 16) - int(b[i:i + 2], 16)) <= tol for i in (1, 3, 5))


def has_color(measured: set[str | None], value: str) -> bool:
    return any(same_color(m, c) for m in measured for c in colors_in(value))


def axe_colors(failure_summary: str) -> tuple[str | None, str | None]:
    """Read the foreground and background colors axe measured."""
    fg = re.search(r"foreground color:\s*(#[0-9a-fA-F]{3,8})", failure_summary)
    bg = re.search(r"background color:\s*(#[0-9a-fA-F]{3,8})", failure_summary)
    norm = lambda m: next(iter(colors_in(m.group(1))), None) if m else None  # noqa: E731
    return norm(fg), norm(bg)


def measured(issue: dict) -> tuple[str, str, float] | None:
    """What axe measured for a contrast issue: (text color, background, ratio it needs)."""
    summary = issue.get("failure_summary") or ""
    fg, bg = axe_colors(summary)
    need = re.search(r"[Ee]xpected contrast ratio of ([\d.]+):1", summary)
    return (fg, bg, float(need.group(1))) if fg and bg and need else None


def note_shared_colors(issues: list[dict]) -> None:
    """Add "same_color_on" to each contrast issue: every background where its text color fails, on the whole
    site. Each fixer sees only its own issues, but changing a shared color changes all of these places."""
    places: dict[tuple, list[str]] = {}
    found = [(i, m) for i in issues if (m := measured(i))]
    for issue, (fg, bg, need) in found:
        backs = places.setdefault((issue.get("theme", "light"), fg, need), [])
        if bg not in backs:
            backs.append(bg)
    for issue, (fg, _, need) in found:
        issue["same_color_on"] = places[(issue.get("theme", "light"), fg, need)][:20]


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
    variables: dict[str, tuple[Rule, Decl]] = {}
    for r in rules:
        for d in r.decls:
            # A variable often has one value per theme (:root and .dark): keep the one axe measured.
            if d.prop.startswith("--") and not (d.prop in variables
                                                and has_color({fg, bg}, variables[d.prop][1].value)):
                variables[d.prop] = (r, d)
    for rule in rules:
        match = max((_compound_matches(_last_compound(s), tag, classes, el_id)
                     for s in rule.selector.split(",")), default=0)
        if not match:
            continue
        for d in rule.decls:
            if d.prop not in ("color", "background", "background-color", "opacity"):
                continue
            values = d.value
            v = _VAR.search(d.value)
            if v and v.group(1) in variables:  # color: var(--x): also look at --x's value
                values += " " + variables[v.group(1)][1].value
            score = float(match)
            kind = d.prop
            if d.prop == "color":
                score += 1
                if has_color({fg}, values):
                    score += 6
            elif has_color({bg}, values):
                score += 4
            if rule.file in prefer_files:
                score += 1
            if best is None or score > best[0]:
                best = (score, rule, d, kind)
    if best is None:
        return None
    score, rule, d, kind = best
    match = max(_compound_matches(_last_compound(s), tag, classes, el_id) for s in rule.selector.split(","))
    result = {"file": rule.file, "line": d.line, "selector": rule.selector,
              "property": d.prop, "value": d.value,
              # How sure: the selector names the element's class or id (>= 3, not just its tag),
              # and/or the rule sets the exact color axe measured.
              "match": match, "color_match": has_color({fg, bg}, d.value)}
    # color: var(--muted)  ->  also point at "--muted: #aaa"
    m = _VAR.search(d.value)
    if m and m.group(1) in variables:
        vrule, vdecl = variables[m.group(1)]
        result["variable"] = {"file": vrule.file, "line": vdecl.line,
                              "name": m.group(1), "value": vdecl.value}
        result["color_match"] = result["color_match"] or has_color({fg, bg}, vdecl.value)
    return result
