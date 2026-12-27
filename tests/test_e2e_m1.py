"""0.3 端到端：取号回执 → 长轮询等待 → 签名 webhook → 重试 / 幂等 / 心跳。

本地起 hub + executor，随机端口，127.0.0.1 上的接收端；不碰任何真实部署。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tests.e2e_logs import DumpLogsOnFailure

REPO_ROOT = Path(__file__).resolve().parents[1]
TOKEN = "e2e-m1-token"
RAW_SECRET = b"e2e-standard-webhooks-secret"
WEBHOOK_SECRET = "whsec_" + base64.b64encode(RAW_SECRET).decode()
#: 占位任务的进程跑起来后打在日志里的一整行：见到它，槽位才算被占住。
BLOCKER_MARKER = "blocker-started"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, check=True).stdout.strip()


def job_id_from(stdout: str) -> str:
    for line in stdout.splitlines():
        if line.startswith("queued "):
            return line.split()[1]
        if line.startswith("already queued "):
            return line.split()[2]
    raise AssertionError("no queued job in output: " + stdout)


class Receiver:
    """记录 webhook 的本地接收端；按事件类型前 N 次返回 500 以测试重试。"""

    def __init__(self, fail_started: int = 0, fail_finished: int = 0,
                 default: int = 204):
        self.fail = {"job.started": fail_started,
                     "job.finished": fail_finished}
        self.counts: dict[str, int] = {}
        self.default = default
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                with outer.lock:
                    outer.requests.append({
                        "headers": {key.lower(): value
                                    for key, value in self.headers.items()},
                        "body": body,
                    })
                    try:
                        kind = json.loads(body)["type"]
                    except (ValueError, KeyError, TypeError):
                        kind = ""
                    seen = outer.counts.get(kind, 0)
                    outer.counts[kind] = seen + 1
                    status = (500 if seen < outer.fail.get(kind, 0)
                              else outer.default)
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/hook"

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def events(self) -> list[dict]:
        with self.lock:
            raw = [json.loads(item["body"]) for item in self.requests]
        return raw


class EndToEndM1Tests(DumpLogsOnFailure, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(cls.tmp.name)
        cls.root = root
        cls.port = free_port()
        cls.repo = root / "demo"
        cls.repo.mkdir()
        git(cls.repo, "init", "-q", "-b", "main")
        git(cls.repo, "config", "user.email", "e2e@example.com")
        git(cls.repo, "config", "user.name", "e2e")
        (cls.repo / "README.md").write_text("demo\n", encoding="utf-8")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-qm", "init")

        profiles = root / "profiles"
        profiles.mkdir()
        (profiles / "demo@testhost.json").write_text(json.dumps({
            "name": "demo@testhost", "slot": "light", "artifacts": [],
            "timeout": "2m"}), encoding="utf-8")

        cls.config_path = root / "config.json"
        cls.config_path.write_text(json.dumps({
            "token": TOKEN,
            "data_dir": str(root / "data"),
            "profiles_dir": str(profiles),
            "hub_url": f"http://127.0.0.1:{cls.port}",
            "hub_bind": "127.0.0.1",
            "hub_port": cls.port,
            "public_url": f"http://127.0.0.1:{cls.port}",
            "hosts": {"testhost": {"slots": {"light": 2}},
                      "idlehost": {"slots": {"light": 1}}},
            "exec_host": "testhost",
            "runs_root": str(root / "runs"),
            "mirror_root": str(root / "mirrors"),
            "max_jobs": 2,
            "poll_interval": 0.3,
            "sample_interval": 1,
            "janitor_interval": 0.3,
            "use_systemd": False,
            "webhook_secret": WEBHOOK_SECRET,
            "webhook_timeout": 2,
            "webhook_retry_base_seconds": 0.2,
            "webhook_max_delay_seconds": 1,
            "webhook_max_attempts": 5,
            "event_heartbeat_seconds": 1,
        }, indent=2), encoding="utf-8")

        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT)
        env["PYTHONUNBUFFERED"] = "1"
        cls.env = env
        cls.hub_log = (root / "hub.log").open("w", encoding="utf-8")
        cls.hub = subprocess.Popen(
            [sys.executable, "-m", "calltable", "hub", "--config",
             str(cls.config_path)],
            cwd=str(REPO_ROOT), env=env, stdout=cls.hub_log,
            stderr=subprocess.STDOUT)
        cls._wait_health()

        cls.exec_log = (root / "exec.log").open("w", encoding="utf-8")
        cls.executor = subprocess.Popen(
            [sys.executable, "-m", "calltable", "exec", "--config",
             str(cls.config_path)],
            cwd=str(REPO_ROOT), env=env, stdout=cls.exec_log,
            stderr=subprocess.STDOUT)
        cls._wait_host_online()

    @classmethod
    def tearDownClass(cls):
        for proc in (getattr(cls, "executor", None), getattr(cls, "hub", None)):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
        for handle in (getattr(cls, "exec_log", None),
                       getattr(cls, "hub_log", None)):
            if handle:
                handle.close()
        cls.tmp.cleanup()

    # ------------------------------------------------------------ helpers
    @classmethod
    def _api(cls, path, method="GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            f"http://127.0.0.1:{cls.port}{path}", data=data, method=method,
            headers={"Authorization": f"Bearer {TOKEN}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as resp:
            payload = resp.read()
            return json.loads(payload) if payload else None

    @classmethod
    def _wait_health(cls, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{cls.port}/api/health", timeout=2):
                    return
            except (urllib.error.URLError, OSError):
                if cls.hub.poll() is not None:
                    raise RuntimeError("hub exited early")
                time.sleep(0.2)
        raise RuntimeError("hub did not become healthy")

    @classmethod
    def _wait_host_online(cls, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for host in cls._api("/api/state")["hosts"]:
                if host["name"] == "testhost" and host["online"]:
                    return
            time.sleep(0.3)
        raise RuntimeError("executor did not heartbeat")

    def _cli(self, *args, timeout=180):
        # --config 必须放在子命令之后、``--`` 之前；放在最后会被 argparse
        # 的 REMAINDER 当成任务命令的一部分。
        command = list(args)
        if command:
            command = [command[0], "--config", str(self.config_path),
                       *command[1:]]
        return subprocess.run(
            [sys.executable, "-m", "calltable", "cli", *command],
            cwd=str(REPO_ROOT), env=self.env, capture_output=True, text=True,
            timeout=timeout)

    def _submit(self, *extra, description="", command=None, wait=False):
        command = command or [sys.executable.replace("\\", "/"), "-c",
                              "print('m1-ok')"]
        args = ["run", "--host", "testhost", "--project", "demo",
                "--repo", str(self.repo)]
        if description:
            args += ["--description", description]
        if wait:
            args.append("--wait")
        args += list(extra)
        args += ["--", *command]
        result = self._cli(*args)
        return result

    def _wait_status(self, job_id, statuses, timeout=60):
        deadline = time.time() + timeout
        job = None
        while time.time() < deadline:
            job = self._api(f"/api/jobs/{job_id}")
            if job["status"] in statuses:
                return job
            time.sleep(0.2)
        self.fail(f"job {job_id} stuck in {job and job['status']}: "
                  f"{job and job.get('error')}")

    def _wait_until(self, predicate, timeout=20, message="condition"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.1)
        self.fail(f"timed out waiting for {message}")

    def _cancel(self, job_id):
        try:
            self._api(f"/api/jobs/{job_id}/cancel", method="POST")
        except urllib.error.HTTPError:
            pass

    def _drain_running(self):
        for job in self._api("/api/state")["running"]:
            self._cancel(job["id"])
        self._wait_until(
            lambda: not self._api("/api/state")["running"], timeout=30,
            message="running jobs to drain")

    def _job_log(self, job_id) -> str:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/jobs/{job_id}/logs?offset=0",
            headers={"Authorization": f"Bearer {TOKEN}"})
        with urllib.request.urlopen(request, timeout=30) as resp:
            return resp.read().decode("utf-8", "replace")

    def _wait_blockers_started(self, job_ids, timeout=60):
        """等每个占位任务的日志里出现标记行；任务提前结束就当场说清是哪一条。"""
        deadline = time.time() + timeout
        pending = list(job_ids)
        while True:
            for job_id in list(pending):
                job = self._api(f"/api/jobs/{job_id}")
                # 已经结束的任务不会再出现标记：当场报，别空等到超时。
                if job["status"] not in ("queued", "running"):
                    self.fail(
                        f"blocker {job['description']} ({job_id}) ended before "
                        f"it held its slot: status={job['status']}, "
                        f"error={job.get('error')!r}\n"
                        f"job log:\n{self._job_log(job_id)}")
                if BLOCKER_MARKER in self._job_log(job_id).splitlines():
                    pending.remove(job_id)
            if not pending:
                return
            if time.time() >= deadline:
                break
            time.sleep(0.2)
        states = {job_id: self._api(f"/api/jobs/{job_id}")["status"]
                  for job_id in pending}
        self.fail(f"blockers did not start within {timeout}s: {states}")

    def _start_blockers(self, prefix, seconds=90, count=2):
        """占满 testhost 的 light 槽，等占位任务的进程真的跑起来才返回。

        hub 在执行器领走任务时就把它标成 running，之后还要取包、clone、写
        启动脚本；其中任何一步出错，任务带着 error 退场、槽位马上空出来，
        后面要「一直排队」的任务就会被领走。所以 running 不算占住：占位任务
        先打一行标记再睡，日志里见到标记才说明进程已经在跑。调用方在
        finally 里 ``_drain_running()`` 收掉它们。
        """
        command = [sys.executable.replace("\\", "/"), "-c",
                   f"import time; print({BLOCKER_MARKER!r}, flush=True); "
                   f"time.sleep({seconds})"]
        job_ids: list[str] = []
        try:
            for index in range(count):
                result = self._submit("--detach", description=f"{prefix}-{index}",
                                      command=command)
                self.assertEqual(result.returncode, 0, result.stderr)
                job_ids.append(job_id_from(result.stdout))
            self._wait_blockers_started(job_ids)
        except Exception:
            # 没占住就别留着：还在排队的那条之后会占着槽位拖累别的用例。
            for job_id in job_ids:
                self._cancel(job_id)
            raise
        return job_ids

    # ------------------------------------------------------------ 兼容性
    def test_legacy_payload_and_plain_get_are_unchanged(self):
        # 用一个没有 executor 的主机，任务不会跑，状态断言是确定的。
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/jobs",
            data=json.dumps({
                "project": "demo", "host": "idlehost",
                "client_version": "0.2.0", "slot": "light",
                "description": "legacy payload check",
                "cmd": ["true"], "sha": ""}).encode(),
            method="POST",
            headers={"Authorization": f"Bearer {TOKEN}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as resp:
            self.assertEqual(resp.status, 201)
            job = json.loads(resp.read())
        self.assertEqual(job["status"], "queued")
        # 新增字段以默认值出现，旧字段不变
        self.assertEqual(job["webhooks"], [])
        self.assertEqual(job["hold_seconds"], 0)
        self.assertIn("queue", job)
        self._cancel(job["id"])

        # 不带 wait 的 GET 不返回长轮询头（0.2 行为）
        with urllib.request.urlopen(urllib.request.Request(
                f"http://127.0.0.1:{self.port}/api/jobs/{job['id']}",
                headers={"Authorization": f"Bearer {TOKEN}"}), timeout=10) as resp:
            self.assertIsNone(resp.headers.get("X-Calltable-Wait-Result"))
            self.assertEqual(json.loads(resp.read())["status"], "cancelled")

    def test_old_executor_protocol_still_works(self):
        """0.2 执行器的请求形状（heartbeat/claim/finish）在新 hub 上照常工作。"""
        created = self._api("/api/jobs", method="POST", body={
            "project": "demo", "host": "idlehost", "client_version": "0.2.0",
            "slot": "light", "description": "old executor protocol",
            "cmd": ["true"], "sha": ""})
        self.assertEqual(created["status"], "queued")

        heartbeat = self._api("/api/hosts/heartbeat", method="POST", body={
            "host": "idlehost", "worker": "old-executor-1", "running": [],
            "os": "linux-posix", "version": "0.2.0"})
        self.assertTrue(heartbeat["ok"])

        claimed = self._api("/api/exec/claim", method="POST", body={
            "host": "idlehost", "worker": "old-executor-1"})
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], created["id"])
        self.assertEqual(claimed["status"], "running")

        finished = self._api(
            f"/api/exec/jobs/{created['id']}/finish", method="POST",
            body={"status": "succeeded", "exit_code": 0})
        self.assertEqual(finished["status"], "succeeded")
        self.assertEqual(finished["exit_code"], 0)
        detail = self._api(f"/api/jobs/{created['id']}")
        self.assertEqual(detail["status"], "succeeded")
        self.assertIsNotNone(detail["started"])
        self.assertIsNotNone(detail["finished"])

    # ------------------------------------------------------------ 回执 + 等待 + webhook
    def test_receipt_wait_and_signed_webhooks(self):
        receiver = Receiver()
        try:
            result = self._submit("--notify", receiver.url, "--detach",
                                  description="receipt")
            self.assertEqual(result.returncode, 0, result.stderr)
            job_id = job_id_from(result.stdout)
            self.assertIn(f"queued {job_id}", result.stdout)
            self.assertIn("queue:", result.stdout)
            self.assertIn("estimate:", result.stdout)
            self.assertIn("notify: 1 webhook(s)", result.stdout)

            job = self._api(f"/api/jobs/{job_id}")
            self.assertEqual(job["webhooks"], [receiver.url])
            # 回执里的 queue/estimate 在提交响应上断言（stdout）；这里任务
            # 可能已经开跑，不能再要求 queue 字段。

            waited = self._cli("wait", job_id, "--until", "done",
                               "--timeout", "120")
            self.assertEqual(waited.returncode, 0, waited.stderr)
            self.assertIn("[succeeded] exit=0", waited.stdout)

            self._wait_until(lambda: len(receiver.requests) >= 2, timeout=30,
                             message="two webhook deliveries")
            events = receiver.events()
            self.assertEqual([event["type"] for event in events],
                             ["job.started", "job.finished"])
            from calltable.webhooks import verify
            for item in list(receiver.requests):
                headers = item["headers"]
                self.assertTrue(headers["webhook-id"].startswith("msg_"))
                self.assertTrue(headers["webhook-signature"].startswith("v1,"))
                self.assertTrue(verify(WEBHOOK_SECRET, headers["webhook-id"],
                                       headers["webhook-timestamp"],
                                       item["body"],
                                       headers["webhook-signature"],
                                       tolerance=300))
            finished = events[1]
            self.assertEqual(finished["job"]["id"], job_id)
            self.assertEqual(finished["job"]["status"], "succeeded")
            self.assertEqual(finished["job"]["exit_code"], 0)
            self.assertIn("/#/job/", finished["dashboard_url"])

            self._wait_until(
                lambda: all(
                    event["status"] == "delivered"
                    for entry in self._api(f"/api/jobs/{job_id}")[
                        "webhook_deliveries"]
                    for event in entry["events"]),
                timeout=20, message="deliveries to be marked delivered")
            shown = self._cli("show", job_id)
            self.assertEqual(shown.returncode, 0, shown.stderr)
            self.assertIn("webhooks", shown.stdout)
            self.assertIn("delivered", shown.stdout)
        finally:
            receiver.close()

    def test_webhook_failures_retry_with_the_same_message_id(self):
        receiver = Receiver(fail_started=2)
        try:
            result = self._submit("--notify", receiver.url, "--detach",
                                  description="retry")
            self.assertEqual(result.returncode, 0, result.stderr)
            job_id = job_id_from(result.stdout)
            self._wait_status(job_id, ("succeeded", "failed"), timeout=60)
            self._wait_until(lambda: len(receiver.requests) >= 4, timeout=30,
                             message="retries + finished delivery")
            requests = list(receiver.requests)
            by_type: dict[str, list[dict]] = {}
            for item in requests:
                by_type.setdefault(json.loads(item["body"])["type"],
                                   []).append(item)
            # started 前两次 500，第三次成功；finished 一次成功。
            self.assertGreaterEqual(len(by_type["job.started"]), 3)
            self.assertGreaterEqual(len(by_type["job.finished"]), 1)
            for event_type, items in by_type.items():
                ids = {item["headers"]["webhook-id"] for item in items}
                self.assertEqual(len(ids), 1,
                                 f"webhook-id must be stable across retries "
                                 f"({event_type})")
                timestamps = [int(item["headers"]["webhook-timestamp"])
                              for item in items]
                self.assertEqual(timestamps, sorted(timestamps))

            def delivered():
                detail = self._api(f"/api/jobs/{job_id}")
                return all(event["status"] == "delivered"
                           for entry in detail["webhook_deliveries"]
                           for event in entry["events"])

            self._wait_until(delivered, timeout=20,
                             message="retried deliveries to succeed")
        finally:
            receiver.close()

    # ------------------------------------------------------------ 自动顶替
    def test_supersede_key_replaces_a_queued_ticket(self):
        # idlehost 没有执行器：两张票都不会被领走。
        args = ("--host", "idlehost", "--supersede-key", "e2e-queued", "--detach")
        first = self._submit(*args, description="old")
        self.assertEqual(first.returncode, 0, first.stderr)
        old_id = job_id_from(first.stdout)
        second = self._submit(*args, description="new")
        self.assertEqual(second.returncode, 0, second.stderr)
        new_id = job_id_from(second.stdout)
        try:
            self.assertIn(f"superseded {old_id}", second.stdout)
            waited = self._cli("wait", old_id)
            self.assertEqual(waited.returncode, 130, waited.stderr)
            self.assertIn(f"superseded by {new_id}", waited.stderr)
            self.assertIn(f"superseded by {new_id}",
                          self._cli("show", old_id).stdout)
            self.assertEqual(self._api(f"/api/jobs/{new_id}")["status"], "queued")
        finally:
            self._cancel(new_id)

    def test_supersede_all_stops_the_running_job(self):
        args = ("--supersede-key", "e2e-running", "--detach")
        first = self._submit(*args, description="old", command=[
            sys.executable.replace("\\", "/"), "-c",
            "import time; print('up', flush=True); time.sleep(90)"])
        self.assertEqual(first.returncode, 0, first.stderr)
        old_id = job_id_from(first.stdout)
        new_id = ""
        try:
            self._wait_until(lambda: "up" in self._job_log(old_id), timeout=60,
                             message="old job to start")
            second = self._submit(*args, "--supersede", "all", description="new")
            self.assertEqual(second.returncode, 0, second.stderr)
            new_id = job_id_from(second.stdout)
            self.assertIn(f"superseded {old_id}", second.stdout)
            old = self._wait_status(old_id, ("cancelled",), timeout=60)
            self.assertEqual(old["superseded_by"], new_id)
            self.assertIn(f"superseded by {new_id}", old["error"])
            self._wait_status(new_id, ("succeeded",))
        finally:
            self._cancel(old_id)
            if new_id:
                self._cancel(new_id)

    # ------------------------------------------------------------ 改动回传
    def _capture_job(self, code, *extra):
        result = self._submit("--detach", *extra, description="capture",
                              command=[sys.executable.replace("\\", "/"),
                                       "-c", code])
        self.assertEqual(result.returncode, 0, result.stderr)
        job_id = job_id_from(result.stdout)
        self._wait_status(job_id, ("succeeded", "failed", "error"))
        return job_id

    def test_capture_diff_and_apply(self):
        clone = self.root / "apply-clone"
        git(self.root, "clone", "-q", str(self.repo), str(clone))
        repo = ("--repo", str(clone))
        job_id = self._capture_job(
            "open('gen.bin','wb').write(bytes(range(256)))", "--capture-diff")
        self._wait_until(lambda: "captured changes to 1 file(s)"
                         in self._job_log(job_id), message="capture log line")

        shown = self._cli("apply", job_id, "--stat")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("gen.bin", shown.stdout)
        self.assertIn("capture   success", self._cli("show", job_id).stdout)
        dry = self._cli("apply", job_id, *repo, "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse((clone / "gen.bin").exists())
        applied = self._cli("apply", job_id, *repo)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual((clone / "gen.bin").read_bytes(), bytes(range(256)))
        # 工作区已经变了：再来一次要拒绝，新分支仍然可以。
        again = self._cli("apply", job_id, *repo)
        self.assertEqual(again.returncode, 2)
        self.assertIn("--branch", again.stderr)
        branch = self._cli("apply", job_id, *repo, "--branch", "from-job")
        self.assertEqual(branch.returncode, 0, branch.stderr)
        self.assertIn("gen.bin", git(clone, "ls-tree", "--name-only", "from-job"))

    def test_capture_diff_of_a_failed_job_needs_always(self):
        code = "open('half.txt','w').write('x'); raise SystemExit(3)"
        for mode, expected in (("success", 2), ("always", 0)):
            with self.subTest(mode=mode):
                job_id = self._capture_job(code, f"--capture-diff={mode}")
                job = self._api(f"/api/jobs/{job_id}")
                self.assertEqual((job["status"], job["exit_code"]),
                                 ("failed", 3))
                shown = self._cli("apply", job_id, "--stat")
                self.assertEqual(shown.returncode, expected, shown.stderr)
                self.assertIn("half.txt" if expected == 0
                              else "--capture-diff=always",
                              shown.stdout + shown.stderr)

    def test_apply_explains_a_job_without_capture(self):
        shown = self._cli("apply", self._capture_job("print(1)"))
        self.assertEqual(shown.returncode, 2)
        self.assertIn("without --capture-diff", shown.stderr)

    # ------------------------------------------------------------ 预计时间
    def test_eta_is_reported_once_history_exists(self):
        for index in range(3):
            result = self._submit("--wait", description=f"history-{index}")
            self.assertEqual(result.returncode, 0, result.stderr)
        # testhost 只有 2 个 light 槽：先全部占住，探针才会稳定留在队列里。
        # 否则执行器可能在取号回执和详情请求之间就把它认领掉，而 queue 段
        # 只对 queued 任务填充——Windows 执行机上偶发 KeyError 就是这个竞态。
        # 占位任务睡得久、断言完再取消：不靠它们恰好睡够几秒。
        try:
            self._start_blockers("eta-blocker")
            receipt = self._submit("--detach", description="eta-probe")
            self.assertEqual(receipt.returncode, 0, receipt.stderr)
            job_id = job_id_from(receipt.stdout)
            job = self._api(f"/api/jobs/{job_id}")
            self.assertEqual(job["status"], "queued", job)
            self.assertIsNotNone(job["queue"]["runtime_seconds"],
                                 f"queue={job['queue']}")
            self.assertGreaterEqual(job["queue"]["runtime_samples"], 3)
            self.assertIn("median of", receipt.stdout)
        finally:
            self._drain_running()
        self._wait_status(job_id, ("succeeded", "failed", "error"), timeout=60)

    # ------------------------------------------------------------ 幂等
    def test_idempotent_key_reuses_one_ticket(self):
        first = self._submit("--detach", "--idempotency-key", "e2e-idem-1",
                             description="idem")
        self.assertEqual(first.returncode, 0, first.stderr)
        first_id = job_id_from(first.stdout)
        second = self._submit("--detach", "--idempotency-key", "e2e-idem-1",
                              description="idem")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("already queued", second.stdout)
        self.assertEqual(job_id_from(second.stdout), first_id)
        self.assertIn("idempotency: replayed", second.stdout)
        self._wait_status(first_id, ("succeeded", "failed", "error"), timeout=60)

        jobs = self._api("/api/jobs?limit=200")["jobs"]
        self.assertEqual(sum(1 for job in jobs if job["description"] == "idem"), 1)

        # 脏工作区：每次 ct run 都会生成不同的快照 sha，重试仍必须复用。
        dirty_file = self.repo / "dirty-for-idem.txt"
        dirty_file.write_text("dirty", encoding="utf-8")
        try:
            dirty_first = self._submit("--detach", "--idempotency-key",
                                       "e2e-idem-dirty", description="idem-dirty")
            self.assertEqual(dirty_first.returncode, 0, dirty_first.stderr)
            dirty_second = self._submit("--detach", "--idempotency-key",
                                        "e2e-idem-dirty", description="idem-dirty")
            self.assertEqual(dirty_second.returncode, 0, dirty_second.stderr)
            self.assertEqual(job_id_from(dirty_first.stdout),
                             job_id_from(dirty_second.stdout))
            # 内容变了（tree hash 变了）：同一个 key 必须 409
            dirty_file.write_text("dirty-changed", encoding="utf-8")
            dirty_changed = self._submit(
                "--detach", "--idempotency-key", "e2e-idem-dirty",
                description="idem-dirty")
            self.assertEqual(dirty_changed.returncode, 2, dirty_changed.stdout)
            self.assertIn("different", dirty_changed.stderr)
        finally:
            dirty_file.unlink(missing_ok=True)

        # 干净树：换一个 commit（内容可能相同）也算新代码，同一 key 必须 409。
        head = git(self.repo, "rev-parse", "HEAD")
        try:
            git(self.repo, "commit", "--allow-empty", "-qm", "idem code bump")
            bumped = self._submit("--detach", "--idempotency-key",
                                  "e2e-idem-1", description="idem")
            self.assertEqual(bumped.returncode, 2, bumped.stdout)
            self.assertIn("different", bumped.stderr)
        finally:
            git(self.repo, "reset", "--hard", "-q", head)

        conflict = self._submit("--detach", "--idempotency-key", "e2e-idem-1",
                                description="idem-other")
        self.assertEqual(conflict.returncode, 2)
        self.assertIn("different", conflict.stderr)

    # ------------------------------------------------------------ 排队心跳
    def test_queue_hold_expires_without_heartbeat(self):
        try:
            self._start_blockers("hold-blocker")

            held = self._submit("--detach", "--hold-while-alive",
                                "--hold-timeout", "2s", description="hold-me")
            self.assertEqual(held.returncode, 0, held.stderr)
            held_id = job_id_from(held.stdout)
            self.assertIn("hold:", held.stdout)
            job = self._api(f"/api/jobs/{held_id}")
            self.assertEqual(job["hold_seconds"], 2)
            self.assertEqual(job["status"], "queued")

            expired = self._wait_status(held_id, ("cancelled",), timeout=30)
            self.assertEqual(expired["exit_code"], -2)
            self.assertIn("queue hold expired", expired["error"])
            shown = self._cli("show", held_id)
            self.assertIn("hold", shown.stdout)
        finally:
            self._drain_running()

    def test_ct_wait_heartbeats_a_held_ticket(self):
        waiter = None
        try:
            self._start_blockers("hb-blocker")

            held = self._submit("--detach", "--hold-while-alive",
                                "--hold-timeout", "6s", description="hb-hold")
            self.assertEqual(held.returncode, 0, held.stderr)
            held_id = job_id_from(held.stdout)

            waiter = subprocess.Popen(
                [sys.executable, "-m", "calltable", "cli", "wait",
                 "--config", str(self.config_path), held_id,
                 "--until", "done", "--timeout", "20s"],
                cwd=str(REPO_ROOT), env=self.env, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True)
            # 心跳间隔被压缩到 hold/3（<=2s），6s 的 hold 不应过期。
            time.sleep(8)
            self.assertEqual(self._api(f"/api/jobs/{held_id}")["status"],
                             "queued")
            # 心跳保住了号码；不用等它的 --timeout（退出码 75 由别的用例覆盖）。
            waiter.terminate()
            waiter.communicate(timeout=30)
        finally:
            if waiter is not None and waiter.poll() is None:
                waiter.terminate()
            self._drain_running()

    # ------------------------------------------------------------ 等待退出码
    def test_wait_until_started_and_local_timeout(self):
        try:
            result = self._submit("--detach", description="started-probe",
                                  command=["bash", "-c", "sleep 8"])
            self.assertEqual(result.returncode, 0, result.stderr)
            job_id = job_id_from(result.stdout)

            started = self._cli("wait", job_id, "--until", "started",
                                "--timeout", "60")
            self.assertEqual(started.returncode, 0, started.stderr)
            self.assertIn("[started]", started.stdout)
            self.assertEqual(self._api(f"/api/jobs/{job_id}")["status"],
                             "running")

            timed_out = self._cli("wait", job_id, "--until", "done",
                                  "--timeout", "1s")
            self.assertEqual(timed_out.returncode, 75, timed_out.stderr)
            self.assertIn("local wait timed out", timed_out.stderr)
        finally:
            self._drain_running()


if __name__ == "__main__":
    unittest.main()
