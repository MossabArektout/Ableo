"""Apply unified diffs (the fixer's output) to file contents."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class PatchError(Exception):
    pass


@dataclass
class FilePatch:
    old_path: str | None  # None = new file
    new_path: str
    hunks: list[tuple[int, list[str]]] = field(default_factory=list)  # (old start, lines)


def parse(diff: str) -> list[FilePatch]:
    files: list[FilePatch] = []
    lines = diff.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        if lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            old = lines[i][4:].strip()
            new = lines[i + 1][4:].strip()
            fp = FilePatch(None if old == "/dev/null" else _strip(old), _strip(new))
            files.append(fp)
            i += 2
            continue
        m = _HUNK.match(lines[i])
        if m and files:
            body: list[str] = []
            i += 1
            while i < len(lines) and lines[i][:1] in (" ", "+", "-", "\\") and not lines[i].startswith("--- "):
                if not lines[i].startswith("\\"):  # "\ No newline at end of file"
                    body.append(lines[i])
                i += 1
            files[-1].hunks.append((int(m.group(1)), body))
            continue
        i += 1
    return files


def _strip(path: str) -> str:
    return path[2:] if path[:2] in ("a/", "b/") else path


def apply(text: str, fp: FilePatch) -> str:
    """Apply one file's hunks. Matches exact context near the expected line."""
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    offset = 0
    for start, body in fp.hunks:
        old = [l[1:] for l in body if l[:1] in (" ", "-")]
        new = [l[1:] for l in body if l[:1] in (" ", "+")]
        expected = max(0, start - 1 + offset)
        for fuzz in range(0, 4):  # like `patch`: drop up to 3 context lines at each end
            o, n = _trim_context(body, fuzz)
            if fuzz and (o == old or not o):  # nothing trimmed, or nothing left to anchor on
                continue
            pos = _find(lines, o, expected + (len(old) - len(o)) // 2)
            if pos >= 0:
                lines[pos:pos + len(o)] = n
                offset += len(n) - len(o)
                break
        else:
            raise PatchError(f"{fp.new_path}: the change at line {start} does not match the current file")
    return eol.join(lines)


def _trim_context(body: list[str], fuzz: int) -> tuple[list[str], list[str]]:
    """Old and new lines of a hunk, without up to `fuzz` context lines at each end."""
    lo, hi = 0, len(body)
    while lo < hi and lo < fuzz and body[lo][:1] == " ":
        lo += 1
    while hi > lo and len(body) - hi < fuzz and body[hi - 1][:1] == " ":
        hi -= 1
    part = body[lo:hi]
    return ([l[1:] for l in part if l[:1] in (" ", "-")],
            [l[1:] for l in part if l[:1] in (" ", "+")])


def apply_all(originals: dict[str, str], diffs: list[str]) -> dict[str, str]:
    """Apply diffs in order. Returns {path: new content} for every file touched."""
    out: dict[str, str] = {}
    for diff in diffs:
        for fp in parse(diff):
            base = out.get(fp.new_path)
            if base is None:
                base = "" if fp.old_path is None else originals[fp.new_path]
            out[fp.new_path] = apply(base, fp)
    return out


def _find(lines: list[str], block: list[str], expected: int) -> int:
    if not block:
        return min(expected, len(lines))
    n = len(block)
    # search outward from the expected line, so the nearest match wins
    for delta in range(0, len(lines) + 1):
        for pos in (expected - delta, expected + delta) if delta else (expected,):
            if 0 <= pos <= len(lines) - n and lines[pos:pos + n] == block:
                return pos
    return -1
