"""A throwaway copy of the project where fixes are built and served.

The user's repo is never changed: we copy it once (node_modules included,
because Next.js refuses linked packages), then swap file contents in the copy.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SKIP_DIRS = {".git", ".next", ".turbo", ".vercel"}
WINDOWS = sys.platform == "win32"


class SandboxError(Exception):
    pass


def default_commands(repo: Path) -> tuple[str | None, str | None]:
    """Build and start commands, guessed from package.json. {port} is filled in."""
    try:
        pkg = json.loads((repo / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    scripts = pkg.get("scripts", {})
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    build = "npm run build" if "build" in scripts else None
    if "next" in deps:  # the start script often hard-codes a port: call next directly
        start = "npx --no-install next start -p {port}"
    elif "start" in scripts:
        start = "npm run start"  # gets the port from the PORT variable
    else:
        start = None
    return build, start


class Sandbox:
    def __init__(self, repo: Path, build_cmd: str | None, start_cmd: str | None,
                 build_timeout: float = 600, start_timeout: float = 90, env: dict | None = None) -> None:
        self.repo = repo.resolve()
        self.build_cmd = build_cmd
        self.start_cmd = start_cmd
        self.build_timeout = build_timeout
        self.start_timeout = start_timeout
        self.env = {**os.environ, **(env or {}), "NEXT_TELEMETRY_DISABLED": "1"}  # build settings
        self.dir = Path(tempfile.mkdtemp(prefix="ableo-verify-"))
        self._written: set[str] = set()  # files that currently differ from the repo

    @classmethod
    def in_place(cls, repo: Path, build_cmd: str | None, start_cmd: str | None, **kw) -> "Sandbox":
        """Build and serve the repo folder itself (a clone Ableo owns). Never deleted."""
        sb = cls(repo, build_cmd, start_cmd, **kw)
        sb.cleanup()  # remove the empty temp folder made by __init__
        sb.dir = sb.repo
        sb._in_place = True
        return sb

    # ------------------------------------------------------------ files

    def create(self) -> None:
        if WINDOWS:  # robocopy is much faster for node_modules' thousands of files
            r = subprocess.run(["robocopy", str(self.repo), str(self.dir), "/E", "/MT:32", "/R:1", "/W:1",
                                "/NFL", "/NDL", "/NJH", "/NJS", "/XD", *[str(self.repo / d) for d in SKIP_DIRS]],
                               capture_output=True, text=True)
            if r.returncode >= 8:  # robocopy: 0-7 = success
                raise SandboxError(f"copy failed: {r.stdout[-500:]}")
        else:
            shutil.copytree(self.repo, self.dir, dirs_exist_ok=True, symlinks=True,
                            ignore=shutil.ignore_patterns(*SKIP_DIRS))

    def set_files(self, contents: dict[str, str]) -> None:
        """Make the copy = the repo + these file contents. Earlier changes are undone."""
        for rel in self._written - set(contents):
            src, dst = self.repo / rel, self.dir / rel
            if src.exists():
                shutil.copyfile(src, dst)
            else:
                dst.unlink(missing_ok=True)
        for rel, text in contents.items():
            dst = self.dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            with open(dst, "w", encoding="utf-8", newline="") as f:
                f.write(text)
        self._written = set(contents)

    def cleanup(self) -> None:
        if getattr(self, "_in_place", False):
            return  # never delete a real project folder
        shutil.rmtree(self.dir, ignore_errors=True)

    # ------------------------------------------------------------ build and serve

    def build(self) -> tuple[bool, str]:
        """Run the build. Returns (passed, last lines of output)."""
        if not self.build_cmd:
            return True, "(no build command)"
        shutil.rmtree(self.dir / ".next", ignore_errors=True)
        try:
            r = subprocess.run(self.build_cmd, shell=True, cwd=self.dir, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=self.build_timeout,
                               env={**self.env, "CI": "1", "NO_COLOR": "1", "FORCE_COLOR": "0"})
        except subprocess.TimeoutExpired:
            return False, f"build took longer than {self.build_timeout:.0f}s"
        return r.returncode == 0, clean_log(r.stdout + "\n" + r.stderr, self.dir)

    @contextmanager
    def serve(self) -> Iterator[str]:
        """Start the built site on a free port; yields its base URL."""
        if not self.start_cmd:
            raise SandboxError("no start command (use --start)")
        port = free_port()
        cmd = self.start_cmd.replace("{port}", str(port))
        log = open(self.dir / ".ableo-server.log", "w", encoding="utf-8", errors="replace")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0
        proc = subprocess.Popen(cmd, shell=True, cwd=self.dir, stdout=log, stderr=subprocess.STDOUT,
                                env={**self.env, "PORT": str(port)},
                                creationflags=flags, start_new_session=not WINDOWS)
        url = f"http://localhost:{port}"
        try:
            wait_for(url, proc, self.start_timeout)
            yield url
        finally:
            kill_tree(proc)
            log.close()


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clean_log(text: str, sandbox_dir: Path, n: int = 25) -> str:
    """The useful part of a build log: from the first error, without colors or stack traces."""
    text = _ANSI.sub("", text)
    for d in {str(sandbox_dir), str(sandbox_dir.resolve())}:
        text = text.replace(d + os.sep, "").replace(d, ".")
    lines = [l.rstrip() for l in text.splitlines()
             if l.strip() and not l.strip().startswith("at ") and not l.startswith("npm notice")]
    first = next((i for i, l in enumerate(lines) if re.search(r"error|failed", l, re.I)), max(0, len(lines) - n))
    return "\n".join(lines[first:first + n])


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(url: str, proc: subprocess.Popen, timeout: float) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise SandboxError(f"the server stopped (exit code {proc.returncode})")
        try:
            urllib.request.urlopen(url, timeout=3)
            return
        except urllib.error.HTTPError:
            return  # it answered (even a 404 means it is up)
        except (urllib.error.URLError, OSError):
            time.sleep(0.5)
    raise SandboxError(f"the server did not answer within {timeout:.0f}s")


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop the server and everything it started (npm -> node)."""
    if proc.poll() is not None:
        return
    if WINDOWS:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
