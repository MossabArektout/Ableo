"""The repo: which files to search, how they import each other, and which
files render a given page (Next.js app/ and pages/ routers)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

MARKUP_EXT = {".tsx", ".jsx", ".ts", ".js", ".mjs", ".cjs", ".mdx", ".html", ".htm",
              ".vue", ".svelte", ".astro"}
STYLE_EXT = {".css", ".scss", ".less"}
CODE_EXT = [".tsx", ".ts", ".jsx", ".js", ".mjs", ".cjs", ".mdx"]

SKIP_DIRS = {"node_modules", ".next", ".git", "dist", "build", "out", "coverage",
             ".turbo", ".vercel", ".cache", ".output", ".nuxt", ".svelte-kit",
             "storybook-static", "__snapshots__", ".venv", "venv", "__pycache__"}
# Tests and stories repeat component markup and would give false matches.
_SKIP_FILE = re.compile(r"(\.(test|spec|stories|story)\.[jt]sx?$)|(\.d\.ts$)|(\.min\.(js|css)$)")
_MAX_FILE_BYTES = 1_500_000

_IMPORT = re.compile(
    r"""(?:import|export)\s[^'";]*?from\s*['"]([^'"]+)['"]"""
    r"""|import\s*\(\s*['"]([^'"]+)['"]\s*\)"""
    r"""|require\(\s*['"]([^'"]+)['"]\s*\)"""
    r"""|import\s+['"]([^'"]+)['"]"""
)


def list_files(root: Path) -> list[str]:
    """Repo-relative paths (forward slashes) of markup and style files.

    Uses `git ls-files` when possible (fast, respects .gitignore); otherwise walks.
    """
    files = _git_files(root)
    if not files:
        files = _walk_files(root)
    out = []
    for rel in files:
        parts = rel.split("/")
        if any(p in SKIP_DIRS for p in parts[:-1]) or _SKIP_FILE.search(rel):
            continue
        ext = os.path.splitext(rel)[1].lower()
        if ext not in MARKUP_EXT and ext not in STYLE_EXT:
            continue
        try:
            if (root / rel).stat().st_size > _MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        out.append(rel)
    return sorted(out)


def _git_files(root: Path) -> list[str]:
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def _walk_files(root: Path) -> list[str]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            out.append(Path(dirpath, name).relative_to(root).as_posix())
    return out


