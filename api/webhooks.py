"""GitHub tells us when somebody installs or uninstalls the App (step 17.7).

    POST /webhooks/github        GitHub calls it; the installations table is updated at once

Anyone on the internet can call this address, so each message must be signed: GitHub makes an
HMAC-SHA256 of the body with a secret that only GitHub and we know (GITHUB_WEBHOOK_SECRET in .env).
We make the same one and compare. A message with a wrong signature is refused before we read it.

If a message is lost (our server was down), `python -m api.installations` repairs the table.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path

from dotenv import dotenv_values
from fastapi import APIRouter, HTTPException, Request

from . import db

router = APIRouter()
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
MAX_BODY = 25 * 1024 * 1024  # GitHub never sends more

# what happened -> the customer's new status. Other actions change nothing for us.
STATUS = {"created": "active", "unsuspend": "active", "new_permissions_accepted": "active",
          "suspend": "suspended", "deleted": "removed"}


def webhook_secret() -> str:
    """Only this one value is read from .env: the API does not need the Claude key in its memory."""
    return os.environ.get("GITHUB_WEBHOOK_SECRET") or dotenv_values(ENV_FILE).get("GITHUB_WEBHOOK_SECRET") or ""


def signature_ok(secret: str, body: bytes, header: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    # compare_digest takes the same time for any wrong value: == would help an attacker guess
    return hmac.compare_digest(expected.encode(), header.encode())


@router.post("/webhooks/github")
async def github_webhook(request: Request) -> dict:
    """Called by GitHub, not by people."""
    secret = webhook_secret()
    if not secret:  # never accept unsigned messages because of a missing setting
        raise HTTPException(status_code=503, detail="webhooks are not configured")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(status_code=413, detail="message too big")
    if not signature_ok(secret, bytes(body), request.headers.get("X-Hub-Signature-256", "")):
        raise HTTPException(status_code=401, detail="wrong signature")

    if request.headers.get("X-GitHub-Event") != "installation":  # ping, and events we don't use
        return {"handled": False}
    try:
        message = json.loads(body)
        status = STATUS.get(message["action"])
        item = message["installation"]
        account = item["account"]
        values = (item["id"], account.get("login") or account["slug"], account.get("type") or "Enterprise")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="unexpected message") from None
    if status is None:
        return {"handled": False}
    await asyncio.to_thread(db.save_installation, request.app.state.pool, *values, status, revive=False)
    return {"handled": True}
