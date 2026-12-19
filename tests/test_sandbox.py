"""Sandbox safety tests: secrets never reach the repo's commands, and the container is locked down.

The real Docker run (install + build + serve the test site in a container) is slow, so it only runs
with ABLEO_DOCKER_TEST=1 and Docker running.
"""

from __future__ import annotations

import os
import tempfile
import unittest
import urllib.request
from pathlib import Path

from verifier.sandbox import (DockerOptions, Sandbox, default_commands, docker_available, install_command,
                              safe_env)

ROOT = Path(__file__).resolve().parent.parent
HOST = {"PATH": "/usr/bin", "TEMP": "/tmp", "ANTHROPIC_API_KEY": "sk-secret", "GITHUB_TOKEN": "ghp_secret",
        "AWS_SECRET_ACCESS_KEY": "aws", "MY_PASSWORD": "pw"}


class SecretsTests(unittest.TestCase):
    def test_local_env_is_an_allowlist(self):
        env = safe_env({"NEXT_PUBLIC_API": "https://x"}, host=HOST)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["NEXT_PUBLIC_API"], "https://x")  # the project's own build settings
        for secret in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "MY_PASSWORD"):
            self.assertNotIn(secret, env)
        self.assertEqual(env["NEXT_TELEMETRY_DISABLED"], "1")

    def test_our_secrets_are_dropped_even_from_the_env_file(self):
        env = safe_env({"ANTHROPIC_API_KEY": "sk", "github_token": "x", "OK": "1"}, host={})
        self.assertEqual({k for k in env if k in ("ANTHROPIC_API_KEY", "github_token", "OK")}, {"OK"})


class DockerCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "My App"
        self.repo.mkdir()
        self.sb = Sandbox(self.repo, "npm run build", "next start -p {port}",
                          env={"NEXT_PUBLIC_X": "public-value", "GITHUB_TOKEN": "ghp_secret"},
                          docker=DockerOptions())

    def tearDown(self):
        self.sb.cleanup()
        self.tmp.cleanup()

    def test_container_is_locked_down(self):
        args = self.sb.docker_cmd("npm run build", "ableo-test")
        line = " ".join(args)
        for flag in ("--rm", "--cap-drop ALL", "--security-opt no-new-privileges", "--user node",
                     "--memory 4g", "--cpus 2", "--pids-limit 1024"):
            self.assertIn(flag, line)
        self.assertIn(f"{self.sb.dir}:/app", args)  # only the project folder...
        self.assertIn(f"{self.sb.volume}:/app/node_modules", args)  # ...and its packages
        self.assertEqual(args[-3:], ["sh", "-c", "npm run build"])

    def test_settings_go_by_name_and_secrets_not_at_all(self):
        args = self.sb.docker_cmd("x", "n")
        self.assertIn("NEXT_PUBLIC_X", args)
        self.assertNotIn("public-value", " ".join(args))  # values are not in the process list
        self.assertNotIn("GITHUB_TOKEN", args)
        cli_env = self.sb._docker_cli_env()
        self.assertEqual(cli_env["NEXT_PUBLIC_X"], "public-value")
        self.assertNotIn("GITHUB_TOKEN", cli_env)
        self.assertNotIn("ANTHROPIC_API_KEY", cli_env)

    def test_port_only_on_this_computer(self):
        args = self.sb.docker_cmd("x", "n", ports=["127.0.0.1:5555:3000"])
        self.assertIn("127.0.0.1:5555:3000", args)

    def test_verifier_copy_shares_the_clones_packages(self):
        # Same source repo -> same volume (the verifier's temp copy reuses the clone's install).
        other = Sandbox(self.repo, None, None, docker=DockerOptions())
        try:
            self.assertEqual(other.volume, self.sb.volume)
            self.assertTrue(self.sb.volume.startswith("ableo-nm-my-app-"))
        finally:
            other.cleanup()


class InstallCommandTests(unittest.TestCase):
    def test_lockfiles(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            self.assertIn("npm install", install_command(repo))
            (repo / "package-lock.json").write_text("{}")
            self.assertIn("npm ci", install_command(repo))
            (repo / "yarn.lock").write_text("")
            self.assertIn("yarn install --frozen-lockfile", install_command(repo))
            (repo / "pnpm-lock.yaml").write_text("")
            self.assertIn("pnpm install --frozen-lockfile", install_command(repo))


@unittest.skipUnless(os.environ.get("ABLEO_DOCKER_TEST") == "1" and docker_available()[0],
                     "set ABLEO_DOCKER_TEST=1 and start Docker to run the real container test")
class DockerIntegrationTest(unittest.TestCase):
    def test_test_site_in_docker(self):
        site = ROOT / "test-site"
        build, start = default_commands(site)
        sb = Sandbox(site, build, start, docker=DockerOptions())
        try:
            sb.create()
            ok, log = sb.install()
            self.assertTrue(ok, log)
            ok, log = sb.build()
            self.assertTrue(ok, log)
            with sb.serve() as url:
                html = urllib.request.urlopen(url, timeout=10).read().decode("utf-8", "replace")
                self.assertIn("<html", html.lower())
        finally:
            sb.cleanup()


if __name__ == "__main__":
    unittest.main()
