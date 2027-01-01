"""Exact WCAG contrast, computed in code: Claude chooses a color, it never estimates a ratio.

    check_contrast(...)  the tool of the Fixer and the Reviewer: exact ratios, and the closest color that passes
    facts(issues)        the same numbers for what axe measured, written into their task

Claude writes colors the way the project does (a Tailwind class, a CSS variable, oklch...), so they are first
turned into real RGB. A color we can't read for sure is an error Claude sees, never a guess.
"""

from __future__ import annotations

import colorsys
import json
import math
import re
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from locator.css import _NAMED, linear_to_hex, measured, oklch_to_linear
from locator.repo import read_text

from .workspace import ToolError, Workspace

RGBA = tuple[float, float, float, float]  # 0-255, alpha 0-1
_STYLES = (".css", ".scss", ".less", ".vue", ".svelte", ".astro", ".html", ".htm")


# ---------------------------------------------------------------- the math


def luminance(hex_color: str) -> float:
    r, g, b = (_linear(int(hex_color[i:i + 2], 16)) for i in (1, 3, 5))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _linear(channel: int) -> float:
    c = channel / 255
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def ratio(a: str, b: str) -> float:
    """WCAG contrast of two #rrggbb colors: 1 (same) to 21 (black on white)."""
    low, high = sorted((luminance(a), luminance(b)))
    return (high + 0.05) / (low + 0.05)


def shown(value: float) -> str:
    """Cut, not rounded (like axe): 4.499 must not read as 4.5."""
    return f"{math.floor(value * 100 + 1e-9) / 100:.2f}:1"


def nearest(color: str, against: list[str], required: float) -> str | None:
    """The closest color with the same hue that reaches `required` against EVERY color in `against`.
    Only the lightness changes (and the saturation, where the screen can't show it). None = impossible."""
    L, c, h = _to_oklch(color)
    for n in range(1, 501):
        for step in (-n, n):
            light = L + step * 0.002
            if 0 <= light <= 1:
                new = _in_gamut(light, c, h)
                if all(ratio(new, other) >= required for other in against):
                    return new
    return None


def _to_oklch(color: str) -> tuple[float, float, float]:
    r, g, b = (_linear(int(color[i:i + 2], 16)) for i in (1, 3, 5))
    l_ = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m_ = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s_ = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    bb = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return (0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_, math.hypot(a, bb),
            math.degrees(math.atan2(bb, a)) % 360)


def _in_gamut(L: float, c: float, h: float) -> str:
    """Lower the saturation until the screen can show the color. (Cutting the channels would change the hue.)"""
    def fits(chroma: float) -> bool:
        return all(-0.0005 <= x <= 1.0005 for x in oklch_to_linear(L, chroma, h))
    if not fits(c):
        low, high = 0.0, c
        for _ in range(16):
            mid = (low + high) / 2
            low, high = (mid, high) if fits(mid) else (low, mid)
        c = low
    return linear_to_hex(oklch_to_linear(L, c, h))


# ---------------------------------------------------------------- reading a color


_FUNC = re.compile(r"(rgba?|hsla?|oklch)\(([^()]*)\)", re.I)
_VAR = re.compile(r"var\(\s*(--[\w-]+)\s*(?:,[^()]*)?\)")
_TW_PREFIX = re.compile(r"^(text|bg|border|fill|stroke|ring|outline|decoration|placeholder|caret|accent|from|via|to)-")


def read_color(text: str, ws: Workspace | None = None) -> RGBA:
    """Any way to write a color -> RGB + alpha. ToolError if we are not sure."""
    raw = " ".join(str(text).split()).strip().rstrip(";").removesuffix("!important").strip()
    if not raw:
        raise ToolError("the color is empty")
    if raw.startswith("--"):
        raw = f"var({raw})"
    value = raw
    for _ in range(8):  # a variable can point at another variable
        m = _VAR.search(value)
        if not m:
            break
        value = value[:m.start()] + _variable(m.group(1), ws) + value[m.end():]
    return _plain(value) or _tailwind(value, ws) or _unknown(raw, value)


def _unknown(raw: str, value: str) -> RGBA:
    where = f"{raw!r}" + (f" (its value is {value!r})" if value != raw else "")
    raise ToolError(f"can't read the color {where}. Give its real value as #hex, rgb(), hsl() or oklch().")


