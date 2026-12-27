"""两个 CLI 共用的客户端构造与格式化工具（issue #52）。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from calltable import cli, cloudrun_cli, doctor, kibotos_cli
from calltable.client import client_for
from calltable.util import human_bytes, version_tuple
from tests.helpers import make_config

ROOT = Path(__file__).resolve().parents[1]


class ClientForTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = make_config(Path(self.tmp.name), token="file-token",
                                  hub_url="http://file.example.internal:1")

    def build(self, hub=None, token=None, env=None):
        with mock.patch.dict(os.environ):
            os.environ.pop("CALLTABLE_TOKEN", None)
            if env:
                os.environ["CALLTABLE_TOKEN"] = env
            client = client_for(self.config, Namespace(hub=hub, token=token))
        return client.base, client.token

    def test_config_values_are_the_default(self):
        self.assertEqual(self.build(),
                         ("http://file.example.internal:1", "file-token"))

    def test_environment_beats_the_file_and_arguments_beat_both(self):
        self.assertEqual(self.build(env="env-token")[1], "env-token")
        self.assertEqual(
            self.build("http://arg.example.internal:2", "arg-token", "env-token"),
            ("http://arg.example.internal:2", "arg-token"))

    def test_both_clis_use_the_same_function(self):
        self.assertIs(cli.client_for, client_for)
        self.assertIs(cloudrun_cli.client_for, client_for)
        self.assertIs(kibotos_cli.client_for, client_for)

    def test_each_cli_module_imports_on_its_own(self):
        for code in ("import calltable.cli",
                     "import calltable.cloudrun_cli, sys; "
                     "assert 'calltable.cli' not in sys.modules",
                     "import calltable.kibotos_cli, sys; "
                     "assert 'calltable.cli' not in sys.modules"):
            with self.subTest(code):
                proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                                      capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)


class FormattingTests(unittest.TestCase):
    def test_memory_unit_boundaries(self):
        for value, text in ((None, "0B"), (0, "0B"), (1023, "1023B"),
                            (1024, "1.0KB"), (1024 ** 2 - 1, "1024.0KB"),
                            (1024 ** 2, "1.0MB"), (1024 ** 3, "1.0GB"),
                            (1024 ** 4, "1.0TB"), (2048 * 1024 ** 4, "2048.0TB")):
            with self.subTest(value=value):
                self.assertEqual(human_bytes(value), text)

    def test_job_line_shows_memory(self):
        line = cli._job_line({"id": "j", "project": "p", "host": "h",
                              "status": "succeeded", "mem_peak": 1536})
        self.assertIn("mem=1.5KB ", line)

    def test_versions(self):
        for text, expected in (("git version 2.39.5 (Apple Git-154)", (2, 39, 5)),
                               ("git version 2.53.0.windows.1", (2, 53, 0)),
                               ("2.40", (2, 40)), ("calltable/0.3.0", (0, 3, 0)),
                               ("unknown", ()), ("", ()), (None, ())):
            with self.subTest(text=text):
                self.assertEqual(version_tuple(text), expected)

    def test_doctor_git_version(self):
        for code, out, expected in ((0, "git version 2.39.5 (Apple Git-154)\n",
                                     (2, 39, 5)), (0, "??", ()), (1, "2.39.5", ())):
            done = subprocess.CompletedProcess([], code, out, "")
            with self.subTest(out=out, code=code), \
                    mock.patch.object(doctor.subprocess, "run", return_value=done):
                self.assertEqual(doctor.git_version(), expected)


if __name__ == "__main__":
    unittest.main()
