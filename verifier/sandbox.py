"""A throwaway copy of the project where fixes are built and served.

The user's repo is never changed: we copy it once (node_modules included,
because Next.js refuses linked packages), then swap file contents in the copy.

Safety (a stranger's repo runs code during install and build):
  - docker mode (default): install, build and start run in a throwaway container that only
    sees the project folder. Limits: memory, CPUs, process count, no Linux capabilities,
    no root. node_modules lives in a Docker volume (Linux packages, not the host's).
  - both modes: the commands never get our secrets (ANTHROPIC_API_KEY, GITHUB_TOKEN...).
    Docker containers get only the --env-file settings; local commands get an allowlist.
"""

from __future__ import annotations

import hashlib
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
import uuid
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

SKIP_DIRS = {".git", ".next", ".turbo", ".vercel"}
WINDOWS = sys.platform == "win32"

# Host variables a local build needs to find node, npm and temp folders. Nothing else gets in.
ALLOWED_ENV = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS", "USER", "USERNAME", "LANG", "LC_ALL", "SHELL", "TERM",
    "NVM_HOME", "NVM_SYMLINK", "NVM_DIR", "VOLTA_HOME", "PNPM_HOME", "COREPACK_HOME",
}
# Our own secrets: never passed to a build, even if someone puts them in the --env-file.
SECRET_ENV = {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GITHUB_TOKEN", "GH_TOKEN",
              "GITHUB_APP_ID", "GITHUB_APP_KEY_PATH", "GITHUB_WEBHOOK_SECRET"}
FIXED_ENV = {"NEXT_TELEMETRY_DISABLED": "1", "CI": "1", "NO_COLOR": "1", "FORCE_COLOR": "0",
             "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0", "npm_config_update_notifier": "false"}


class SandboxError(RuntimeError):  # the pipeline and verifier stop cleanly on it
    pass


@dataclass
class DockerOptions:
    """The container every repo command runs in."""
    image: str = "node:22-bookworm-slim"
    memory: str = "4g"
    cpus: str = "2"
    pids: int = 1024


def volume_name(repo: Path) -> str:
    """One node_modules volume per source folder: the verifier's copies reuse the clone's packages."""
    repo = repo.resolve()
    return ("ableo-nm-" + re.sub(r"[^a-z0-9]+", "-", repo.name.lower())[:30] + "-"
            + hashlib.sha1(str(repo).lower().encode()).hexdigest()[:8])  # same name on every run


def project_env(extra: dict | None) -> dict[str, str]:
    """The --env-file settings, minus our secrets."""
    return {k: str(v) for k, v in (extra or {}).items() if k.upper() not in SECRET_ENV and v is not None}


def safe_env(extra: dict | None = None, host: dict | None = None) -> dict[str, str]:
    """Environment for a LOCAL command: allowlisted host variables + project settings."""
    host = os.environ if host is None else host
    env = {k: v for k, v in host.items() if k.upper() in ALLOWED_ENV}
    return {**env, **project_env(extra), **FIXED_ENV}


def install_command(repo: Path) -> str:
    """Install packages exactly as the lockfile says."""
    if (repo / "pnpm-lock.yaml").exists():
        return "corepack pnpm install --frozen-lockfile"
    if (repo / "yarn.lock").exists():
        return "corepack yarn install --frozen-lockfile"
    if (repo / "package-lock.json").exists():
        return "npm ci --no-audit --no-fund"
    return "npm install --no-audit --no-fund"


def docker_available() -> tuple[bool, str]:
    try:
        r = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                           capture_output=True, text=True, timeout=20)
    except FileNotFoundError:
        return False, "Docker is not installed"
    except subprocess.TimeoutExpired:
        return False, "Docker did not answer"
    if r.returncode != 0:
        return False, "Docker is not running (start Docker Desktop)"
    return True, r.stdout.strip()


STATIC = "static:"  # start command that means "serve this folder's files", e.g. static:dist


