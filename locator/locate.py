"""Map each scanner issue to the source file and line that produced it.

How it works, in short:
1. Index the repo once: every JSX/HTML element (tag, attributes, text) and
   every CSS rule.
2. For each issue, read axe's HTML (tag, classes, attributes, text) and score
   every candidate element in the code. Rare clues count more than common ones
   (a class used once beats "flex" used 900 times).
3. Use the page URL: files that the page actually imports get a boost.
4. Color bugs also get the CSS line that sets the failing color.
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .css import Rule, axe_colors, find_color_decl, note_shared_colors, parse_css
from .htmlinfo import HtmlElement, parse_element
from .jsx import SourceElement, extract_elements, normalize_text
from .frameworks import extra_deps, find_apps, page_files, stop_files
from .landmarks import note_landmarks
from .repo import MARKUP_EXT, STYLE_EXT, ImportResolver, list_files, read_text

COLOR_RULES = {"color-contrast", "color-contrast-enhanced", "link-in-text-block"}
VIEWPORT_RULES = {"meta-viewport", "meta-viewport-large"}
TITLE_RULES = {"document-title"}

# How much a matching attribute says about identity (before rarity weighting).
ATTR_WEIGHT = {"id": 5, "name": 3, "src": 3, "href": 3, "placeholder": 3, "title": 3,
               "alt": 3, "for": 3, "action": 2, "value": 2, "role": 2, "type": 1.5,
               "autocomplete": 2, "tabindex": 2, "width": 1, "height": 1, "rows": 1,
               "cols": 1, "lang": 2, "content": 2, "method": 1, "target": 1, "rel": 1}
# Missing in the source = probably not this element (unless {...props}).
IDENTITY_ATTRS = {"id", "name", "type", "role", "href", "src", "for", "action", "placeholder"}
# Props that never become HTML attributes.
NOT_RENDERED = {"key", "ref", "children", "dangerouslysetinnerhtml",
                "suppresshydrationwarning", "suppresscontenteditablewarning", "muted"}
# Components that render a known HTML tag.
ALIASES = {"img": {"Image", "NextImage", "Img"}, "a": {"Link", "NextLink", "NavLink", "Anchor"},
           "script": {"Script"}}
_CSS_MODULE = re.compile(r"^([A-Za-z0-9]+)_([\w-]+?)__[\w-]{5}$")
_CLASS_TOKEN = re.compile(r"[^\s\"'`{}(),]+")
_MODULE_REF = re.compile(r"\b\w+\.([A-Za-z_][\w]*)|\b\w+\[\s*['\"]([\w-]+)['\"]\s*\]")
_CODE_EXT = (".tsx", ".jsx", ".ts", ".js", ".mjs", ".cjs", ".mdx", ".vue", ".html", ".htm")
# One per page: the tag alone identifies them.
UNIQUE_TAGS = {"html", "head", "body"}


def norm_attr(name: str) -> str:
    n = name.lower()
    if n == "classname":
        return "class"
    if n == "htmlfor":
        return "for"
    if n in ("defaultvalue", "defaultchecked"):
        return n[len("default"):]
    if n.startswith(("aria-", "data-")):
        return n
    return n.replace("-", "").replace(":", "")


def _norm_value(v: str) -> str:
    return " ".join(v.split())


@dataclass
class Candidate:
    el: SourceElement
    attrs: dict[str, tuple[str, str]]  # normalized names
    class_words: set[str]
    class_is_static: bool
    module_locals: set[str]
    static_classes: set[str] = field(default_factory=set)


class RepoIndex:
    """Everything the locator needs to know about a repo, built once."""

    def __init__(self, root: Path) -> None:
        t0 = time.monotonic()
        self.root = root.resolve()
        self.files = list_files(self.root)
        self.by_tag: dict[str, list[Candidate]] = defaultdict(list)
        self.components: dict[str, list[Candidate]] = defaultdict(list)
        self.by_token: dict[str, list[Candidate]] = defaultdict(list)
        self.css_rules: list[Rule] = []
        self.class_df: Counter = Counter()
        self.attr_df: Counter = Counter()
        self.element_count = 0
        self._texts: dict[str, str] = {}

        for rel in self.files:
            ext = Path(rel).suffix.lower()
            text = read_text(self.root / rel)
            if text is None:
                continue
            if ext in STYLE_EXT:
                self.css_rules += parse_css(text, rel)
                continue
            if ext not in MARKUP_EXT or "<" not in text:
                continue
            self._texts[rel] = text
            for el in extract_elements(text, rel):
                cand = _make_candidate(el)
                self.element_count += 1
                if el.is_component:
                    self.components[el.tag].append(cand)
                else:
                    self.by_tag[el.tag.lower()].append(cand)
                for w in cand.class_words:
                    self.class_df[w] += 1
                    self.by_token["c:" + w].append(cand)
                for n, (kind, v) in cand.attrs.items():
                    if kind == "static" and n != "class":
                        self.attr_df[(n, _norm_value(v))] += 1
                        self.by_token[f"a:{n}={_norm_value(v)}"].append(cand)

        self.resolver = ImportResolver(self.root)
        self.apps = find_apps(self.root)  # Next, Nuxt, React/Vue single-page apps, plain HTML
        self.app_roots = [a.root for a in self.apps if a.kind == "next"]
        self._reach: dict[str, set[str] | None] = {}
        self.build_seconds = time.monotonic() - t0

    def text_of(self, rel: str) -> str | None:
        if rel not in self._texts:
            self._texts[rel] = read_text(self.root / rel)
        return self._texts[rel]

    def route_entries(self, page_url: str) -> list[str]:
        """Files that render this page: the page itself first, then layouts / app shell."""
        path = urlsplit(page_url).path or "/"
        out = []
        for app in self.apps:
            for f in page_files(app, path, self.resolver):
                out.append(self._rel(f))
        return list(dict.fromkeys(o for o in out if o))

    def reachable(self, page_url: str) -> set[str] | None:
        """Repo files that the page imports (directly or not). None = unknown."""
        path = urlsplit(page_url).path or "/"
        if path in self._reach:
            return self._reach[path]
        entries = [self.root / e for e in self.route_entries(page_url)]
        if not entries:
            self._reach[path] = None
            return None
        seen: set[Path] = set()
        todo = [e.resolve() for e in entries]
        # Single-page apps: the shell imports every page; don't walk into the OTHER pages.
        stops = {f for app in self.apps for f in stop_files(app, self.resolver)} - set(todo)
        while todo and len(seen) < 20000:
            f = todo.pop()
            if f in seen or f in stops:
                continue
            seen.add(f)
            if f.suffix in _CODE_EXT:
                todo += [t for t in self.resolver.imports_of(f) if t not in seen]
                app = self._app_of(f)
                if app is not None:
                    todo += [t for t in extra_deps(app, f, read_text(f) or "") if t not in seen]
        result = {r for r in (self._rel(f) for f in seen) if r}
        self._reach[path] = result
        return result

    def _app_of(self, f: Path):
        """The innermost app that contains this file."""
        best = None
        for app in self.apps:
            if app.root == f or app.root in f.parents:
                if best is None or len(app.root.parts) > len(best.root.parts):
                    best = app
        return best

    def _rel(self, p: Path) -> str | None:
        try:
            return p.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return None


def _make_candidate(el: SourceElement) -> Candidate:
    attrs = {norm_attr(k): v for k, v in el.attrs.items()}
    class_words: set[str] = set()
    module_locals: set[str] = set()
    static_classes: set[str] = set()
    is_static = False
    if "class" in attrs:
        kind, value = attrs["class"]
        class_words = set(_CLASS_TOKEN.findall(value))
        if kind == "static":
            is_static = True
            static_classes = set(value.split())
        else:
            for m in _MODULE_REF.finditer(value):
                module_locals.add(m.group(1) or m.group(2))
    return Candidate(el, attrs, class_words, is_static, module_locals, static_classes)


# ---------------------------------------------------------------- scoring


def _score(c: Candidate, target: HtmlElement, idx: RepoIndex,
           reach: set[str] | None) -> tuple[float, list[str], int] | None:
    """Returns (score, reasons, identity). identity = how many clues say WHICH
    element this is (class, fixed attribute value, text). Tag, dynamic values
    and the page route only say what KIND of element it could be."""
    el = c.el
    s = 0.0
    why: list[str] = []
    identity = 0

    # 1. Tag
    if not el.is_component:
        if el.tag.lower() != target.tag:
            return None
        s += 2
        why.append(f"tag <{target.tag}>")
    else:
        last = el.tag.split(".")[-1]
        if last == target.tag or el.tag in ALIASES.get(target.tag, ()):
            s += 2 if last == target.tag else 1.5
            why.append(f"<{el.tag}> renders <{target.tag}>")
        elif last.lower() == target.tag:
            s += 1.5
            why.append(f"<{el.tag}> likely renders <{target.tag}>")

    # 2. Classes
    html_classes = target.classes
    matched_classes = 0
    for t in html_classes:
        mod = _CSS_MODULE.match(t)
        if t in c.class_words:
            w = 3 / math.sqrt(max(1, idx.class_df[t]))
            s += w
            matched_classes += 1
            identity += 1
            why.append(f"class {t}")
        elif mod and mod.group(2) in c.module_locals:
            s += 3
            matched_classes += 1
            identity += 1
            why.append(f"CSS module class {mod.group(2)}")
        elif c.class_is_static and not el.is_component:
            s -= 1
            why.append(f"source has no class {t}")
    if c.class_is_static and not el.is_component and html_classes:
        extra = c.static_classes - set(html_classes)
        if extra:
            s -= min(3, len(extra))
            why.append(f"source has other classes {sorted(extra)[:3]}")
    elif c.class_is_static and not el.is_component and not html_classes and c.static_classes:
        s -= 2
        why.append("source has classes, page element has none")

    # 3. Other attributes
    html_names = set()
    for name, value in target.attrs.items():
        n = norm_attr(name)
        html_names.add(n)
        if n in ("class", "style"):
            continue
        base = ATTR_WEIGHT.get(n, 3 if n.startswith(("aria-", "data-")) else 1)
        src = c.attrs.get(n)
        if src is None:
            if not el.spread and not el.is_component and n in IDENTITY_ATTRS:
                s -= 0.5 * base
                why.append(f"source has no {name}")
            continue
        kind, sval = src
        if kind in ("static", "bool"):
            sv = "" if kind == "bool" else sval
            if _norm_value(sv) == _norm_value(value) or (kind == "bool" and value in ("", name)):
                df = idx.attr_df[(n, _norm_value(sv))] if kind == "static" else 1
                s += base / math.sqrt(max(1, df))
                if base >= 1.5:
                    identity += 1
                why.append(f'{name}="{value}"')
            else:
                s -= base
                why.append(f'{name}: source "{sv}" vs page "{value}"')
        else:
            bonus = 0.6 if value and value in sval else 0.3
            s += bonus * base
            why.append(f"{name}={{{sval[:30]}}} (dynamic)")

    if not el.is_component:
        for n, (kind, v) in c.attrs.items():
            if n in html_names or n in NOT_RENDERED or n.startswith("on") or n == "class":
                continue
            if kind in ("static", "bool") and v != "false":
                s -= 1
                why.append(f"source has {n}, page element does not")

    # 4. Text
    for t in [t for t in target.texts if len(t) >= 2 and not t.isdigit()][:8]:
        if t in el.children_text:
            s += min(4.0, 1 + len(t) / 8)
            identity += 1
            why.append(f'text "{t[:30]}"')
        elif el.is_component and t in normalize_text(el.raw):
            s += 2
            identity += 1
            why.append(f'text "{t[:30]}" in props')

    # 5. Page
    if reach is not None and el.file.endswith(_CODE_EXT):
        if el.file in reach:
            s += 1.5
            why.append("imported by the page")
        else:
            s -= 1.5
            why.append("not imported by the page")
    return s, why, identity


_BIG_TAG = 3000  # above this many elements of one tag, filter before scoring
_RARE = 2000  # a clue shared by at most this many elements narrows the search


def _candidates(target: HtmlElement, idx: RepoIndex) -> tuple[list[Candidate], bool]:
    """Elements worth scoring, and whether the issue is ambiguous (only common
    clues on a very common tag, e.g. class "btn" on 30,000 buttons)."""
    natives = idx.by_tag.get(target.tag, [])
    comps: list[Candidate] = []
    for name, cands in idx.components.items():
        last = name.split(".")[-1]
        if last == target.tag or last.lower() == target.tag or name in ALIASES.get(target.tag, ()):
            comps += cands
    # Other components only if they share a class or attribute value.
    tokens = [f"c:{t}" for t in target.classes]
    tokens += [f"a:{norm_attr(k)}={_norm_value(v)}" for k, v in target.attrs.items()
               if norm_attr(k) not in ("class", "style")]
    for mod in (_CSS_MODULE.match(t) for t in target.classes):
        if mod:
            tokens.append(f"c:{mod.group(2)}")
    seen = {id(c) for c in comps}
    for tok in tokens:
        for c in idx.by_token.get(tok, []):
            if c.el.is_component and id(c) not in seen:
                seen.add(id(c))
                comps.append(c)
    if len(natives) <= _BIG_TAG:
        return natives + comps, False
    # Very common tag on a big repo: only elements sharing a RARE clue can be it.
    keep = {id(c) for tok in tokens for c in (idx.by_token.get(tok, [])
                                              if len(idx.by_token.get(tok, [])) <= _RARE else [])}
    texts = [t for t in target.texts if len(t) >= 3]
    if texts:
        keep |= {id(c) for c in natives if any(t in c.el.children_text for t in texts)}
    if keep:
        return [c for c in natives if id(c) in keep] + comps, False
    return natives + comps, True


def _confidence(best: float, margin: float) -> str:
    if best < 2.5:
        return "none"
    if best >= 5 and margin >= 2:
        return "high"
    if best >= 3.5 and margin >= 1:
        return "medium"
    return "low"


def _locate_element(issue: dict, target: HtmlElement, idx: RepoIndex,
                    reach: set[str] | None) -> dict:
    scored: dict[tuple[str, int], tuple[float, list[str], Candidate]] = {}
    identity: dict[tuple[str, int], int] = {}

    def score_all(cands: list[Candidate]) -> None:
        for c in cands:
            r = _score(c, target, idx, reach)
            if r is None:
                continue
            key = (c.el.file, c.el.line)
            if key not in scored or r[0] > scored[key][0]:
                scored[key] = (r[0], r[1], c)
                identity[key] = r[2]

    cands, ambiguous = _candidates(target, idx)
    if ambiguous:
        # Nothing specific to search for. Score only what the page imports (or a
        # sample), and never claim more than "low" confidence.
        if reach is not None:
            cands = [c for c in cands if c.el.file in reach or not c.el.file.endswith(_CODE_EXT)]
        else:
            cands = cands[:_BIG_TAG]
        score_all(cands)
    elif reach is not None:
        # Big repos: a page imports a small part of the code. Look there first;
        # search everything else only if nothing on the page matches well.
        on_page = [c for c in cands if c.el.file in reach or not c.el.file.endswith(_CODE_EXT)]
        score_all(on_page)
        good = any(sc >= 5 and identity[k] > 0 for k, (sc, _, _) in scored.items())
        if not good:
            score_all([c for c in cands if not (c.el.file in reach or not c.el.file.endswith(_CODE_EXT))])
    else:
        score_all(cands)
    if not scored:
        return {"status": "not_found", "confidence": "none",
                "reason": f"no <{target.tag}> element in the code"}
    ranked = sorted(scored.values(), key=lambda x: -x[0])
    best_score, why, best = ranked[0]
    second = ranked[1][0] if len(ranked) > 1 else 0.0

    # Shared components: <Button className="close-btn"> renders the <button> in
    # Button.tsx. The fix (e.g. aria-label) belongs where it is USED, so if a
    # usage explains clues the definition can't, point at the usage.
    definition = None
    usage = _find_usage(best, target, idx, reach)
    if usage is not None:
        u_score, u_why, u = usage
        definition = {"file": best.el.file, "line": best.el.line}
        why = u_why + [f"renders <{target.tag}> from {best.el.file}:{best.el.line}"]
        best_score = max(best_score, u_score)
        best = u
        second = next((sc for sc, _, c in ranked if c is not ranked[0][2]
                       and (c.el.file, c.el.line) != (u.el.file, u.el.line)), 0.0)
        second = min(second, best_score - 2)  # definition + usage agree
    conf = _confidence(best_score, best_score - second)
    if ambiguous and conf in ("high", "medium"):
        conf = "low"
    no_identity = (usage is None and target.tag not in UNIQUE_TAGS
                   and identity.get((best.el.file, best.el.line), 0) == 0)
    if no_identity:
        conf = "none"
    out = {
        "status": "found" if conf != "none" else "not_found",
        "file": best.el.file,
        "line": best.el.line,
        "column": best.el.col,
        "confidence": conf,
        "score": round(best_score, 2),
        "snippet": best.el.raw[:200],
        "reasons": why,
        "alternatives": [{"file": c.el.file, "line": c.el.line, "score": round(sc, 2)}
                         for sc, _, c in ranked[1:4] if sc > 0],
    }
    if definition:
        out["definition"] = definition
    if ambiguous and not no_identity:
        out["reason"] = (f"many <{target.tag}> elements look the same; "
                         "this is the best guess on the page")
    if no_identity:
        out["reason"] = ("only the tag matches, nothing says which element it is "
                         "(third-party widget or CMS content?)")
    elif conf == "none":
        out["reason"] = "no element in the code matches well (third-party widget or CMS content?)"
    return out


def _find_usage(best: Candidate, target: HtmlElement, idx: RepoIndex,
                reach: set[str] | None) -> tuple[float, list[str], Candidate] | None:
    """If `best` is a generic component definition, find the usage that explains
    the clues it can't (classes passed via className, text passed as children)."""
    el = best.el
    if el.is_component:
        return None
    class_kind, class_expr = best.attrs.get("class", ("", ""))
    vue = el.file.endswith(".vue")
    # Vue: a parent's class lands on the component's root element by itself; <slot> = children.
    passes_class = vue or (class_kind == "expr" and re.search(r"\bclassName\b|\bprops\b", class_expr))
    passes_children = el.spread or "children" in el.children_text or (vue and "<slot" in el.children_text)
    if not (passes_class or passes_children):
        return None
    missing_classes = [t for t in target.classes if t not in best.class_words] if passes_class else []
    texts = [t for t in target.texts if len(t) >= 2 and not t.isdigit()]
    missing_texts = [t for t in texts if t not in el.children_text] if passes_children else []
    if not missing_classes and not missing_texts:
        return None

    # Which component names does the definition's file export?
    src = idx.text_of(el.file) or ""
    names = set(re.findall(r"(?:function|const|class)\s+([A-Z]\w*)", src))
    if el.file.endswith(".vue"):  # a Vue component is named after its file
        names.add(Path(el.file).stem)
    if not names:
        return None
    found: list[tuple[float, list[str], Candidate]] = []
    for name in names:
        for c in idx.components.get(name, []):
            why = [f"<{name}> usage"]
            s = 2.0
            for t in missing_classes:
                if t in c.class_words:
                    s += 3 / math.sqrt(max(1, idx.class_df[t]))
                    why.append(f"class {t}")
            for t in missing_texts:
                if t in c.el.children_text or t in normalize_text(c.el.raw):
                    s += min(4.0, 1 + len(t) / 8)
                    why.append(f'text "{t[:30]}"')
            if len(why) == 1:
                continue
            if reach is not None and c.el.file.endswith(_CODE_EXT):
                s += 1.5 if c.el.file in reach else -1.5
                why.append("imported by the page" if c.el.file in reach else "not imported by the page")
            found.append((s, why, c))
    if not found:
        return None
    found.sort(key=lambda x: -x[0])
    if len(found) > 1 and found[0][0] - found[1][0] < 1:
        return None  # two usages look the same: keep the definition, don't guess
    return found[0]


