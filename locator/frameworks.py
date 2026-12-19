"""Which kind of web project this is, and which files render a given page URL.

Supported:
    next        Next.js (app/ and pages/ routers)            -> repo.route_files
    nuxt        Nuxt (pages/*.vue, app.vue, layouts/)          file-based routes
    vite-react  React + Vite, cra (Create React App), react     React Router table
    vite-vue    Vue + Vite, vue-cli, vue                        Vue Router table
    html        plain HTML files                                about.html, about/index.html

For single-page apps (React/Vue) the router table says which component renders a URL.
The app shell (index.html, main.tsx, App) renders every page; the other pages' components don't.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .jsx import extract_elements
from .repo import SKIP_DIRS, ImportResolver, _match_pages, list_files, read_text, route_files

SPA_REACT = {"vite-react", "cra", "react"}
SPA_VUE = {"vite-vue", "vue-cli", "vue"}
STATIC_DIRS = ("", "public", "src", "docs", "site", "www")  # where a plain HTML site keeps its pages


@dataclass
class App:
    kind: str
    root: Path
    # single-page apps, filled on first use
    routes: list[tuple[list[str], bool, Path]] | None = None  # (segments, absolute, component file)
    shell: list[Path] = field(default_factory=list)  # index.html + entry script
    components: dict[str, Path] = field(default_factory=dict)  # Vue auto-imported components


# ---------------------------------------------------------------- detection


def kind_of(folder: Path) -> str | None:
    """The kind of project in this folder (from package.json), or None."""
    pkg = _package(folder)
    if pkg is None:
        if any(folder.glob("next.config.*")):
            return "next"
        return "html" if (folder / "index.html").is_file() else None
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    if "next" in deps:
        return "next"
    if "nuxt" in deps or "nuxt3" in deps:
        return "nuxt"
    if "@vue/cli-service" in deps:
        return "vue-cli"
    if "vue" in deps:
        return "vite-vue" if "vite" in deps else "vue"
    if "react-scripts" in deps:
        return "cra"
    if "react" in deps:
        return "vite-react" if "vite" in deps else "react"
    if any((folder / d / "index.html").is_file() for d in STATIC_DIRS):
        return "html"
    return None


def find_apps(root: Path) -> list[App]:
    """Every web app in the repo (monorepos have several), at most 4 folders deep."""
    root = root.resolve()
    apps: list[App] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        here = Path(dirpath)
        if "package.json" in filenames or any(f.startswith("next.config.") for f in filenames) \
                or (here == root and "index.html" in filenames):
            kind = kind_of(here)
            if kind and not (kind == "html" and here != root):
                apps.append(App(kind, here))
        if here != root and len(here.relative_to(root).parts) >= 4:
            dirnames[:] = []
    if not apps and any((root / d / "index.html").is_file() for d in STATIC_DIRS):
        apps.append(App("html", root))  # e.g. only public/index.html
    return apps


def _package(folder: Path) -> dict | None:
    try:
        data = json.loads((folder / "package.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- page URL -> files


def page_files(app: App, url_path: str, resolver: ImportResolver) -> list[Path]:
    """Files that render this page, most specific first (the page, then layouts and shell)."""
    segs = [s for s in url_path.split("/") if s]
    if app.kind == "next":
        return route_files(app.root, url_path)
    if app.kind == "nuxt":
        return _nuxt_files(app.root, segs)
    if app.kind == "html":
        return _html_files(app.root, segs)
    if app.kind in SPA_REACT | SPA_VUE:
        _load_spa(app, resolver)
        hit = _match_route(app.routes or [], segs)
        return ([hit] if hit else []) + app.shell
    return []


def stop_files(app: App, resolver: ImportResolver) -> set[Path]:
    """Files only some pages render (the other routes' components): don't follow imports into them."""
    if app.kind in SPA_REACT | SPA_VUE:
        _load_spa(app, resolver)
        return {f for _, _, f in app.routes or []}
    return set()


def extra_deps(app: App, file: Path, text: str) -> list[Path]:
    """Dependencies that are not `import` lines: Vue auto-imported components, HTML <link>/<script>."""
    if file.suffix == ".vue" and app.kind in SPA_VUE | {"nuxt"}:
        comps = _vue_components(app)
        out = []
        for tag in set(re.findall(r"<([A-Z][\w]*|[a-z][\w]*-[\w-]+)", text)):
            name = tag if tag[0].isupper() else _pascal(tag)  # <base-button> = <BaseButton>
            if name in comps:
                out.append(comps[name])
        return out
    if file.suffix in (".html", ".htm"):
        out = []
        for ref in re.findall(r"""<(?:link|script)\b[^>]*?(?:href|src)\s*=\s*["']([^"'#?]+)""", text, re.I):
            if "://" in ref or ref.startswith("//"):
                continue
            base = app.root if ref.startswith("/") else file.parent
            for cand in (base / ref.lstrip("/"), app.root / "public" / ref.lstrip("/")):
                if cand.is_file():
                    out.append(cand.resolve())
                    break
        return out
    return []


# ---------------------------------------------------------------- Nuxt


def _nuxt_files(root: Path, segs: list[str]) -> list[Path]:
    out: list[Path] = []
    for src in (root / "app", root):  # Nuxt 4 keeps pages in app/
        pages = src / "pages"
        if pages.is_dir():
            hit = _match_pages(pages, segs, exts=(".vue", ".tsx", ".jsx"))
            if hit:
                out.append(hit)
        for shell in (src / "app.vue", src / "layouts" / "default.vue"):
            if shell.is_file():
                out.append(shell)
    return [p.resolve() for p in out]


# ---------------------------------------------------------------- plain HTML


def _html_files(root: Path, segs: list[str]) -> list[Path]:
    rel = "/".join(segs)
    for d in STATIC_DIRS:
        base = root / d if d else root
        names = [f"{rel}/index.html", f"{rel}.html", rel] if rel else ["index.html"]
        for n in names:
            p = base / n
            if n and p.is_file() and p.suffix in (".html", ".htm"):
                return [p.resolve()]
    return []


# ---------------------------------------------------------------- single-page apps (router tables)

_JSX_ELEMENT = re.compile(r"^\s*<\s*([A-Z][\w.]*)")
_NAME = re.compile(r"^\s*([A-Z][\w]*)\s*$")
_OBJ_PATH = re.compile(r"""\bpath\s*:\s*['"`]([^'"`]*)['"`]""")
_OBJ_TARGET = re.compile(
    r"""\belement\s*:\s*<\s*([A-Z][\w]*)"""
    r"""|\b(?:component|Component)\s*:\s*([A-Z][\w]*)\b(?!\s*\()"""
    r"""|\b(?:component|lazy|Component)\s*:\s*(?:async\s*)?\(\s*\)\s*=>\s*import\(\s*['"]([^'"]+)['"]""")
_IMPORT_DEFAULT = re.compile(r"""import\s+([A-Za-z_$][\w$]*)\s*(?:,\s*\{[^}]*\})?\s*from\s*['"]([^'"]+)['"]""")
_IMPORT_NAMED = re.compile(r"""import\s*(?:[A-Za-z_$][\w$]*\s*,\s*)?\{([^}]*)\}\s*from\s*['"]([^'"]+)['"]""")
_IMPORT_LAZY = re.compile(
    r"""(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:React\.)?(?:lazy|defineAsyncComponent)?\s*\(?\s*"""
    r"""(?:async\s*)?\(\s*\)\s*=>\s*import\(\s*['"]([^'"]+)['"]""")


def _load_spa(app: App, resolver: ImportResolver) -> None:
    if app.routes is not None:
        return
    app.routes = []
    app.shell = _spa_shell(app, resolver)
    for rel in list_files(app.root):
        f = app.root / rel
        if f.suffix not in (".tsx", ".jsx", ".ts", ".js", ".mjs", ".vue"):
            continue
        text = read_text(f)
        if not text or "path" not in text or not re.search(r"Route|routes|createRouter|Router", text):
            continue
        imports = _import_map(text)

        def target(name: str | None, spec: str | None) -> Path | None:
            if spec:
                return resolver.resolve(spec, f)
            if name:
                if name in imports:
                    return resolver.resolve(imports[name], f)
                if re.search(rf"\b(?:function|const|class)\s+{re.escape(name)}\b", text):
                    return f.resolve()  # defined in the router file itself
            return None

        # <Route path="/about" element={<About />} /> and <Route path="/x" component={X} />
        for el in extract_elements(text, rel):
            if el.tag != "Route" or el.attrs.get("path", ("", ""))[0] != "static":
                continue
            name = None
            for key in ("element", "component", "Component"):
                kind, val = el.attrs.get(key, ("", ""))
                m = (_JSX_ELEMENT if key == "element" else _NAME).match(val) if kind == "expr" else None
                if m:
                    name = m.group(1).split(".")[0]
                    break
            hit = target(name, None)
            if hit:
                app.routes.append(_route(el.attrs["path"][1], hit))
        # { path: "/about", element: <About />, component: About, component: () => import("./About.vue") }
        paths = list(_OBJ_PATH.finditer(text))
        for i, m in enumerate(paths):
            window = text[m.end(): paths[i + 1].start() if i + 1 < len(paths) else m.end() + 600][:600]
            t = _OBJ_TARGET.search(window)
            if t:
                hit = target(t.group(1) or t.group(2), t.group(3))
                if hit:
                    app.routes.append(_route(m.group(1), hit))


def _route(path: str, file: Path) -> tuple[list[str], bool, Path]:
    return [s for s in path.split("/") if s], path.startswith("/"), file.resolve()


def _import_map(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _IMPORT_DEFAULT.finditer(text):
        out[m.group(1)] = m.group(2)
    for m in _IMPORT_NAMED.finditer(text):
        for part in m.group(1).split(","):
            bits = part.strip().split(" as ")
            if bits[0].strip():
                out[bits[-1].strip()] = m.group(2)
    for m in _IMPORT_LAZY.finditer(text):
        out[m.group(1)] = m.group(2)
    return out


def _match_route(routes: list[tuple[list[str], bool, Path]], segs: list[str]) -> Path | None:
    """The most specific route that matches the URL. Nested (relative) routes match the URL's end."""
    best: tuple[float, Path] | None = None
    for pat, absolute, file in routes:
        if absolute:
            score = _match_segments(pat, segs)
        else:
            score = None
            if pat and len(pat) <= len(segs):
                score = _match_segments(pat, segs[len(segs) - len(pat):])
                score = None if score is None else score - 0.5  # less sure than a full path
        if score is not None and (best is None or score > best[0]):
            best = (score, file)
    return best[1] if best else None


def _match_segments(pat: list[str], segs: list[str]) -> float | None:
    score = 0.0
    for i, p in enumerate(pat):
        if p in ("*", "**") or re.fullmatch(r":\w+\(\.\*\)\*?", p) or p.startswith("[..."):
            return score + 0.1  # catch-all: matches the rest
        if i >= len(segs):
            return score if p.endswith("?") and i == len(pat) - 1 else None
        if p.startswith(":") or p.startswith("["):
            score += 1
        elif p == segs[i]:
            score += 2
        else:
            return None
    return score if len(pat) == len(segs) else None


def _spa_shell(app: App, resolver: ImportResolver) -> list[Path]:
    """index.html and the entry script: they render every page."""
    out: list[Path] = []
    for html in (app.root / "index.html", app.root / "public" / "index.html"):
        if html.is_file():
            out.append(html.resolve())
            text = read_text(html) or ""
            for src in re.findall(r"""<script\b[^>]*\bsrc\s*=\s*["']/?([^"']+\.(?:tsx?|jsx?|mjs))["']""", text):
                p = app.root / src
                if p.is_file():
                    out.append(p.resolve())
            break
    if len(out) < 2:  # CRA / Vue CLI: the entry is src/index.* or src/main.*
        for name in ("main", "index"):
            for ext in (".tsx", ".ts", ".jsx", ".js"):
                p = app.root / "src" / f"{name}{ext}"
                if p.is_file():
                    out.append(p.resolve())
                    return out
    return out


# ---------------------------------------------------------------- Vue auto-imported components


def _vue_components(app: App) -> dict[str, Path]:
    """components/base/Button.vue -> BaseButton and Button (Nuxt and unplugin-vue-components)."""
    if app.components:
        return app.components
    for d in (app.root / "components", app.root / "src" / "components", app.root / "app" / "components"):
        if not d.is_dir():
            continue
        for f in d.rglob("*.vue"):
            parts = [_pascal(p) for p in f.relative_to(d).with_suffix("").parts]
            if parts and parts[-1] == "Index" and len(parts) > 1:
                parts = parts[:-1]
            app.components.setdefault("".join(parts), f.resolve())
            app.components.setdefault(parts[-1], f.resolve())
    return app.components


def _pascal(name: str) -> str:
    return "".join(w[:1].upper() + w[1:] for w in re.split(r"[-_\s]+", name) if w)
