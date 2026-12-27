"""重启后残留任务进程的清理（issue #47）与执行器初始化、目录权限（issue #50）。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from calltable import executor as executor_module
from calltable import proc, proc_linux, proc_posix
from tests.helpers import make_config, wait_until
from tests.test_executor import FakeClient

JOB = "job-20260101000000-abc123"
#: 起一个子进程，把两个 PID 写出来，然后一直等：组长和后代都要被收掉。
TREE = ("import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; "
        "time.sleep(120)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(120)\n")


@unittest.skipIf(os.name == "nt", "posix process groups")
class KillLeftoverPosixTests(unittest.TestCase):
    def setUp(self):
        # 不碰本机真的 systemd。
        patcher = mock.patch.object(proc_linux, "_systemd_run",
                                    side_effect=FileNotFoundError("systemctl"))
        self.systemctl = patcher.start()
        self.addCleanup(patcher.stop)

    def spawn(self, *args: str, own_group: bool = True) -> tuple[subprocess.Popen, int]:
        popen = subprocess.Popen([sys.executable, "-c", TREE, *args],
                                 stdout=subprocess.PIPE, text=True,
                                 start_new_session=own_group)
        child = int(popen.stdout.readline())

        def reap():
            for pid in (child, popen.pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            popen.wait(10)
            popen.stdout.close()

        self.addCleanup(reap)
        return popen, child

    @staticmethod
    def gone(pid: int) -> bool:
        """已退出；没人收尸的僵尸也算（容器里 1 号进程可能不收）。"""
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                             capture_output=True, text=True).stdout.strip()
        return not out or out.startswith("Z")

    def on(self, platform):
        return mock.patch.object(proc, "_direct", return_value=platform)

    def platforms(self):
        yield "ps only (macOS)", proc_posix
        if os.path.isdir("/proc"):
            yield "linux", proc_linux

    def test_the_whole_group_of_the_job_is_killed(self):
        for name, platform in self.platforms():
            with self.subTest(name), self.on(platform):
                popen, child = self.spawn(f"/runs/{JOB}/run.sh")
                self.assertTrue(proc.kill_leftover(popen.pid, JOB))
                self.assertEqual(popen.wait(10), -signal.SIGKILL)
                self.assertTrue(wait_until(lambda: self.gone(child), 10))

    def test_without_proc_the_ps_implementation_is_chosen(self):
        with mock.patch.object(proc.os.path, "isdir", return_value=False):
            self.assertIs(proc._direct(), proc_posix)

    def test_a_long_command_line_is_not_truncated(self):
        popen, _child = self.spawn("x" * 3000, JOB)
        self.assertIn(JOB, proc_posix.command_line(popen.pid))

    def test_reused_pid_is_left_alone(self):
        for name, platform in self.platforms():
            with self.subTest(name), self.on(platform):
                popen, _child = self.spawn("/runs/another-job/run.sh")
                self.assertFalse(proc.kill_leftover(popen.pid, JOB))
                self.assertIsNone(popen.poll())

    def test_a_process_that_does_not_lead_its_group_is_left_alone(self):
        """命令行里碰巧带着 job id 的进程（编辑器、tail），不能连它的组一起杀。"""
        for name, platform in self.platforms():
            with self.subTest(name), self.on(platform):
                popen, _child = self.spawn(JOB, own_group=False)
                self.assertFalse(proc.kill_leftover(popen.pid, JOB))
                self.assertIsNone(popen.poll())

    def test_unreadable_command_line_kills_nothing(self):
        popen, _child = self.spawn(JOB)
        for failure in (OSError("no ps"),
                        subprocess.TimeoutExpired("ps", 1)):
            with self.subTest(failure=failure), self.on(proc_posix), \
                    mock.patch.object(proc_posix.subprocess, "run",
                                      side_effect=failure):
                self.assertFalse(proc.kill_leftover(popen.pid, JOB))
        for platform in (proc_posix, proc_linux):
            with self.on(platform), \
                    mock.patch.object(platform, "command_line", return_value=None):
                self.assertFalse(proc.kill_leftover(popen.pid, JOB))
        self.assertIsNone(popen.poll())

    def test_exited_process_and_bad_pids(self):
        done = subprocess.Popen([sys.executable, "-c", "pass", JOB],
                                start_new_session=True)
        done.wait(10)
        for name, platform in self.platforms():
            with self.subTest(name), self.on(platform), \
                    mock.patch.object(platform, "kill_tree") as kill:
                for pid in (done.pid, None, 0, 1):
                    self.assertFalse(proc.kill_leftover(pid, JOB))
                kill.assert_not_called()

    def test_scope_is_stopped_before_ownership_is_checked(self):
        order = []
        self.systemctl.side_effect = lambda argv, **_kw: order.append(argv)
        with self.on(proc_linux), \
                mock.patch.object(proc_linux, "command_line",
                                  side_effect=lambda pid: order.append(pid)):
            self.assertFalse(proc.kill_leftover(4242, JOB))
            # 主进程已经没了，scope 里的后代照样要收。
            self.assertFalse(proc.kill_leftover(None, JOB))
        stop = ["systemctl", "--user", "stop",
                proc_linux.unit_name(JOB) + ".scope"]
        self.assertEqual(order, [stop, 4242, stop])

    def test_empty_job_id_does_not_stop_a_scope(self):
        with self.on(proc_linux), \
                mock.patch.object(proc_linux, "command_line") as cmdline, \
                mock.patch.object(proc_linux, "kill_tree") as kill:
            self.assertFalse(proc.kill_leftover(4242, ""))
        self.systemctl.assert_not_called()
        cmdline.assert_not_called()
        kill.assert_not_called()

    def test_a_stuck_systemctl_does_not_block_the_kill(self):
        self.systemctl.side_effect = subprocess.TimeoutExpired("systemctl", 30)
        with self.on(proc_linux), \
                mock.patch.object(proc_linux, "command_line", return_value=JOB), \
                mock.patch.object(proc.os, "getpgid", return_value=4242), \
                mock.patch.object(proc_linux, "kill_tree") as kill:
            self.assertTrue(proc.kill_leftover(4242, JOB))
        kill.assert_called_once_with(4242)


class KillLeftoverWindowsTests(unittest.TestCase):
    """平台模块只能在 Windows 上导入；这里验证的是分派和归属判断。"""

    def kill(self, command_line):
        platform = mock.Mock(spec=["command_line", "kill_tree"])
        platform.command_line.return_value = command_line
        with mock.patch.object(proc.os, "name", "nt"), \
                mock.patch.object(proc, "_windows", return_value=platform):
            return proc.kill_leftover(4242, JOB), platform.kill_tree

    def test_only_the_owned_process_tree_is_killed(self):
        killed, kill_tree = self.kill(rf"powershell.exe C:\runs\{JOB}\run.ps1")
        self.assertTrue(killed)
        kill_tree.assert_called_once_with(4242)
        for other in ("notepad.exe", None):
            killed, kill_tree = self.kill(other)
            self.assertFalse(killed)
            kill_tree.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "windows only")
    def test_real_process_on_windows(self):
        popen = subprocess.Popen([sys.executable, "-c",
                                  "import time; time.sleep(120)", JOB])
        self.addCleanup(popen.wait, 10)
        self.addCleanup(popen.kill)
        self.assertFalse(proc.kill_leftover(popen.pid, "job-other"))
        self.assertTrue(proc.kill_leftover(popen.pid, JOB))
        popen.wait(10)


class ExecutorInitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.exec = executor_module.Executor(
            make_config(Path(self.tmp.name)), client=FakeClient())

    def test_tightening_again_keeps_the_running_state(self):
        self.exec._active["job"] = threading.current_thread()
        self.exec._stop.set()
        before = dict(vars(self.exec))
        self.exec._tighten_private_dirs()
        after = vars(self.exec)
        self.assertEqual(before.keys(), after.keys())
        for name, value in before.items():
            self.assertIs(after[name], value, name)
        self.assertIn("job", self.exec._active)

    def test_make_private(self):
        path = Path(self.tmp.name) / "dir"
        path.mkdir()
        path.chmod(0o755)
        with mock.patch.object(executor_module.os, "name", "nt"), \
                mock.patch.object(executor_module.os, "chmod") as chmod:
            executor_module._make_private(path)
        chmod.assert_not_called()
        with mock.patch.object(executor_module.os, "chmod",
                               side_effect=PermissionError("denied")):
            executor_module._make_private(path)
        if os.name != "nt":
            executor_module._make_private(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)

    @unittest.skipIf(os.name == "nt", "posix permissions only")
    def test_run_directories_are_private_after_creation_and_after_clone(self):
        seen = {}

        def clone(_mirror, work, _sha):
            run_dir = Path(work).parent
            for name in (".", "work", "tmp"):
                seen[name] = (run_dir / name).stat().st_mode & 0o777
            Path(work).chmod(0o755)

        def launcher(run_dir, *_args, **_kw):
            seen["after clone"] = (run_dir / "work").stat().st_mode & 0o777
            raise RuntimeError("stop here")

        # umask 会掩盖漏掉的 chmod，先放开。
        self.addCleanup(os.umask, os.umask(0o022))
        with mock.patch.object(executor_module.gitops, "clone_shared", clone), \
                mock.patch.object(executor_module.gitops, "has_commit",
                                  return_value=True), \
                mock.patch.object(self.exec, "_write_launcher", launcher):
            self.exec._run_job({"id": "job-perm", "project": "demo",
                                "sha": "a" * 40, "cmd": ["true"],
                                "timeout": 60, "profile": {}})
        self.assertEqual(seen, {".": 0o700, "work": 0o700, "tmp": 0o700,
                                "after clone": 0o700})


if __name__ == "__main__":
    unittest.main()