def _plain(value: str) -> RGBA | None:
    low = value.lower()
    if low == "transparent":
        return 0.0, 0.0, 0.0, 0.0
    low = _NAMED.get(low, low)
    if re.fullmatch(r"#([0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})", low):
        h = low[1:]
        h = "".join(ch * 2 for ch in h) if len(h) < 5 else h
        parts = [int(h[i:i + 2], 16) for i in range(0, len(h), 2)]
        return (*map(float, parts[:3]), parts[3] / 255 if len(parts) == 4 else 1.0)
    m = _FUNC.fullmatch(low)
    if not m:
        return None
    parts = re.split(r"[\s,/]+", m.group(2).strip())
    if len(parts) not in (3, 4):
        return None
    try:
        alpha = min(1.0, max(0.0, _num(parts[3], 1))) if len(parts) == 4 else 1.0
        if m.group(1).startswith("rgb"):
            rgb = [min(255.0, max(0.0, _num(p, 255))) for p in parts[:3]]
        elif m.group(1).startswith("hsl"):
            s, l = (float(p.rstrip("%")) / 100 for p in parts[1:3])
            rgb = [x * 255 for x in colorsys.hls_to_rgb(_hue(parts[0]) / 360, l, s)]
        else:
            h = linear_to_hex(oklch_to_linear(_num(parts[0], 1), _num(parts[1], 0.4), _hue(parts[2])))
            rgb = [float(int(h[i:i + 2], 16)) for i in (1, 3, 5)]
    except ValueError:
        return None
    return rgb[0], rgb[1], rgb[2], alpha


def _num(part: str, full: float) -> float:
    return float(part[:-1]) / 100 * full if part.endswith("%") else 0.0 if part == "none" else float(part)


def _hue(part: str) -> float:
    return 0.0 if part == "none" else float(part.removesuffix("deg")) % 360


def _variable(name: str, ws: Workspace | None) -> str:
    """The value of a CSS variable, from the repo's files with Claude's edits."""
    found: dict[str, list[str]] = {}  # value -> where
    pattern = re.compile(rf"(?<![\w-]){re.escape(name)}\s*:\s*([^;{{}}]+)")
    for rel, text in _texts(ws, _STYLES):
        text = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group()), text, flags=re.S)
        for m in pattern.finditer(text):
            value = " ".join(m.group(1).split()).removesuffix("!important").strip()
            found.setdefault(value, []).append(f"{rel}:{text.count(chr(10), 0, m.start()) + 1}")
    if not found:
        raise ToolError(f"{name} is not defined in this repo's styles. Give its real value.")
    if len(found) > 1:  # e.g. one value in :root and one in .dark
        options = "; ".join(f"{v} ({', '.join(places[:2])})" for v, places in list(found.items())[:6])
        raise ToolError(f"{name} has several values: {options}. Give the one for the theme you are checking.")
    return next(iter(found))


def _texts(ws: Workspace | None, ends: tuple[str, ...]):
    for rel in (ws.files + sorted(ws.new_files)) if ws else []:
        if rel.lower().endswith(ends):
            text = ws.changes[rel] if rel in ws.changes else read_text(ws.root / rel)
            if text:
                yield rel, text


# ---------------------------------------------------------------- Tailwind


@lru_cache
def _palettes() -> dict[str, dict[str, str]]:
    return json.loads((Path(__file__).parent / "tailwind_colors.json").read_text(encoding="utf-8"))


def _tailwind(value: str, ws: Workspace | None) -> RGBA | None:
    """dark:hover:text-pink-600/80 -> its color. Only for a name we are sure about."""
    name = re.sub(r"^(?:[\w-]+:)*!?", "", value).removesuffix("!")  # drop dark: hover: and !
    name, _, alpha = _TW_PREFIX.sub("", name).partition("/")
    custom = re.fullmatch(r"\[(?:color:)?(.+)\]", name)
    if custom:  # text-[#d6006c]
        color = read_color(custom.group(1).replace("_", " "), ws)
    elif name in ("white", "black"):
        color = _plain(name)
    elif re.fullmatch(r"[a-z][a-z-]*(-\d{2,3})?", name):
        color = _theme_color(name, ws)
    else:
        return None
    if color is None or not alpha:
        return color
    try:
        opacity = _num(alpha.strip("[]"), 1)
    except ValueError:
        return None
    return *color[:3], color[3] * (opacity if "[" in alpha or "%" in alpha else opacity / 100)


def _theme_color(name: str, ws: Workspace | None) -> RGBA | None:
    if ws and any(f"--color-{name}:" in text.replace(" ", "") for _, text in _texts(ws, _STYLES)):
        return read_color(f"var(--color-{name})", ws)  # Tailwind 4: the project's own @theme
    versions = _tailwind_versions(ws)
    family = name.rsplit("-", 1)[0]
    for rel, text in _texts(ws, ("tailwind.config.js", "tailwind.config.ts", "tailwind.config.mjs", "tailwind.config.cjs")):
        if re.search(rf"""(?<![\w-])['"]?{re.escape(family)}['"]?\s*:""", text):
            raise ToolError(f"{name} is changed in {rel}. Look up its real value there and give that.")
    values = {_palettes()[v].get(name) for v in versions}
    if len(values) != 1 or None in values:
        return None  # not a Tailwind color, or the repo uses both versions and they differ
    return _plain(values.pop())


