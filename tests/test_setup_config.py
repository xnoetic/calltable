"""``ct setup`` 合并已有配置：读不了就停下，不覆盖（issue #45）。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from calltable import setup as setup_module
from calltable.setup import SetupError


class SetupConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"

    def run_setup(self):
        return setup_module.setup(hub="http://hub.example.internal:8091",
                                  token="new-token", path=self.path, environ={})

    def test_first_run_creates_the_file(self):
        self.run_setup()
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["token"], "new-token")
        self.assertEqual(data["hub_url"], "http://hub.example.internal:8091")

    def test_unrelated_settings_survive_a_merge(self):
        old = {"token": "old", "hosts": {"h1": {"slots": {"light": 2}}},
               "groups": {"g": ["h1"]}, "note": "保留"}
        self.path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        self.run_setup()
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["token"], "new-token")
        for key in ("hosts", "groups", "note"):
            self.assertEqual(data[key], old[key])

    def test_unusable_content_is_an_error_and_stays_unchanged(self):
        for raw in (b'{"hosts": {"h1": {}},}', b"", b"[1, 2]", b"null",
                    b'{"a": "\xff"}'):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                with self.assertRaises(SetupError) as ctx:
                    self.run_setup()
                self.assertIn(str(self.path), str(ctx.exception))
                self.assertEqual(self.path.read_bytes(), raw)

    def test_permission_error_is_an_error_and_nothing_is_written(self):
        raw = b'{"hosts": {}}'
        self.path.write_bytes(raw)
        with mock.patch.object(Path, "read_text",
                               side_effect=PermissionError(13, "denied")), \
                mock.patch.object(setup_module, "write_config") as write:
            with self.assertRaises(SetupError) as ctx:
                self.run_setup()
        write.assert_not_called()
        self.assertIn(str(self.path), str(ctx.exception))
        self.assertEqual(self.path.read_bytes(), raw)

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", int)() == 0,
                     "needs a non-root POSIX user")
    def test_file_without_read_permission(self):
        raw = b'{"hosts": {}}'
        self.path.write_bytes(raw)
        self.path.chmod(0o200)
        with self.assertRaises(SetupError):
            self.run_setup()
        self.path.chmod(0o600)
        self.assertEqual(self.path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
