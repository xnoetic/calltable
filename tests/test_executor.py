"""执行器：终态上报重试与 pending 重放（B1）、准备阶段取消/超时（I8）、
产物失败不改判（B3）、镜像路径约束（I4）、启动器约束（A10）。"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from calltable import executor as executor_module
from calltable import gitops
from calltable.client import HubError
from calltable.db import Store
from calltable.executor import Aborted, Executor, LogPump
from tests.helpers import make_config
from tests.mirror_race import (Background, LockChild, MirrorWrites, grab,
                               run_together)


class FakeClient:
    def __init__(self):
        self.posts: list[tuple[str, dict]] = []
        self.uploads: list[tuple[str, str]] = []
        self.downloads: list[str] = []
        self.finish_failures = 0
        self.claim_job = None
        self.claims: list[dict] = []
        self.cancel_jobs: set[str] = set()
        self.on_download = None

    def post_json(self, path, body=None, **_kw):
        if path.endswith("/finish") and self.finish_failures > 0:
            self.finish_failures -= 1
            raise HubError("finish rejected")
        if path == "/api/exec/claim":
            self.claims.append(body or {})
            return self.claim_job
        self.posts.append((path, body))
        return {"ok": True}

    def get_json(self, path, params=None, **kw):
        return {"cancel_requested": path.rstrip("/").split("/")[-1] in self.cancel_jobs}

    def download(self, path, dest, params=None):
        self.downloads.append(path)
        if self.on_download:
            self.on_download(path)
        Path(dest).write_bytes(b"bundle")
        return Path(dest)

    def upload_file(self, path, file_path, headers=None):
        self.uploads.append((path, str(file_path)))
        return {}

    def request(self, *args, **kwargs):
        raise HubError("log upload failed")


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.client = FakeClient()
        self.exec = Executor(self.config, client=self.client)

    def tearDown(self):
        self.exec.stop()
        self.tmp.cleanup()

    def test_supervise_counts_time_already_spent(self):
        class Tree:
            code = None
            soft_limit_exceeded = False

            def poll(self):
                return self.code

            def terminate(self, grace):
                self.code = -9

        tree = Tree()
        status = self.exec._supervise(
            {"timeout": 10, "started": __import__("time").time() - 60},
            tree, "job-old")
        self.assertEqual(status[0], "timeout")
        self.assertEqual(tree.code, -9)

    def test_artifact_scan_matches_and_prunes_node_modules(self):
        work = self.root / "scan" / "work"
        (work / "tests" / "A" / "TestResults").mkdir(parents=True)
        (work / "tests" / "A" / "TestResults" / "a.trx").write_text("x")
        (work / "artifacts" / "test-results").mkdir(parents=True)
        (work / "artifacts" / "test-results" / "b.trx").write_text("y")
        (work / "node_modules" / "pkg" / "TestResults").mkdir(parents=True)
        (work / "node_modules" / "pkg" / "TestResults" / "n.trx").write_text("z")
        notes = self.exec._collect_artifacts(
            "job-scan", work, ["**/TestResults/**/*.trx",
                               "artifacts/test-results/**/*.trx"])
        uploaded = sorted(__import__("os").path.basename(path)
                          for _, path in self.client.uploads)
        self.assertEqual(uploaded, ["a.trx", "b.trx"])
        self.assertEqual(notes, [])

    def test_artifact_scan_is_bounded(self):
        work = self.root / "bounded" / "work"
        (work / "tests" / "TestResults").mkdir(parents=True)
        (work / "tests" / "TestResults" / "a.trx").write_text("x")
        with mock.patch.object(executor_module, "ARTIFACT_SCAN_SECONDS", 0):
            notes = self.exec._collect_artifacts(
                "job-bounded", work, ["**/*.trx"])
        self.assertTrue(any("truncated" in note for note in notes), notes)

    def test_startup_reclaims_orphan_job(self):
        run_dir = self.exec.runs_root / "job-orphan"
        run_dir.mkdir(parents=True)
        (run_dir / ".running").write_text("previous-worker", encoding="utf-8")
        (run_dir / ".pid").write_text("999999", encoding="utf-8")
        with mock.patch.object(self.exec, "_pid_matches", return_value=True),                 mock.patch.object(self.exec, "_kill_tree") as kill,                 mock.patch.object(self.exec, "_schedule_cleanup"):
            self.exec._reclaim_orphans()
        kill.assert_called_once_with(999999, "job-orphan")
        self.assertIn("/api/exec/jobs/job-orphan/finish", [p for p, _ in self.client.posts])
        self.assertFalse((run_dir / ".running").exists())

    # ------------------------------------------------------------ B1
    def test_finish_retries_then_succeeds(self):
        self.client.finish_failures = 3
        with mock.patch("calltable.executor.time.sleep", return_value=None):
            self.assertTrue(self.exec._finish("job-1", {"status": "succeeded",
                                                        "exit_code": 0}))
        self.assertEqual([p for p, _ in self.client.posts],
                         ["/api/exec/jobs/job-1/finish"])
        self.assertFalse(list(self.exec.pending_dir.glob("*.json")))

    def test_finish_exhaustion_writes_pending_and_replay_succeeds(self):
        self.client.finish_failures = 999
        with mock.patch.object(executor_module, "FINISH_BUDGET", 0), \
                mock.patch("calltable.executor.time.sleep", return_value=None), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertFalse(self.exec._finish("job-2", {"status": "failed",
                                                         "exit_code": 7,
                                                         "error": "boom"}))
        self.assertIn("queued for replay", stderr.getvalue())
        pending = self.exec.pending_dir / "job-2.json"
        self.assertTrue(pending.exists())
        self.assertEqual(json.loads(pending.read_text())["exit_code"], 7)

        self.client.finish_failures = 0
        self.assertEqual(self.exec.replay_pending(), 1)
        self.assertFalse(pending.exists())
        self.assertEqual(self.client.posts[-1],
                         ("/api/exec/jobs/job-2/finish",
                          {"status": "failed", "exit_code": 7, "error": "boom"}))

    def test_replay_pending_keeps_file_when_hub_still_down(self):
        pending = self.exec.pending_dir / "job-3.json"
        pending.write_text(json.dumps({"status": "succeeded", "exit_code": 0}))
        self.client.finish_failures = 99
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.exec.replay_pending(), 0)
        self.assertTrue(pending.exists())

    # ------------------------------------------------------------ I8
    def test_cancel_during_preparation_aborts_before_launch(self):
        job = {"id": "job-cancel", "project": "demo", "sha": "a" * 40,
               "timeout": 60, "profile_data": {}, "cmd": ["true"],
               "bundle_url": "/api/jobs/job-cancel/bundle"}
        self.client.on_download = lambda path: self.exec._cancel_flags.update(
            {"job-cancel": True})
        self.exec._run_job(job)
        finish = [body for path, body in self.client.posts
                  if path.endswith("/finish")][-1]
        self.assertEqual(finish["status"], "cancelled")
        self.assertIn("preparation", finish["error"])

    def test_timeout_during_preparation_aborts(self):
        job = {"id": "job-timeout", "project": "demo", "sha": "b" * 40,
               "timeout": 0, "profile_data": {}, "cmd": ["true"],
               "bundle_url": ""}
        self.exec._run_job(job)
        finish = [body for path, body in self.client.posts
                  if path.endswith("/finish")][-1]
        self.assertEqual(finish["status"], "timeout")

    def test_checkpoint_prefers_cancel_over_deadline(self):
        self.exec._cancel_flags["x"] = True
        with self.assertRaises(Aborted) as ctx:
            self.exec._checkpoint("x", deadline=0)
        self.assertEqual(ctx.exception.status, "cancelled")

    # ------------------------------------------------------------ B3
    def test_artifact_upload_failure_is_annotated_not_fatal(self):
        work = self.root / "runs" / "j1" / "work"
        work.mkdir(parents=True)
        (work / "ok.json").write_text("{}", encoding="utf-8")
        self.client.upload_file = mock.Mock(side_effect=HubError("nope"))
        notes = self.exec._collect_artifacts("j1", work, ["*.json"])
        self.assertTrue(notes)
        self.assertIn("artifact upload failed", notes[0])

    def test_artifact_glob_collects_nested_testresults(self):
        work = self.root / "runs" / "j3" / "work"
        nested = work / "tests" / "Example.Mcp.Tests" / "TestResults"
        nested.mkdir(parents=True)
        (nested / "a.trx").write_text("<trx/>", encoding="utf-8")
        (work / "tests" / "Example.Web.Tests" / "TestResults").mkdir(parents=True)
        (work / "tests" / "Example.Web.Tests" / "TestResults" / "b.trx").write_text(
            "<trx/>", encoding="utf-8")
        notes = self.exec._collect_artifacts(
            "j3", work, ["tests/**/TestResults/**/*.trx"])
        self.assertEqual(notes, [])
        uploaded = [path for _, path in self.client.uploads]
        self.assertEqual(len(uploaded), 2)

    def test_artifact_paths_outside_worktree_are_skipped(self):
        work = self.root / "runs" / "j2" / "work"
        work.mkdir(parents=True)
        (self.root / "outside.json").write_text("{}", encoding="utf-8")
        (work / "inside.json").write_text("{}", encoding="utf-8")
        notes = self.exec._collect_artifacts(
            "j2", work, ["../outside.json", "inside.json"])
        self.assertIn("pattern rejected", " ".join(notes))
        uploaded = [path for _, path in self.client.uploads]
        self.assertEqual(len(uploaded), 1)
        self.assertTrue(uploaded[0].endswith("inside.json"))

    # ------------------------------------------------------------ I4 / A10
    def test_mirror_path_must_stay_inside_root(self):
        with self.assertRaises(RuntimeError):
            self.exec._mirror_for("../evil")
        with self.assertRaises(RuntimeError):
            self.exec._mirror_for("bad/name")
        path = self.exec._mirror_for("demo")
        self.assertTrue(str(path).startswith(str(self.config.mirror_root.resolve())))

    def test_launcher_runs_profile_setup_before_the_command(self):
        run_dir = self.root / "run-setup"
        run_dir.mkdir()
        script = self.exec._write_launcher(
            run_dir, {"cmd": ["echo", "job"]},
            {"setup": ["cd web && pnpm install"]}, self.root)
        content = script.read_text(encoding="utf-8")
        self.assertLess(content.index("pnpm install"), content.index("echo job"))
        self.assertIn("umask 077", content)

    def test_runs_dir_is_tightened_on_posix(self):
        if __import__("os").name == "nt":
            self.skipTest("posix permissions only")
        import os as os_module
        runs = self.root / "perm" / "runs"
        runs.mkdir(parents=True)
        os_module.chmod(runs.parent, 0o775)
        os_module.chmod(runs, 0o770)
        self.exec._tighten_private_dirs_for(runs)
        self.assertEqual(runs.stat().st_mode & 0o777, 0o700)
        self.assertEqual(runs.parent.stat().st_mode & 0o777, 0o755)

    def test_cmd_launcher_is_rejected_on_windows(self):
        if __import__("os").name != "nt":
            self.skipTest("windows-only launcher rule")
        self.exec.config.raw["shell"] = "cmd.exe"
        with self.assertRaises(RuntimeError) as ctx:
            self.exec._write_launcher(self.root / "run", {"cmd": ["true"]}, {},
                                      self.root)
        self.assertIn("Git Bash", str(ctx.exception))

    # ------------------------------------------------------------ B2
    def test_systemd_probe_failure_falls_back_to_direct(self):
        self.config.raw.pop("use_systemd", None)
        with mock.patch("calltable.executor.proc.probe_systemd",
                        return_value=(False, "Failed to connect to bus")):
            ex = Executor(self.config, client=self.client)
        self.assertFalse(ex.use_systemd)
        self.assertIn("probe failed", ex.systemd_reason)

    def test_systemd_probe_success_enables_scope(self):
        self.config.raw.pop("use_systemd", None)
        with mock.patch("calltable.executor.proc.probe_systemd",
                        return_value=(True, "ok")):
            ex = Executor(self.config, client=self.client)
        self.assertTrue(ex.use_systemd)
        self.assertEqual(ex.systemd_reason, "probe ok")

    def test_systemd_explicitly_disabled_by_config(self):
        self.config.raw["use_systemd"] = False
        ex = Executor(self.config, client=self.client)
        self.assertFalse(ex.use_systemd)
        self.assertEqual(ex.systemd_reason, "disabled by config")

    # ------------------------------------------------------------ 构建环境
    def test_env_has_build_defaults_and_job_identity(self):
        job = {"id": "job-env", "project": "p", "host": "runner-a",
               "submitter": "s", "sha": "a" * 40, "dirty": False}
        tmp = self.root / "tmp-env"
        work = self.root / "work-env"
        env = self.exec._build_env(job, {}, tmp, work)
        self.assertEqual(env["MSBUILDDISABLENODEREUSE"], "1")
        self.assertEqual(env["DOTNET_CLI_USE_MSBUILD_SERVER"], "0")
        self.assertEqual(env["UseSharedCompilation"], "false")
        self.assertEqual(env["DOTNET_CLI_TELEMETRY_OPTOUT"], "1")
        self.assertEqual(env["DOTNET_NOLOGO"], "1")
        self.assertEqual(env["TMPDIR"], str(tmp))
        self.assertEqual(env["TMP"], str(tmp))
        self.assertEqual(env["TEMP"], str(tmp))
        self.assertEqual(env["CALLTABLE_JOB_ID"], "job-env")
        self.assertEqual(env["CALLTABLE_HOST"], "runner-a")

    def test_env_drops_hub_credentials(self):
        # Cloud Run 上 token 由 Secret Manager 注入容器环境：任务命令不能看到，
        # 但执行器自己还要用（配置文件里没有 token 时回退到环境变量）。
        job = {"id": "job-secret", "project": "p", "host": "runner-a"}
        secrets = {"CALLTABLE_TOKEN": "hub-secret", "TS_AUTHKEY": "tskey-secret",
                   "CALLTABLE_KEEP_ME": "kept"}
        with mock.patch.dict(os.environ, secrets):
            env = self.exec._build_env(job, {}, self.root / "tmp",
                                       self.root / "work")
            self.assertNotIn("CALLTABLE_TOKEN", env)
            self.assertNotIn("TS_AUTHKEY", env)
            self.assertNotIn("hub-secret", env.values())
            self.assertNotIn("tskey-secret", env.values())
            self.assertEqual(env["CALLTABLE_KEEP_ME"], "kept")
            # 只动传给任务的副本，执行器进程自己的环境不变。
            self.assertEqual(os.environ["CALLTABLE_TOKEN"], "hub-secret")
            self.assertEqual(self.config.token_value, "hub-secret")

    def test_profile_env_can_still_set_credential_names(self):
        job = {"id": "job-explicit", "project": "p", "host": "runner-a"}
        profile = {"env": {"CALLTABLE_TOKEN": "from-profile",
                           "TS_AUTHKEY": "profile-key"}}
        with mock.patch.dict(os.environ, {"CALLTABLE_TOKEN": "hub-secret",
                                          "TS_AUTHKEY": "tskey-secret"}):
            env = self.exec._build_env(job, profile, self.root / "tmp",
                                       self.root / "work")
        self.assertEqual(env["CALLTABLE_TOKEN"], "from-profile")
        self.assertEqual(env["TS_AUTHKEY"], "profile-key")

    def test_launcher_raises_task_oom_score(self):
        self.exec.config.raw["task_oom_score_adj"] = 650
        run_dir = self.root / "run-oom"
        run_dir.mkdir()
        script = self.exec._write_launcher(
            run_dir, {"cmd": ["true"]}, {}, self.root)
        content = script.read_text(encoding="utf-8")
        self.assertIn(executor_module.OOM_SCORE_ADJ_PATH, content)
        self.assertIn("650", content)

    def test_launcher_guards_the_oom_score_write(self):
        # 只在 procfs 入口存在且可写时才写：Windows / Git Bash 上没有
        # /proc，旧写法 `echo ... > /proc/... 2>/dev/null` 仍会把重定向失败
        # 的报错打进每个任务的日志。
        self.exec.config.raw["task_oom_score_adj"] = 650
        run_dir = self.root / "run-oom-guard"
        run_dir.mkdir()
        script = self.exec._write_launcher(
            run_dir, {"cmd": ["true"]}, {}, self.root)
        content = script.read_text(encoding="utf-8")
        self.assertIn(f"[ -w {executor_module.OOM_SCORE_ADJ_PATH} ]", content)

    def _run_launcher_with_oom_path(self, name: str, target: str) -> tuple:
        self.exec.config.raw["task_oom_score_adj"] = 640
        run_dir = self.root / name
        run_dir.mkdir()
        with mock.patch.object(executor_module, "OOM_SCORE_ADJ_PATH", target):
            script = self.exec._write_launcher(
                run_dir, {"cmd": ["true"]}, {}, self.root)
        import subprocess
        proc = subprocess.run([self.config.shell, str(script)],
                              cwd=str(self.root), capture_output=True,
                              text=True, timeout=60)
        return proc

    def test_launcher_writes_oom_score_when_the_entry_is_writable(self):
        # 用临时文件冒充 /proc/self/oom_score_adj：Linux 上的调整行为不变。
        fake = self.root / "oom_score_adj"
        fake.write_text("0\n", encoding="utf-8")
        proc = self._run_launcher_with_oom_path("run-oom-writable", str(fake))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(fake.read_text(encoding="utf-8").strip(), "640")
        self.assertEqual(proc.stderr, "")

    def test_launcher_is_quiet_when_the_oom_entry_is_missing(self):
        # 非 Linux（或任何没有 procfs 的环境）：不写、也不报错。
        missing = self.root / "no-such-dir" / "oom_score_adj"
        proc = self._run_launcher_with_oom_path("run-oom-missing", str(missing))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertFalse(missing.exists())

    def test_real_oom_score_is_applied_on_linux(self):
        import os as os_module
        import sys as sys_module
        if not sys_module.platform.startswith("linux"):
            self.skipTest("procfs oom_score_adj is Linux-only")
        if not os_module.access("/proc/self/oom_score_adj", os_module.W_OK):
            self.skipTest("/proc/self/oom_score_adj is not writable here")
        self.exec.config.raw["task_oom_score_adj"] = 620
        run_dir = self.root / "run-oom-real"
        run_dir.mkdir()
        script = self.exec._write_launcher(
            run_dir, {"cmd": ["cat", "/proc/self/oom_score_adj"]}, {},
            self.root)
        import subprocess
        proc = subprocess.run([self.config.shell, str(script)],
                              cwd=str(self.root), capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "620")

    # ------------------------------------------------------------ 基线 ref
    def test_env_exposes_baseline_contract(self):
        job = {"id": "j1", "project": "p", "host": "h", "submitter": "s",
               "sha": "a" * 40, "base_sha": "b" * 40, "base_ref": "origin/main",
               "base_ref_sha": "c" * 40, "dirty": True}
        env = self.exec._build_env(job, {}, self.root / "tmp", self.root / "work")
        self.assertEqual(env["CALLTABLE_SHA"], "a" * 40)
        self.assertEqual(env["CALLTABLE_BASE_SHA"], "b" * 40)
        self.assertEqual(env["CALLTABLE_BASE_REF_SHA"], "c" * 40)
        self.assertEqual(env["CALLTABLE_DIRTY"], "1")

    def test_env_marks_clean_tree(self):
        job = {"id": "j2", "project": "p", "host": "h", "submitter": "s",
               "sha": "a" * 40, "base_sha": "a" * 40,
               "base_ref_sha": "a" * 40, "dirty": False}
        env = self.exec._build_env(job, {}, self.root / "tmp", self.root / "work")
        self.assertEqual(env["CALLTABLE_DIRTY"], "0")

    # ------------------------------------------------------------ I5
    def test_janitor_keeps_running_dirs_and_prunes_worktrees(self):
        runs = self.config.runs_root
        running = runs / "job-running"
        running.mkdir(parents=True)
        (running / ".running").write_text(self.exec.worker_id)
        expired = runs / "job-expired"
        expired.mkdir(parents=True)
        (expired / ".retention").write_text("0")
        fresh = runs / "job-fresh"
        fresh.mkdir(parents=True)
        (fresh / ".retention").write_text(str(__import__("time").time() + 3600))

        self.exec.janitor()

        self.assertTrue(running.exists(), "running job dir must be kept")
        self.assertFalse(expired.exists(), "expired job dir must be removed")
        self.assertTrue(fresh.exists(), "unexpired job dir must be kept")

    def test_janitor_does_not_take_mirror_lock_files_for_mirrors(self):
        mirror = self.exec.mirror_root / "demo.git"
        gitops.ensure_mirror(mirror)
        lock_file = Path(gitops.mirror_lock(mirror).path)
        self.assertEqual(sorted(path.name for path in mirror.parent.iterdir()),
                         ["demo.git", "demo.git.lock"])
        pruned = []
        real = gitops.git

        def git(args, *a, **kwargs):
            if list(args[2:4]) == ["worktree", "prune"]:
                pruned.append(Path(args[1]))
            return real(args, *a, **kwargs)

        with mock.patch.object(gitops, "git", git):
            self.exec.janitor()
        self.assertEqual(pruned, [mirror])
        self.assertTrue(lock_file.is_file())

    # ------------------------------------------------------------ A1 / A7
    def test_once_returns_after_one_empty_claim(self):
        once = Executor(self.config, once=True, client=self.client)
        with contextlib.redirect_stdout(io.StringIO()):
            once.run()
        paths = [path for path, _ in self.client.posts]
        self.assertIn("/api/hosts/heartbeat", paths)
        self.assertEqual(len(self.client.claims), 1)
        self.assertEqual(self.client.claims[0]["host"], "h1")
        self.assertTrue(self.client.claims[0]["worker"])

    # ------------------------------------------------------------ 磁盘水位
    def test_heartbeat_reports_disk_memory_and_load(self):
        self.client.claim_job = None
        self.exec.disk_status = lambda force=False: executor_module.disk.DiskStatus(
            free=120 * executor_module.disk.GB,
            runs=40 * executor_module.disk.GB,
            min_free_gb=100, runs_max_gb=300, low=False)
        self.assertTrue(self.exec.heartbeat())
        body = [b for path, b in self.client.posts
                if path == "/api/hosts/heartbeat"][-1]
        system = body["system"]
        self.assertEqual(system["disk_free_gb"], 120.0)
        self.assertEqual(system["min_free_gb"], 100)
        self.assertFalse(system["disk_low"])
        self.assertIn("mem_total_gb", system)
        self.assertIn("load1", system)
        self.assertEqual(system["max_jobs"], self.config.max_jobs)

    def test_once_executor_does_not_report_max_jobs(self):
        # Cloud Run 这类一次一任务的执行器同一主机名下有多个实例，各自的
        # max_jobs 不是这台主机的上限。
        once = Executor(self.config, once=True, client=self.client)
        self.assertTrue(once.heartbeat())
        body = [b for path, b in self.client.posts
                if path == "/api/hosts/heartbeat"][-1]
        self.assertNotIn("max_jobs", body["system"])

    def test_claim_loop_stops_while_disk_is_low(self):
        self.exec.disk_status = lambda force=False: executor_module.disk.DiskStatus(
            free=1024, runs=0, min_free_gb=100, runs_max_gb=0, low=True,
            reason="free 0.0GB < 100GB")
        with mock.patch.object(executor_module, "print") as printer:
            self.exec._claim_loop()
        self.assertEqual(self.client.claims, [])
        self.assertTrue(printer.called)

    def test_disk_watermark_config_is_used_by_cleanup(self):
        self.config.raw["min_free_gb"] = 100
        self.config.raw["runs_max_gb"] = 300
        seen = {}

        def fake_enforce(runs_root, *, min_free_gb, runs_max_gb, protected,
                         cache=None, scan_budget=None, **_more):
            seen.update(min_free_gb=min_free_gb, runs_max_gb=runs_max_gb)
            return executor_module.disk.DiskStatus(min_free_gb=min_free_gb,
                                                  runs_max_gb=runs_max_gb)

        with mock.patch.object(executor_module.disk, "enforce",
                               side_effect=fake_enforce):
            self.exec.cleanup_disk()
        self.assertEqual(seen, {"min_free_gb": 100, "runs_max_gb": 300})

    def test_cleanup_disk_is_single_flight(self):
        # janitor 线程和按需清理线程曾经同时在删同一批目录。
        calls = []

        def fake_enforce(runs_root, **kwargs):
            calls.append(1)
            return executor_module.disk.DiskStatus()

        with mock.patch.object(executor_module.disk, "enforce",
                               side_effect=fake_enforce):
            self.assertTrue(self.exec._disk_cleanup_running.acquire(blocking=False))
            try:
                self.exec.cleanup_disk()  # 另一份清理还在跑：直接返回
            finally:
                self.exec._disk_cleanup_running.release()
            self.assertEqual(calls, [])
            self.exec.cleanup_disk()
        self.assertEqual(calls, [1])

    def test_cleanup_disk_reports_undeletable_dirs_once(self):
        def fake_enforce(runs_root, **kwargs):
            return executor_module.disk.DiskStatus(
                low=True, reason="runs 334.7GB > 300GB",
                undeletable=["job-stuck"])

        with mock.patch.object(executor_module.disk, "enforce",
                               side_effect=fake_enforce), \
                mock.patch.object(executor_module, "print") as printer:
            self.exec.cleanup_disk()
            self.exec.cleanup_disk()
        messages = [" ".join(str(arg) for arg in call.args)
                    for call in printer.call_args_list]
        stuck = [text for text in messages if "job-stuck" in text]
        self.assertEqual(len(stuck), 1)
        self.assertIn("cannot fully remove", stuck[0])

    def test_heartbeat_measurement_never_deletes_run_dirs(self):
        run_dir = self.root / "runs" / "old-run"
        (run_dir / "work").mkdir(parents=True)
        (run_dir / "work" / "f.bin").write_bytes(b"x" * 1024)
        self.config.raw["min_free_gb"] = 10 ** 6  # 永远不够
        with mock.patch.object(executor_module.disk, "enforce") as enforce:
            status = self.exec.disk_status(force=True)
        enforce.assert_not_called()
        self.assertTrue(status.low)
        self.assertTrue(run_dir.exists())

    def test_claim_loop_schedules_background_cleanup_when_low(self):
        self.exec.disk_status = lambda force=False: executor_module.disk.DiskStatus(
            free=1, runs=0, min_free_gb=100, runs_max_gb=0, low=True,
            reason="free 0.0GB < 100GB")
        started = []
        with mock.patch.object(self.exec, "request_disk_cleanup",
                               side_effect=lambda: started.append(1) or True),                 mock.patch.object(executor_module, "print"):
            self.exec._claim_loop()
        self.assertEqual(started, [1])
        self.assertEqual(self.client.claims, [])

    def test_claim_loop_schedules_background_cleanup_at_capacity(self):
        self.config.raw["max_jobs"] = 1
        active = mock.Mock()
        active.is_alive.return_value = True
        self.exec._active["job-running"] = active
        self.exec._active_jobs.add("job-running")
        self.exec.disk_status = lambda force=False: executor_module.disk.DiskStatus(
            free=1, runs=0, min_free_gb=100, runs_max_gb=0, low=True,
            reason="free 0.0GB < 100GB")
        started = []
        with mock.patch.object(self.exec, "request_disk_cleanup",
                               side_effect=lambda: started.append(1) or True), \
                mock.patch.object(executor_module, "print"):
            self.exec._claim_loop()
        self.assertEqual(started, [1])
        self.assertEqual(self.client.claims, [])

    def test_cleanup_marker_records_completion_time(self):
        run_dir = self.root / "runs" / "job-done"
        run_dir.mkdir(parents=True)
        self.exec._schedule_cleanup(run_dir, "failed")
        finished = float((run_dir / executor_module.disk.FINISHED_MARKER)
                         .read_text())
        retention = float((run_dir / ".retention").read_text())
        self.assertAlmostEqual(retention - finished,
                               self.config.retention_failure, delta=5)

    # ------------------------------------------------------------ 软内存上限
    def test_supervise_kills_tree_when_soft_memory_limit_is_exceeded(self):
        class Tree:
            code = None
            soft_limit_exceeded = False
            killed = False

            def poll(self):
                return self.code

            def terminate(self, grace):
                self.killed = True
                self.code = -9

        tree = Tree()

        def flips_exceeded(seconds):
            tree.soft_limit_exceeded = True
            return 0

        with mock.patch("calltable.executor.time.sleep",
                        side_effect=flips_exceeded):
            status, error = self.exec._supervise({"timeout": 60}, tree, "job-mem")
        self.assertEqual(status, "error")
        self.assertEqual(error, "memory limit exceeded (soft, direct mode)")
        self.assertTrue(tree.killed)

    def test_log_pump_reports_upload_failure_to_stderr(self):
        pump = LogPump(self.client, "job-log", None)
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            with mock.patch("calltable.executor.time.sleep", return_value=None):
                pump._post(b"hello")
        self.assertIn("log upload", stderr.getvalue())


GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def run_git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, check=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


class GitRelayFetchTests(unittest.TestCase):
    """Cloud Run + cloudrun.git：执行器先从远端仓库（这里是本地裸仓库）取
    hub 推过去的临时 ref，到手就不下载 hub bundle；失败照旧走 bundle。"""

    TOKEN = "ghp-test-token-should-never-leak"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.client = FakeClient()
        self.exec = Executor(self.config, client=self.client)
        self.src = self.root / "src"
        self.src.mkdir()
        run_git(self.src, "init", "-q", "-b", "main")
        (self.src / "a.txt").write_text("one\n", encoding="utf-8")
        run_git(self.src, "add", "-A")
        run_git(self.src, "commit", "-qm", "one")
        self.base = run_git(self.src, "rev-parse", "HEAD")
        (self.src / "a.txt").write_text("two\n", encoding="utf-8")
        run_git(self.src, "commit", "-qam", "two")
        self.sha = run_git(self.src, "rev-parse", "HEAD")
        self.remote = self.root / "remote.git"
        run_git(self.root, "init", "-q", "--bare", str(self.remote))
        self.refs = "refs/calltable/jobs/job-relay"
        # 真 bundle：回退到 hub 时 FakeClient 交出它。
        self.bundle = self.root / "full.bundle"
        run_git(self.src, "bundle", "create", str(self.bundle), "main")
        self.client.download = self._download

    def tearDown(self):
        self.exec.stop()
        self.tmp.cleanup()

    def _download(self, path, dest, params=None):
        self.client.downloads.append(path)
        shutil.copyfile(self.bundle, dest)
        return Path(dest)

    def push_refs(self, head=None, base=None):
        refspecs = [f"{head or self.sha}:{self.refs}/head"]
        if base:
            refspecs.append(f"{base}:{self.refs}/base")
        run_git(self.src, "push", "-q", str(self.remote), *refspecs)

    def run_job(self, env, **job_fields):
        job = {"id": "job-relay", "project": "demo", "host": "h1",
               "sha": self.sha,
               "timeout": 120, "profile_data": {}, "cmd": ["true"],
               "bundle_url": "/api/jobs/job-relay/bundle"}
        job.update(job_fields)
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.exec._run_job(job)
        finish = [body for path, body in self.client.posts
                  if path.endswith("/finish")][-1]
        return finish, out.getvalue()

    def relay_env(self, url=None, token=None):
        env = {"CALLTABLE_GIT_URL": str(url or self.remote),
               "CALLTABLE_GIT_REFS": self.refs}
        if token:
            env["CALLTABLE_GIT_TOKEN"] = token
        return env

    def test_commit_from_the_remote_skips_the_hub_bundle(self):
        self.push_refs(base=self.base)
        finish, out = self.run_job(self.relay_env(), base_ref="origin/main",
                                   base_ref_sha=self.base)
        self.assertEqual(finish["status"], "succeeded", finish)
        self.assertEqual(self.client.downloads, [])
        self.assertIn("git relay: fetched", out)
        mirror = self.exec._mirror_for("demo")
        self.assertEqual(run_git(mirror, "rev-parse", "refs/calltable/relay/head"),
                         self.sha)

    def test_missing_base_alone_is_fetched_from_the_hub(self):
        self.push_refs()  # 只有 head：基线仍向 hub 要
        finish, _ = self.run_job(self.relay_env(), base_ref="origin/main",
                                 base_ref_sha="f" * 40)
        # 基线 sha 不存在于任何地方：hub 回退被调用（bundle 里也没有），任务出错，
        # 但关键是只为基线下载过一次，没有下载 head 的 bundle。
        self.assertEqual(len(self.client.downloads), 1, self.client.downloads)
        self.assertIn("sha=" + "f" * 40, self.client.downloads[0])
        self.assertEqual(finish["status"], "error")

    def test_fetch_failure_falls_back_to_hub_bundles(self):
        finish, out = self.run_job(self.relay_env(url=self.root / "missing.git"))
        self.assertEqual(finish["status"], "succeeded", finish)
        self.assertEqual(self.client.downloads, ["/api/jobs/job-relay/bundle"])
        self.assertIn("git relay fetch failed, falling back to hub bundles", out)

    def test_commit_missing_from_the_refs_falls_back(self):
        self.push_refs(head=self.base)  # 远端 ref 指向别的提交
        finish, out = self.run_job(self.relay_env())
        self.assertEqual(finish["status"], "succeeded", finish)
        self.assertEqual(self.client.downloads, ["/api/jobs/job-relay/bundle"])
        self.assertIn("not in " + self.refs, out)

    def test_without_relay_env_nothing_changes(self):
        self.push_refs()
        env = {"CALLTABLE_GIT_URL": "", "CALLTABLE_GIT_REFS": ""}
        with mock.patch.object(Executor, "_fetch_git_relay") as fetch:
            finish, out = self.run_job(env)
        fetch.assert_not_called()
        self.assertEqual(finish["status"], "succeeded", finish)
        self.assertEqual(self.client.downloads, ["/api/jobs/job-relay/bundle"])
        self.assertNotIn("git relay", out)

    def test_token_goes_through_env_config_only(self):
        self.push_refs()
        calls = []
        real_run = subprocess.run

        def spy(argv, *args, **kwargs):
            calls.append((list(argv), dict(kwargs.get("env") or {})))
            return real_run(argv, *args, **kwargs)

        with mock.patch.object(executor_module.gitops.subprocess, "run",
                               side_effect=spy):
            finish, out = self.run_job(self.relay_env(token=self.TOKEN))
        self.assertEqual(finish["status"], "succeeded", finish)
        self.assertEqual(self.client.downloads, [])
        fetches = [(argv, env) for argv, env in calls if "fetch" in argv]
        self.assertEqual(len(fetches), 1)
        argv, env = fetches[0]
        self.assertNotIn(self.TOKEN, " ".join(argv))
        basic = base64.b64encode(
            f"x-access-token:{self.TOKEN}".encode()).decode()
        self.assertNotIn(basic, " ".join(argv))
        index = int(env["GIT_CONFIG_COUNT"]) - 1
        self.assertEqual(env[f"GIT_CONFIG_KEY_{index}"], "http.extraheader")
        self.assertEqual(env[f"GIT_CONFIG_VALUE_{index}"],
                         f"Authorization: Basic {basic}")
        mirror = self.exec._mirror_for("demo")
        config = (mirror / "config").read_text(encoding="utf-8")
        self.assertNotIn(self.TOKEN, config)
        self.assertNotIn(basic, config)
        self.assertNotIn("extraheader", config)
        self.assertNotIn(self.TOKEN, out)

    def test_token_is_scrubbed_from_failure_logs(self):
        # 让 git 的报错带上 token：URL 里故意含 token 文本，日志里必须被打码。
        url = self.root / f"missing-{self.TOKEN}.git"
        finish, out = self.run_job(self.relay_env(url=url, token=self.TOKEN))
        self.assertEqual(finish["status"], "succeeded", finish)
        self.assertIn("git relay fetch failed", out)
        self.assertNotIn(self.TOKEN, out)
        self.assertNotIn(self.TOKEN, json.dumps(finish))

    def fetch_times_out(self):
        """远端卡住：fetch 用完给它的超时后抛 TimeoutExpired。"""
        seen = []
        real = executor_module.gitops.git

        def git(args, *a, **kwargs):
            if "fetch" in args and kwargs.get("timeout") is not None \
                    and "refs/calltable/relay" in args[-1]:
                seen.append(kwargs["timeout"])
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return real(args, *a, **kwargs)

        return seen, mock.patch.object(executor_module.gitops, "git", side_effect=git)

    def test_fetch_timeout_uses_at_most_half_the_budget(self):
        seen, patch = self.fetch_times_out()
        with patch:
            finish, out = self.run_job(self.relay_env(), timeout=120)
        self.assertEqual(len(seen), 1)
        self.assertLessEqual(seen[0], 60.0)
        self.assertGreater(seen[0], 50.0)
        # 超时后预算还剩一半：回退到 hub bundle，任务成功而不是超时。
        self.assertEqual(finish["status"], "succeeded", finish)
        self.assertEqual(self.client.downloads, ["/api/jobs/job-relay/bundle"])
        self.assertIn("git relay fetch failed", out)
        self.assertIn("TimeoutExpired", out)

    def test_fetch_timeout_is_capped(self):
        seen, patch = self.fetch_times_out()
        with patch:
            finish, _ = self.run_job(self.relay_env(), timeout=6 * 3600)
        self.assertEqual(seen, [executor_module.GIT_RELAY_FETCH_TIMEOUT])
        self.assertLessEqual(executor_module.GIT_RELAY_FETCH_TIMEOUT, 300)
        self.assertEqual(finish["status"], "succeeded", finish)

    @unittest.skipIf(os.name == "nt", "uses the POSIX sleep command")
    def test_hung_fetch_really_falls_back_to_bundles(self):
        # 不联网地模拟卡住的远端：fetch 换成一个 sleep 30 的真实子进程，到
        # fetch 的超时就被 subprocess 杀掉，之后走 hub bundle。
        # 不靠真实耗时：fetch 超时压到 2 秒，任务预算给足（fetch 超时取上限与
        # 剩余一半里小的那个），主机再忙也不会把后面的取包 / clone 拖到超时。
        fetch_timeout = 2.0
        seen = []
        cut_off = []
        real_run = subprocess.run

        def slow(argv, *a, **kwargs):
            if "fetch" in argv and any("refs/calltable/relay" in x for x in argv):
                seen.append(kwargs.get("timeout"))
                try:
                    return real_run(["sleep", "30"], *a, **{**kwargs, "input": None})
                except subprocess.TimeoutExpired as exc:
                    cut_off.append(exc.timeout)  # sleep 没睡满，是超时把它杀了
                    raise
            return real_run(argv, *a, **kwargs)

        with mock.patch.object(executor_module, "GIT_RELAY_FETCH_TIMEOUT",
                               fetch_timeout), \
                mock.patch.object(executor_module.gitops.subprocess, "run",
                                  side_effect=slow):
            finish, out = self.run_job(self.relay_env(), timeout=600)
        self.assertEqual(seen, [fetch_timeout])
        self.assertEqual(cut_off, [fetch_timeout])
        self.assertEqual(finish["status"], "succeeded", finish)
        self.assertEqual(self.client.downloads, ["/api/jobs/job-relay/bundle"])
        self.assertIn("git relay fetch failed", out)

    def test_git_token_is_not_in_the_job_env(self):
        job = {"id": "job-secret", "project": "p", "host": "runner-a"}
        with mock.patch.dict(os.environ, {"CALLTABLE_GIT_TOKEN": self.TOKEN}):
            env = self.exec._build_env(job, {}, self.root / "tmp",
                                       self.root / "work")
        self.assertNotIn("CALLTABLE_GIT_TOKEN", env)
        self.assertNotIn(self.TOKEN, env.values())


class ArtifactRegexTests(unittest.TestCase):
    """产物 glob -> 正则：连续的 ``*`` 合成一个通配，匹配集合不变，且在上限
    之内（最多 4 段通配）的最坏 glob 也很快匹配完。"""

    def matches(self, pattern, path):
        return bool(executor_module._artifact_regex(pattern).fullmatch(path))

    def test_patterns_in_use_keep_matching(self):
        cases = [
            ("ct-smoke-artifacts/**", "ct-smoke-artifacts/a/b.txt", True),
            ("ct-smoke-artifacts/**", "other/a.txt", False),
            ("artifacts/*", "artifacts/big.bin", True),
            ("artifacts/*", "artifacts/sub/big.bin", False),
            ("**/TestResults/*.trx", "TestResults/a.trx", True),
            ("**/TestResults/*.trx", "x/y/TestResults/a.trx", True),
            ("tests/**/TestResults/**/*.trx", "tests/P/TestResults/a.trx", True),
            ("reports/**/*.xml", "reports/a.xml", True),
            ("out/*.json", "out/a.json", True),
            ("out/?.json", "out/ab.json", False),
        ]
        for pattern, path, expected in cases:
            with self.subTest(pattern=pattern, path=path):
                self.assertEqual(self.matches(pattern, path), expected)

    def test_longer_star_runs_match_like_before(self):
        # 原来逐对翻译：*** = ** + *，**** = ** + **（最后一对后跟 / 时是 **/）。
        cases = [
            ("a/***", "a/b/c", True),
            ("***.txt", "x/y.txt", True),
            ("***/a", "a", False),        # 奇数个：/ 按字面匹配
            ("***/a", "x/a", True),
            ("****/a", "a", True),        # 偶数个：最后一对是 **/，/ 可以不出现
            ("****/a", "xa", True),
            ("**/a", "xa", False),
        ]
        for pattern, path, expected in cases:
            with self.subTest(pattern=pattern, path=path):
                self.assertEqual(self.matches(pattern, path), expected)
        regex = executor_module._artifact_regex("a/******b")
        self.assertEqual(regex.pattern.count("*"), 1)

    def test_worst_allowed_pattern_is_fast(self):
        from calltable.util import artifact_pattern_problem
        name = "a" * 120
        for pattern in ("**a**a**a**a!", "*a*a*a*a!", "**?**?**?**?!",
                        "*****a*****a*****a*****a!"):
            with self.subTest(pattern=pattern):
                self.assertIsNone(artifact_pattern_problem(pattern))
                regex = executor_module._artifact_regex(pattern)
                started = time.monotonic()
                self.assertIsNone(regex.fullmatch(name))
                self.assertLess(time.monotonic() - started, 1.0)




class DiskAndJanitorTests(unittest.TestCase):
    """磁盘清理与 janitor 的收尾（issue #19「磁盘」）：删不动的目录跨轮退避、
    runs 里的符号链接不当 run 目录、janitor 各步互不拖累、每轮有界。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root, runs_max_gb=1 / 1024)   # 1 MiB
        self.client = FakeClient()
        self.exec = Executor(self.config, client=self.client)
        self.runs = self.exec.runs_root

    def tearDown(self):
        self.exec.stop()
        self.tmp.cleanup()

    def run_dir(self, name: str, finished: float, size: int = 1024 * 1024) -> Path:
        path = self.runs / name
        (path / "work").mkdir(parents=True)
        (path / "work" / "blob.bin").write_bytes(b"x" * size)
        (path / executor_module.disk.FINISHED_MARKER).write_text(str(finished))
        return path

    @contextlib.contextmanager
    def undeletable(self, *names: str):
        """rmtree 对这些目录什么都删不掉；记下每次尝试。"""
        attempts: list[str] = []
        original = executor_module.disk.shutil.rmtree

        def fake(path, ignore_errors=False):
            attempts.append(Path(path).name)
            if Path(path).name not in names:
                original(path, ignore_errors=ignore_errors)

        with mock.patch.object(executor_module.disk.shutil, "rmtree", fake), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            yield attempts

    # -------------------------------------------------- 跨轮退避
    def test_undeletable_run_is_not_retried_on_every_round(self):
        # 磁盘告急时清理几秒一轮；删不动的目录每轮都重新走一遍整棵树没有意义。
        self.run_dir("stuck", finished=1000, size=2 * 1024 * 1024)
        with self.undeletable("stuck") as attempts:
            for _ in range(6):
                status = self.exec.cleanup_disk()
        self.assertEqual(attempts.count("stuck"), 1)
        self.assertEqual(status.undeletable, ["stuck"])
        self.assertTrue(status.low)

    def test_backoff_expires_and_then_doubles(self):
        self.run_dir("stuck", finished=1000, size=2 * 1024 * 1024)
        clock = {"now": 1000.0}
        with self.undeletable("stuck") as attempts, \
                mock.patch.object(executor_module.time, "monotonic",
                                  lambda: clock["now"]):
            self.exec.cleanup_disk()
            first = executor_module.DISK_STUCK_BACKOFF
            clock["now"] += first - 1
            self.exec.cleanup_disk()
            self.assertEqual(attempts.count("stuck"), 1)
            clock["now"] += 2                       # 过了第一次退避
            self.exec.cleanup_disk()
            self.assertEqual(attempts.count("stuck"), 2)
            clock["now"] += first + 1               # 第二次退避翻倍：还不到
            self.exec.cleanup_disk()
            self.assertEqual(attempts.count("stuck"), 2)
            clock["now"] += first
            self.exec.cleanup_disk()
            self.assertEqual(attempts.count("stuck"), 3)

    def test_other_runs_are_still_cleaned_while_one_is_backing_off(self):
        self.run_dir("stuck", finished=1000, size=2 * 1024 * 1024)
        with self.undeletable("stuck") as attempts:
            self.exec.cleanup_disk()
            later = self.run_dir("later", finished=2000)
            self.exec.cleanup_disk()
        self.assertFalse(later.exists())
        self.assertEqual(attempts.count("stuck"), 1)

    def test_retention_pass_shares_the_backoff(self):
        # 过了保留期却删不掉的目录：保留期清理同样不该每轮都把它走一遍。
        stuck = self.run_dir("job-stuck", finished=1000, size=2 * 1024 * 1024)
        (stuck / ".retention").write_text("0", encoding="utf-8")
        gone = self.runs / "job-gone"
        gone.mkdir()
        (gone / ".retention").write_text("0", encoding="utf-8")
        attempts: list[str] = []
        original = shutil.rmtree

        def fake(path, ignore_errors=False):
            attempts.append(Path(path).name)
            if Path(path).name != "job-stuck":
                original(path, ignore_errors=ignore_errors)

        with mock.patch.object(executor_module.shutil, "rmtree", fake):
            for _ in range(4):
                self.exec.janitor()
        self.assertEqual(attempts.count("job-stuck"), 1)
        self.assertFalse(gone.exists())
        self.assertIn("job-stuck", self.exec._disk_stuck)
        # 水位清理这边也不再去碰它（同一份记账）：runs 超了水位，它是唯一的
        # 候选，仍然一次都不试。
        with self.undeletable("job-stuck") as watermark_attempts:
            status = self.exec.cleanup_disk()
        self.assertTrue(status.low)
        self.assertEqual(status.undeletable, ["job-stuck"])
        self.assertEqual(watermark_attempts, [])

    def test_backoff_is_forgotten_once_the_directory_is_gone(self):
        stuck = self.run_dir("stuck", finished=1000, size=2 * 1024 * 1024)
        with self.undeletable("stuck"):
            self.exec.cleanup_disk()
        self.assertIn("stuck", self.exec._disk_stuck)
        shutil.rmtree(stuck)
        with contextlib.redirect_stdout(io.StringIO()):
            self.exec.cleanup_disk()
        self.assertEqual(self.exec._disk_stuck, {})

    # -------------------------------------------------- 符号链接
    def test_janitor_and_orphan_reclaim_ignore_symlinks_in_runs_root(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / ".running").write_text("some-other-worker", encoding="utf-8")
        (outside / ".pid").write_text("1", encoding="utf-8")
        (outside / ".retention").write_text("0", encoding="utf-8")
        (outside / "keep.txt").write_text("precious", encoding="utf-8")
        link = self.runs / "job-link"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"cannot create a directory symlink here: {exc}")
        with mock.patch.object(self.exec, "_pid_matches", return_value=True), \
                mock.patch.object(self.exec, "_kill_tree") as kill, \
                contextlib.redirect_stderr(io.StringIO()):
            self.exec._reclaim_orphans()
            self.exec.janitor()
        kill.assert_not_called()
        self.assertEqual([path for path, _ in self.client.posts], [],
                         "a symlink is not an orphaned job")
        self.assertTrue((outside / ".running").exists())
        self.assertTrue((outside / "keep.txt").exists())
        self.assertTrue(link.is_symlink())

    # -------------------------------------------------- janitor 各步互不拖累
    def test_one_failing_step_does_not_skip_the_others(self):
        calls: list[str] = []
        with mock.patch.object(self.exec, "cleanup_disk",
                               side_effect=RuntimeError("disk probe exploded")), \
                mock.patch.object(self.exec, "janitor",
                                  side_effect=lambda: calls.append("retention")), \
                mock.patch.object(self.exec, "_has_unsent_results",
                                  return_value=True), \
                mock.patch.object(self.exec, "replay_pending",
                                  side_effect=lambda *a, **k: calls.append("replay")), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.exec._janitor_round()
        self.assertEqual(sorted(calls), ["replay", "retention"])
        self.assertIn("disk probe exploded", stderr.getvalue())

    def test_a_hung_git_prune_cannot_stall_the_janitor(self):
        (self.exec.mirror_root / "demo.git").mkdir(parents=True)
        (self.exec.mirror_root / "other.git").mkdir(parents=True)
        seen: list[dict] = []

        def git(args, **kwargs):
            seen.append(kwargs)
            raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))

        with mock.patch.object(executor_module.gitops, "git", side_effect=git), \
                contextlib.redirect_stderr(io.StringIO()):
            self.exec.janitor()          # 不抛、不挂
        self.assertEqual(len(seen), 2, "every mirror is still visited")
        self.assertTrue(all(kwargs.get("timeout") for kwargs in seen),
                        "git worktree prune must run with a timeout")

    # -------------------------------------------------- 有界预算
    def test_retention_pass_stops_at_its_budget_and_reports_leftovers(self):
        for index in range(4):
            path = self.runs / f"job-{index}"
            path.mkdir()
            (path / ".retention").write_text("0", encoding="utf-8")
        with mock.patch.object(executor_module, "JANITOR_BUDGET", 0):
            unfinished = self.exec.janitor()
        left = sorted(path.name for path in self.runs.iterdir())
        self.assertTrue(unfinished, "leftovers must be reported to the loop")
        self.assertEqual(len(left), 3, "one directory per round at the very least")
        self.assertFalse(self.exec.janitor(), "nothing left: a normal round")
        self.assertEqual(list(self.runs.iterdir()), [])


