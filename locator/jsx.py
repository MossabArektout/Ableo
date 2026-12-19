"""Find every element (<tag ...>) in a JSX/TSX/HTML/Vue source file.

Not a full parser: it finds opening tags and reads their attributes, which is
all the locator needs. It handles {expressions}, strings, template literals
and comments inside attributes, e.g. onClick={() => a > b} does not end the tag.

Vue templates: :alt="x" / v-bind:alt="x" are dynamic (like JSX alt={x}), @click and
v-if / v-for are not HTML attributes, and <base-button> is the component BaseButton.
"""

from __future__ import annotations

import bisect
import html
import re
from dataclasses import dataclass

# "static": a fixed value we can compare ("40", "/logo.svg", "true")
# "expr":   a JS expression we can't evaluate ({image}, {cn("a", x)})
# "bool":   attribute with no value (<input disabled>)
Attr = tuple[str, str]

_TAG_START = re.compile(r"<([A-Za-z][\w.:-]*)")
_ATTR_NAME = re.compile(r"[A-Za-z_:@#][\w:.\-@#]*")
_TEMPLATE_EXT = (".vue", ".html", ".htm")  # files that may use Vue/Alpine attribute syntax
_UNQUOTED = re.compile(r"[^\s>]+")
_NUMBER = re.compile(r"-?\d+(\.\d+)?")
_MAX_TAG_CHARS = 8000
_MAX_CHILD_CHARS = 3000


@dataclass
class SourceElement:
    file: str  # repo-relative, forward slashes
    line: int  # 1-based line of the "<"
    col: int  # 1-based column of the "<"
    tag: str
    attrs: dict[str, Attr]
    spread: bool  # has {...props}: unknown attributes may come from there
    self_closing: bool
    raw: str  # the opening tag text
    children_text: str  # whitespace-collapsed text after the tag (up to its close)

    @property
    def is_component(self) -> bool:
        return self.tag[:1].isupper() or "." in self.tag


def extract_elements(text: str, file: str) -> list[SourceElement]:
    line_starts = [0] + [m.end() for m in re.finditer(r"\n", text)]
    out: list[SourceElement] = []
    for m in _TAG_START.finditer(text):
        start = m.start()
        prev = text[start - 1] if start else ""
        # "useState<string>", "a<b", "fn()<x": not elements
        if prev and (prev.isalnum() or prev in "_$)].\"'`"):
            continue
        tag = m.group(1)
        parsed = _parse_open_tag(text, m.end())
        if parsed is None:
            continue
        attrs, spread, end, self_closing = parsed
        if file.endswith(_TEMPLATE_EXT):
            attrs, spread = _template_attrs(attrs, spread)
            if file.endswith(".vue") and "-" in tag and tag.islower():
                tag = "".join(w.capitalize() for w in tag.split("-"))  # <base-button> -> BaseButton
        line = bisect.bisect_right(line_starts, start)
        col = start - line_starts[line - 1] + 1
        out.append(SourceElement(
            file=file, line=line, col=col, tag=tag, attrs=attrs, spread=spread,
            self_closing=self_closing, raw=text[start:end],
            children_text="" if self_closing else _children_text(text, end, tag),
        ))
    return out