# ---------------------------------------------------------------- special rules


def _locate_viewport(target: HtmlElement, idx: RepoIndex, reach: set[str] | None) -> dict | None:
    content = target.attrs.get("content", "")
    keys: list[str] = []
    m = re.search(r"maximum-scale\s*=\s*([\d.]+)", content)
    if m:
        keys += ["maximumScale", "maximum-scale"]
    if re.search(r"user-scalable\s*=\s*(no|0)\b", content):
        keys += ["userScalable", "user-scalable"]
    if not keys:
        keys = ["viewport"]
    key_re = re.compile(r"\b(" + "|".join(re.escape(k) for k in keys) + r")\b")
    files = sorted(idx._texts, key=lambda f: (reach is None or f not in reach, f))
    for rel in files:
        text = idx.text_of(rel)
        if not text or "viewport" not in text:
            continue
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if key_re.search(line):
                window = "\n".join(lines[max(0, i - 30):i + 1])
                if "viewport" in window:
                    return {"status": "found", "file": rel, "line": i + 1, "column": 1,
                            "confidence": "high", "score": 10.0, "snippet": line.strip()[:200],
                            "reasons": ["viewport setting that blocks zoom"], "alternatives": []}
    return None


def _locate_title(idx: RepoIndex, page_url: str) -> dict | None:
    pats = [re.compile(r"export\s+(const\s+metadata|async\s+function\s+generateMetadata|function\s+generateMetadata)"),
            re.compile(r"\b(useHead|useSeoMeta)\s*\("),  # Nuxt / Vue
            re.compile(r"\bdocument\.title\s*="),  # single-page apps
            re.compile(r"<title\b"), re.compile(r"<Head\b"), re.compile(r"<head\b")]
    for rel in idx.route_entries(page_url):
        text = idx.text_of(rel) or ""
        for p in pats:
            m = p.search(text)
            if m:
                line = text.count("\n", 0, m.start()) + 1
                return {"status": "found", "file": rel, "line": line, "column": 1,
                        "confidence": "medium", "score": 5.0,
                        "snippet": text.splitlines()[line - 1].strip()[:200],
                        "reasons": ["page metadata / <head> for this route"], "alternatives": []}
    return None


