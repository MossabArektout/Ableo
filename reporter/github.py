"""GitHub side of the reporter: safety checks, branch, commit, push, pull request.

Safety rules (checked in code, not just promised):
  - personal token: only repos owned by the token's user (or with --allow-org), with push access
  - GitHub App: only repos the customer gave to the App, with a 1-hour token for that one repo
  - never pushes to the default branch, never force-pushes: only new `ableo/...` branches
  - the token is passed to git per command (never saved in .git/config) and hidden in errors
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

BRANCH_PREFIX = "ableo/"


class ReportError(Exception):
    pass


@dataclass
class RepoInfo:
    owner: str
    name: str
    default_branch: str
    user: str  # who opens the PR: the token's user, or the App's bot

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.full_name}"


def parse_repo(text: str) -> tuple[str, str]:
    """'https://github.com/a/b(.git)' or 'a/b' -> ('a', 'b')."""
    m = re.match(r"^(?:https?://github\.com/)?([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", text.strip())
    if not m:
        raise ReportError(f"not a GitHub repo: {text!r} (use owner/name or https://github.com/owner/name)")
    return m.group(1), m.group(2)


class GitHubRepo:
    def __init__(self, token: str, owner: str, name: str, allow_org: bool = False) -> None:
        from githubkit import GitHub
        if not token:
            raise ReportError("GITHUB_TOKEN is missing: put it in the .env file")
        self.token = token
        self.gh = GitHub(token)
        try:
            me = self.gh.rest.users.get_authenticated().parsed_data
            user = me.login
            repo = self.gh.rest.repos.get(owner, name).parsed_data
        except Exception as exc:
            raise ReportError(f"GitHub refused: {_hide(str(exc), token)} "
                              "(check the token and that it can see this repo)") from None
        perms = repo.permissions
        if not perms or not perms.push:
            raise ReportError(f"the token cannot push to {owner}/{name}")
        if repo.owner.login.lower() != user.lower() and not allow_org:
            raise ReportError(f"{owner}/{name} is owned by {repo.owner.login}, not you ({user}). "
                              "Ableo only opens PRs on your own repos and forks.")
        self.info = RepoInfo(repo.owner.login, repo.name, repo.default_branch, user)
        # Commit author if the clone has none: the user's private GitHub "noreply" address.
        self.noreply = (user, f"{me.id}+{user}@users.noreply.github.com")
        self.as_app = False

    @classmethod
    def from_installation(cls, installation_id: int, owner: str, name: str) -> GitHubRepo:
        """The same, but as the Ableo App on a customer's repo: the PR comes from "ableo[bot]"."""
        from githubkit import GitHub

        from .app_auth import app_slug, installation_token
        access = installation_token(installation_id, name)
        if not access.can_open_pr:
            raise ReportError("the App needs write access to contents and pull requests on this repo")
        self = cls.__new__(cls)
        self.token, self.as_app = access.token, True
        self.gh = GitHub(access.token)
        try:
            repos = self.gh.rest.apps.list_repos_accessible_to_installation().parsed_data.repositories
            bot = self.gh.rest.users.get_by_username(f"{app_slug()}[bot]").parsed_data
        except Exception as exc:
            raise ReportError(f"GitHub refused: {_hide(str(exc), access.token)}") from None
        # The token was asked with the repo NAME only: check it is this owner's repo, not a namesake.
        # (repo.permissions says push=False for Apps even when they can push: the token's own count.)
        repo = next((r for r in repos if r.full_name.lower() == f"{owner}/{name}".lower()), None)
        if repo is None:
            raise ReportError(f"the App is not installed on {owner}/{name}")
        self.info = RepoInfo(repo.owner.login, repo.name, repo.default_branch, bot.login)
        self.noreply = (bot.login, f"{bot.id}+{bot.login}@users.noreply.github.com")
        return self

    # ------------------------------------------------------------ git

    def git(self, repo_dir: Path, *args: str, auth: bool = False) -> str:
        cmd = ["git"]
        if auth:  # token only for this one command
            basic = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
            cmd += ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]
        r = subprocess.run(cmd + list(args), cwd=repo_dir, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise ReportError(f"git {args[0]} failed: {_hide(r.stderr.strip() or r.stdout.strip(), self.token)}")
        return r.stdout.strip()

    def commit_patch(self, repo_dir: Path, patch_file: Path, branch: str, message: str) -> str:
        """New branch from the default branch, apply the patch, commit. Returns the commit sha."""
        if not branch.startswith(BRANCH_PREFIX) or branch == self.info.default_branch:
            raise ReportError(f"refusing branch {branch!r}: Ableo only creates {BRANCH_PREFIX}... branches")
        if self.git(repo_dir, "status", "--porcelain"):
            raise ReportError(f"{repo_dir} has uncommitted changes: Ableo needs a clean clone")
        self.git(repo_dir, "fetch", "origin", self.info.default_branch, auth=True)
        self.git(repo_dir, "checkout", "-q", "-B", branch, f"origin/{self.info.default_branch}")
        try:
            self.git(repo_dir, "apply", "--check", str(patch_file.resolve()))
            self.git(repo_dir, "apply", str(patch_file.resolve()))
            self.git(repo_dir, "add", "-A")
            ident = []
            if self.as_app or not _config(repo_dir, "user.email"):  # the App always signs as its bot
                ident = ["-c", f"user.name={self.noreply[0]}", "-c", f"user.email={self.noreply[1]}"]
            # The message goes through stdin: any length, any characters.
            r = subprocess.run(["git", *ident, "commit", "-q", "-F", "-"], cwd=repo_dir, input=message,
                               capture_output=True, text=True, encoding="utf-8")
            if r.returncode != 0:
                raise ReportError(f"git commit failed: {r.stderr.strip()}")
            return self.git(repo_dir, "rev-parse", "HEAD")
        except ReportError:
            # Leave the clone as we found it: clean, on the default branch, no half-made branch.
            self.git(repo_dir, "reset", "-q", "--hard")
            self.back_to_default(repo_dir)
            self.git(repo_dir, "branch", "-q", "-D", branch)
            raise

    def push(self, repo_dir: Path, branch: str) -> None:
        if not branch.startswith(BRANCH_PREFIX):
            raise ReportError("refusing to push a non-Ableo branch")
        # No --force: if the branch exists on GitHub, the push fails instead of overwriting it.
        self.git(repo_dir, "push", "origin", f"{branch}:refs/heads/{branch}", auth=True)

    def back_to_default(self, repo_dir: Path) -> None:
        self.git(repo_dir, "checkout", "-q", self.info.default_branch)

    # ------------------------------------------------------------ pull request

    def open_pr(self, branch: str, title: str, body: str, draft: bool = False) -> str:
        i = self.info
        try:
            pr = self.gh.rest.pulls.create(i.owner, i.name, data={
                "title": title, "head": branch, "base": i.default_branch, "body": body, "draft": draft,
            }).parsed_data
        except Exception as exc:
            raise ReportError(f"could not open the PR: {_hide(str(exc), self.token)}") from None
        return pr.html_url


def connect(owner: str, name: str, installation_id: int | None = None, allow_org: bool = False) -> GitHubRepo:
    """As the App when we know the customer's installation, else with the personal GITHUB_TOKEN."""
    if installation_id:
        return GitHubRepo.from_installation(installation_id, owner, name)
    return GitHubRepo(os.environ.get("GITHUB_TOKEN", ""), owner, name, allow_org=allow_org)


def _config(repo_dir: Path, key: str) -> str:
    r = subprocess.run(["git", "config", key], cwd=repo_dir, capture_output=True, text=True)
    return r.stdout.strip()


def _hide(text: str, token: str) -> str:
    if token:
        text = text.replace(token, "***")
        text = text.replace(base64.b64encode(f"x-access-token:{token}".encode()).decode(), "***")
    return text