def _parse_open_tag(text: str, i: int):
    n = len(text)
    limit = min(n, i + _MAX_TAG_CHARS)
    attrs: dict[str, Attr] = {}
    spread = False
    while i < limit:
        while i < limit and text[i].isspace():
            i += 1
        if i >= limit:
            return None
        c = text[i]
        if c == ">":
            return attrs, spread, i + 1, False
        if text.startswith("/>", i):
            return attrs, spread, i + 2, True
        if c == "{":  # {...props} or {/* comment */}
            j = match_brace(text, i)
            if j < 0:
                return None
            if text[i + 1:j].strip().startswith("..."):
                spread = True
            i = j + 1
            continue
        m = _ATTR_NAME.match(text, i)
        if not m:
            return None
        name = m.group(0)
        i = m.end()
        while i < limit and text[i].isspace():
            i += 1
        if i < limit and text[i] == "=":
            i += 1
            while i < limit and text[i].isspace():
                i += 1
            if i >= limit:
                return None
            q = text[i]
            if q in "\"'":
                j = text.find(q, i + 1)
                if j < 0:
                    return None
                attrs[name] = ("static", text[i + 1:j])
                i = j + 1
            elif q == "{":
                j = match_brace(text, i)
                if j < 0:
                    return None
                attrs[name] = classify_expression(text[i + 1:j])
                i = j + 1
            elif q == "<":  # a JSX element as a prop value: too complex, skip tag
                return None
            else:
                m2 = _UNQUOTED.match(text, i)
                if not m2:
                    return None
                attrs[name] = ("static", m2.group(0))
                i = m2.end()
        else:
            attrs[name] = ("bool", "")
    return None


def _template_attrs(attrs: dict[str, Attr], spread: bool) -> tuple[dict[str, Attr], bool]:
    """Vue/Alpine attribute syntax -> the same shape as JSX attributes."""
    out: dict[str, Attr] = {}
    dynamic: dict[str, str] = {}
    for name, (kind, value) in attrs.items():
        if name.startswith((":", "v-bind:", "x-bind:")):
            prop = name.split(":", 1)[1]
            if not prop:  # v-bind="obj": passes unknown attributes, like {...props}
                spread = True
            else:
                dynamic[prop] = value
        elif name == "v-bind":
            spread = True
        elif name.startswith(("@", "v-on:", "x-on:")):
            out["on" + name.split(":", 1)[-1].lstrip("@")] = ("expr", value)  # handlers are skipped like onClick
        elif name.startswith(("v-", "#", "x-")):
            continue  # v-if, v-for, v-model, slots...: not HTML attributes
        else:
            out[name] = (kind, value)
    for prop, expr in dynamic.items():
        if prop == "class" and out.get("class", ("", ""))[0] == "static":
            out["class"] = ("expr", f"{out['class'][1]} {expr}")  # class="a" :class="{b: x}"
        else:
            out[prop] = ("expr", expr)
    return out, spread


def match_brace(text: str, i: int) -> int:
    """Index of the "}" matching the "{" at i, or -1. Skips strings and comments."""
    depth = 0
    n = min(len(text), i + _MAX_TAG_CHARS)
    j = i
    while j < n:
        c = text[j]
        if c in "\"'":
            k = j + 1
            while k < n and text[k] != c:
                k += 2 if text[k] == "\\" else 1
            j = k + 1
            continue
        if c == "`":
            k = j + 1
            while k < n and text[k] != "`":
                if text[k] == "\\":
                    k += 2
                    continue
                if text.startswith("${", k):
                    end = match_brace(text, k + 1)
                    if end < 0:
                        return -1
                    k = end + 1
                    continue
                k += 1
            j = k + 1
            continue
        if text.startswith("//", j):
            k = text.find("\n", j)
            j = n if k < 0 else k + 1
            continue
        if text.startswith("/*", j):
            k = text.find("*/", j + 2)
            j = n if k < 0 else k + 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return -1


def classify_expression(inner: str) -> Attr:
    """{40} -> static "40", {"a"} -> static "a", {true} -> static "true", {x} -> expr."""
    s = inner.strip()
    if _NUMBER.fullmatch(s) or s in ("true", "false"):
        return ("static", s)
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return ("static", s[1:-1])
    if len(s) >= 2 and s[0] == s[-1] == "`" and "${" not in s:
        return ("static", s[1:-1])
    return ("expr", s)


def _children_text(text: str, end: int, tag: str) -> str:
    close = text.find(f"</{tag}", end, end + _MAX_CHILD_CHARS)
    region = text[end:close] if close >= 0 else text[end:end + _MAX_CHILD_CHARS // 2]
    return normalize_text(region)


def normalize_text(s: str) -> str:
    return " ".join(html.unescape(s).split())
