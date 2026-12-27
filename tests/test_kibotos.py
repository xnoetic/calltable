"""``provider: kibotos``：配置、传输层（本地 HTTP 服务 / 假 curl）与编排。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from calltable import gitrelay, kibotos
from calltable.hub import CAPABILITIES, Hub
from calltable.kibotos import (HttpKibotosAPI, KibotosAPI, KibotosDriver,
                               KibotosError, KibotosSettings, label_value,
                               parse_selector, resolve_packs, workspace_detail,
                               workspace_payload)
from calltable.profiles import Profile
from tests.helpers import make_config

API_KEY = "kb_api-key-secret"
CREDENTIAL = 'cred"with\\quotes'
HUB_URL = "http://100.64.0.10:8091"
JOB = {"id": "job-1", "project": "webapp", "slot": "light", "host": "kb"}


def settings(**raw) -> KibotosSettings:
    raw.setdefault("api_key", API_KEY)
    raw.setdefault("template", "kibotos-coding")
    raw.setdefault("hub_url", HUB_URL)
    return KibotosSettings.from_host("kb", raw)


def frame(value, flag=0) -> bytes:
    data = json.dumps(value).encode()
    return struct.pack(">BI", flag, len(data)) + data


class SettingsTests(unittest.TestCase):
    def test_hub_url_is_required(self):
        with self.assertRaisesRegex(ValueError, "hub_url is required"):
            KibotosSettings.from_host("kb", {})
        self.assertEqual(KibotosSettings.from_host("kb", {}, hub_url=HUB_URL).hub_url,
                         HUB_URL)

    def test_defaults(self):
        parsed = settings()
        self.assertEqual((parsed.cleanup_delay(), parsed.reconcile_interval,
                          parsed.monthly_budget_usd), (10, 30, 120.0))
        self.assertEqual(parsed.slot_resources("light"), (2, 4.0, 10.0))
        self.assertEqual(parsed.slot_resources("other"), (2, 4.0, 10.0))
        self.assertIsNone(settings(monthly_budget_usd=None).monthly_budget_usd)

    def test_api_url_must_be_https_except_loopback(self):
        settings(api_url="http://127.0.0.1:1/")
        for url in ("http://api.example.com", "ftp://x", "https://u:p@example.com",
                    "https://example.com/?a=1", "https://exa mple.com"):
            with self.subTest(url), self.assertRaises(ValueError):
                settings(api_url=url)

    def test_bad_values(self):
        for raw in ({"on_budget_exceeded": "stop"},
                    {"resources": {"light": {"cpu": 1.5}}},
                    {"resources": {"light": {"cpu": 0}}},
                    {"resources": {"light": {"memory": "64Mi"}}},
                    {"network": {"rules": []}}, {"entrypoint": ""},
                    {"template": {"id": "t", "tag": "a", "revision": "b"}},
                    {"exec_pack": {"tag": "a"}}):
            with self.subTest(raw), self.assertRaises(ValueError):
                settings(**raw)

    def test_secret_pasted_into_env_field_is_not_echoed(self):
        with self.assertRaises(ValueError) as ctx:
            settings(api_key_env="kb_pasted-secret")
        self.assertNotIn("pasted", str(ctx.exception))

    def test_secrets_come_from_the_environment_and_stay_out_of_repr(self):
        parsed = settings(api_key="", api_key_env="MY_KEY", hub_token="hub-secret",
                          tailscale_authkey="ts-secret", git_token="git-secret")
        self.assertEqual(parsed.api_key, "")
        with mock.patch.dict(os.environ, {"MY_KEY": "late"}):
            self.assertEqual(parsed.api_key, "late")
        self.assertNotIn("secret", repr(parsed))

    def test_cost(self):
        parsed = settings()
        self.assertAlmostEqual(parsed.cost(3600, 2, 4, 10), 2 * .0010 + 4 * .0008)
        self.assertAlmostEqual(parsed.cost(720 * 3600, 0, 0, 20), 0.4)
        self.assertAlmostEqual(parsed.cost(0, 3600, 0), 0.001)


class PayloadTests(unittest.TestCase):
    def test_payload(self):
        payload = workspace_payload(
            settings(zone="nrt-1", exec_pack="exec"), JOB,
            {"packs": [{"id": "desk", "tag": "v1"}],
             "network": {"mode": "deny_all"}}, 900)
        self.assertEqual(payload["template"], {"id": "kibotos-coding"})
        self.assertEqual(payload["resources"],
                         {"vcpus": 2, "memory_mib": 4096, "disk_mib": 10240})
        self.assertEqual(payload["timeout"], {"seconds": 900, "action": "delete"})
        self.assertEqual(payload["packs"], [{"id": "exec"},
                                            {"id": "desk", "tag": "v1"}])
        self.assertEqual(payload["network"], {"mode": "deny_all"})
        self.assertEqual(payload["zone"], "nrt-1")
        self.assertEqual(payload["labels"]["calltable.job"], "job-1")

    def test_optional_fields_are_left_out(self):
        payload = workspace_payload(settings(), JOB, {}, 900)
        self.assertEqual(set(payload), {"template", "resources", "timeout", "labels"})

    def test_labels(self):
        self.assertEqual(label_value("My App/测试"), "My-App")
        self.assertEqual(label_value("测试"), "x")
        self.assertEqual(label_value("a" * 62 + "--b"), "a" * 62)

    def test_packs(self):
        host = settings(exec_pack="exec")
        self.assertEqual(resolve_packs(host, {"use_exec_pack": False}), [])
        self.assertEqual(
            resolve_packs(host, {"packs": ["a", {"id": "exec", "revision": "r"}]}),
            [{"id": "exec", "revision": "r"}, {"id": "a"}])
        with self.assertRaisesRegex(ValueError, "at most 4"):
            resolve_packs(host, {"packs": ["a", "b", "c", "d"]})
        self.assertEqual(len(resolve_packs(host, {"packs": ["a", "b", "c"]})), 4)

    def test_template_falls_back_and_is_required(self):
        self.assertEqual(workspace_payload(settings(), JOB, {"template": {
            "id": "t", "revision": "r"}}, 60)["template"], {"id": "t", "revision": "r"})
        with self.assertRaisesRegex(ValueError, "no kibotos template"):
            workspace_payload(settings(template=""), JOB, {}, 60)

    def test_selector(self):
        self.assertIsNone(parse_selector("", "x"))
        with self.assertRaisesRegex(ValueError, "unknown fields: tagg"):
            parse_selector({"id": "a", "tagg": "b"}, "x")

    def test_detail(self):
        text = workspace_detail({
            "status": "stopped",
            "failure": {"code": "boot_failed", "message": "no\nluck"},
            "last_stop": {"cause": "host_memory_exhausted", "message": "m"},
            "guest_observation": {"memory_kill_count": 2,
                                  "memory_condition": "saturated"},
            "storage_observations": [{"target": "writable_layer"}]})
        for part in ("status=stopped", "failure=boot_failed: no luck",
                     "host_memory_exhausted", "2 process(es) killed",
                     "memory saturated", "writable_layer"):
            self.assertIn(part, text)
        self.assertEqual(workspace_detail({"status": "stopped", "failure": None,
                                           "last_stop": None}), "status=stopped")


class ControlPlaneTests(unittest.TestCase):
    """真实本地 HTTP 服务；``self.replies`` 依次给出 (状态码, 响应体, 头)。"""

    def setUp(self):
        self.replies: list = []
        self.seen: list[dict] = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self):
                size = int(self.headers.get("Content-Length") or 0)
                test.seen.append({
                    "method": self.command, "path": self.path,
                    "headers": dict(self.headers), "body": self.rfile.read(size)})
                status, body, headers = (*test.replies.pop(0), {})[:3]
                if status == 0:  # 不回应就断开：结果不明
                    self.close_connection = True
                    return
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = reply

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        self.settings = settings(api_url=self.url)
        self.api = HttpKibotosAPI(retry_delays=(0.0, 0.0))

    def wait(self, **kwargs):
        return self.api.wait_workspace(
            self.settings, "wks_1", statuses=("available", "failed"),
            **{"timeout": 10, "is_closing": lambda: False, **kwargs})

    def test_create(self):
        self.replies = [(202, {"id": "wks_1"})]
        self.assertEqual(self.api.create_workspace(
            self.settings, {"a": 1}, idempotency_key="k")["id"], "wks_1")
        request = self.seen[0]
        self.assertEqual((request["method"], request["path"]),
                         ("POST", "/v1/workspaces"))
        self.assertEqual(request["headers"]["Authorization"], f"Bearer {API_KEY}")
        self.assertEqual(request["headers"]["Idempotency-Key"], "k")
        self.assertEqual(json.loads(request["body"]), {"a": 1})

    def test_unknown_outcome_is_retried_with_the_same_key(self):
        self.replies = [(0, {}), (503, {"error": {"code": "outcome_unknown"}}),
                        (202, {"id": "wks_1"})]
        self.api.create_workspace(self.settings, {}, idempotency_key="k")
        self.assertEqual([r["headers"]["Idempotency-Key"] for r in self.seen],
                         ["k"] * 3)

    def test_unknown_outcome_is_reported(self):
        self.replies = [(503, {}), (503, {}), (503, {})]
        with self.assertRaises(KibotosError) as ctx:
            self.api.create_workspace(self.settings, {}, idempotency_key="k")
        self.assertTrue(ctx.exception.maybe_created)
        # 第一次可能已经建出来，第二次被明确拒绝也不能当成没建。
        self.replies = [(503, {}), (409, {})]
        with self.assertRaises(KibotosError) as ctx:
            self.api.create_workspace(self.settings, {}, idempotency_key="k")
        self.assertTrue(ctx.exception.maybe_created)

    def test_rejection_is_definite_and_explained(self):
        self.replies = [(422, {"error": {
            "code": "quota_exceeded", "message": "too many", "request_id": "req_1"}})]
        with self.assertRaises(KibotosError) as ctx:
            self.api.create_workspace(self.settings, {}, idempotency_key="k")
        self.assertFalse(ctx.exception.maybe_created)
        self.assertEqual(str(ctx.exception), "create workspace: HTTP 422 "
                         "quota_exceeded: too many (request_id req_1)")
        self.assertNotIn(API_KEY, str(ctx.exception))

    def test_refused_connection_is_definite(self):
        closed = settings(api_url="http://127.0.0.1:1")
        with self.assertRaises(KibotosError) as ctx:
            self.api.create_workspace(closed, {}, idempotency_key="k")
        self.assertFalse(ctx.exception.maybe_created)

    def test_redirects_are_not_followed(self):
        for status in (302, 307, 308):
            self.seen.clear()
            self.replies = [(status, {}, {"Location": self.url + "/elsewhere"})]
            with self.assertRaises(KibotosError) as ctx:
                self.api.get_workspace(self.settings, "wks_1")
            self.assertEqual(ctx.exception.status, status)
            self.assertEqual(len(self.seen), 1)

    def test_missing_key(self):
        with self.assertRaisesRegex(KibotosError, "no API key"):
            self.api.get_workspace(settings(api_url=self.url, api_key="",
                                            api_key_env="NOT_SET_ANYWHERE"), "w")
        self.assertEqual(self.seen, [])

    def test_wait(self):
        self.replies = [(408, {"error": {"code": "wait_timeout"}}), (502, b"<html>"),
                        (200, {"id": "wks_1", "status": "available"})]
        self.assertEqual(self.wait()["status"], "available")
        parts = urllib.parse.urlsplit(self.seen[0]["path"])
        self.assertEqual(parts.path, "/v1/workspaces/wks_1/wait")
        query = urllib.parse.parse_qs(parts.query)
        self.assertEqual(query["status"], ["available", "failed"])
        self.assertLessEqual(int(query["timeout"][0]), 60)

    def test_wait_returns_the_workspace_of_an_unexpected_status(self):
        self.replies = [(409, {"error": {"code": "unexpected_status", "details": {
            "workspace": {"id": "wks_1", "status": "stopped"}}}})]
        self.assertEqual(self.wait()["status"], "stopped")

    def test_wait_gives_up(self):
        with self.assertRaisesRegex(KibotosError, "shutting down"):
            self.wait(is_closing=lambda: True)
        with self.assertRaisesRegex(KibotosError, "not ready within 0s"):
            self.wait(timeout=0)
        self.replies = [(404, {})]
        with self.assertRaises(KibotosError):
            self.wait()

    def test_get_and_delete(self):
        self.replies = [(404, {}), (202, {}), (204, b""), (404, {})]
        self.assertIsNone(self.api.get_workspace(self.settings, "wks_1"))
        for _ in range(3):
            self.api.delete_workspace(self.settings, "wks_1")
        self.assertEqual(self.seen[-1]["method"], "DELETE")
        for status in (401, 403, 409, 503):
            self.replies = [(status, {})]
            with self.subTest(status), self.assertRaises(KibotosError):
                self.api.delete_workspace(self.settings, "wks_1")

    def test_session(self):
        self.replies = [(201, {"endpoint": "e", "credential": "c"})]
        self.api.create_session(self.settings, "wks/1", idempotency_key="s")
        self.assertEqual(self.seen[0]["path"], "/v1/workspaces/wks%2F1/sessions")
        self.assertEqual(self.seen[0]["body"], b"{}")

    def test_list(self):
        self.replies = [(200, {"data": [], "next_page_token": "p2"}),
                        (200, {"data": [{"id": "wks_1"}], "next_page_token": None,
                               "unavailable_zones": ["z"]})]
        self.assertEqual(self.api.list_workspaces(
            self.settings, labels={"calltable.job": "j"}), [{"id": "wks_1"}])
        self.assertIn("label.calltable.job=j", self.seen[0]["path"])
        self.assertIn("page_token=p2", self.seen[1]["path"])
        self.replies = [(200, {"data": [], "unavailable_zones": ["nrt-1"]})]
        with self.assertRaisesRegex(KibotosError, "zones unavailable: nrt-1"):
            self.api.list_workspaces(self.settings, labels={})


FAKE_CURL = r'''
import json, os, sys, time
root = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
plan = json.load(open(os.path.join(root, "plan.json")))
config = argv[argv.index("-K") + 1]
seen = {"argv": argv, "config": open(config).read(),
        "mode": os.stat(config).st_mode & 0o777, "pid": os.getpid(),
        "dir": os.path.dirname(config)}
body = sys.stdin.buffer.read()
seen["body"] = body.hex()
json.dump(seen, open(os.path.join(root, "seen.json"), "w"))
sys.stdout.buffer.write(bytes.fromhex(plan["out"]))
sys.stdout.buffer.flush()
time.sleep(plan.get("sleep", 0))
with open(argv[argv.index("-D") + 1], "w") as handle:
    handle.write("HTTP/2 %d \r\n\r\n" % plan.get("status", 200))
sys.stderr.write(plan.get("err", ""))
sys.exit(plan.get("exit", 0))
'''


@unittest.skipIf(os.name == "nt", "假 curl 是带 shebang 的脚本")
class DataPlaneTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        curl = self.root / "curl"
        curl.write_text(f"#!{sys.executable}\n{FAKE_CURL}", encoding="utf-8")
        curl.chmod(0o755)
        self.settings = settings(curl=str(curl))

    def start(self, out=b"", *, timeout=15.0, endpoint="https://ws.example.com/x/",
              **plan):
        (self.root / "plan.json").write_text(json.dumps({"out": out.hex(), **plan}))
        try:
            return HttpKibotosAPI().start_process(
                self.settings, endpoint, CREDENTIAL, argv=["entry"],
                env={"CALLTABLE_TOKEN": "hub-secret", "TS_AUTHKEY": "ts-secret"},
                user="dev", timeout=timeout)
        finally:
            path = self.root / "seen.json"
            self.seen = json.loads(path.read_text()) if path.exists() else {}

    def test_attached(self):
        started = time.monotonic()
        got = self.start(frame({"keepalive": {}})
                         + frame({"attached": {"pid": 7, "execId": "ab"}}), sleep=60)
        self.assertEqual(got, {"pid": 7, "execId": "ab"})
        self.assertLess(time.monotonic() - started, 15)
        with self.assertRaises(ProcessLookupError):
            os.kill(self.seen["pid"], 0)
        self.assertFalse(Path(self.seen["dir"]).exists())

        argv = " ".join(self.seen["argv"])
        for secret in (CREDENTIAL, "hub-secret", "ts-secret", API_KEY):
            self.assertNotIn(secret, argv)
        self.assertEqual(self.seen["argv"][0], "-q")
        self.assertEqual(self.seen["argv"][-1],
                         "https://ws.example.com/x/kibotos.ctrl.v1.ProcessService/Start")
        self.assertIn("=https", self.seen["argv"])
        self.assertEqual(self.seen["mode"], 0o600)
        self.assertIn(r'Bearer cred\"with\\quotes"', self.seen["config"])
        body = bytes.fromhex(self.seen["body"])
        flag, size = struct.unpack(">BI", body[:5])
        self.assertEqual((flag, size), (0, len(body) - 5))
        self.assertEqual(json.loads(body[5:]), {
            "argv": ["entry"], "user": "dev", "pipe": {},
            "environment": {"CALLTABLE_TOKEN": "hub-secret",
                            "TS_AUTHKEY": "ts-secret"}})

    def assert_fails(self, pattern, *args, **kwargs):
        with self.assertRaisesRegex(KibotosError, pattern) as ctx:
            self.start(*args, **kwargs)
        self.assertNotIn("secret", str(ctx.exception))

    def test_failures(self):
        self.assert_fails("exited at once.*127", frame({"exited": {"exitCode": 127}}))
        self.assert_fails("not_found: no such file", frame(
            {"error": {"code": "not_found", "message": "no such file"}}, 2))
        self.assert_fails("stream ended", frame({}, 2))
        self.assert_fails("HTTP 401 unauthenticated: expired", json.dumps(
            {"code": "unauthenticated", "message": "expired"}).encode(), status=401)
        self.assert_fails("HTTP 502", b"<html>bad gateway</html>", status=502)
        self.assert_fails("HTTP 503", b"", status=503)
        self.assert_fails("could not resolve", b"", err="could not resolve", exit=6)
        self.assert_fails("oversized frame", struct.pack(">BI", 0, 1 << 30))
        self.assert_fails("unreadable frame", struct.pack(">BI", 0, 3) + b"abc")

    def test_timeout_kills_curl(self):
        self.assert_fails("no confirmation within 2s", b"", sleep=60, timeout=2)
        with self.assertRaises(ProcessLookupError):
            os.kill(self.seen["pid"], 0)

    def test_credential_is_only_sent_to_https(self):
        self.assert_fails("must use https", endpoint="http://ws.example.com")
        self.assertEqual(self.seen, {})

    def test_missing_curl(self):
        self.settings.curl = str(self.root / "nope")
        self.assert_fails("curl failed to start")


NODE_SERVER = r"""
const http2 = require('http2');
const server = http2.createServer();
server.on('stream', (stream, headers) => {
  const chunks = [];
  stream.on('data', (c) => chunks.push(c));
  stream.on('error', () => {});
  stream.on('end', () => {
    const body = Buffer.concat(chunks);
    const info = { path: headers[':path'], auth: headers.authorization,
      type: headers['content-type'], version: headers['connect-protocol-version'],
      message: JSON.parse(body.subarray(5).toString()) };
    console.log(JSON.stringify(info));
    if (info.message.argv[0] === 'deny') {
      stream.respond({ ':status': 401, 'content-type': 'application/json' });
      stream.end(JSON.stringify({ code: 'unauthenticated' }));
      return;
    }
    stream.respond({ ':status': 200, 'content-type': 'application/connect+json' });
    const data = Buffer.from(JSON.stringify({ attached: { pid: 1, execId: 'x' } }));
    const head = Buffer.alloc(5);
    head.writeUInt32BE(data.length, 1);
    stream.write(Buffer.concat([head, data]));  // 流保持打开
  });
});
server.listen(0, '127.0.0.1', () => console.log(server.address().port));
"""


def _curl_has_http2() -> bool:
    try:
        out = subprocess.run(["curl", "-q", "--version"], capture_output=True,
                             text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "HTTP2" in out


@unittest.skipUnless(shutil.which("node") and _curl_has_http2(),
                     "需要 node 和支持 HTTP/2 的 curl")
class RealCurlTests(unittest.TestCase):
    """真 curl 对本地 HTTP/2 服务：参数、流式读取和断开都按真实行为走。"""

    def test_round_trip(self):
        server = subprocess.Popen([shutil.which("node"), "-e", NODE_SERVER],
                                  stdout=subprocess.PIPE, text=True, encoding="utf-8")
        self.addCleanup(server.stdout.close)
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        endpoint = f"http://127.0.0.1:{int(server.stdout.readline())}"
        api = HttpKibotosAPI()
        self.assertEqual(api.start_process(
            settings(), endpoint, CREDENTIAL, argv=["entry"], env={"A": "测"},
            timeout=20), {"pid": 1, "execId": "x"})
        info = json.loads(server.stdout.readline())
        self.assertEqual(info["path"], "/kibotos.ctrl.v1.ProcessService/Start")
        self.assertEqual(info["auth"], f"Bearer {CREDENTIAL}")
        self.assertEqual((info["type"], info["version"]),
                         ("application/connect+json", "1"))
        self.assertEqual(info["message"]["environment"], {"A": "测"})
        with self.assertRaisesRegex(KibotosError, "HTTP 401 unauthenticated"):
            api.start_process(settings(), endpoint, CREDENTIAL, argv=["deny"],
                              env={}, timeout=20)


class FakeAPI(KibotosAPI):
    """内存里的 Kibotos：建出来的 Workspace 一直在，直到被 DELETE。"""

    def __init__(self):
        self.workspaces: dict[str, dict] = {}
        self.payloads: list[dict] = []
        self.keys: list[str] = []
        self.started: list[dict] = []
        self.deleted: list[str] = []
        self.ready_status = "available"
        self.create_error: Exception | None = None
        self.start_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.on_start = None

    def create_workspace(self, settings, payload, *, idempotency_key,
                         is_closing=lambda: False):
        self.payloads.append(payload)
        self.keys.append(idempotency_key)
        ws = {"id": f"wks_{len(self.payloads)}", "status": "creating",
              "labels": payload["labels"]}
        self.workspaces[ws["id"]] = ws
        if self.create_error:
            raise self.create_error
        return dict(ws)

    def wait_workspace(self, settings, workspace_id, *, statuses, timeout,
                       is_closing):
        self.workspaces[workspace_id]["status"] = self.ready_status
        return dict(self.workspaces[workspace_id])

    def get_workspace(self, settings, workspace_id):
        return self.workspaces.get(workspace_id)

    def list_workspaces(self, settings, *, labels):
        return [ws for ws in self.workspaces.values()
                if labels.items() <= ws["labels"].items()]

    def delete_workspace(self, settings, workspace_id):
        if self.delete_error:
            raise self.delete_error
        self.deleted.append(workspace_id)
        self.workspaces.pop(workspace_id, None)

    def create_session(self, settings, workspace_id, *, idempotency_key,
                       is_closing=lambda: False):
        return {"endpoint": f"https://{workspace_id}.example.com",
                "credential": "cred"}

    def start_process(self, settings, endpoint, credential, **kwargs):
        if self.on_start:
            self.on_start(kwargs)
        if self.start_error:
            raise self.start_error
        self.started.append({"endpoint": endpoint, **kwargs})
        return {"pid": 1}


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.config = make_config(Path(tmp.name), hosts={
            "h1": {"slots": {"light": 1}},
            "kb": {"slots": {"light": 2}, "provider": "kibotos", "kibotos": {
                "api_key": API_KEY, "template": "tpl", "hub_url": HUB_URL,
                "tailscale_authkey": "ts-secret", "git_token": "git-secret",
                "reconcile_interval": 0, "cleanup_grace": 0}}})
        self.api = FakeAPI()
        self.hub = self.make_hub()
        self.store = self.hub.store

    def make_hub(self, api=None):
        hub = Hub(self.config, provider_apis={"kibotos": api or self.api})
        self.addCleanup(hub.store.close)
        self.addCleanup(hub.close)
        return hub

    def submit(self, targets=("kb",)):
        return self.store.create_job(project="webapp", host="kb", slot="light",
                                     cmd=["true"], locks=[], timeout=600,
                                     targets=list(targets))

    def tick(self, hub=None):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            (hub or self.hub).providers_once()
        return out.getvalue()

    def row(self, job):
        return next(r for r in self.store.cloud_executions()
                    if r["job_id"] == job["id"])

    def test_launch(self):
        self.assertIn("kibotos", CAPABILITIES)
        job = self.submit()
        log = self.tick()
        self.assertEqual(self.api.keys, [f"ct-ws-{job['id']}"])
        self.assertEqual(self.api.payloads[0]["timeout"],
                         {"seconds": 900, "action": "delete"})
        started = self.api.started[0]
        self.assertEqual(started["argv"], ["calltable-kibotos-entrypoint"])
        self.assertEqual(started["env"], {
            "CALLTABLE_JOB_ID": job["id"], "CALLTABLE_EXEC_HOST": "kb",
            "CALLTABLE_HUB_URL": HUB_URL, "CALLTABLE_TOKEN": self.config.token,
            "TS_AUTHKEY": "ts-secret"})
        row = self.row(job)
        self.assertEqual((row["state"], row["execution"], row["cloud_job"]),
                         ("launched", "wks_1", "tpl"))
        shown = log + json.dumps(self.hub.providers.summary()) \
            + json.dumps(self.hub.hosts_view())
        for secret in (API_KEY, "ts-secret", "git-secret", self.config.token):
            self.assertNotIn(secret, shown)

    def test_finished_and_cancelled_jobs_delete_the_workspace(self):
        for status in ("succeeded", "cancelled"):
            job = self.submit()
            self.tick()
            self.store.finish(job["id"], status=status, exit_code=0)
            self.tick()
            self.assertEqual(self.row(job)["state"], "cancelled")
        self.assertEqual(self.api.deleted, ["wks_1", "wks_2"])
        self.assertEqual(self.api.workspaces, {})

    def test_failed_boot(self):
        self.api.ready_status = "failed"
        job = self.submit(["kb", "h1"])
        self.tick()
        self.assertEqual(self.api.deleted, ["wks_1"])
        self.assertEqual(self.store.job(job["id"])["targets"], ["h1"])
        self.assertIn("did not start: status=failed", self.row(job)["note"])
        self.assertEqual(self.hub.providers.host_state("kb")["status"],
                         "cooling_down")

    def test_failed_start_with_failing_delete(self):
        self.api.start_error = KibotosError("start executor: HTTP 503")
        self.api.delete_error = KibotosError("HTTP 503")
        job = self.submit()
        self.tick()
        self.assertEqual(self.store.job(job["id"])["status"], "error")
        self.assertEqual(self.row(job)["state"], "cleanup")
        self.api.delete_error = None
        self.tick()
        self.assertEqual(self.api.workspaces, {})
        self.assertIsNotNone(self.row(job)["ended"])

    def test_create_without_an_answer_is_found_by_label(self):
        self.api.create_error = KibotosError("timeout", maybe_created=True)
        job = self.submit()
        self.tick()
        self.assertEqual(self.row(job)["state"], "cleanup")
        self.tick()
        self.assertEqual(self.api.deleted, ["wks_1"])

    def test_restart_during_launch(self):
        """hub 在等待启动确认时崩溃：新 hub 凭落盘的 wks_ 回收。"""
        class Crash(BaseException):
            pass

        self.api.start_error = Crash()
        job = self.submit()
        with self.assertRaises(Crash):
            self.tick()
        self.assertEqual((self.row(job)["state"], self.row(job)["execution"]),
                         ("creating", "wks_1"))
        self.hub.store.close()
        hub = self.make_hub()
        self.store = hub.store
        hub.providers.get("kibotos").settings["kb"].attach_timeout = 0
        self.tick(hub)
        self.assertEqual(self.api.deleted, ["wks_1"])
        self.assertEqual(self.store.job(job["id"])["status"], "error")

    def test_stopped_workspace_is_diagnosed_and_deleted(self):
        job = self.submit()
        self.tick()
        self.store.attach_job(job["id"], "kb", "w1")
        self.api.workspaces["wks_1"].update(
            status="stopped", last_stop={"cause": "host_memory_exhausted"})
        self.tick()
        self.assertEqual(self.api.deleted, ["wks_1"])
        self.assertIn("host_memory_exhausted", self.store.job(job["id"])["error"])

    def test_deleted_workspace_is_finished_and_skipped_in_lookup(self):
        job = self.submit()
        self.tick()
        self.api.workspaces["wks_1"]["status"] = "deleted"
        driver = KibotosDriver(self.api)
        host_settings = self.hub.providers.get("kibotos").settings["kb"]
        self.assertEqual(driver.find_execution(host_settings, job["id"]), "")
        status = driver.describe(host_settings, "wks_1")
        self.assertTrue(status.finished)
        self.assertFalse(status.needs_cleanup)

    def test_kill_skips_killpg_once_process_already_exited(self):
        proc = mock.Mock(pid=4242)
        proc.poll.return_value = 0
        with mock.patch.object(kibotos.os, "killpg", create=True) as killpg:
            kibotos._kill(proc)
        killpg.assert_not_called()
        proc.kill.assert_called_once()
        proc.wait.assert_called_once()

    def test_unknown_status_is_not_an_end(self):
        job = self.submit()
        self.tick()
        self.api.workspaces["wks_1"]["status"] = "unknown"
        self.tick()
        self.assertEqual(self.store.job(job["id"])["status"], "running")
        self.assertEqual(self.api.deleted, [])

    def test_missing_template_fails_before_anything_is_created(self):
        self.hub.providers.get("kibotos").settings["kb"].template = None
        job = self.submit()
        self.tick()
        self.assertIn("no kibotos template", self.store.job(job["id"])["error"])
        self.assertEqual(self.api.payloads, [])

    def test_host_without_key_or_curl_warns(self):
        self.config.raw["hosts"]["kb"]["kibotos"].update(
            api_key="", api_key_env="NOT_SET_ANYWHERE", curl="/no/such/curl")
        from calltable.config import Config
        config = Config(path=self.config.path, raw=self.config.raw,
                        token=self.config.token,
                        data_dir=self.config.data_dir / "other")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            hub = Hub(config)
        self.addCleanup(hub.store.close)
        self.assertIn("NOT_SET_ANYWHERE", out.getvalue())
        self.assertIn("curl not found", out.getvalue())


class GitRelayTests(unittest.TestCase):
    GIT = {"url": "https://git.example.com/o/r.git"}

    def relay(self, git, **host):
        host.setdefault("git_token", "host-token")
        return KibotosDriver(FakeAPI()).git_relay(settings(**host), Profile(
            name="webapp@kb", project="webapp", host="kb", kibotos={"git": git}))

    def test_token_precedence(self):
        self.assertEqual(self.relay(self.GIT).token, "host-token")
        self.assertEqual(self.relay({**self.GIT, "token": "own"}).token, "own")
        with mock.patch.dict(os.environ, {"PROJECT_TOKEN": "from-env"}):
            self.assertEqual(
                self.relay({**self.GIT, "token_env": "PROJECT_TOKEN"}).token, "from-env")
        for off in ("", None):
            self.assertEqual(self.relay({**self.GIT, "token_env": off}).token, "")

    def test_no_git_section(self):
        self.assertIsNone(self.relay({}))
        self.assertIsNone(KibotosDriver(FakeAPI()).git_relay(settings(), None))

    def test_errors_name_the_kibotos_section(self):
        with self.assertRaisesRegex(ValueError, r"^kibotos\.git\.url"):
            self.relay({"url": "git@github.com:o/r.git"})

    def test_token_reaches_the_executor_only_with_a_relay(self):
        driver = KibotosDriver(FakeAPI())
        env = driver.extra_launch_env(settings(git_token="g"), JOB, None, relay=None,
                                      hub_token="t")
        self.assertEqual(env, {"CALLTABLE_TOKEN": "t"})
        env = driver.extra_launch_env(settings(hub_token="own"), JOB, None,
                                      relay=self.relay(self.GIT), hub_token="t")
        self.assertEqual(env, {"CALLTABLE_TOKEN": "own",
                               "CALLTABLE_GIT_TOKEN": "host-token"})

    def test_public_repository_is_refused(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            config = make_config(root, hosts={"kb": {
                "slots": {"light": 1}, "provider": "kibotos",
                "kibotos": {"api_key": API_KEY, "template": "t", "hub_url": HUB_URL,
                            "git_token": "git-secret"}}})
            (root / "profiles" / "webapp@kb.json").write_text(json.dumps(
                {"name": "webapp@kb", "kibotos": {"git": self.GIT}}))
            api = FakeAPI()
            hub = Hub(config, provider_apis={"kibotos": api})
            self.addCleanup(hub.store.close)
            hub.store.create_job(project="webapp", host="kb", slot="light",
                                 cmd=["true"], locks=[], sha="a" * 40)
            with mock.patch.object(gitrelay, "repo_visibility",
                                   return_value=("public", "")), \
                    mock.patch.object(gitrelay, "run_git") as run_git, \
                    contextlib.redirect_stdout(io.StringIO()):
                hub.providers_once()
            run_git.assert_not_called()
            self.assertNotIn("CALLTABLE_GIT_URL", api.started[0]["env"])
            self.assertNotIn("CALLTABLE_GIT_TOKEN", api.started[0]["env"])


if __name__ == "__main__":
    unittest.main()