def _attach_css(result: dict, issue: dict, target: HtmlElement, idx: RepoIndex,
                reach: set[str] | None) -> None:
    fg, bg = axe_colors(issue.get("failure_summary", ""))
    classes = set(target.classes)
    for t in target.classes:
        mod = _CSS_MODULE.match(t)
        if mod:
            classes.add(mod.group(2))
    prefer = {f for f in (reach or set()) if Path(f).suffix in STYLE_EXT}
    css = find_color_decl(idx.css_rules, target.tag, classes, target.attrs.get("id"),
                          fg, bg, prefer)
    if css is None and "style" in target.attrs and result.get("file"):
        css = {"file": result["file"], "line": result["line"], "selector": "inline style",
               "property": "style", "value": target.attrs["style"]}
    if css is None and result.get("file"):
        css = {"file": result["file"], "line": result["line"], "selector": "class on the element",
               "property": "class", "value": target.attrs.get("class", ""),
               "note": "no CSS rule found; the color probably comes from a utility class (e.g. Tailwind)"}
    result["css"] = css
    result["colors"] = {"foreground": fg, "background": bg}


def _css_only(result: dict) -> dict:
    """A color issue on an element that is not in the code (Markdown / CMS content, e.g. a
    link or highlighted code in a blog post) can still be fixed: in the stylesheet rule that
    gives it the failing color. Only for a real rule in a style file, never a guess."""
    css = result.get("css") or {}
    if Path(css.get("file") or "").suffix.lower() not in STYLE_EXT:
        return result  # no rule, or only the "class on the element" fallback
    strong = css.get("match", 0) >= 3  # the selector names the element's class or id
    if not (strong or css.get("color_match")):
        return result  # e.g. a bare "a { }" rule with another color: not proof enough
    return {
        "status": "found", "file": css["file"], "line": css["line"], "column": 1,
        "confidence": "medium" if strong and css.get("color_match") else "low",
        "score": result.get("score", 0), "snippet": f"{css['selector']} {{ {css['property']}: {css['value']} }}",
        "reasons": ["the element is not in the code (Markdown or CMS content?): "
                    "fix the CSS rule that gives it this color",
                    f"selector {css['selector']}" + (" sets the exact color axe measured"
                                                     if css.get("color_match") else "")],
        "alternatives": [], "css": css, "colors": result.get("colors"),
        "css_only": True,
        "element_guess": {"file": result.get("file"), "line": result.get("line")} if result.get("file") else None,
    }