def read_text(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # Minified or generated: very long lines. Not source anyone edits.
    lines = text.count("\n") + 1
    if len(text) > 5000 and len(text) / lines > 500:
        return None
    return text


# ---------------------------------------------------------------- imports


class ImportResolver:
    """Resolves import specifiers to repo files, using tsconfig/jsconfig paths."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._config_cache: dict[Path, tuple[Path, list[tuple[str, list[str]]]] | None] = {}

    def imports_of(self, file: Path) -> list[Path]:
        text = read_text(file)
        if text is None:
            return []
        out = []
        for m in _IMPORT.finditer(text):
            spec = next(g for g in m.groups() if g)
            target = self.resolve(spec, file)
            if target is not None:
                out.append(target)
        return out

    def resolve(self, spec: str, from_file: Path) -> Path | None:
        if spec.startswith("."):
            return _try_paths(from_file.parent / spec)
        config = self._config_for(from_file.parent)
        if config is None:
            return None
        base_url, paths = config
        for pattern, targets in paths:
            if pattern.endswith("*"):
                prefix = pattern[:-1]
                if not spec.startswith(prefix):
                    continue
                rest = spec[len(prefix):]
                for t in targets:
                    hit = _try_paths(base_url / t.replace("*", rest))
                    if hit:
                        return hit
            elif spec == pattern:
                for t in targets:
                    hit = _try_paths(base_url / t)
                    if hit:
                        return hit
        # baseUrl imports like "components/Header"
        if not spec.startswith("@") or "/" in spec:
            hit = _try_paths(base_url / spec)
            if hit and self.root in hit.parents:
                return hit
        return None

    def _config_for(self, folder: Path):
        folder = folder.resolve()
        if folder in self._config_cache:
            return self._config_cache[folder]
        result = None
        for name in ("tsconfig.json", "jsconfig.json"):
            cfg = folder / name
            if cfg.is_file():
                data = _read_jsonc(cfg)
                opts = (data or {}).get("compilerOptions", {}) or {}
                base = (folder / opts.get("baseUrl", ".")).resolve()
                paths = list((opts.get("paths") or {}).items())
                result = (base, paths)
                break
        if result is None and folder != self.root and self.root in folder.parents:
            result = self._config_for(folder.parent)
        elif result is None:
            result = (self.root, [])
        self._config_cache[folder] = result
        return result


def _try_paths(base: Path) -> Path | None:
    if base.is_file():
        return base.resolve()
    for ext in CODE_EXT:
        p = base.with_name(base.name + ext)
        if p.is_file():
            return p.resolve()
    if base.is_dir():
        for ext in CODE_EXT:
            p = base / f"index{ext}"
            if p.is_file():
                return p.resolve()
    return None


def _read_jsonc(path: Path) -> dict | None:
    """Read tsconfig.json, which may contain comments and trailing commas."""
    text = path.read_text(encoding="utf-8", errors="replace")
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    cleaned = re.sub(r",(\s*[}\]])", r"\1", "".join(out))
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------- Next.js routes


def find_app_roots(root: Path) -> list[Path]:
    """Folders that hold a Next.js app (next.config.* or a "next" dependency).
    Monorepos can have several (apps/web, apps/docs...)."""
    roots = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        here = Path(dirpath)
        is_app = any(f.startswith("next.config.") for f in filenames)
        if not is_app and "package.json" in filenames:
            try:
                pkg = json.loads((here / "package.json").read_text(encoding="utf-8"))
                deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
                is_app = "next" in deps
            except (OSError, json.JSONDecodeError, AttributeError):
                pass
        if is_app:
            roots.append(here.resolve())
        if here != root and len(here.relative_to(root).parts) >= 4:
            dirnames[:] = []
    return roots


def route_files(app_root: Path, url_path: str) -> list[Path]:
    """Files that render `url_path`: the page plus every layout above it."""
    segments = [s for s in url_path.split("/") if s]
    out: list[Path] = []
    for app_dir in (app_root / "app", app_root / "src" / "app"):
        if app_dir.is_dir():
            hit = _match_app(app_dir, segments, [])
            if hit:
                out += hit
    for pages_dir in (app_root / "pages", app_root / "src" / "pages"):
        if pages_dir.is_dir():
            hit = _match_pages(pages_dir, segments)
            if hit:
                out.append(hit)
                for special in ("_app", "_document"):
                    s = _first_with_ext(pages_dir / special)
                    if s:
                        out.append(s)
    return [p.resolve() for p in out]


def _special(folder: Path, name: str) -> Path | None:
    return _first_with_ext(folder / name)


def _first_with_ext(base: Path) -> Path | None:
    for ext in (".tsx", ".jsx", ".ts", ".js", ".mdx"):
        p = base.with_name(base.name + ext)
        if p.is_file():
            return p
    return None


def _match_app(folder: Path, segs: list[str], layouts: list[Path]) -> list[Path] | None:
    here = list(layouts)
    for name in ("layout", "template"):
        f = _special(folder, name)
        if f:
            here.append(f)
    if not segs:
        page = _special(folder, "page")
        if page:
            return [page] + here
    try:
        children = sorted(p for p in folder.iterdir() if p.is_dir())
    except OSError:
        return None
    static = [c for c in children if segs and c.name == segs[0]]
    groups = [c for c in children if (c.name.startswith("(") and c.name.endswith(")")) or c.name.startswith("@")]
    dynamic = [c for c in children if c.name.startswith("[") and not c.name.startswith("[[") and not c.name.startswith("[...")]
    catch_all = [c for c in children if c.name.startswith("[...")]
    optional = [c for c in children if c.name.startswith("[[...")]
    for c in static:
        hit = _match_app(c, segs[1:], here)
        if hit:
            return hit
    for c in groups:
        hit = _match_app(c, segs, here)
        if hit:
            return hit
    if segs:
        for c in dynamic:
            hit = _match_app(c, segs[1:], here)
            if hit:
                return hit
        for c in catch_all:
            hit = _match_app(c, [], here)
            if hit:
                return hit
    for c in optional:
        hit = _match_app(c, [], here)
        if hit:
            return hit
    return None


def _match_pages(folder: Path, segs: list[str]) -> Path | None:
    if not segs:
        return _first_with_ext(folder / "index")
    head, rest = segs[0], segs[1:]
    if not rest:
        f = _first_with_ext(folder / head)
        if f:
            return f
    sub = folder / head
    if sub.is_dir():
        hit = _match_pages(sub, rest)
        if hit:
            return hit
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return None
    for e in entries:
        name = e.stem if e.is_file() else e.name
        if not name.startswith("["):
            continue
        if name.startswith("[..."):
            if e.is_file():
                return e
            hit = _first_with_ext(e / "index")
            if hit:
                return hit
        elif e.is_file() and not rest:
            return e
        elif e.is_dir():
            hit = _match_pages(e, rest)
            if hit:
                return hit
    return None
