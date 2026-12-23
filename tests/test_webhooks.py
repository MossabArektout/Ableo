"""Step 17.7: GitHub's webhook, on the real test database. Messages are signed like GitHub does."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import unittest
from unittest import mock

from api import db, webhooks

try:
    from tests.test_api import READY, ServiceTest
except ImportError:
    from test_api import READY, ServiceTest


class SignatureTests(unittest.TestCase):
    def test_githubs_own_example(self):  # from GitHub's documentation
        good = "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
        self.assertTrue(webhooks.signature_ok("It's a Secret to Everybody", b"Hello, World!", good))
        self.assertFalse(webhooks.signature_ok("It's a Secret to Everybody", b"Hello, World?", good))


@unittest.skipUnless(READY, "local Postgres + Redis not running: docker compose up -d")
class WebhookTests(ServiceTest):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"GITHUB_WEBHOOK_SECRET": "s3cret"})
        p.start()
        self.addCleanup(p.stop)

    def send(self, action="created", event="installation", secret="s3cret", body=None, id=7, login="acme"):
        if body is None:
            body = json.dumps({"action": action, "installation": {
                "id": id, "account": {"login": login, "type": "Organization"}}}).encode()
        sign = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return self.client.post("/webhooks/github", content=body,
                                headers={"X-GitHub-Event": event, "X-Hub-Signature-256": sign})

    def active(self, owner="acme"):
        return db.installation_for(self.app.state.pool, owner)

    def test_install_suspend_uninstall(self):
        for action, expected in (("created", 7), ("suspend", None), ("unsuspend", 7), ("deleted", None)):
            with self.subTest(action):
                self.assertEqual(self.send(action).json(), {"handled": True})
                self.assertEqual(self.active(), expected)

    def test_a_new_customer_can_ask_for_a_real_run(self):
        real = {"repo": "acme/shop", "dry_run": False}
        self.assertEqual(self.client.post("/runs", json=real).status_code, 409)
        self.send("created")
        self.assertEqual(self.client.post("/runs", json=real).json()["installation_id"], 7)

    def test_late_message_does_not_bring_a_customer_back(self):
        self.send("created")
        self.send("deleted")
        self.assertEqual(self.send("created").status_code, 200)  # the first message, sent again
        self.assertIsNone(self.active())
        self.send("created", id=8)  # a real new install has a new id
        self.assertEqual(self.active(), 8)

    def test_fake_messages_are_refused(self):
        self.assertEqual(self.send(secret="guess").status_code, 401)
        body = b"{}"
        for headers in ({}, {"X-Hub-Signature-256": ""}, {"X-Hub-Signature-256": "sha256=\u00e9".encode("latin-1")}):
            r = self.client.post("/webhooks/github", content=body, headers={"X-GitHub-Event": "installation", **headers})
            self.assertEqual(r.status_code, 401)
        self.assertIsNone(self.active())

    def test_no_secret_means_closed(self):
        with mock.patch.object(webhooks, "webhook_secret", return_value=""):
            self.assertEqual(self.send(secret="").status_code, 503)

    def test_other_and_strange_messages(self):
        self.assertEqual(self.send(event="ping").json(), {"handled": False})
        self.assertEqual(self.send("something_new").json(), {"handled": False})
        for body in (b"not json", b"[]", b"{}", b'{"action": "created", "installation": null}'):
            self.assertEqual(self.send(body=body).status_code, 400)
        with mock.patch.object(webhooks, "MAX_BODY", 10):
            self.assertEqual(self.send().status_code, 413)
        self.assertIsNone(self.active())


if __name__ == "__main__":
    unittest.main()
