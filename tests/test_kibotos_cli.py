"""``ct kibotos status / pack / template``：参数校验、构建上下文与 dry-run。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from calltable import __version__, cli, kibotos_cli
from calltable.cloudrun_cli import UsageError

SECRETS = ("kb-secret-key", "hub-secret-token", "ts-secret-key", "git-secret-token")


class ContextTests(unittest.TestCase):
    def test_pack_labels(self):
        text = kibotos_cli.render_pack("calltable-exec")
        for label in ('schema="v1"', 'mount="calltable-exec"', 'path="bin"',
                      f'version="{__version__}"'):
            self.assertIn(f"app.kibotos.pack.{label}", text)
        self.assertNotIn("@@", text)
        for mount in ("", "Upper", "a_b", "-a", "a-", "a/b", "a\n"):
            with self.subTest(mount), self.assertRaises(UsageError):
                kibotos_cli.render_pack(mount)

    def test_template(self):
        text = kibotos_cli.render_template({
            "base_image": "mcr.microsoft.com/dotnet/sdk:10.0",
            "install": ["apt-get update", "echo @@USER@@"],
            "env": {"B": "two words", "A": "1"}, "user": "dev"})
        lines = text.splitlines()
        self.assertIn("ARG BASE_IMAGE=mcr.microsoft.com/dotnet/sdk:10.0", lines)
        self.assertIn("RUN apt-get update", lines)
        self.assertIn("RUN echo @@USER@@", lines)
        self.assertIn("ENV B='two words'", lines)
        self.assertLess(lines.index("ENV A=1"), lines.index("ENV B='two words'"))
        # 最后一条 USER 决定运行账号。
        self.assertEqual([x for x in lines if x.startswith("USER ")],
                         ["USER root", "USER dev"])
        self.assertEqual(lines[-1], "USER dev")

    def test_template_defaults_to_a_plain_user(self):
        text = kibotos_cli.render_template({})
        self.assertTrue(text.endswith("USER calltable\n"))
        self.assertNotIn("@@", text)

    def test_template_rejects_bad_values(self):
        for section in ({"user": "root"}, {"user": "0"}, {"user": "00"},
                        {"user": "1000"}, {"user": "a b"}, {"user": "a;id"},
                        {"base_image": "a\nRUN x"}, {"env": {"A-B": "1"}},
                        {"env": {"A": "1\nRUN x"}}):
            with self.subTest(section), self.assertRaises(UsageError):
                kibotos_cli.render_template(section)


class CommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "profiles").mkdir()
        (self.root / "profiles" / "webapp@kb.json").write_text(json.dumps({
            "name": "webapp@kb", "slot": "light", "kibotos": {
                "base_image": "node:24",
                "git": {"url": "https://example.com/r.git",
                        "token": "git-secret-token"}}}), encoding="utf-8")
        self.host = {"api_key": "kb-secret-key", "hub_token": "hub-secret-token",
                     "tailscale_authkey": "ts-secret-key",
                     "hub_url": "http://100.64.0.10:8091", "zone": "nrt-1"}
        self.write_config({"kb": self.host})

    def write_config(self, hosts):
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({
            "token": "hub-secret-token", "data_dir": str(self.root / "data"),
            "profiles_dir": str(self.root / "profiles"),
            "hosts": {name: {"slots": {"light": 1}, "provider": "kibotos",
                             "kibotos": raw} for name, raw in hosts.items()},
        }), encoding="utf-8")

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(["cli", "kibotos", args[0], "--config", str(self.config),
                                 *args[1:]])
            except SystemExit as exc:
                code = exc.code
        return code or 0, out.getvalue(), err.getvalue()

    def command(self, out):
        return shlex.split(next(line for line in out.splitlines()
                                if line.startswith("  ")))

    def test_pack_dry_run(self):
        context = self.root / "ctx"
        with mock.patch.object(kibotos_cli, "apply_commands") as apply:
            code, out, err = self.run_cli("pack", "--context", str(context))
        self.assertEqual(code, 0, err)
        apply.assert_not_called()
        self.assertEqual(self.command(out), [
            "kibo", "pack", "build", str(context.resolve()), "--display-name",
            "calltable executor", "--zone", "nrt-1", "--tag", "latest",
            "--no-input", "--json"])
        self.assertIn("dry run", out)
        for name in ("Containerfile", "entrypoint.sh", "calltable/__main__.py",
                     "calltable/kibotos.py", ".dockerignore"):
            self.assertTrue((context / name).is_file(), name)
        self.assertNotIn(b"\r", (context / "entrypoint.sh").read_bytes())
        if os.name != "nt":
            self.assertTrue(os.access(context / "entrypoint.sh", os.X_OK))
        self.assertEqual(list(context.rglob("__pycache__")), [])

    def test_revisions(self):
        context = str((self.root / "ctx").resolve())
        for args in (("pack", "--pack-id", "pck_1"),
                     ("template", "--project", "webapp", "--template-id", "tpl_1")):
            code, out, err = self.run_cli(*args, "--context", context,
                                          "--tag", "stable")
            self.assertEqual(code, 0, err)
            self.assertEqual(self.command(out), [
                "kibo", args[0], "revision", "build", args[-1], context,
                "--tag", "stable", "--no-input", "--json"])

    def test_template_uses_the_profile_and_leaks_nothing(self):
        context = self.root / "ctx"
        code, out, err = self.run_cli("template", "--project", "webapp",
                                      "--context", str(context))
        self.assertEqual(code, 0, err)
        self.assertIn("calltable webapp", self.command(out))
        self.assertIn("ARG BASE_IMAGE=node:24",
                      (context / "Containerfile").read_text(encoding="utf-8"))
        text = out + err + "".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in context.rglob("*") if path.is_file())
        for secret in SECRETS:
            self.assertNotIn(secret, text)

    def test_apply(self):
        self.write_config({"kb": {**self.host, "kibo": sys.executable}})
        with mock.patch.object(kibotos_cli, "apply_commands",
                               return_value=3) as apply:
            code, out, _ = self.run_cli("pack", "--apply", "--context",
                                        str(self.root / "ctx"))
        self.assertEqual(code, 3)
        self.assertEqual(apply.call_args.args[0][0][:3],
                         [sys.executable, "pack", "build"])
        self.assertNotIn("exec_pack", out)

    def test_apply_without_kibo(self):
        self.write_config({"kb": {**self.host, "kibo": "no-such-kibo"}})
        code, _, err = self.run_cli("pack", "--apply")
        self.assertEqual(code, 2)
        self.assertIn("no-such-kibo not found", err)

    def test_host_selection(self):
        self.write_config({"a": self.host, "b": self.host})
        code, _, err = self.run_cli("pack")
        self.assertEqual((code, "pass --host (a, b)" in err), (2, True), err)
        self.assertEqual(self.run_cli("pack", "--host", "c")[0], 2)
        self.assertEqual(self.run_cli("pack", "--host", "b", "--context",
                                      str(self.root / "ctx"))[0], 0)
        self.assertEqual(self.run_cli("template", "--host", "a", "--project",
                                      "../x")[0], 2)
        self.assertNotEqual(self.run_cli("template")[0], 0)
        self.write_config({})
        self.assertIn("no host with provider", self.run_cli("pack")[2])

    def test_status(self):
        row = {"job_id": "j1", "cloud_job": "tpl", "execution": "", "state": "creating"}
        info = {"provider": "kibotos", "zone": "", "status": "cooling_down",
                "month_spend_usd": 1.5, "monthly_budget_usd": None,
                "over_budget": False, "active_executions": 1, "cooling_down": True,
                "cooldown_until": 1.0, "cooldown_reason": "quota",
                "executions": [row]}
        client = mock.Mock()
        client.get_json.return_value = {"hosts": {"kb": info}}
        with mock.patch.object(kibotos_cli, "client_for", return_value=client):
            code, out, err = self.run_cli("status")
            self.assertEqual(code, 0, err)
            client.get_json.assert_called_with("/api/providers?provider=kibotos")
            self.assertIn("kb: zone=default status=cooling_down "
                          "spend=$1.50 / no limit this month active=1", out)
            self.assertIn(": quota", out)
            self.assertIn("j1  tpl  -  creating", out)
            client.get_json.return_value = {"hosts": {}}
            self.assertIn("no kibotos hosts", self.run_cli("status")[1])


if __name__ == "__main__":
    unittest.main()