# ---------------------------------------------------------------- public API


def locate(report: dict[str, Any], repo: Path, index: RepoIndex | None = None,
           config: Any = None) -> dict[str, Any]:
    """Return a copy of the scan report where every issue has a "source" field.

    Issues the repo's .ableo.yml excludes (rules or paths) move to "ignored", with the reason,
    so no later step tries to fix them. `config` = a fixer.config.Config (default: read the repo's).
    """
    if config is None:
        from fixer.config import load_config  # here: fixer imports the locator too
        config = load_config(repo)
    t0 = time.monotonic()
    idx = index or RepoIndex(repo)
    out = deepcopy(report)
    cache: dict[tuple, dict] = {}

    for issue in out.get("issues", []):
        in_frame = ">>>" in issue.get("selector", "")
        page = issue["pages"][0] if issue.get("pages") else ""
        reach = None if in_frame or not page else idx.reachable(page)
        if reach is not None and len(issue["pages"]) > 1:
            for p in issue["pages"][1:]:
                more = idx.reachable(p)
                if more:
                    reach = reach | more
        key = (issue["rule"], issue["html"], tuple(issue.get("pages", [])),
               issue.get("failure_summary", "") if issue["rule"] in COLOR_RULES else "")
        if key in cache:
            issue["source"] = deepcopy(cache[key])
            continue

        target = parse_element(issue["html"])
        result: dict | None = None
        if target is None:
            result = {"status": "not_found", "confidence": "none",
                      "reason": "could not read the element HTML"}
        elif issue["rule"] in VIEWPORT_RULES:
            result = _locate_viewport(target, idx, reach)
        elif issue["rule"] in TITLE_RULES and page:
            result = _locate_title(idx, page)
        if result is None and target is not None:
            result = _locate_element(issue, target, idx, reach)
        if target is not None and issue["rule"] in COLOR_RULES:
            _attach_css(result, issue, target, idx, reach)
            if result["status"] != "found":
                result = _css_only(result)
        cache[key] = result
        issue["source"] = deepcopy(result)

    kept, ignored = [], []
    for issue in out.get("issues", []):
        src = issue["source"]
        files = [src.get("file")] + [(src.get("css") or {}).get("file")]
        reasons = [r for r in (config.skip_reason(issue["rule"], f) for f in files if f) if r]
        reason = config.skip_reason(issue["rule"], None) or (reasons[0] if reasons else None)
        if reason:
            issue["ignored"] = reason
            ignored.append(issue)
        else:
            kept.append(issue)
    note_shared_colors(kept)
    places: dict[str, dict | None] = {}

    def find(issue: dict, html: str) -> dict | None:
        """Where a parent element is in the code (None = not sure enough to say)."""
        if html not in places:
            target = parse_element(html)
            page = issue["pages"][0] if issue.get("pages") else ""
            src = _locate_element({**issue, "html": html}, target, idx, idx.reachable(page) if page else None) \
                if target else {}
            # A wrapper used in several places is fixed where it is written, not where it is used.
            at = src.get("definition") or src
            places[html] = {"file": at["file"], "line": at["line"], "confidence": src["confidence"]} \
                if src.get("status") == "found" else None
        return places[html]

    note_landmarks(kept, find)
    out["issues"] = kept
    out["ignored"] = ignored

    out["locations"] = _group_locations(out.get("issues", []))
    found = [i for i in out.get("issues", []) if i["source"]["status"] == "found"]
    out["locator"] = {
        "repo": str(idx.root),
        "files_indexed": len(idx.files),
        "elements_indexed": idx.element_count,
        "css_rules_indexed": len(idx.css_rules),
        "next_apps": [str(a) for a in idx.app_roots],
        "apps": [{"kind": a.kind, "root": str(a.root)} for a in idx.apps],
        "index_seconds": round(idx.build_seconds, 2),
        "locate_seconds": round(time.monotonic() - t0, 2),
        "config": config.file,
        "ignored": len(ignored),
        "found": len(found),
        "not_found": len(out.get("issues", [])) - len(found),
        "by_confidence": dict(Counter(i["source"]["confidence"] for i in out.get("issues", []))),
    }
    return out


def _group_locations(issues: list[dict]) -> list[dict]:
    """One entry per source line: 3 product cards = 1 line to fix."""
    groups: dict[tuple[str, int], dict] = {}
    for issue in issues:
        src = issue["source"]
        if src["status"] != "found":
            continue
        k = (src["file"], src["line"])
        g = groups.setdefault(k, {"file": k[0], "line": k[1], "rules": [], "issues": [],
                                  "instances": 0, "css": []})
        if issue["rule"] not in g["rules"]:
            g["rules"].append(issue["rule"])
        g["issues"].append(issue["id"])
        g["instances"] += len(issue.get("pages", [])) or 1
        css = src.get("css")
        if css and {"file": css["file"], "line": css["line"]} not in g["css"]:
            g["css"].append({"file": css["file"], "line": css["line"]})
    return sorted(groups.values(), key=lambda g: (g["file"], g["line"]))