def _tailwind_versions(ws: Workspace | None) -> set[str]:
    """"3" and/or "4", from every package.json next to the source files."""
    folders = {PurePosixPath(".")} | {p for f in (ws.files if ws else []) for p in PurePosixPath(f).parents}
    out = set()
    for folder in folders:
        try:
            data = json.loads((ws.root / folder / "package.json").read_text(encoding="utf-8")) if ws else {}
            wanted = {**data.get("dependencies", {}), **data.get("devDependencies", {})}.get("tailwindcss")
        except (OSError, ValueError, AttributeError, TypeError):
            continue
        if wanted:
            m = re.search(r"\d+", str(wanted))
            out.add(m.group() if m else "4" if wanted == "latest" else "?")
    return out if out <= {"3", "4"} else set()


# ---------------------------------------------------------------- what Claude sees


def check_contrast(args: dict, ws: Workspace | None = None) -> str:
    """The tool: one text color on one or more backgrounds."""
    names = args["backgrounds"]
    if not isinstance(names, list) or not names:
        raise ToolError("backgrounds must be a list with at least one color")
    required = float(args["required_ratio"])
    text = read_color(args["text_color"], ws)
    pairs: list[tuple[str, str]] = []  # (text as seen, background)
    lines = []
    for name in names[:20]:
        bg = read_color(name, ws)
        if bg[3] < 1:
            raise ToolError(f"the background {name!r} is see-through. Give the color that is really seen "
                            "behind the text (mixed with what is under it).")
        back = _hex(bg)
        seen = _hex(tuple(text[i] * text[3] + bg[i] * (1 - text[3]) for i in range(3)))
        pairs.append((seen, back))
        value = ratio(seen, back)
        label = f"{name} = {back}" if str(name).lower() != back else back
        mixed = f" (seen as {seen})" if text[3] < 1 else ""
        lines.append(f"- on {label}{mixed}: {shown(value)} {'PASS' if value >= required else 'FAIL'}")
    ok = all(ratio(a, b) >= required for a, b in pairs)
    head = f"{args['text_color']} = {_hex(text)}" + (f" at {text[3]:.0%} opacity" if text[3] < 1 else "")
    out = [f"{head}: {'PASSES' if ok else 'FAILS'} {required:g}:1" + (" on every background" if ok else ""), *lines]
    if len(names) > 20:
        out.append(f"{len(names) - 20} background(s) were NOT checked: give at most 20 at a time.")
    if not ok:
        out.append(_advice(_hex(text), [b for _, b in pairs], required))
    return "\n".join(out)


def _hex(color: Any) -> str:
    return "#" + "".join(f"{math.floor(x + 0.5):02x}" for x in color[:3])


def _advice(text: str, backs: list[str], required: float) -> str:
    new = nearest(text, backs, required)
    if new:
        low = min(ratio(new, b) for b in backs)
        return f"Closest text color that passes on all of them, same hue, no opacity: {new} (lowest: {shown(low)})"
    return "No text color of this hue passes on all of them: use different colors for different backgrounds."


def facts(issues: list[dict], before: bool = False) -> list[str]:
    """Exact numbers for the colors axe measured. One text color often sits on several backgrounds, and a
    fix has to pass on every one of them: list them together."""
    groups: dict[tuple[str, str, float], dict[str, None]] = {}
    shared: dict[tuple[str, str, float], dict[str, None]] = {}  # the same color elsewhere on the site
    for issue in issues:
        found = measured(issue)
        if found:
            fg, bg, need = found
            key = (issue.get("theme", "light"), fg, need)
            groups.setdefault(key, {})[bg] = None
            shared.setdefault(key, {}).update(dict.fromkeys(issue.get("same_color_on", [])))
    if not groups:
        return []
    lines = ["## Exact contrast" + (" before the fix" if before else "") + " (computed, not estimated)"]
    for (theme, fg, required), backs in list(groups.items())[:10]:
        lines.append(f"Text {fg} ({theme} theme) needs {required:g}:1. Measured on: "
                     + ", ".join(f"{b} {shown(ratio(fg, b))}" for b in backs))
        lines.append("  " + _advice(fg, list(backs), required))
        if len(backs) == 1 and (back := nearest(next(iter(backs)), [fg], required)):
            lines.append(f"  Or keep the text and change the background to: {back}")
        other = [b for b in shared[theme, fg, required] if b not in backs]
        if other:
            lines.append("  This text color also fails in other places, on: "
                         + ", ".join(f"{b} {shown(ratio(fg, b))}" for b in other)
                         + ". If the color comes from a shared variable or rule, its new value must pass there too. "
                         + _advice(fg, [*backs, *other], required))
    if len(groups) > 10:
        lines.append(f"...and {len(groups) - 10} more colors: use check_contrast.")
    return [*lines, ""]
