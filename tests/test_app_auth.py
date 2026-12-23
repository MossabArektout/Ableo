"""App login tests. No network: GitHub is a fake transport, the key is made for the test."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from githubkit import AppAuthStrategy, GitHub
from githubkit._httpx import httpx

from reporter import app_auth
from reporter.github import ReportError

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                        serialization.NoEncryption()).decode()


class AppAuthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key_path = Path(tmp.name) / "app.pem"
        self.key_path.write_text(PEM, encoding="utf-8")
        self.env({"GITHUB_APP_ID": "42", "GITHUB_APP_KEY_PATH": str(self.key_path)})
        self.requests = []

    def env(self, values):
        p = mock.patch.dict(os.environ, values)
        p.start()
        self.addCleanup(p.stop)

    def github(self, status, body):
        """Replace GitHub with a fake that always gives this answer."""
        def answer(request):
            self.requests.append(request)
            return httpx.Response(status, json=body)
        client = GitHub(AppAuthStrategy("42", PEM), transport=httpx.MockTransport(answer), auto_retry=False)
        p = mock.patch.object(app_auth, "app_client", return_value=client)
        p.start()
        self.addCleanup(p.stop)

    def test_token_for_one_repo(self):
        self.github(201, {"token": "ghs_secret", "expires_at": "2026-12-23T17:24:05Z",
                          "permissions": {"contents": "write", "pull_requests": "write"}})
        t = app_auth.installation_token(7, repo="blog")
        self.assertEqual(t.token, "ghs_secret")
        self.assertEqual(t.expires_at.isoformat(), "2026-12-23T17:24:05+00:00")
        self.assertTrue(t.can_open_pr)
        self.assertNotIn("ghs_secret", repr(t))
        request = self.requests[0]
        self.assertEqual(request.url.path, "/app/installations/7/access_tokens")
        self.assertEqual(json.loads(request.content), {"repositories": ["blog"]})
        # The JWT is really signed with our key, says who we are, and is short-lived.
        claims = jwt.decode(request.headers["Authorization"].removeprefix("Bearer "), KEY.public_key(),
                            algorithms=["RS256"])
        self.assertEqual(claims["iss"], "42")
        self.assertLessEqual(claims["exp"] - claims["iat"], 600)

    def test_read_only_installation_cannot_open_a_pr(self):
        self.github(201, {"token": "t", "expires_at": "2026-12-23T17:24:05Z", "permissions": {"contents": "read"}})
        self.assertFalse(app_auth.installation_token(7).can_open_pr)

    def test_refused(self):
        for status, words in ((401, "private key"), (403, "suspended"), (404, "uninstalled"), (422, "no access")):
            with self.subTest(status=status):
                self.github(status, {"message": "no", "documentation_url": "x"})
                with self.assertRaisesRegex(ReportError, words):
                    app_auth.installation_token(7, repo="blog")

    def test_missing_settings(self):
        self.env({"GITHUB_APP_ID": ""})
        with self.assertRaisesRegex(ReportError, "GITHUB_APP_ID"):
            app_auth.app_client()

    def test_missing_key_file(self):
        self.env({"GITHUB_APP_KEY_PATH": str(self.key_path) + ".nope"})
        with self.assertRaisesRegex(ReportError, "cannot read"):
            app_auth.app_client()

    def test_broken_key_is_not_leaked(self):
        self.key_path.write_text("not-a-key-SECRET", encoding="utf-8")
        with self.assertRaises(ReportError) as caught:
            app_auth.installation_token(7)
        self.assertNotIn("SECRET", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
