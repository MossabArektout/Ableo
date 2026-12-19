"""The code behind Claude's tools, and the safe workspace they run in.

Claude uses Anthropic's predefined text editor tool (view / str_replace / insert /
create) plus two Ableo tools (search_code, flag_issue). Claude only ASKS; this
file does the work, with Ableo's safety rules.

Claude never touches the real files. Every change goes into an in-memory copy
(the "overlay"); the original repo stays untouched. The verifier (step 7)
decides later which changes are good enough to keep.
"""

from __future__ import annotations

import difflib
import fnmatch
import re
from pathlib import Path, PurePosixPath

from locator.repo import list_files, read_text

# Files Claude may never read or change, even if asked.
BLOCKED = [".env", ".env.*", "*.pem", "*.key", "*.p12", "*secret*", "*credential*",
           "id_rsa*", ".npmrc", ".git/*"]
MAX_READ_LINES = 400
NEW_FILE_EXT = {".tsx", ".jsx", ".ts", ".js", ".mjs", ".css", ".scss", ".module.css", ".html", ".vue", ".svelte"}
MAX_SEARCH_RESULTS = 40


class ToolError(Exception):
    """A problem Claude should see and react to (sent back with is_error=true)."""


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.files = list_files(self.root)
        self._file_set = set(self.files)
        self.changes: dict[str, str] = {}  # rel path -> new content (the overlay)
        self.new_files: set[str] = set()  # files Claude created (not on disk)
        from .config import load_config
        self.config = load_config(self.root)  # paths.ignore: Claude may read them, never change them

    # ------------------------------------------------------------ helpers

    def resolve(self, path: str, must_exist: bool = True) -> str:
        """Turn Claude's path into a safe repo-relative path, or refuse."""
        raw = str(path).strip().replace("\\", "/")
        if not raw:
            raise ToolError("path is empty")
        p = PurePosixPath(raw)
        if p.is_absolute() or re.match(r"^[A-Za-z]:", raw):
            try:
                rel = Path(raw).resolve().relative_to(self.root).as_posix()
            except ValueError:
                raise ToolError(f"{raw} is outside the repo") from None
        else:
            if ".." in p.parts:
                raise ToolError("paths with '..' are not allowed")
            rel = p.as_posix()  # PurePosixPath already drops a leading "./"
        name = PurePosixPath(rel).name.lower()
        if any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel.lower(), pat) for pat in BLOCKED):
            raise ToolError(f"{rel} is a protected file")
        if rel in self.new_files:
            return rel
        if not must_exist:
            if (self.root / rel).exists():
                raise ToolError(f"{rel} already exists outside the source files Ableo may change")
            if not any(rel.endswith(ext) for ext in NEW_FILE_EXT):
                raise ToolError(f"new files must be source files ({', '.join(sorted(NEW_FILE_EXT))})")
            return rel
        if rel not in self._file_set:
            close = difflib.get_close_matches(rel, self.files, n=3)
            hint = f" Did you mean: {', '.join(close)}?" if close else ""
            raise ToolError(f"{rel} is not a source file in this repo.{hint}")
        return rel

    def editable(self, path: str, must_exist: bool = True) -> str:
        """resolve() + the repo's .ableo.yml: ignored paths are read-only."""
        rel = self.resolve(path, must_exist)
        if self.config.path_ignored(rel):
            raise ToolError(f"{rel} is ignored in {self.config.file}: Ableo must not change it. "
                            "Fix the issue where the code is used instead, or flag it.")
        return rel

    def original(self, rel: str) -> str:
        if rel in self.new_files:
            return ""
        with open(self.root / rel, encoding="utf-8", errors="replace", newline="") as f:
            return f.read()

    def current(self, rel: str) -> str:
        return self.changes[rel] if rel in self.changes else self.original(rel)

    def snapshot(self) -> dict:
        return {"changes": dict(self.changes), "new": set(self.new_files)}

    def restore(self, snap: dict) -> None:
        self.changes = dict(snap["changes"])
        self.new_files = set(snap["new"])

    # ------------------------------------------------------------ text editor tool

    def editor(self, args: dict) -> str:
        """Anthropic's text editor tool: dispatch on args["command"]."""
        cmd = args.get("command")
        if cmd == "view":
            return self.view(args["path"], args.get("view_range"))
        if cmd == "str_replace":
            return self.str_replace(args["path"], args.get("old_str", ""), args.get("new_str", ""))
        if cmd == "insert":
            text = args.get("insert_text", args.get("new_str"))
            if text is None:
                raise ToolError("insert needs insert_text")
            return self.insert(args["path"], int(args["insert_line"]), text)
        if cmd == "create":
            return self.create(args["path"], args.get("file_text", ""))
        raise ToolError(f"unknown command {cmd!r}: use view, str_replace, insert or create")

    def view(self, path: str, view_range: list[int] | None = None) -> str:
        raw = str(path).strip().replace("\\", "/").rstrip("/")
        if raw in ("", ".") or any(f.startswith(raw + "/") for f in self.files):
            return self._list_dir("" if raw in ("", ".") else raw)
        rel = self.resolve(path)
        lines = self.current(rel).replace("\r\n", "\n").split("\n")
        total = len(lines)
        start, wanted_end = 1, total
        if view_range:
            start = max(1, int(view_range[0]))
            wanted_end = total if int(view_range[1]) == -1 else min(total, int(view_range[1]))
        if start > total:
            raise ToolError(f"{rel} has only {total} lines")
        end = min(wanted_end, start + MAX_READ_LINES - 1)
        body = "\n".join(f"{n:>6}\t{lines[n - 1]}" for n in range(start, end + 1))
        # Only mention the rest when we cut the output short, not for an exact range.
        more = (f"\n... ({wanted_end - end} more lines; view with view_range [{end + 1}, {wanted_end}])"
                if end < wanted_end else "")
        return body + more

    def _list_dir(self, prefix: str) -> str:
        pre = prefix + "/" if prefix else ""
        entries = sorted({pre + f[len(pre):].split("/")[0] + ("/" if "/" in f[len(pre):] else "")
                          for f in self.files + sorted(self.new_files) if f.startswith(pre)})
        return f"{prefix or '.'} (source files and folders):\n" + "\n".join(entries[:300])

    def str_replace(self, path: str, old_str: str, new_str: str) -> str:
        """Replace old_str (must appear exactly once) with new_str, in the overlay."""
        rel = self.editable(path)
        content = self.current(rel)
        eol = "\r\n" if "\r\n" in content else "\n"
        old = old_str.replace("\r\n", "\n").replace("\n", eol)
        new = new_str.replace("\r\n", "\n").replace("\n", eol)
        if not old:
            raise ToolError("old_str is empty")
        if old == new:
            raise ToolError("old_str and new_str are the same: nothing would change")
        count = content.count(old)
        if count == 0:
            raise ToolError("old_str was not found. Copy it exactly from the view output "
                            "(without the line numbers), including spaces.")
        if count > 1:
            raise ToolError(f"old_str appears {count} times. Include more surrounding lines "
                            "so it matches exactly one place.")
        before = content
        self.changes[rel] = content.replace(old, new, 1)
        return "Edited the working copy:\n" + unified_diff(rel, before, self.changes[rel])

    def insert(self, path: str, insert_line: int, text: str) -> str:
        rel = self.editable(path)
        content = self.current(rel)
        eol = "\r\n" if "\r\n" in content else "\n"
        lines = content.split(eol)
        if not 0 <= insert_line <= len(lines):
            raise ToolError(f"insert_line must be between 0 and {len(lines)}")
        new_lines = text.replace("\r\n", "\n").split("\n")
        before = content
        self.changes[rel] = eol.join(lines[:insert_line] + new_lines + lines[insert_line:])
        return "Edited the working copy:\n" + unified_diff(rel, before, self.changes[rel])

    def create(self, path: str, file_text: str) -> str:
        rel = self.editable(path, must_exist=False)
        before = self.current(rel) if (rel in self._file_set or rel in self.new_files) else ""
        if rel not in self._file_set:
            self.new_files.add(rel)
        self.changes[rel] = file_text
        return "Created in the working copy:\n" + unified_diff(rel, before, file_text)

    # ------------------------------------------------------------ Ableo's search tool

    def search_code(self, query: str, regex: bool = False, path_glob: str | None = None) -> str:
        if not query:
            raise ToolError("query is empty")
        try:
            pattern = re.compile(query if regex else re.escape(query))
        except re.error as exc:
            raise ToolError(f"bad regex: {exc}") from None
        hits: list[str] = []
        total = 0
        for rel in self.files + sorted(self.new_files):
            if path_glob and not fnmatch.fnmatch(rel, path_glob):
                continue
            text = self.changes.get(rel)
            if text is None:
                text = read_text(self.root / rel)
                if text is None:
                    continue
            for n, line in enumerate(text.replace("\r\n", "\n").split("\n"), 1):
                if pattern.search(line):
                    total += 1
                    if len(hits) < MAX_SEARCH_RESULTS:
                        hits.append(f"{rel}:{n}: {line.strip()[:200]}")
        if not hits:
            return f"No matches for {query!r}."
        more = f"\n... {total - len(hits)} more matches (narrow the query or use path_glob)" if total > len(hits) else ""
        return f"{total} match(es):\n" + "\n".join(hits) + more

    # ------------------------------------------------------------ output

    def diff(self, since: dict | None = None) -> str:
        """Unified diff of all changes (or of changes made after a snapshot)."""
        out = []
        base = since["changes"] if since is not None else {}
        for rel in sorted(self.changes):
            before = base.get(rel, self.original(rel))
            after = self.changes[rel]
            if before != after:
                out.append(unified_diff(rel, before, after))
        return "".join(out)


def unified_diff(rel: str, before: str, after: str) -> str:
    a = before.replace("\r\n", "\n").splitlines(keepends=True)
    b = after.replace("\r\n", "\n").splitlines(keepends=True)
    for lines in (a, b):
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
    src = "/dev/null" if not before else f"a/{rel}"
    return "".join(difflib.unified_diff(a, b, fromfile=src, tofile=f"b/{rel}", n=3))