def default_commands(repo: Path) -> tuple[str | None, str | None]:
    """Build and start commands for the kind of project. {port} is filled in.

    Single-page apps (Vite, Create React App, Vue CLI) and plain HTML sites are only files after the
    build: Ableo serves them itself (static:<folder>), so no repo code runs while the site is scanned.
    """
    from locator.frameworks import STATIC_DIRS, kind_of
    kind = kind_of(repo)
    try:
        pkg = json.loads((repo / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pkg = {}
    scripts = pkg.get("scripts", {}) if isinstance(pkg, dict) else {}
    build = "npm run build" if "build" in scripts else None
    if kind == "next":  # the start script often hard-codes a port: call next directly
        return build, "npx --no-install next start -p {port}"
    if kind == "nuxt":  # Nuxt's server reads PORT
        return build or "npx --no-install nuxt build", "node .output/server/index.mjs"
    if kind in ("vite-react", "vite-vue"):
        return build or "npx --no-install vite build", STATIC + _vite_out_dir(repo)
    if kind == "cra":
        return build, STATIC + "build"
    if kind == "vue-cli":
        return build, STATIC + "dist"
    if kind == "html" and not build:
        folder = next(d for d in STATIC_DIRS if (repo / d / "index.html").is_file())
        return None, STATIC + (folder or ".")
    return build, ("npm run start" if "start" in scripts else None)  # gets the port from PORT


def _vite_out_dir(repo: Path) -> str:
    for cfg in repo.glob("vite.config.*"):
        m = re.search(r"""outDir\s*:\s*['"]([^'"]+)['"]""", cfg.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(1).strip("./") or "dist"
    return "dist"


class Sandbox:
    def __init__(self, repo: Path, build_cmd: str | None, start_cmd: str | None,
                 build_timeout: float = 600, start_timeout: float = 90, env: dict | None = None,
                 docker: DockerOptions | None = None, install_timeout: float = 900) -> None:
        self.repo = repo.resolve()
        self.build_cmd = build_cmd
        self.start_cmd = start_cmd
        self.build_timeout = build_timeout
        self.start_timeout = start_timeout
        self.install_timeout = install_timeout
        self.docker = docker
        self.project_env = project_env(env)  # --env-file settings, never our secrets
        self.env = safe_env(env)  # for local commands
        self.volume = volume_name(self.repo)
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
        skip = SKIP_DIRS | ({"node_modules"} if self.docker else set())  # docker: packages are in the volume
        if WINDOWS:  # robocopy is much faster for node_modules' thousands of files
            r = subprocess.run(["robocopy", str(self.repo), str(self.dir), "/E", "/MT:32", "/R:1", "/W:1",
                                "/NFL", "/NDL", "/NJH", "/NJS", "/XD", *[str(self.repo / d) for d in skip]],
                               capture_output=True, text=True)
            if r.returncode >= 8:  # robocopy: 0-7 = success
                raise SandboxError(f"copy failed: {r.stdout[-500:]}")
        else:
            shutil.copytree(self.repo, self.dir, dirs_exist_ok=True, symlinks=True,
                            ignore=shutil.ignore_patterns(*skip))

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

    # ------------------------------------------------------------ running repo commands

    def docker_cmd(self, cmd: str, name: str, ports: list[str] = ()) -> list[str]:
        """`docker run` for one repo command. Only the project folder and the packages volume are inside."""
        d = self.docker
        args = ["docker", "run", "--rm", "--name", name, "--init",
                "--memory", d.memory, "--cpus", d.cpus, "--pids-limit", str(d.pids),
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "node",
                "-v", f"{self.dir}:/app", "-v", f"{self.volume}:/app/node_modules", "-w", "/app"]
        for p in ports:
            args += ["-p", p]
        if os.environ.get("ABLEO_RUN_ID"):  # set by the worker: lets it stop this run's containers
            args += ["--label", f"ableo.run={os.environ['ABLEO_RUN_ID']}"]
        # "-e NAME" without a value: docker reads the value from its own environment, so
        # settings never show up in the process list.
        for k in [*self.project_env, *FIXED_ENV]:
            args += ["-e", k]
        return args + [d.image, "sh", "-c", cmd]

    def _docker_cli_env(self) -> dict[str, str]:
        """What the docker CLI itself runs with: host basics + DOCKER_* + the values for -e."""
        host = {k: v for k, v in os.environ.items() if k.upper().startswith("DOCKER_")}
        return {**safe_env(self.project_env), **host}

    def _exec(self, cmd: str, timeout: float) -> tuple[int, str]:
        """Run one repo command (install or build). Raises TimeoutExpired."""
        if not self.docker:
            r = subprocess.run(cmd, shell=True, cwd=self.dir, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout, env=self.env)
            return r.returncode, r.stdout + "\n" + r.stderr
        name = f"ableo-{uuid.uuid4().hex[:10]}"
        try:
            r = subprocess.run(self.docker_cmd(cmd, name), capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, env=self._docker_cli_env())
        except subprocess.TimeoutExpired:
            _docker_rm(name)  # killing the CLI does not stop the container
            raise
        return r.returncode, r.stdout + "\n" + r.stderr

    def install(self) -> tuple[bool, str]:
        """Install packages (skipped when they are already there)."""
        if not (self.dir / "package.json").is_file():
            return True, "no package.json: nothing to install"
        cmd = install_command(self.dir)
        if not self.docker:
            if (self.dir / "node_modules").is_dir():
                return True, "node_modules already there: skipping install"
        else:
            self._prepare_volume()
            code, _ = self._exec("test -f node_modules/.ableo-installed", 60)
            if code == 0:
                return True, f"packages already in Docker volume {self.volume}: skipping install"
            cmd += " && touch node_modules/.ableo-installed"
        try:
            code, out = self._exec(cmd, self.install_timeout)
        except subprocess.TimeoutExpired:
            return False, f"install took longer than {self.install_timeout:.0f}s"
        return code == 0, clean_log(out, self.dir)

    def _prepare_volume(self) -> None:
        """A new volume belongs to root: hand it to the `node` user once. Runs our command, not the repo's."""
        r = subprocess.run(["docker", "run", "--rm", "-v", f"{self.volume}:/nm", self.docker.image,
                            "sh", "-c", "chown node:node /nm"], capture_output=True, text=True, timeout=300,
                           env=self._docker_cli_env())
        if r.returncode != 0:
            raise SandboxError(f"could not prepare the Docker volume: {r.stderr.strip()[-300:]}")

    def build(self) -> tuple[bool, str]:
        """Run the build. Returns (passed, last lines of output)."""
        if not self.build_cmd:
            return True, "(no build command)"
        shutil.rmtree(self.dir / ".next", ignore_errors=True)
        try:
            code, out = self._exec(self.build_cmd, self.build_timeout)
        except subprocess.TimeoutExpired:
            return False, f"build took longer than {self.build_timeout:.0f}s"
        return code == 0, clean_log(out, self.dir)

    @contextmanager
    def serve(self) -> Iterator[str]:
        """Start the built site on a free port; yields its base URL."""
        if not self.start_cmd:
            raise SandboxError("no start command (use --start)")
        if self.start_cmd.startswith(STATIC):
            folder = (self.dir / self.start_cmd[len(STATIC):]).resolve()
            if folder != self.dir.resolve() and self.dir.resolve() not in folder.parents:
                raise SandboxError(f"{self.start_cmd}: the folder must be inside the project")
            with serve_static(folder) as url:
                yield url
            return
        port = free_port()
        log = open(self.dir / ".ableo-server.log", "w", encoding="utf-8", errors="replace")
        name = None
        if self.docker:
            # Inside: port 3000. Outside: only this computer (127.0.0.1) can reach it.
            name = f"ableo-{uuid.uuid4().hex[:10]}"
            self.project_env.setdefault("PORT", "3000")
            args = self.docker_cmd(self.start_cmd.replace("{port}", "3000"), name,
                                   ports=[f"127.0.0.1:{port}:3000"])
            proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, env=self._docker_cli_env())
        else:
            cmd = self.start_cmd.replace("{port}", str(port))
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0
            proc = subprocess.Popen(cmd, shell=True, cwd=self.dir, stdout=log, stderr=subprocess.STDOUT,
                                    env={**self.env, "PORT": str(port)},
                                    creationflags=flags, start_new_session=not WINDOWS)
        url = f"http://localhost:{port}"
        try:
            wait_for(url, proc, self.start_timeout)
            yield url
        finally:
            if name:
                _docker_rm(name)
            kill_tree(proc)
            log.close()


@contextmanager
def serve_static(folder: Path) -> Iterator[str]:
    """Serve built files from this computer (127.0.0.1 only). Runs none of the repo's code.

    /about -> about.html or about/index.html; a single-page app's routes (no file) -> index.html.
    """
    import functools
    import threading
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import unquote, urlsplit

    if not (folder / "index.html").is_file():
        raise SandboxError(f"nothing to serve: {folder.name}/index.html is missing (did the build run?)")

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def send_head(self):
            path = unquote(urlsplit(self.path).path)
            local = Path(self.translate_path(path))
            if not local.exists():
                if Path(str(local).rstrip("/\\") + ".html").is_file():
                    self.path = path.rstrip("/") + ".html"
                elif "." not in path.rsplit("/", 1)[-1]:
                    self.path = "/index.html"  # single-page app: the router shows the page
            return super().send_head()

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(folder)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"  # the address it listens on
    finally:
        server.shutdown()
        server.server_close()


def _docker_rm(name: str) -> None:
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clean_log(text: str, sandbox_dir: Path, n: int = 25) -> str:
    """The useful part of a build log: from the first error, without colors or stack traces."""
    text = _ANSI.sub("", text)
    for d in {str(sandbox_dir), str(sandbox_dir.resolve())}:
        text = text.replace(d + os.sep, "").replace(d, ".")
    text = text.replace("/app/", "")  # paths inside the Docker container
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
