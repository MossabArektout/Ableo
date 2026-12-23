"""Log in to GitHub as the Ableo App, and get a 1-hour token for one customer.

  private key (.pem) -> JWT ("I am App 123", signed, lives under 10 minutes)
  JWT                -> installation token (lives 1 hour, only sees the repos the customer chose)

githubkit makes and signs the JWT for us. The key and the tokens are never printed or saved.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from reporter.github import ReportError


@dataclass
class InstallationToken:
    token: str = field(repr=False)  # hidden if the object is printed or logged
    expires_at: datetime
    can_open_pr: bool = False  # the customer accepted: write code + write pull requests


def app_client():
    """A GitHub client logged in as the App itself (not as a customer)."""
    from githubkit import AppAuthStrategy, GitHub
    app_id = os.environ.get("GITHUB_APP_ID", "").strip()
    key_path = os.environ.get("GITHUB_APP_KEY_PATH", "").strip()
    if not app_id or not key_path:
        raise ReportError("GITHUB_APP_ID and GITHUB_APP_KEY_PATH are missing: put them in the .env file")
    try:
        key = Path(key_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReportError(f"cannot read the App private key at {key_path} ({type(exc).__name__})") from None
    return GitHub(AppAuthStrategy(app_id, key))


def installation_token(installation_id: int, repo: str | None = None) -> InstallationToken:
    """A 1-hour token for one installation. With `repo` (name only), it works on that repo only."""
    from githubkit.exception import RequestFailed
    gh = app_client()
    try:
        data = gh.rest.apps.create_installation_access_token(
            installation_id, data={"repositories": [repo]} if repo else {}).parsed_data
    except RequestFailed as exc:
        status = exc.response.status_code
        hint = {401: "wrong App ID or private key",
                403: "the customer suspended the App",
                404: "this installation does not exist (was the App uninstalled?)",
                422: f"the App has no access to the repo {repo!r}"}.get(status, "try again later")
        raise ReportError(f"GitHub refused the App login ({status}): {hint}") from None
    except Exception as exc:  # network down, or a key file that is not a valid key
        raise ReportError(f"the App login failed ({type(exc).__name__}): "
                          "check the private key file and the network") from None
    perms = data.permissions
    can_open_pr = getattr(perms, "contents", None) == "write" and getattr(perms, "pull_requests", None) == "write"
    return InstallationToken(data.token, datetime.fromisoformat(data.expires_at.replace("Z", "+00:00")), can_open_pr)


def app_slug() -> str:
    """The App's name in URLs. Its bot account is "<slug>[bot]"."""
    gh = app_client()
    return gh.rest.apps.get_authenticated().parsed_data.slug
