"""任务收尾（issue #19「执行器」）。

* 主进程退出后，脱离了进程组的后代还占着 stdout：收尾必须有界，不能把任务
  一直挂在 running；有办法认出它们的平台（Linux 的 direct 模式按环境里的
  token，Windows 靠 Job Object）还要把它们杀掉——只杀这条任务自己的；
* ``exec --once`` 跑任务期间照样心跳，不然 15 分钟后 hub 会按主机失联回收；
* 任务被 hub 撤回（已经结算、放回了队列、换了执行者）之后停止本地工作，
  也不再上报这条任务的终态。
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from calltable import executor as executor_module
from calltable import proc, proc_tree
from calltable.client import HubError
from calltable.executor import Executor
from tests.helpers import make_config

WINDOWS = os.name == "nt"
#: 任务命令经 bash 启动：Windows 上解释器路径用正斜杠（与 e2e 用例相同）。
PYTHON = sys.executable.replace("\\", "/")
#: 有 /proc：direct 模式能按环境里的 token 找到脱离进程组的后代。
PROCFS = os.path.isdir("/proc")
#: 这些平台上收尾会把脱离进程组的后代也杀掉。
KILLS_STRAYS = PROCFS or WINDOWS

#: 任务命令：留下一个脱离进程组、占着 stdout 的后代，自己立刻成功退出。
#: argv: <pid 文件> <后代存活秒数>
if WINDOWS:
    DETACH = textwrap.dedent("""
        import subprocess, sys
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(%s)" % sys.argv[2]],
            stdout=sys.stdout, stderr=sys.stdout, creationflags=flags)
        open(sys.argv[1], "w").write(str(child.pid))
        print("main done", flush=True)
    """)
else:
    DETACH = textwrap.dedent("""
        import os, sys, time
        pid = os.fork()
        if pid == 0:
            os.setsid()                      # 离开任务的进程组和 session
            time.sleep(float(sys.argv[2]))
            os._exit(0)
        open(sys.argv[1], "w").write(str(pid))
        print("main done", flush=True)
    """)


def kill_quietly(pid: int) -> None:
    try:
        if WINDOWS:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=20)
        else:
            os.kill(pid, 9)
    except (OSError, subprocess.SubprocessError):
        pass


def still_running(pid: int) -> bool:
    """进程还在跑。被杀掉、还没被收养它的进程回收的僵尸不算。"""
    if PROCFS:
        try:
            text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii",
                                                       errors="replace")
        except OSError:
            return False
        return text.rpartition(")")[2].split()[:1] != ["Z"]
    return proc.pid_alive(pid)


def wait_gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not still_running(pid):
            return True
        time.sleep(0.1)
    return not still_running(pid)


class TeardownClient:
    """最小的 hub 替身：记下 POST、日志字节和心跳时刻。"""

    def __init__(self):
        self.posts: list[tuple[str, dict]] = []
        self.logs = bytearray()
        self.beats: list[float] = []
        self.claim_job = None
        self.job_state: dict = {"cancel_requested": False}
        self.uploads: list[str] = []
        self.lock = threading.Lock()

    def post_json(self, path, body=None, **_kw):
        with self.lock:
            if path == "/api/exec/claim":
                job, self.claim_job = self.claim_job, None
                return job
            if path == "/api/hosts/heartbeat":
                self.beats.append(time.monotonic())
            self.posts.append((path, body))
        return {"ok": True}

    def get_json(self, path, params=None, **kw):
        return dict(self.job_state)

    def request(self, method, path, data=None, **kwargs):
        if path.endswith("/logs"):
            with self.lock:
                self.logs.extend(data or b"")
        return {"ok": True}, {}

    def upload_file(self, path, file_path, headers=None):
        self.uploads.append(str(file_path))
        return {}

    def download(self, path, dest, params=None):
        raise HubError("no bundles in this test")

    def finishes(self) -> list[dict]:
        return [body for path, body in self.posts if path.endswith("/finish")]


class ExecutorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = make_config(self.root)
        self.client = TeardownClient()
        self.exec = Executor(self.config, client=self.client)
        self.addCleanup(self.exec.stop)

    def job(self, cmd: list[str], job_id: str = "job-t", **extra) -> dict:
        return {"id": job_id, "project": "demo", "host": "h1", "sha": "a" * 40,
                "timeout": 120, "cmd": cmd, "profile_data": {}, **extra}

    def run_job(self, job: dict, executor: Executor | None = None,
                limit: float = 60.0) -> float:
        """在线程里跑 ``_run_job``（不碰 git）；返回耗时，超过 limit 就失败。"""
        executor = executor or self.exec

        def fake_clone(mirror, work, sha):
            Path(work).mkdir(parents=True, exist_ok=True)

        errors: list[BaseException] = []

        def target():
            try:
                with mock.patch.object(executor_module.gitops, "has_commit",
                                       return_value=True), \
                        mock.patch.object(executor_module.gitops, "clone_shared",
                                          side_effect=fake_clone), \
                        mock.patch.object(executor, "_mirror_for",
                                          return_value=self.root / "m.git"):
                    executor._run_job(job)
            except BaseException as exc:  # 交给主线程断言
                errors.append(exc)

        started = time.monotonic()
        thread = threading.Thread(target=target, daemon=True)
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            thread.start()
            thread.join(timeout=limit)
        elapsed = time.monotonic() - started
        self.assertFalse(thread.is_alive(),
                         f"_run_job did not finish within {limit:.0f}s")
        self.assertEqual(errors, [])
        return elapsed


class DetachedOutputTests(ExecutorCase):
    """脱离进程组的后代占着 stdout。"""

    #: 后代想活这么久；收尾不能等它。
    HOLD = 300

    def detaching_job(self, job_id: str = "job-t") -> tuple[dict, Path]:
        pid_file = self.root / f"{job_id}.pid"
        cmd = [PYTHON, "-c", DETACH, pid_file.as_posix(), str(self.HOLD)]
        return self.job(cmd, job_id=job_id), pid_file

    def stray_pid(self, pid_file: Path) -> int:
        pid = int(pid_file.read_text().strip())
        self.addCleanup(kill_quietly, pid)
        return pid

    def test_job_finishes_in_bounded_time_with_its_real_result(self):
        job, pid_file = self.detaching_job()
        with mock.patch.object(executor_module, "LOG_DRAIN_SECONDS", 3.0):
            elapsed = self.run_job(job, limit=60)
        stray = self.stray_pid(pid_file)
        self.assertLess(elapsed, 45)
        finishes = self.client.finishes()
        self.assertEqual(len(finishes), 1)
        self.assertEqual((finishes[0]["status"], finishes[0]["exit_code"]),
                         ("succeeded", 0))
        self.assertIn(b"main done", bytes(self.client.logs))
        if KILLS_STRAYS:
            # 认得出它是这条任务留下的：杀掉，日志管道随之读到头。
            self.assertTrue(wait_gone(stray), "the detached process survived")
            self.assertEqual(finishes[0]["error"], "")
        else:
            # 认不出来（macOS 没有 /proc）：不等它，但要留一句说明。
            self.assertIn("still holds the job output", finishes[0]["error"])

    def test_log_reader_stops_buffering_after_it_is_abandoned(self):
        # 放弃之后读线程还活着（管道没关）：再读到的数据直接丢，不攒内存，
        # 也不再往 hub 发。
        read_end, write_end = os.pipe()
        stream = os.fdopen(read_end, "rb")
        pump = executor_module.LogPump(self.client, "job-t", stream)
        pump.start()
        os.write(write_end, b"before\n")
        with mock.patch.object(executor_module, "LOG_DRAIN_SECONDS", 0.5):
            self.assertFalse(pump.finish(), "the writer is still open")
        self.assertIn(b"before", bytes(self.client.logs))
        sent = len(self.client.logs)
        os.write(write_end, b"x" * 65536)
        time.sleep(0.3)
        self.assertEqual(len(pump.buffer), 0)
        self.assertEqual(len(self.client.logs), sent)
        os.close(write_end)                         # 写端关了：读线程自己结束
        pump.reader.join(timeout=5)
        self.assertFalse(pump.reader.is_alive())
        # 没有人再来关这条管道：读线程读到头时自己关掉，fd 不留着。
        self.assertTrue(stream.closed)

    def test_tree_close_can_leave_the_pipe_to_an_abandoned_reader(self):
        tree = proc.spawn(argv=[sys.executable, "-c", "print('x')"],
                          cwd=str(self.root), env=dict(os.environ),
                          job_id="job-close", use_systemd=False)
        tree.wait(timeout=30)
        real = tree.popen.stdout
        self.addCleanup(real.close)
        tree.close(close_stdout=False)
        self.assertFalse(real.closed)
        tree.close()
        self.assertTrue(real.closed)

    def test_tree_close_never_raises_when_no_thread_can_be_started(self):
        # close() 在任务收尾的 finally 里：起不了线程也不能把收尾打断。
        tree = proc.spawn(argv=[sys.executable, "-c", "print('x')"],
                          cwd=str(self.root), env=dict(os.environ),
                          job_id="job-close", use_systemd=False)
        tree.wait(timeout=30)
        self.addCleanup(tree.popen.stdout.close)
        with mock.patch("calltable.proc_types.threading.Thread",
                        side_effect=RuntimeError("can't start new thread")):
            tree.close()

    def test_closing_the_tree_does_not_wait_for_a_blocked_reader(self):
        # 读线程卡在 read 里时握着缓冲对象的锁，stdout.close() 会一直等它：
        # tree.close() 不能跟着卡住。
        tree = proc.spawn(argv=[sys.executable, "-c", "print('x')"],
                          cwd=str(self.root), env=dict(os.environ),
                          job_id="job-close", use_systemd=False)
        tree.wait(timeout=30)
        real = tree.popen.stdout
        self.addCleanup(real.close)
        release = threading.Event()
        self.addCleanup(release.set)
        stuck = mock.Mock()
        stuck.close.side_effect = lambda: release.wait(120)
        started = time.monotonic()
        with mock.patch.object(tree.popen, "stdout", stuck):
            tree.close()
        self.assertLess(time.monotonic() - started, 30)
        stuck.close.assert_called_once()


@unittest.skipUnless(PROCFS, "needs /proc: strays are found by their environment")
class StrayProcessTests(ExecutorCase):
    """direct 模式按 token 找脱离进程组的后代：只找自己这条任务的。"""

    HOLD = 300

    def spawn_detaching(self, job_id: str):
        pid_file = self.root / f"{job_id}.pid"
        tree = proc.spawn(
            argv=[sys.executable, "-c", DETACH, str(pid_file), str(self.HOLD)],
            cwd=str(self.root), env=dict(os.environ), job_id=job_id,
            use_systemd=False)
        self.addCleanup(tree.close)
        self.assertEqual(tree.wait(timeout=30), 0)
        stray = int(pid_file.read_text().strip())
        self.addCleanup(kill_quietly, stray)
        return tree, stray

    def test_terminate_kills_only_this_jobs_detached_processes(self):
        first, first_stray = self.spawn_detaching("job-a")
        second, second_stray = self.spawn_detaching("job-b")
        self.assertTrue(still_running(first_stray))
        self.assertTrue(still_running(second_stray))

        first.terminate(2)
        self.assertTrue(wait_gone(first_stray),
                        "job-a's detached process survived terminate()")
        self.assertTrue(still_running(second_stray),
                        "terminate() of job-a killed a process of job-b")

        second.close()
        self.assertTrue(wait_gone(second_stray),
                        "job-b's detached process survived close()")

    def test_stray_search_matches_the_exact_token_only(self):
        tree, stray = self.spawn_detaching("job-a")
        impl = tree._impl
        self.assertIn(stray, impl._strays())
        self.assertNotIn(os.getpid(), impl._strays())
        # 前缀相同的另一个 token、没有 token：都不算。
        longer = type(impl)(tree.popen.pid, token=impl.token + "0")
        self.assertEqual(longer._strays(), [])
        untagged = type(impl)(tree.popen.pid)
        self.assertEqual(untagged._strays(), [])

    def test_job_environment_carries_a_fresh_token_per_spawn(self):
        seen = []
        for job_id in ("job-a", "job-b"):
            tree = proc.spawn(
                argv=[sys.executable, "-c",
                      "import os; print(os.environ[%r])" % proc_tree.TREE_TOKEN_ENV],
                cwd=str(self.root), env=dict(os.environ), job_id=job_id,
                use_systemd=False)
            self.addCleanup(tree.close)
            seen.append(tree.popen.stdout.readline().decode().strip())
            tree.wait(timeout=30)
        self.assertTrue(all(len(token) >= 32 for token in seen), seen)
        self.assertNotEqual(seen[0], seen[1])


class OnceHeartbeatTests(ExecutorCase):
    """``exec --once``：任务跑多久就心跳多久。"""

    def test_once_without_a_job_id_keeps_heartbeating_during_the_job(self):
        config = make_config(self.root / "once", poll_interval=0.02)
        once = Executor(config, once=True, client=self.client)
        self.addCleanup(once.stop)
        self.client.claim_job = self.job(["true"], job_id="job-once")
        running = {}

        def slow_job(job):
            running["from"] = time.monotonic()
            time.sleep(5.5)
            running["to"] = time.monotonic()

        with mock.patch.object(once, "_run_job", side_effect=slow_job), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            once._run_once()
        during = [beat for beat in self.client.beats
                  if running["from"] < beat < running["to"]]
        # 间隔是 max(1s, poll_interval * 10)：5.5 秒里该有五次，要求至少两次。
        self.assertGreaterEqual(len(during), 2, self.client.beats)

    def test_the_beat_thread_stops_when_the_job_is_over(self):
        config = make_config(self.root / "once", poll_interval=0.02)
        once = Executor(config, once=True, client=self.client)
        self.addCleanup(once.stop)
        self.client.claim_job = self.job(["true"], job_id="job-once")
        before = set(threading.enumerate())
        with mock.patch.object(once, "_run_job"), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            once._run_once()
        settled = len(self.client.beats)
        time.sleep(1.6)
        self.assertEqual(len(self.client.beats), settled,
                         "heartbeats continued after --once returned")
        # 只看这次调用起的线程：别的用例的执行器不归这里管。
        self.assertFalse([thread for thread in set(threading.enumerate()) - before
                          if thread.name == "exec-beat" and thread.is_alive()])


class RevokedJobTests(ExecutorCase):
    """hub 已经不认这条任务是本执行器在跑：停下来，不再上报。"""

    def test_revocation_is_read_from_the_job_state(self):
        reason = self.exec._revoked_reason
        mine = {"status": "running", "host": "h1",
                "worker": self.exec.worker_id}
        self.assertEqual(reason(mine), "")
        # 没有状态的回答（旧 hub、只回 cancel_requested 的替身）不做判断。
        self.assertEqual(reason({"cancel_requested": False}), "")
        self.assertEqual(reason({}), "")
        # provider 预留占位还在（attach 之前）不算换了执行者。
        self.assertEqual(reason({**mine, "worker": "pending:abc"}), "")
        self.assertEqual(reason({**mine, "worker": ""}), "")
        for state, expected in (
                ({**mine, "status": "error",
                  "error": "host h1 heartbeat lost (last seen 960s ago); reaped"},
                 "settled it as error"),
                ({**mine, "status": "cancelled"}, "settled it as cancelled"),
                ({**mine, "status": "succeeded"}, "settled it as succeeded"),
                ({**mine, "status": "queued"}, "queue"),
                ({**mine, "host": "h2"}, "h2"),
                ({**mine, "worker": "h1-someone-else"}, "h1-someone-else")):
            with self.subTest(state=state):
                self.assertIn(expected, reason(state))

    def test_supervise_stops_a_revoked_job(self):
        class Tree:
            code = None
            soft_limit_exceeded = False
            terminated = 0

            def poll(self):
                return self.code

            def terminate(self, grace):
                self.terminated += 1
                self.code = -15

        tree = Tree()
        self.exec._revoked["job-r"] = "the hub already settled it as error"
        status, note = self.exec._supervise({"timeout": 600}, tree, "job-r")
        self.assertEqual(status, executor_module.REVOKED)
        self.assertIn("settled it as error", note)
        self.assertGreaterEqual(tree.terminated, 1)

    #: 任务命令：在工作区里留一个产物和自己的 pid，然后一直睡。
    LONG_JOB = textwrap.dedent("""
        import os, time
        open("result.txt", "w").write("partial")
        open("started.pid", "w").write(str(os.getpid()))
        time.sleep(300)
    """)

    def test_revoked_job_is_stopped_and_not_reported(self):
        # 任务正在跑、还要跑很久；这时 hub 把它按主机失联结算掉了。
        job = self.job([PYTHON, "-c", self.LONG_JOB], job_id="job-r")
        job["profile_data"] = {"artifacts": ["*.txt"]}
        mine = {"cancel_requested": False, "status": "running", "host": "h1",
                "worker": self.exec.worker_id}
        self.client.job_state = dict(mine)
        work = self.exec.runs_root / "job-r" / "work"
        started = {}

        def settle_once_running():
            deadline = time.time() + 40
            while time.time() < deadline and not (work / "started.pid").exists():
                time.sleep(0.05)
            if (work / "started.pid").exists():
                time.sleep(0.2)                       # pid 写完
                started["pid"] = int((work / "started.pid").read_text())
                self.client.job_state = {
                    **mine, "status": "error",
                    "error": "host h1 heartbeat lost (last seen 960s ago); reaped"}

        self.exec._start_watcher()
        with self.exec._lock:
            self.exec._active_jobs.add("job-r")       # _claim_loop 做的登记
        flipper = threading.Thread(target=settle_once_running, daemon=True)
        flipper.start()
        elapsed = self.run_job(job, limit=90)
        flipper.join(timeout=5)
        self.assertIn("pid", started, "the job command never started")
        self.addCleanup(kill_quietly, started["pid"])
        self.assertLess(elapsed, 60, "the revoked job kept running")
        self.assertTrue(wait_gone(started["pid"]),
                        "the revoked job's process is still running")
        self.assertTrue((work / "result.txt").exists())
        self.assertEqual(self.client.finishes(), [],
                         "a revoked job must not be reported")
        self.assertEqual(self.client.uploads, [],
                         "a revoked job's artifacts must not be collected")
        with self.exec._lock:
            self.assertNotIn("job-r", self.exec._unreported)
            self.assertNotIn("job-r", self.exec._revoked)
        self.assertFalse((self.exec.pending_dir / "job-r.json").exists())
        run_dir = self.exec.runs_root / "job-r"
        self.assertFalse((run_dir / ".running").exists())
        self.assertTrue((run_dir / ".retention").exists(),
                        "the run directory still follows the retention")

    def test_job_revoked_before_launch_is_never_started(self):
        # 准备阶段（拉起之前的那次查询）就发现已被撤回：不拉起、不上报。
        job = self.job([PYTHON, "-c", self.LONG_JOB], job_id="job-p")
        self.client.job_state = {"cancel_requested": False, "status": "queued",
                                 "host": "linux", "worker": ""}
        with self.exec._lock:
            self.exec._active_jobs.add("job-p")
        with mock.patch.object(executor_module.proc, "spawn",
                               side_effect=AssertionError("launched")) as spawn:
            self.run_job(job, limit=60)
        spawn.assert_not_called()
        self.assertEqual(self.client.finishes(), [])

    def test_job_revoked_during_teardown_is_not_reported_either(self):
        # 主进程自己先跑完了，收尾期间（收产物之前）才被撤回：照样不收产物、
        # 不上报。
        job = self.job([PYTHON, "-c", "open('result.txt', 'w').write('done')"],
                       job_id="job-late")
        job["profile_data"] = {"artifacts": ["*.txt"]}
        with self.exec._lock:
            self.exec._active_jobs.add("job-late")
        real_supervise = self.exec._supervise

        def supervise_then_revoke(*args, **kwargs):
            result = real_supervise(*args, **kwargs)
            self.exec._note_job_state("job-late", {
                "status": "error", "host": "h1", "worker": self.exec.worker_id})
            return result

        with mock.patch.object(self.exec, "_supervise",
                               side_effect=supervise_then_revoke):
            self.run_job(job, limit=60)
        self.assertEqual(self.client.finishes(), [])
        self.assertEqual(self.client.uploads, [])

    def test_revocation_during_preparation_aborts_before_launch(self):
        self.exec._revoked["job-p"] = "the hub put it back in the queue"
        with self.assertRaises(executor_module.Aborted) as ctx:
            self.exec._checkpoint("job-p", time.time() + 60, "bundle fetch")
        self.assertEqual(ctx.exception.status, executor_module.REVOKED)

    def test_a_job_the_hub_still_runs_here_is_left_alone(self):
        job = self.job([PYTHON, "-c", "print('fine')"], job_id="job-ok")
        self.client.job_state = {"cancel_requested": False, "status": "running",
                                 "host": "h1", "worker": self.exec.worker_id}
        self.exec._start_watcher()
        with self.exec._lock:
            self.exec._active_jobs.add("job-ok")
        self.run_job(job, limit=60)
        finishes = self.client.finishes()
        self.assertEqual(len(finishes), 1)
        self.assertEqual(finishes[0]["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()
