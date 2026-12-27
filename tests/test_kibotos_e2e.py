"""Kibotos provider 端到端：真实 hub 子进程 + 假控制面 HTTP 服务 + 假 ``curl``。

hub 用的是真正的 ``HttpKibotosAPI``。假控制面实现 Workspace 与 session 的几个接口；
假 ``curl`` 代替 HTTP/2 数据面：从 stdin 解出 Connect 请求帧，在本机运行真实的
``entrypoint.sh``，再回一帧 ``attached``。Pack 与自包含 Template 两种目录布局都按
``ct kibotos`` 生成的构建上下文摆放。不访问 Kibotos，不产生费用。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from calltable import kibotos_cli
from tests.test_e2e import free_port, git, job_id_from, tail

REPO_ROOT = Path(__file__).resolve().parents[1]
TOKEN = "kibotos-e2e-token"
API_KEY = "kb_e2e-api-key"
TS_KEY = "tskey-e2e-secret"

FAKE_CURL = r'''#!PYTHON
"""Fake data plane: run the entrypoint, answer one Connect frame, keep streaming."""
import json, os, struct, subprocess, sys, time
from pathlib import Path

state = Path("STATE")
args = sys.argv[1:]
config = Path(args[args.index("-K") + 1]).read_text()
raw = sys.stdin.buffer.read()
flag, size = struct.unpack(">BI", raw[:5])
request = json.loads(raw[5:5 + size])
workspace = args[-1].split("/kibotos.ctrl.v1.")[0].rsplit("/", 1)[1]
(state / f"{workspace}.curl.json").write_text(json.dumps(
    {"argv": args, "config": config, "env": request["environment"]}))
# A workspace starts with its own environment, not the hub's.
home = state / f"{workspace}.home"
home.mkdir()
env = {"PATH": "SHIM:" + os.environ["PATH"], "HOME": str(home), "LANG": "C.UTF-8",
       "TMPDIR": str(home), **json.loads((state / "guest-env.json").read_text()),
       **request["environment"]}
log = open(state / f"{workspace}.log", "w")
proc = subprocess.Popen(request["argv"], env=env, cwd=str(home), stdout=log,
                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                        start_new_session=True)
(state / f"{workspace}.pid").write_text(str(proc.pid))
data = json.dumps({"attached": {"pid": proc.pid, "execId": "e1"}}).encode()
sys.stdout.buffer.write(struct.pack(">BI", 0, len(data)) + data)
sys.stdout.buffer.flush()
code = proc.wait()
(state / f"{workspace}.exit").write_text(str(code))
'''

#: 假 tailscale：记下参数与环境；``tailscaled`` 一直跑到被 TERM。
FAKE_TAILSCALE = r'''#!/bin/sh
name=$(basename "$0")
printf '%s %s\n' "$name" "$*" >>"$FAKE_TS_LOG"
case "$name" in
tailscaled)
  env >"$FAKE_TS_LOG.env"
  trap 'echo stopped >>"$FAKE_TS_LOG"; exit 0' TERM
  while :; do sleep 0.1; done ;;
*)
  for arg in "$@"; do
    case "$arg" in --auth-key=file:*)
      printf 'key %s\n' "$(cat "${arg#--auth-key=file:}")" >>"$FAKE_TS_LOG" ;;
    esac
  done ;;
esac
'''


class FakeControlPlane:
    """``/v1/workspaces`` 的最小实现；``DELETE`` 会杀掉那台「机器」里的进程。"""

    def __init__(self, state: Path):
        self.state = state
        self.workspaces: dict[str, dict] = {}
        self.deleted: list[str] = []
        self.keys: dict[str, str] = {}
        self.bad_auth = 0
        self.lock = threading.Lock()
        plane = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size) or b"{}")
                if self.headers.get("Authorization") != f"Bearer {API_KEY}":
                    plane.bad_auth += 1
                with plane.lock:
                    status, value = plane.reply(
                        self.command, urllib.parse.urlsplit(self.path),
                        body, self.headers)
                data = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = handle_any

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reply(self, method, url, body, headers):
        parts = url.path.strip("/").split("/")[2:]
        if not parts:
            if method == "POST":
                key = headers["Idempotency-Key"]
                if key not in self.keys:
                    self.keys[key] = f"wks_{len(self.keys) + 1}"
                    self.workspaces[self.keys[key]] = {
                        "id": self.keys[key], "status": "creating", **body}
                return 201, self.workspaces[self.keys[key]]
            labels = {k[6:]: v for k, v in urllib.parse.parse_qsl(url.query)
                      if k.startswith("label.")}
            return 200, {"data": [ws for ws in self.workspaces.values()
                                  if labels.items() <= ws["labels"].items()]}
        workspace = self.workspaces.get(parts[0])
        if workspace is None:
            return 404, {"error": {"code": "not_found", "message": "gone"}}
        if method == "DELETE":
            del self.workspaces[parts[0]]
            self.deleted.append(parts[0])
            self.kill(parts[0])
            return 202, {}
        if parts[1:] == ["wait"]:
            workspace["status"] = "available"
        if parts[1:] == ["sessions"]:
            return 201, {"endpoint": f"{self.url}/data/{parts[0]}",
                         "credential": "data-plane-credential"}
        return 200, workspace

    def kill(self, workspace: str) -> None:
        try:
            pid = int((self.state / f"{workspace}.pid").read_text())
            os.killpg(pid, signal.SIGKILL)
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        for path in self.state.glob("*.pid"):
            self.kill(path.stem)
        self.server.shutdown()
        self.server.server_close()


@unittest.skipIf(os.name == "nt" or not shutil.which("sh"),
                 "the Kibotos entrypoint is a POSIX shell script")
class KibotosEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(tmp.cleanup)
        root = cls.root = Path(tmp.name).resolve()
        cls.state = root / "workspaces"
        cls.state.mkdir()
        cls.repo = root / "demo"
        cls.repo.mkdir()
        git(cls.repo, "init", "-q", "-b", "main")
        git(cls.repo, "config", "user.email", "e2e@example.com")
        git(cls.repo, "config", "user.name", "e2e")
        (cls.repo / "README.md").write_text("demo\n", encoding="utf-8")
        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-qm", "init")

        cls._install_layouts()
        shim = root / "shim"
        shim.mkdir()
        (shim / "python3").symlink_to(sys.executable)
        curl = root / "fake-curl"
        curl.write_text(FAKE_CURL.replace("PYTHON", sys.executable, 1)
                        .replace("STATE", str(cls.state))
                        .replace("SHIM", str(shim)), encoding="utf-8")
        curl.chmod(0o755)
        cls.ts_log = root / "tailscale.log"
        (cls.state / "guest-env.json").write_text(json.dumps({
            "CALLTABLE_ROOT": str(root / "opt" / "calltable"),
            "CALLTABLE_MIRROR_ROOT": str(root / "opt" / "calltable" / "mirrors"),
            "FAKE_TS_LOG": str(cls.ts_log)}), encoding="utf-8")

        cls.plane = FakeControlPlane(cls.state)
        cls.addClassCleanup(cls.plane.close)
        cls.port = free_port()
        common = {"api_url": cls.plane.url, "api_key_env": "E2E_KIBOTOS_KEY",
                  "curl": str(curl), "hub_url": f"http://127.0.0.1:{cls.port}",
                  "template": "kibotos-coding", "reconcile_interval": "1s",
                  "cleanup_grace": "1s",
                  # 花费按 4 位小数汇总，默认单价跑几秒会舍成 0。
                  "cpu_price": 0.001}
        profiles = root / "profiles"
        profiles.mkdir()
        for host in ("pack", "template"):
            (profiles / f"demo@{host}.json").write_text(json.dumps({
                "name": f"demo@{host}", "slot": "light", "timeout": "5m",
                "artifacts": ["out/*"]}), encoding="utf-8")
        cls.config_path = root / "config.json"
        cls.config_path.write_text(json.dumps({
            "token": TOKEN, "data_dir": str(root / "data"),
            "profiles_dir": str(profiles),
            "hub_url": f"http://127.0.0.1:{cls.port}",
            "hub_bind": "127.0.0.1", "hub_port": cls.port,
            "janitor_interval": 0.3, "use_systemd": False,
            "hosts": {
                "pack": {"slots": {"light": 2}, "provider": "kibotos", "kibotos": {
                    **common, "exec_pack": "calltable-exec",
                    "entrypoint": str(cls.pack_entry)}},
                "template": {"slots": {"light": 2}, "provider": "kibotos",
                             "kibotos": {**common,
                                         "entrypoint": str(cls.template_entry)}},
            }}, indent=2), encoding="utf-8")

        cls.env = {**os.environ, "PYTHONPATH": str(REPO_ROOT),
                   "PYTHONUNBUFFERED": "1", "E2E_KIBOTOS_KEY": API_KEY}
        cls.env.pop("TS_AUTHKEY", None)
        cls.hub_log = (root / "hub.log").open("w", encoding="utf-8")
        cls.addClassCleanup(cls.hub_log.close)
        cls.hub = subprocess.Popen(
            [sys.executable, "-m", "calltable", "hub", "--config",
             str(cls.config_path)], cwd=str(REPO_ROOT), env=cls.env,
            stdout=cls.hub_log, stderr=subprocess.STDOUT)
        cls.addClassCleanup(cls._stop_hub)
        deadline = time.time() + 30
        while True:
            try:
                cls._api("/api/health")
                break
            except OSError:
                if cls.hub.poll() is not None or time.time() > deadline:
                    raise RuntimeError("hub did not start:\n"
                                       + tail(root / "hub.log")) from None
                time.sleep(0.2)

    @classmethod
    def _install_layouts(cls):
        """照两份 Containerfile 的 COPY 摆文件；Pack 是只读挂载。"""
        pack = cls.root / "opt" / "kibotos" / "packs" / "calltable-exec"
        context = kibotos_cli.write_context(
            kibotos_cli.render_pack("calltable-exec"), cls.root / "pack-context")
        shutil.copytree(context / "calltable", pack / "calltable")
        (pack / "bin").mkdir()
        cls.pack_entry = pack / "bin" / "calltable-kibotos-entrypoint"
        shutil.copy2(context / "entrypoint.sh", cls.pack_entry)
        for name in ("tailscale", "tailscaled"):
            (pack / "bin" / name).write_text(FAKE_TAILSCALE, encoding="utf-8")
            (pack / "bin" / name).chmod(0o755)
        paths = [pack, *pack.rglob("*")]
        for path in paths:
            path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)
        cls.addClassCleanup(lambda: [path.chmod(0o755) for path in paths])

        context = kibotos_cli.write_context(
            kibotos_cli.render_template({}), cls.root / "template-context")
        opt = cls.root / "opt" / "calltable"
        shutil.copytree(context / "calltable", opt / "calltable")
        (opt / "mirrors").mkdir()
        cls.template_entry = (cls.root / "usr" / "local" / "bin"
                              / "calltable-kibotos-entrypoint")
        cls.template_entry.parent.mkdir(parents=True)
        shutil.copy2(context / "entrypoint.sh", cls.template_entry)

    @classmethod
    def _stop_hub(cls):
        cls.hub.terminate()
        try:
            cls.hub.wait(timeout=15)
        except subprocess.TimeoutExpired:
            cls.hub.kill()
            cls.hub.wait()

    @classmethod
    def _api(cls, path, method="GET", raw=False):
        request = urllib.request.Request(
            f"http://127.0.0.1:{cls.port}{path}", method=method,
            data=b"{}" if method == "POST" else None,
            headers={"Authorization": f"Bearer {TOKEN}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as resp:
            data = resp.read()
            return data if raw else json.loads(data or b"null")

    # ------------------------------------------------------------ helpers
    def _diagnostics(self) -> str:
        logs = [f"hub log:\n{tail(self.root / 'hub.log')}"]
        logs += [f"{log.name}:\n{tail(log)}" for log in sorted(self.state.glob("*.log"))]
        return "\n".join(logs)

    def _until(self, check, what, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = check()
            if value:
                return value
            time.sleep(0.2)
        self.fail(f"timed out waiting for {what}\n{self._diagnostics()}")

    def _submit(self, host, script, *extra, wait=True):
        result = subprocess.run(
            [sys.executable, "-m", "calltable", "cli", "run", "--config",
             str(self.config_path), "--host", host, "--project", "demo", "--repo",
             str(self.repo), "--wait" if wait else "--detach", "--description",
             "kibotos e2e", "--timeout", "3m", *extra, "--",
             sys.executable, "-c", script],
            cwd=str(REPO_ROOT), env=self.env, capture_output=True, text=True,
            timeout=240)
        return result, job_id_from(result.stdout)

    def _workspace_of(self, job_id):
        return self.plane.keys.get(f"ct-ws-{job_id}", "")

    def _wait_deleted(self, job_id):
        workspace = self._workspace_of(job_id)
        self.assertTrue(workspace, self._diagnostics())
        self._until(lambda: workspace in self.plane.deleted,
                    f"DELETE of {workspace}")
        return workspace

    def _wait_started(self, job_id):
        self._until(lambda: b"job started" in self._api(
            f"/api/jobs/{job_id}/logs?offset=0", raw=True), "the job to start")

    def _check_layout(self, host):
        script = (
            "import os, pathlib, signal, subprocess\n"
            "print('hello from', os.environ['CALLTABLE_HOST'])\n"
            "print(open('README.md').read().strip())\n"
            "print('secrets:', [k for k in ('CALLTABLE_TOKEN', 'TS_AUTHKEY',"
            " 'CALLTABLE_GIT_TOKEN') if k in os.environ])\n"
            "print('sigint default:', signal.getsignal(signal.SIGINT)"
            " is signal.default_int_handler)\n"
            "git = lambda *a: subprocess.run(['git', *a], check=True,"
            " capture_output=True, text=True).stdout.strip()\n"
            "git('init', '-q', 'scratch')\n"
            "git('-C', 'scratch', 'commit', '-q', '--allow-empty', '-m', 'x')\n"
            "print('git:', git('-C', 'scratch', 'log', '-1', '--format=%an'),"
            " git('-C', 'scratch', 'branch', '--show-current'))\n"
            "pathlib.Path('out').mkdir()\n"
            "pathlib.Path('out/result.txt').write_text('artifact body')\n")
        result, job_id = self._submit(host, script)
        detail = result.stdout + result.stderr + self._diagnostics()
        self.assertEqual(result.returncode, 0, detail)
        for line in (f"hello from {host}", "demo", "secrets: []",
                     "sigint default: True", "git: calltable kibotos main"):
            self.assertIn(line, result.stdout, detail)
        self.assertEqual(self._api(f"/api/jobs/{job_id}/artifacts/"
                                   "out%2Fresult.txt", raw=True), b"artifact body")
        workspace = self._wait_deleted(job_id)
        self._until(lambda: self._api("/api/providers?provider=kibotos")
                    ["hosts"][host]["active_executions"] == 0, "the record to close")
        info = self._api("/api/providers")["hosts"][host]
        self.assertGreater(info["month_spend_usd"], 0)
        self.assertEqual(self.plane.bad_auth, 0)

        # 密钥只经配置文件与 stdin 交给 curl，不进 argv，也不进 hub 日志。
        call = json.loads((self.state / f"{workspace}.curl.json").read_text())
        self.assertIn("data-plane-credential", call["config"])
        self.assertEqual(call["env"]["CALLTABLE_TOKEN"], TOKEN)
        exposed = " ".join(call["argv"]) + tail(self.root / "hub.log")
        for secret in ("data-plane-credential", TOKEN, API_KEY):
            self.assertNotIn(secret, exposed)
        return workspace

    # ------------------------------------------------------------ 用例
    def test_pack_layout(self):
        workspace = self._check_layout("pack")
        home = self.state / f"{workspace}.home"
        # 没有可写的预置镜像时用主目录，不用 tmpfs。
        self.assertTrue((home / "calltable-work").is_dir())

    def test_template_layout_uses_the_baked_mirrors(self):
        self._check_layout("template")
        self.assertTrue((self.root / "opt/calltable/mirrors/demo.git").is_dir(),
                        self._diagnostics())

    def test_failed_job_exit_code_and_state_cleanup(self):
        result, job_id = self._submit("pack", "raise SystemExit(7)")
        self.assertEqual(result.returncode, 7, self._diagnostics())
        self.assertEqual(self._api(f"/api/jobs/{job_id}")["status"], "failed")
        workspace = self._wait_deleted(job_id)
        self.assertEqual(list((self.state / f"{workspace}.home")
                              .glob("calltable-state.*")), [])

    def test_cancel_deletes_the_workspace(self):
        _, job_id = self._submit(
            "pack", "import time; print('job started', flush=True); time.sleep(120)",
            wait=False)
        self._wait_started(job_id)
        self._api(f"/api/jobs/{job_id}/cancel", method="POST")
        self._until(lambda: self._api(f"/api/jobs/{job_id}")["status"] == "cancelled",
                    "the cancellation")
        self._wait_deleted(job_id)

    def test_superseded_job_deletes_its_workspace(self):
        key = ("--supersede-key", "demo-pr-1", "--supersede", "all")
        _, first = self._submit(
            "template",
            "import time; print('job started', flush=True); time.sleep(120)",
            *key, wait=False)
        self._wait_started(first)
        result, second = self._submit("template", "print('newer')", *key)
        self.assertEqual(result.returncode, 0,
                         result.stdout + result.stderr + self._diagnostics())
        self._until(lambda: self._api(f"/api/jobs/{first}")["status"]
                    not in ("queued", "running"), "the first job to end")
        self.assertNotEqual(self._wait_deleted(first), self._wait_deleted(second))

    # ------------------------------------------------------------ 只跑入口脚本
    def _entry(self, entry, **extra):
        home = Path(tempfile.mkdtemp(dir=self.root))
        guest = json.loads((self.state / "guest-env.json").read_text())
        env = {"PATH": f"{self.root / 'shim'}:{os.environ['PATH']}",
               "HOME": str(home), "TMPDIR": str(home), **guest,
               "CALLTABLE_JOB_ID": "no-such-job", "CALLTABLE_TOKEN": TOKEN,
               "CALLTABLE_HUB_URL": f"http://127.0.0.1:{self.port}", **extra}
        result = subprocess.run([str(entry)], env=env, cwd=str(home),
                                capture_output=True, text=True, timeout=120)
        return home, result

    def test_tailscale_comes_from_the_pack_and_never_shows_the_key(self):
        # 连不上假代理，执行器会失败；这里只看 tailscale 的启动与收尾。
        root = self.root / "fake-package"
        (root / "bin").mkdir(parents=True)
        (root / "calltable").mkdir()
        (root / "calltable" / "__main__.py").write_text(
            "import json, os, sys\n"
            "config = json.load(open(sys.argv[sys.argv.index('--config') + 1]))\n"
            "print(json.dumps([config, 'TS_AUTHKEY' in os.environ]))\n"
            "sys.exit(9)\n", encoding="utf-8")
        entry = root / "bin" / "calltable-kibotos-entrypoint"
        shutil.copy2(self.template_entry, entry)
        for name in ("tailscale", "tailscaled"):
            (root / "bin" / name).write_text(FAKE_TAILSCALE, encoding="utf-8")
            (root / "bin" / name).chmod(0o755)
        home, result = self._entry(entry, TS_AUTHKEY=TS_KEY)
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        config, leaked = json.loads(result.stdout.splitlines()[-1])
        self.assertFalse(leaked)
        self.assertEqual((config["hub_proxy"], config["token"], config["max_jobs"]),
                         ("http://127.0.0.1:1055", "", 1))
        log = self.ts_log.read_text()
        self.assertIn(f"key {TS_KEY}\n", log)
        self.assertEqual(log.count(TS_KEY), 1)  # 只在密钥文件里，不在 argv
        self.assertIn("--tun=userspace-networking --state=mem:", log)
        self.assertIn("--hostname=ct-kibotos-no-such-job", log)
        self.assertTrue(log.endswith("stopped\n"), log)
        daemon_env = Path(f"{self.ts_log}.env").read_text()
        self.assertNotIn(TS_KEY, daemon_env)
        self.assertNotIn(TOKEN, daemon_env)
        self.assertEqual(list(home.glob("calltable-state.*")), [])

    def test_term_reaches_the_executor_and_state_is_removed(self):
        root = self.root / "slow-package"
        (root / "bin").mkdir(parents=True)
        (root / "calltable").mkdir()
        (root / "calltable" / "__main__.py").write_text(
            "import signal, sys, time\n"
            "def stop(*_):\n"
            "    time.sleep(0.5); print('drained', flush=True); sys.exit(6)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "print('up', flush=True)\n"
            "time.sleep(60)\n", encoding="utf-8")
        entry = root / "bin" / "entry"
        shutil.copy2(self.template_entry, entry)
        # 从含有 calltable/ 的目录启动，也不能用错包。
        env = {"PATH": f"{self.root / 'shim'}:{os.environ['PATH']}",
               "HOME": str(root), "TMPDIR": str(root), "CALLTABLE_JOB_ID": "j",
               "CALLTABLE_TOKEN": TOKEN, "CALLTABLE_HUB_URL": "http://127.0.0.1:1"}
        with subprocess.Popen([str(entry)], env=env, cwd=str(REPO_ROOT),
                              stdout=subprocess.PIPE, text=True) as proc:
            self.assertEqual(proc.stdout.readline(), "up\n")
            self.assertEqual(len(list(root.glob("calltable-state.*"))), 1)
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.stdout.read(), "drained\n")
            self.assertEqual(proc.wait(30), 6)
        self.assertEqual(list(root.glob("calltable-state.*")), [])

    def test_missing_package_is_explained(self):
        _, result = self._entry(self.template_entry, CALLTABLE_ROOT="/nonexistent")
        self.assertEqual(result.returncode, 4)
        self.assertIn("no calltable package in /nonexistent", result.stderr)


if __name__ == "__main__":
    unittest.main()