class ArtifactClient(FakeClient):
    """记下每个产物的相对路径（X-Calltable-Path）和发到任务日志里的字节。"""

    def __init__(self):
        super().__init__()
        self.names: list[str] = []
        self.log_posts: list[bytes] = []
        self.log_error: Exception | None = None

    def upload_file(self, path, file_path, headers=None):
        import urllib.parse
        self.names.append(urllib.parse.unquote(
            (headers or {}).get("X-Calltable-Path", "")))
        return super().upload_file(path, file_path, headers=headers)

    def request(self, method, path, data=None, **kwargs):
        if method == "POST" and path.endswith("/logs"):
            if self.log_error is not None:
                raise self.log_error
            self.log_posts.append(bytes(data or b""))
            return {"start": 0, "bytes": len(data or b"")}, {}
        return super().request(method, path, data=data, **kwargs)


class ArtifactMatchingTests(unittest.TestCase):
    """产物 glob 的匹配规则（issue #19「产物」）：``./`` 前缀、显式写出的输出
    目录、零匹配时的说明。扫描时限和大目录剪枝照旧。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.client = ArtifactClient()
        self.exec = Executor(self.config, client=self.client)
        self.work = self.root / "job" / "work"
        self.work.mkdir(parents=True)

    def tearDown(self):
        self.exec.stop()
        self.tmp.cleanup()

    def tree(self, *files: str) -> None:
        for name in files:
            path = self.work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")

    def collect(self, *patterns: str) -> tuple[list[str], list[str]]:
        self.client.names.clear()
        notes = self.exec._collect_artifacts("job-a", self.work, list(patterns))
        return sorted(self.client.names), notes

    def log_text(self) -> str:
        return b"".join(self.client.log_posts).decode("utf-8")

    # ---------------------------------------------------------- ./ 前缀
    def test_dot_slash_prefix_matches_like_the_bare_pattern(self):
        self.tree("reports/junit.xml", "out/a/b.txt", "out/c.txt", "other.txt")
        names, notes = self.collect("./reports/junit.xml", "./out/**/*.txt")
        self.assertEqual(names, ["out/a/b.txt", "out/c.txt", "reports/junit.xml"])
        self.assertEqual(notes, [])
        # 中间多写的 `/`、`./` 也不影响。
        names, _ = self.collect("out//a/./b.txt")
        self.assertEqual(names, ["out/a/b.txt"])

    def test_patterns_that_are_not_worktree_relative_are_rejected(self):
        # 去掉 `./` 不等于把绝对路径、盘符、`..` 也当成工作区里的相对路径。
        self.tree("etc/passwd", "out/a.txt")
        for pattern in ("/etc/passwd", "\\out\\a.txt", "C:/out/a.txt",
                        "out/../etc/passwd", "out\\..\\etc\\passwd", ".", "./",
                        " ../etc/passwd", "\t/etc/passwd"):
            with self.subTest(pattern=pattern):
                names, notes = self.collect(pattern)
                self.assertEqual(names, [])
                self.assertEqual(notes, [f"artifact pattern rejected: {pattern}"])
        # 被拒的模式有自己的说明，不再补「零匹配」那一行。
        self.assertEqual(self.client.log_posts, [])

    # ---------------------------------------------------------- 显式写出的目录
    def test_explicitly_named_output_directories_are_scanned(self):
        # dist / coverage / target 默认被剪掉（它们常常很大）；模式里把目录名
        # 按字面写出来，就是明说要从那里收。
        self.tree("dist/app-1.0.whl", "coverage/lcov.info",
                  "pkg/target/site/index.html", "packages/web/dist/main.js")
        names, notes = self.collect("dist/*.whl", "coverage/lcov.info",
                                    "pkg/target/site/**", "**/dist/*.js")
        self.assertEqual(names, ["coverage/lcov.info", "dist/app-1.0.whl",
                                 "packages/web/dist/main.js",
                                 "pkg/target/site/index.html"])
        self.assertEqual(notes, [])

    def test_a_directory_pattern_collects_everything_under_it(self):
        self.tree("TestResults/a.trx", "TestResults/deep/b.trx",
                  "coverage/html/index.html", "coverage/lcov.info", "src/a.py")
        names, notes = self.collect("TestResults", "coverage/")
        self.assertEqual(names, ["TestResults/a.trx", "TestResults/deep/b.trx",
                                 "coverage/html/index.html", "coverage/lcov.info"])
        self.assertEqual(notes, [])

    def test_wildcards_do_not_unprune_large_directories(self):
        # 只有按字面写出的目录名才算「显式」：`*`、`**`、`d*st` 碰巧能匹配到
        # dist / node_modules 不算，剪枝照旧。
        self.tree("dist/report.xml", "node_modules/pkg/report.xml",
                  "node_modules/pkg/dist/app.whl", "build/report.xml",
                  ".venv/lib/report.xml")
        names, _ = self.collect("**/report.xml", "*/report.xml", "d*st/report.xml",
                                "**/*.whl")
        self.assertEqual(names, ["build/report.xml"])
        # 写了 dist 只放开 dist：node_modules 里面的 dist 仍然进不去。
        names, _ = self.collect("dist/*.xml", "**/dist/*.whl")
        self.assertEqual(names, ["dist/report.xml"])

    def test_stacked_double_stars_do_not_blow_up_on_deep_trees(self):
        # 多个 `**` 叠在一起、目录又很深：判断「是不是显式写出的目录」不能随
        # 深度成倍变慢（这一步在扫描时限检查之前）。
        deep = tuple(f"d{index}" for index in range(60)) + ("node_modules",)
        segments = ("**", "**", "**", "**", "**", "**", "x")
        started = time.monotonic()
        for _ in range(200):
            self.assertFalse(executor_module._names_directory(segments, deep))
        self.assertTrue(executor_module._names_directory(
            ("**", "**", "node_modules", "**"), deep))
        self.assertLess(time.monotonic() - started, 5.0)

    def test_pruned_directories_are_not_even_walked(self):
        self.tree("node_modules/pkg/a.js", "src/a.js")
        seen: list[str] = []
        real_walk = executor_module.os.walk

        def walk(top, *args, **kwargs):
            for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
                seen.append(Path(dirpath).name)
                yield dirpath, dirnames, filenames

        with mock.patch.object(executor_module.os, "walk", walk):
            names, _ = self.collect("**/*.js")
        self.assertEqual(names, ["src/a.js"])
        self.assertNotIn("node_modules", seen)
        self.assertNotIn("pkg", seen)

    # ---------------------------------------------------------- 零匹配
    def test_zero_matches_are_explained_in_the_job_log_only(self):
        self.tree("src/a.py", "node_modules/pkg/report.xml")
        names, notes = self.collect("reports/**/*.xml", "./out/*.txt")
        self.assertEqual(names, [])
        # 不进 notes：notes 会并进任务的 error，零匹配不是错误，状态和退出码
        # 都不该因此多出一段「错误说明」。
        self.assertEqual(notes, [])
        text = self.log_text()
        self.assertIn("[calltable] artifacts: no files matched", text)
        self.assertIn("reports/**/*.xml", text)
        self.assertIn("out/*.txt", text)
        self.assertIn("node_modules", text)      # 提示：有目录被剪掉了
        self.assertTrue(text.startswith("\n") and text.endswith("\n"))

    def test_no_diagnostic_when_something_matched_or_nothing_was_asked(self):
        self.tree("reports/a.xml")
        self.collect("reports/*.xml", "never/*.bin")
        self.collect()
        self.assertEqual(self.client.log_posts, [])

    def test_a_failing_log_post_does_not_disturb_the_job(self):
        self.client.log_error = HubError("log upload failed")
        names, notes = self.collect("reports/*.xml")
        self.assertEqual((names, notes), ([], []))

    def test_zero_matches_do_not_change_the_job_outcome(self):
        # 端到端：命令成功、产物模式一个都没匹配到 → 仍是 succeeded / 0，
        # error 为空，说明在任务日志里。
        job = {"id": "job-z", "project": "demo", "host": "h1", "sha": "a" * 40,
               "timeout": 60, "cmd": ["true"],
               "profile_data": {"artifacts": ["reports/*.xml"]}}
        mirror = self.exec.mirror_root / "demo.git"

        def fake_clone(mirror_path, work, sha):
            Path(work).mkdir(parents=True, exist_ok=True)

        with mock.patch.object(executor_module.gitops, "has_commit",
                               return_value=True), \
                mock.patch.object(executor_module.gitops, "clone_shared",
                                  side_effect=fake_clone), \
                mock.patch.object(self.exec, "_mirror_for", return_value=mirror), \
                contextlib.redirect_stderr(io.StringIO()):
            self.exec._run_job(job)
        finish = [body for path, body in self.client.posts
                  if path.endswith("/job-z/finish")]
        self.assertEqual(len(finish), 1)
        self.assertEqual((finish[0]["status"], finish[0]["exit_code"],
                          finish[0]["error"]), ("succeeded", 0, ""))
        self.assertIn("artifacts: no files matched 'reports/*.xml'",
                      self.log_text())


class RecordingClient(FakeClient):
    """在 FakeClient 上加三件事：记录每一次 finish 尝试（含失败的那几次）、
    能返回带状态码/payload 的错误、以及 Cloud Run 一次性执行器的 attach 路由。"""

    def __init__(self):
        super().__init__()
        self.attempts: list[tuple[str, dict]] = []
        self.attachments: list[tuple[str, dict]] = []
        self.attach_job = None
        self.on_finish = None
        self.finish_error = None
        self.timeouts: list[float | None] = []

    def post_json(self, path, body=None, **kw):
        if "/attach" in path:
            self.attachments.append((path, body))
            return self.attach_job
        if path.endswith("/finish"):
            self.attempts.append((path, body))
            self.timeouts.append(kw.get("timeout"))
            if self.on_finish is not None:
                self.on_finish(path, body)
            if self.finish_failures > 0:
                self.finish_failures -= 1
                raise self.finish_error or HubError("finish rejected")
        return super().post_json(path, body)


class PendingDurabilityTests(unittest.TestCase):
    """终态先原子落盘、短暂错误保留、重放有界且不重复发送（B1 的加固）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.client = RecordingClient()
        self.exec = Executor(self.config, client=self.client)

    def tearDown(self):
        self.exec.stop()
        self.tmp.cleanup()

    def pending(self, job_id="job-1"):
        return self.exec.pending_dir / f"{job_id}.json"

    # -------------------------------------------------- 先落盘，再上报
    def test_result_is_on_disk_before_the_first_report(self):
        seen = {}

        def on_finish(path, body):
            seen["exists"] = self.pending().exists()
            seen["body"] = (json.loads(self.pending().read_text(encoding="utf-8"))
                            if seen["exists"] else None)

        self.client.on_finish = on_finish
        outcome = {"status": "failed", "exit_code": 7, "error": "boom"}
        self.assertTrue(self.exec._finish("job-1", outcome))
        self.assertTrue(seen["exists"], "上报之前终态必须已经在盘上")
        self.assertEqual(seen["body"], outcome)
        self.assertFalse(self.pending().exists(), "送达之后要删掉")

    def test_pending_write_leaves_no_partial_file(self):
        self.assertTrue(self.exec._persist_pending(
            "job-1", {"status": "succeeded", "exit_code": 0}))
        self.assertEqual(sorted(p.name for p in self.exec.pending_dir.iterdir()),
                         ["job-1.json"])
        self.assertEqual(json.loads(self.pending().read_text(
            encoding="utf-8"))["exit_code"], 0)

    def test_result_that_cannot_be_persisted_is_replayed_from_memory(self):
        self.client.finish_failures = 99
        with mock.patch.object(executor_module.os, "replace",
                               side_effect=OSError("read-only file system")), \
                mock.patch.object(executor_module, "FINISH_BUDGET", 0), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertFalse(self.exec._finish(
                "job-1", {"status": "failed", "exit_code": 3}))
        self.assertIn("kept in memory only", stderr.getvalue())
        self.assertFalse(self.pending().exists())

        self.client.finish_failures = 0
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.exec.replay_pending(), 1)
        self.assertEqual(self.client.posts[-1],
                         ("/api/exec/jobs/job-1/finish",
                          {"status": "failed", "exit_code": 3}))

    def test_complete_temporary_result_is_recovered_on_startup(self):
        partial = self.exec.pending_dir / ".job-a.json.tmp"
        partial.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                           encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.exec._recover_partial_pending_once()
            self.assertEqual(self.exec.replay_pending(), 1)
        self.assertFalse(partial.exists())
        self.assertEqual(self.client.attempts[-1][0],
                         "/api/exec/jobs/job-a/finish")

    def test_unusable_temporary_result_is_moved_aside(self):
        partial = self.exec.pending_dir / ".job-a.json.tmp"
        partial.write_text("{not json", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.exec._recover_partial_pending_once()
            self.assertEqual(self.exec.replay_pending(), 0)
        self.assertTrue((self.exec.pending_dir / ".job-a.json.tmp.bad").exists())

    # -------------------------------------------------- 短暂错误保留
    def test_transient_failure_keeps_the_result_for_the_next_heartbeat(self):
        self.client.finish_failures = 99
        with mock.patch.object(executor_module, "FINISH_BUDGET", 0), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(self.exec._finish(
                "job-1", {"status": "succeeded", "exit_code": 0}))
        self.assertTrue(self.pending().exists(), "没送达的结果必须留着")

        self.client.finish_failures = 0
        self.assertTrue(self.exec.heartbeat())
        self.assertEqual([p for p, _ in self.client.posts][-2:],
                         ["/api/exec/jobs/job-1/finish", "/api/hosts/heartbeat"])
        self.assertFalse(self.pending().exists())

    def test_replay_keeps_the_result_when_the_hub_is_unreachable(self):
        job_a, job_b = self.pending("job-a"), self.pending("job-b")
        for path in (job_a, job_b):
            path.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                            encoding="utf-8")
        self.client.finish_failures = 99
        self.client.finish_error = HubError("connect failed", status=None)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.exec.replay_pending(), 0)
        # 第一份连不上就收手：这一轮剩下的不做，心跳不能被拖住。
        self.assertEqual(len(self.client.attempts), 1)
        self.assertTrue(job_a.exists() and job_b.exists())

    def test_replay_honours_its_time_budget(self):
        pending = self.pending("job-a")
        pending.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                           encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.exec.replay_pending(budget=0), 0)
        self.assertEqual(self.client.attempts, [])
        self.assertTrue(pending.exists())

    def test_answered_refusal_backs_off_instead_of_spinning(self):
        pending = self.pending("job-a")
        pending.write_text(json.dumps({"status": "failed", "exit_code": 1}),
                           encoding="utf-8")
        self.client.finish_error = HubError("bad exit_code", status=400)
        self.client.finish_failures = 99
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.exec.replay_pending(), 0)
            self.assertEqual(len(self.client.attempts), 1)
            self.assertEqual(self.exec.replay_pending(), 0)
        self.assertEqual(len(self.client.attempts), 1, "退避期间不该再打 hub")
        self.assertTrue(pending.exists())

    def test_hub_refusal_marker_drops_the_result(self):
        pending = self.pending("job-a")
        pending.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                           encoding="utf-8")
        self.client.finish_error = HubError("no such job", status=404,
                                           payload={"finish_rejected": True})
        self.client.finish_failures = 1
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.exec.replay_pending(), 0)
        self.assertFalse(pending.exists(), "明确拒收的结果不能一直留着")

    def test_unrouted_refusal_without_the_marker_is_kept(self):
        pending = self.pending("job-a")
        pending.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                           encoding="utf-8")
        self.client.finish_error = HubError("no such job", status=404)
        self.client.finish_failures = 1
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.exec.replay_pending(), 0)
        self.assertTrue(pending.exists(), "代理/路由没对上的 404 要照旧重放")

    # -------------------------------------------------- 没被采用的结果留痕
    def test_result_the_hub_did_not_adopt_is_logged(self):
        # hub 已经自己结算过（例如主机失联回收成 error）：迟到的真实结果不会
        # 被采用。执行器这边要留一行，否则只看得到「上报成功」。
        outcome = {"status": "succeeded", "exit_code": 0, "error": ""}
        self.exec._persist_pending("job-a", outcome)
        answer = {"id": "job-a", "status": "error", "exit_code": -1,
                  "error": "host h1 heartbeat lost (last seen 960s ago); reaped",
                  "finish_accepted": False, "finish_reason": "conflict"}
        with mock.patch.object(self.client, "post_json", return_value=answer), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(self.exec._deliver("job-a", outcome), "reported")
        line = stderr.getvalue()
        self.assertIn("hub kept its own result for job-a", line)
        self.assertIn("recorded error (exit -1): host h1 heartbeat lost", line)
        self.assertIn("reported succeeded (exit 0)", line)
        self.assertFalse(self.pending("job-a").exists(), "这份结果已经了结")

    def test_adopted_and_duplicate_results_are_not_logged(self):
        outcome = {"status": "failed", "exit_code": 2, "error": ""}
        for answer in ({"ok": True},                       # 旧 hub：没有这些字段
                       {"finish_accepted": True, "finish_reason": "recorded"},
                       {"finish_accepted": False, "finish_reason": "duplicate"}):
            with self.subTest(answer=answer):
                self.exec._persist_pending("job-a", outcome)
                with mock.patch.object(self.client, "post_json",
                                       return_value=answer), \
                        contextlib.redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(self.exec._deliver("job-a", outcome),
                                     "reported")
                self.assertEqual(stderr.getvalue(), "")

    def test_refused_result_is_logged_before_it_is_dropped(self):
        outcome = {"status": "succeeded", "exit_code": 0, "error": ""}
        self.exec._persist_pending("job-a", outcome)
        self.client.finish_failures = 1
        self.client.finish_error = HubError(
            "POST /api/exec/jobs/job-a/finish -> HTTP 409", status=409,
            payload={"error": "job is queued again; the result is not recorded",
                     "finish_rejected": True, "finish_reason": "not_running"})
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(self.exec._deliver("job-a", outcome), "settled")
        line = stderr.getvalue()
        self.assertIn("hub refused the result for job-a (not_running)", line)
        self.assertIn("job is queued again", line)
        self.assertIn("succeeded (exit 0)", line)

    def test_missing_exit_codes_are_written_as_a_dash(self):
        outcome = {"status": "error", "exit_code": None, "error": "boom"}
        self.exec._persist_pending("job-a", outcome)
        answer = {"status": "cancelled", "exit_code": None, "error": "",
                  "finish_accepted": False, "finish_reason": "conflict"}
        with mock.patch.object(self.client, "post_json", return_value=answer), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.exec._deliver("job-a", outcome)
        self.assertIn("recorded cancelled (exit -)", stderr.getvalue())
        self.assertIn("reported error (exit -)", stderr.getvalue())
        self.assertFalse(self.pending("job-a").exists())

    # -------------------------------------------------- 不重复发送
    def test_a_result_being_delivered_is_not_sent_twice(self):
        pending = self.pending("job-a")
        pending.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                           encoding="utf-8")
        with self.exec._lock:
            self.exec._delivering.add("job-a")
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.exec.replay_pending(), 0)
        finally:
            with self.exec._lock:
                self.exec._delivering.discard("job-a")
        self.assertEqual(self.client.attempts, [])
        self.assertTrue(pending.exists())

    def test_settled_result_is_not_reported_again(self):
        outcome = {"status": "succeeded", "exit_code": 0}
        self.exec._persist_pending("job-a", outcome)
        self.assertEqual(self.exec._deliver("job-a", outcome), "reported")
        self.assertFalse(self.pending("job-a").exists())
        self.assertEqual(self.exec._deliver("job-a", outcome), "settled")
        self.assertEqual(len(self.client.attempts), 1)

    def test_finish_waits_for_a_concurrent_replay_instead_of_resending(self):
        outcome = {"status": "succeeded", "exit_code": 0}

        def fake_deliver(job_id, payload):
            self.exec._settle(job_id)      # 心跳前的重放刚把它送走
            return None

        with mock.patch.object(self.exec, "_deliver", side_effect=fake_deliver), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(self.exec._finish("job-1", outcome))
        self.assertEqual(self.client.attempts, [], "不能重发已经被送走的结果")

    # -------------------------------------------------- 与启动回收、一次性执行器
    def test_orphan_with_a_pending_result_is_left_to_the_replay(self):
        run_dir = self.exec.runs_root / "job-orphan"
        run_dir.mkdir(parents=True)
        (run_dir / ".running").write_text("previous-worker", encoding="utf-8")
        (run_dir / ".pid").write_text("999999", encoding="utf-8")
        self.exec._persist_pending("job-orphan",
                                   {"status": "succeeded", "exit_code": 0})
        with mock.patch.object(self.exec, "_pid_matches", return_value=True), \
                mock.patch.object(self.exec, "_kill_tree") as kill, \
                mock.patch.object(self.exec, "_schedule_cleanup") as cleanup:
            self.exec._reclaim_orphans()
        kill.assert_called_once_with(999999, "job-orphan")
        self.assertEqual(self.client.attempts, [],
                         "不能用一个 error 盖掉上一个实例留下的真实结果")
        cleanup.assert_called_once_with(run_dir, "succeeded")
        self.assertFalse((run_dir / ".running").exists())

    def test_once_mode_delivers_a_left_over_result_before_exiting(self):
        job = {"id": "job-9", "project": "demo", "sha": "a" * 40,
               "timeout": 60, "profile_data": {}, "cmd": ["true"]}
        once = Executor(self.config, client=self.client, job_id="job-9")
        self.client.attach_job = job
        try:
            with mock.patch.object(once, "_run_job") as run_job, \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                run_job.side_effect = lambda payload: once._persist_pending(
                    payload["id"], {"status": "succeeded", "exit_code": 0})
                once._run_once()
        finally:
            once.stop()
        self.assertIn("/api/exec/jobs/job-9/finish",
                      [path for path, _ in self.client.posts])
        self.assertFalse(self.pending("job-9").exists())

    # -------------------------------------------------- 启动恢复不能和活跃写入打架
    def test_replay_never_touches_a_temp_file_being_written_now(self):
        self.exec._recover_partial_pending_once()   # 启动时做过一次
        partial = self.exec.pending_dir / ".job-live.json.tmp"
        partial.write_text('{"status": "succeeded"', encoding="utf-8")  # 正在写
        with contextlib.redirect_stderr(io.StringIO()):
            self.exec.replay_pending()
        self.assertTrue(partial.exists(), "活跃写入的临时文件不能被重放动")
        self.assertFalse(
            (self.exec.pending_dir / ".job-live.json.tmp.bad").exists())

    def test_recovery_happens_only_once(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.exec._recover_partial_pending_once()
        partial = self.exec.pending_dir / ".job-late.json.tmp"
        partial.write_text(json.dumps({"status": "succeeded"}),
                           encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.exec._recover_partial_pending_once()
        self.assertTrue(partial.exists(), "第二次调用不能再碰临时文件")

    # -------------------------------------------------- 重放不饿死后面的结果
    def test_backed_off_results_do_not_hide_the_rest_forever(self):
        max_files = executor_module.REPLAY_MAX_FILES
        for index in range(max_files):
            job_id = f"job-{index:03d}"
            (self.exec.pending_dir / f"{job_id}.json").write_text(
                json.dumps({"status": "failed", "exit_code": 1}),
                encoding="utf-8")
            self.exec._back_off(job_id)       # 这些全在退避里
        fresh = self.pending("job-zzz")
        fresh.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                         encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.exec.replay_pending(budget=5), 1)
        self.assertFalse(fresh.exists(), "退避中的前 50 项不能挡住后面的结果")

    def test_replay_cursor_walks_past_the_first_batch(self):
        total = executor_module.REPLAY_MAX_WALK + 5
        for index in range(total):
            (self.exec.pending_dir / f"job-{index:04d}.json").write_text(
                json.dumps({"status": "succeeded", "exit_code": 0}),
                encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            for _ in range(20):
                if not self.exec._has_unsent_results():
                    break
                self.exec.replay_pending(budget=5)
        self.assertFalse(list(self.exec.pending_dir.glob("*.json")),
                         "游标轮转之后所有结果都要送到")
        attempted = {path.rsplit("/", 2)[-2] for path, _ in self.client.attempts}
        self.assertIn(f"job-{total - 1:04d}", attempted)

    # -------------------------------------------------- 单次请求也受预算约束
    def test_replay_passes_the_remaining_budget_as_the_request_timeout(self):
        pending = self.pending("job-a")
        pending.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                           encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.exec.replay_pending(budget=30), 1)
        self.assertEqual(len(self.client.timeouts), 1)
        timeout = self.client.timeouts[0]
        self.assertIsNotNone(timeout, "重放必须给单次请求带上预算内的超时")
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 30)

    def test_finish_keeps_the_client_default_timeout(self):
        self.assertTrue(self.exec._finish(
            "job-1", {"status": "succeeded", "exit_code": 0}))
        self.assertEqual(self.client.timeouts, [None])

    # -------------------------------------------------- _unreported 不能残留
    def test_settle_during_persist_does_not_leave_a_stale_running_entry(self):
        outcome = {"status": "succeeded", "exit_code": 0}
        real_persist = self.exec._persist_pending

        def persist_then_settle(job_id, payload):
            ok = real_persist(job_id, payload)
            # 心跳线程正好在这个窗口里把这份结果送走了
            self.exec._settle(job_id)
            return ok

        with mock.patch.object(self.exec, "_persist_pending",
                               side_effect=persist_then_settle), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(self.exec._finish("job-1", outcome))
        self.assertNotIn("job-1", self.exec._unreported,
                         "送达后不能再被登记回 running")
        self.assertEqual(self.client.attempts, [], "已被送走的结果不能重发")

    # -------------------------------------------------- 启动时旧结果不被首次心跳回收
    def test_first_heartbeat_is_held_until_the_inherited_result_is_delivered(self):
        pending = self.pending("job-old")
        pending.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                           encoding="utf-8")
        self.client.finish_failures = 1        # 第一轮送不出去，第二轮才成功
        with mock.patch.object(executor_module, "INHERITED_HOLD_PAUSE", 0.01), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.exec._snapshot_inherited_results()
            self.assertTrue(self.exec._await_inherited_results(grace=5))
        self.assertFalse(pending.exists())
        self.assertEqual([path for path, _ in self.client.posts],
                         ["/api/exec/jobs/job-old/finish"],
                         "结果送到之前不能发第一次心跳")
        self.assertEqual(len(self.client.attempts), 2)

    def test_first_heartbeat_hold_is_bounded(self):
        pending = self.pending("job-old")
        pending.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                           encoding="utf-8")
        self.client.finish_failures = 999
        self.client.finish_error = HubError("connect failed", status=None)
        with mock.patch.object(executor_module, "INHERITED_HOLD_PAUSE", 0.01), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.exec._snapshot_inherited_results()
            started = time.monotonic()
            self.assertFalse(self.exec._await_inherited_results(grace=0.05))
        self.assertLess(time.monotonic() - started, 2.0, "到点必须放行心跳")
        self.assertTrue(pending.exists())
        self.assertIn("heartbeating anyway", stderr.getvalue())

    def test_first_heartbeat_is_not_held_for_results_the_hub_refuses(self):
        # hub 明确答复拒收（没有 finish_rejected 标记的 4xx：旧 hub 对已清理的
        # 任务回 404）时，再等也不会变。不能因为盘上有这样一份旧结果，就让
        # 执行器每次重启都白等满 5 分钟才发第一次心跳。
        pending = self.pending("job-old")
        pending.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                           encoding="utf-8")
        self.client.finish_failures = 999
        self.client.finish_error = HubError("no such job", status=404)
        with mock.patch.object(executor_module, "INHERITED_HOLD_PAUSE", 0.01), \
                contextlib.redirect_stdout(io.StringIO()) as stdout, \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.exec._snapshot_inherited_results()
            self.exec._replay_pending_quietly()      # run() 里的那一轮
            started = time.monotonic()
            self.assertFalse(self.exec._await_inherited_results(grace=30))
        self.assertLess(time.monotonic() - started, 2.0,
                        "被拒收的结果不该推迟第一次心跳")
        self.assertEqual(len(self.client.attempts), 1, "退避期间不该再打 hub")
        self.assertTrue(pending.exists(), "没有拒收标记的结果要留着重放")
        self.assertNotIn("holding the first heartbeat", stdout.getvalue())
        self.assertIn("refused 1 inherited result", stderr.getvalue())

    def test_hold_still_waits_for_the_results_the_hub_has_not_refused(self):
        # 两份继承的结果：一份被拒收，另一份只是暂时没送出去——后者照样等。
        refused, late = self.pending("job-a"), self.pending("job-b")
        for path in (refused, late):
            path.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                            encoding="utf-8")
        rounds = {"job-b": 0}

        def on_finish(path, body):
            if "/job-a/" in path:
                raise HubError("no such job", status=404)
            rounds["job-b"] += 1
            if rounds["job-b"] == 1:
                raise HubError("connect failed", status=None)

        self.client.on_finish = on_finish
        with mock.patch.object(executor_module, "INHERITED_HOLD_PAUSE", 0.01), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.exec._snapshot_inherited_results()
            self.assertFalse(self.exec._await_inherited_results(grace=5))
        self.assertFalse(late.exists(), "还送得出去的那份必须在心跳前送达")
        self.assertTrue(refused.exists())
        self.assertNotIn("/api/hosts/heartbeat",
                         [path for path, _ in self.client.posts])

    def test_no_hold_without_inherited_results(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.exec._snapshot_inherited_results()
            self.assertTrue(self.exec._await_inherited_results(grace=60))

    def test_once_executor_does_not_delay_its_first_heartbeat(self):
        pending = self.pending("job-old")
        pending.write_text(json.dumps({"status": "succeeded", "exit_code": 0}),
                           encoding="utf-8")
        once = Executor(self.config, client=self.client, job_id="job-9")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                once._snapshot_inherited_results()
                started = time.monotonic()
                self.assertFalse(once._await_inherited_results(grace=60))
            self.assertLess(time.monotonic() - started, 0.5,
                            "一次性执行器（Cloud Run）不能拖着不 attach")
        finally:
            once.stop()
        self.assertTrue(pending.exists())

    # -------------------------------------------------- 归档的 hub 回收顺序
    def test_hub_reaps_a_worker_change_before_looking_at_running(self):
        """把 hub 的回收顺序钉住：worker 变了就先结算，``running`` 免不了灾。

        这条用例解释为什么继承的结果只能靠"推迟第一次心跳"保护：只要心跳先
        到，job 就会按 worker changed 回收，结果是 late finish。
        """
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        store = Store(Path(tmp.name) / "hub.sqlite3")
        try:
            store.seed_host("h1", {"light": 1}, [])
            # seed_host 故意不刷新 last_seen：先发一次心跳让主机在线。claim 只会
            # 把任务交给 90 秒内见过、未 drain、未被冷却、slot 还有空位的主机。
            store.heartbeat("h1", "h1-old", [])
            job = store.create_job(project="demo", host="h1", slot="light",
                                   locks=[], cmd=["true"])
            claimed = store.claim("h1", "h1-old")
            self.assertIsNotNone(claimed, "夹具应让主机在线且 slot=light 有空位")
            self.assertEqual(claimed["id"], job["id"])
            # 新 worker 把这条任务报进 running，它还是会被回收。
            reaped = store.heartbeat("h1", "h1-new", [job["id"]])
            self.assertEqual([r["id"] for r in reaped], [job["id"]])
            after = store.job(job["id"])
            self.assertEqual(after["status"], "error")
            self.assertIn("worker changed", after["error"])
        finally:
            store.close()
            tmp.cleanup()


class SharedMirrorPreparationTests(unittest.TestCase):
    """同一项目的两个任务共用执行器上的一个镜像（#31）：它们同时准备时，
    对镜像的写必须一个一个来——不能撞 ``git init``，也不能互相收走对方的
    临时 ref。镜像被别的线程或进程占着时，等锁的任务照样要看取消和超时。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.src = Path(cls._tmp.name) / "src"
        cls.src.mkdir()
        run_git(cls.src, "init", "-q", "-b", "main")
        (cls.src / "base.txt").write_text("base\n", encoding="utf-8")
        run_git(cls.src, "add", "-A")
        run_git(cls.src, "commit", "-qm", "base")
        # 两个任务各验一个提交：从同一个基线分出去的两个分支。
        cls.shas, cls.bundles = {}, {}
        for name in ("a", "b"):
            run_git(cls.src, "checkout", "-q", "-b", name, "main")
            (cls.src / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
            run_git(cls.src, "add", "-A")
            run_git(cls.src, "commit", "-qm", name)
            cls.shas[name] = run_git(cls.src, "rev-parse", "HEAD")
            cls.bundles[name] = Path(cls._tmp.name) / f"{name}.bundle"
            gitops.create_bundle(cls.src, cls.shas[name], None, cls.bundles[name])
        # hub 为 git relay 推出去的临时 ref：src 仓库本身就当远端。
        cls.relay_refs = "refs/calltable/jobs/job-relay"
        run_git(cls.src, "update-ref", f"{cls.relay_refs}/head", cls.shas["a"])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.client = FakeClient()
        self.exec = Executor(self.config, client=self.client)
        self.client.download = self._download
        # 两个任务都把包取到手再一起 ingest：把撞车的窗口对齐。
        self.gate = threading.Barrier(2, timeout=30)

    def tearDown(self):
        self.exec.stop()
        self.tmp.cleanup()

    def _download(self, path, dest, params=None):
        self.client.downloads.append(path)
        name = path.split("/")[3].removeprefix("job-")
        self.gate.wait()
        shutil.copyfile(self.bundles[name], dest)
        return Path(dest)

    def job(self, name):
        # 没有 bundle_url：hub 那边已经有提交，任务走「镜像里没有 → 取整包
        # → ingest」，这一步没有重试，撞车就是直接 error。
        return {"id": f"job-{name}", "project": "demo", "host": "h1",
                "sha": self.shas[name], "timeout": 120, "profile_data": {},
                "cmd": ["true"]}

    def finishes(self):
        return {path.split("/")[-2]: body for path, body in self.client.posts
                if path.endswith("/finish")}

    def test_two_jobs_prepare_on_a_fresh_mirror_at_the_same_time(self):
        mirror = self.exec._mirror_for("demo")
        self.assertFalse(mirror.exists())
        with MirrorWrites() as writes, contextlib.redirect_stdout(io.StringIO()):
            jobs = run_together(*[lambda job=job: self.exec._run_job(job)
                                  for job in (self.job("a"), self.job("b"))])
        self.assertEqual([job.error for job in jobs], [None, None])
        finish = self.finishes()
        for name in ("a", "b"):
            # 两个任务都走到了运行那一步，并且跑成功了。
            self.assertEqual(finish[f"job-{name}"]["status"], "succeeded", finish)
            self.assertEqual(finish[f"job-{name}"]["exit_code"], 0, finish)
            self.assertTrue(gitops.has_commit(mirror, self.shas[name]))
        self.assertEqual(writes.writers(str(mirror)), 2)
        self.assertFalse(writes.overlapped(str(mirror)), writes.events)
        self.assertFalse(writes.interleaved(str(mirror)), writes.events)

    def test_git_relay_fetches_into_one_mirror_one_at_a_time(self):
        sha = self.shas["a"]
        mirror = self.exec._mirror_for("demo")
        deadline = time.time() + 120
        env = {"CALLTABLE_GIT_URL": str(self.src),
               "CALLTABLE_GIT_REFS": self.relay_refs}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), MirrorWrites() as writes, \
                contextlib.redirect_stdout(out):
            jobs = run_together(
                lambda: self.exec._fetch_git_relay("job-a", mirror, sha, deadline),
                lambda: self.exec._fetch_git_relay("job-b", mirror, sha, deadline))
        self.assertEqual([job.error for job in jobs], [None, None])
        self.assertEqual([job.result for job in jobs], [True, True], out.getvalue())
        self.assertEqual(writes.writers(str(mirror)), 2)
        self.assertFalse(writes.overlapped(str(mirror)), writes.events)
        self.assertFalse(writes.interleaved(str(mirror)), writes.events)

    # ------------------------------------------------------------ 等锁时看取消 / 超时
    def solo(self):
        """只有一个任务：取包不用等另一个任务一起到。"""
        self.gate = threading.Barrier(1)
        return self.exec._mirror_for("demo")

    def quick_polls(self):
        """等锁的间隔压短，用例不用干等一秒一轮的检查。"""
        return mock.patch.object(executor_module, "MIRROR_LOCK_POLL", 0.2)

    def watch_waiting(self) -> threading.Event:
        """任务走到「等镜像锁」的检查点（第一次没拿到锁）时置位。"""
        waiting = threading.Event()
        real = self.exec._checkpoint

        def checkpoint(job_id, deadline, stage=""):
            if stage == "waiting for the mirror":
                waiting.set()
            return real(job_id, deadline, stage)

        patch = mock.patch.object(self.exec, "_checkpoint", checkpoint)
        patch.start()
        self.addCleanup(patch.stop)
        return waiting

    def relay_env(self):
        return {"CALLTABLE_GIT_URL": str(self.src),
                "CALLTABLE_GIT_REFS": self.relay_refs}

    def stop_after_preparation(self):
        """准备阶段走完（取包、ingest、clone）就停：不真的拉起任务进程。"""
        def spawn(**_kwargs):
            raise RuntimeError("stopped after preparation")

        return mock.patch.object(executor_module.proc, "spawn", spawn)

    def test_default_poll_is_about_a_second(self):
        self.assertGreater(executor_module.MIRROR_LOCK_POLL, 0)
        self.assertLessEqual(executor_module.MIRROR_LOCK_POLL, 1.0)

    def test_cancel_wakes_a_job_waiting_for_the_mirror(self):
        mirror = self.solo()
        waiting = self.watch_waiting()
        started = time.monotonic()
        with gitops.mirror_lock(mirror), self.quick_polls(), \
                contextlib.redirect_stdout(io.StringIO()):
            job = Background(lambda: self.exec._run_job(self.job("a")))
            self.assertTrue(waiting.wait(30), "the job never waited for the lock")
            self.exec._cancel_flags["job-a"] = True
            # 锁一直在这条线程手里：任务是被取消叫醒的，不是等到了锁。
            self.assertIsNone(job.wait(30).error)
        self.assertLess(time.monotonic() - started, 10)
        finish = self.finishes()["job-a"]
        self.assertEqual(finish["status"], "cancelled", finish)
        self.assertIn("preparation", finish["error"])
        self.assertFalse(gitops.has_commit(mirror, self.shas["a"]))

    def test_job_waiting_for_the_mirror_runs_out_of_time(self):
        mirror = self.solo()
        started = time.monotonic()
        with gitops.mirror_lock(mirror), self.quick_polls(), \
                contextlib.redirect_stdout(io.StringIO()):
            # 预算只有 1 秒，锁一直占着：任务得自己超时收尾，不能等锁。
            job = Background(
                lambda: self.exec._run_job(dict(self.job("a"), timeout=1)))
            self.assertIsNone(job.wait(30).error)
        self.assertLess(time.monotonic() - started, 10)
        finish = self.finishes()["job-a"]
        self.assertEqual(finish["status"], "timeout", finish)
        self.assertIn("preparation", finish["error"])
        self.assertFalse(gitops.has_commit(mirror, self.shas["a"]))

    def test_the_wait_for_the_mirror_stops_at_the_deadline(self):
        # 上面那条走完整的 _run_job，超时可能落在等锁之前的检查点；这里直接
        # 对等锁的这一步，一定是它自己在截止时间到了之后抛出来。
        mirror = self.solo()

        def wait():
            with self.exec._mirror_locked("job-a", mirror, time.time() + 0.3):
                return "got the lock"

        with gitops.mirror_lock(mirror), self.quick_polls():
            waiter = Background(wait).wait(30)
        self.assertIsNone(waiter.result)
        self.assertIsInstance(waiter.error, Aborted)
        self.assertEqual(waiter.error.status, "timeout")

    def test_job_goes_on_when_the_mirror_lock_is_released(self):
        mirror = self.solo()
        waiting = self.watch_waiting()
        lock = gitops.mirror_lock(mirror)
        with self.quick_polls(), self.stop_after_preparation(), \
                contextlib.redirect_stdout(io.StringIO()):
            lock.acquire()
            try:
                job = Background(lambda: self.exec._run_job(self.job("a")))
                self.assertTrue(waiting.wait(30), "the job never waited for the lock")
            finally:
                lock.release()
            self.assertIsNone(job.wait(60).error)
        # 等到了锁，准备阶段一路走完，停在拉起进程那一步。
        finish = self.finishes()["job-a"]
        self.assertEqual(finish["status"], "error", finish)
        self.assertIn("stopped after preparation", finish["error"])
        self.assertTrue(gitops.has_commit(mirror, self.shas["a"]))

    def test_cancel_wakes_a_job_waiting_for_another_process(self):
        mirror = self.solo()
        child = LockChild(self, "hold", mirror).wait_ready()
        waiting = self.watch_waiting()
        with self.quick_polls(), contextlib.redirect_stdout(io.StringIO()):
            job = Background(lambda: self.exec._run_job(self.job("a")))
            self.assertTrue(waiting.wait(30), "the job never waited for the lock")
            self.exec._cancel_flags["job-a"] = True
            self.assertIsNone(job.wait(30).error)
        self.assertTrue(child.running(), "the other process let go of the lock")
        self.assertEqual(self.finishes()["job-a"]["status"], "cancelled")
        child.release()
        self.assertEqual(child.finish()[0], 0)
        # 被取消的任务没有把线程锁留在手里：别的线程拿得到锁。
        lock = gitops.mirror_lock(mirror)
        self.assertTrue(Background(lambda: grab(lock, 10)).wait(30).result)

    def test_cancel_while_the_git_relay_waits_for_the_mirror(self):
        # _fetch_git_relay 吞掉一切异常、回退到 hub bundle；等锁时的取消、超时和
        # 撤回不能被它吞掉，要原样抛给 _run_job 收尾。
        mirror = self.solo()
        waiting = self.watch_waiting()
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.relay_env()), self.quick_polls(), \
                contextlib.redirect_stdout(out), gitops.mirror_lock(mirror):
            deadline = time.time() + 120
            relay = Background(lambda: self.exec._fetch_git_relay(
                "job-a", mirror, self.shas["a"], deadline))
            self.assertTrue(waiting.wait(30), "the relay never waited for the lock")
            self.exec._cancel_flags["job-a"] = True
            relay.wait(30)
        self.assertIsNone(relay.result)
        self.assertIsInstance(relay.error, Aborted)
        self.assertEqual(relay.error.status, "cancelled")
        self.assertNotIn("falling back", out.getvalue())
        # 建镜像也在锁里：没拿到锁，镜像就还没动过。
        self.assertFalse((mirror / "HEAD").exists())

    def test_git_relay_fetch_timeout_counts_the_time_spent_waiting(self):
        mirror = self.solo()
        seen = []
        real = gitops.git

        def git(args, *a, **kwargs):
            if "fetch" in args and any("refs/calltable/relay" in x for x in args):
                seen.append(kwargs.get("timeout"))
            return real(args, *a, **kwargs)

        hold, remaining = 0.5, 6.0  # 开始等锁时，抓取的超时本来是 6 / 2 = 3 秒
        with mock.patch.dict(os.environ, self.relay_env()), self.quick_polls(), \
                contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(gitops, "git", git):
            deadline = time.time() + remaining
            lock = gitops.mirror_lock(mirror)
            lock.acquire()
            try:
                relay = Background(lambda: self.exec._fetch_git_relay(
                    "job-a", mirror, self.shas["a"], deadline))
                time.sleep(hold)
            finally:
                lock.release()
            self.assertIsNone(relay.wait(60).error)
        self.assertTrue(relay.result)
        # 等锁至少等了 hold 秒：抓取的超时按拿到锁之后剩下的时间算，不是按等之前的。
        self.assertEqual(len(seen), 1)
        self.assertLessEqual(seen[0], (remaining - hold) / 2 + 0.05)

    def test_git_relay_is_skipped_when_too_little_time_is_left(self):
        mirror = self.solo()
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.relay_env()), \
                contextlib.redirect_stdout(out):
            result = self.exec._fetch_git_relay(
                "job-a", mirror, self.shas["a"], time.time() + 1.0)
        self.assertFalse(result)
        self.assertIn("git relay skipped: not enough time left", out.getvalue())
        self.assertFalse(mirror.exists())

    def test_every_ingest_holds_the_mirror_lock_and_no_download_does(self):
        mirror = self.solo()
        lock = gitops.mirror_lock(mirror)
        calls = []

        def locked() -> bool:
            # 在别的线程里试一下：拿不到，说明调用的这条线程占着锁。
            return not Background(lambda: grab(lock, 0)).wait(30).result

        real_ingest = gitops.ingest_bundle
        real_download = self._download

        # 一个不在任何任务历史里的提交，当作任务 a 的基线：要为它单独取一次包。
        orphan = run_git(self.src, "commit-tree", "main^{tree}", "-m", "orphan")
        orphan_bundle = self.root / "orphan.bundle"
        gitops.create_bundle(self.src, orphan, None, orphan_bundle)

        def ingest(mirror_arg, bundle):
            calls.append(("ingest", locked()))
            return real_ingest(mirror_arg, bundle)

        def download(path, dest, params=None):
            calls.append(("download", locked()))
            if path.endswith("job-a/bundle"):
                # 增量包：前置提交不在镜像里，ingest 失败，任务改取整包。
                Path(dest).write_bytes(b"not a bundle")
                return Path(dest)
            if "sha=" in path:
                shutil.copyfile(orphan_bundle, dest)
                return Path(dest)
            return real_download(path, dest, params)

        # 任务 a：增量包 → 整包 → 基线包；任务 b：没有 bundle_url，走整包。
        job_a = dict(self.job("a"), bundle_url="/api/jobs/job-a/bundle",
                     base_ref="origin/main", base_ref_sha=orphan)
        with mock.patch.object(gitops, "ingest_bundle", ingest), \
                mock.patch.object(self.client, "download", download), \
                self.stop_after_preparation(), \
                contextlib.redirect_stdout(io.StringIO()):
            self.exec._run_job(job_a)
            self.exec._run_job(self.job("b"))
        # 两个任务都走完了准备阶段（取包、ingest、clone、基线 ref），停在拉起进程。
        for name, body in self.finishes().items():
            self.assertIn("stopped after preparation", body["error"], (name, body))
        self.assertEqual([kind for kind, _held in calls],
                         ["download", "ingest"] * 4)
        for kind, held in calls:
            self.assertEqual(held, kind == "ingest", calls)


if __name__ == "__main__":
    unittest.main()
