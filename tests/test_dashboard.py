"""单页看板（/）：页面拼装、token 安全注入、打包清单、/hall 302 重定向与 /api/state 字段契约。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from calltable.dashboard import ASSETS, PAGE, render_page
from calltable.hub import Handler, Hub, HubServer
from tests.helpers import make_config

TOKEN = "dash-token"
ROOT = Path(__file__).resolve().parents[1]
ASSET_NAMES = ("index.html", "dashboard.css", "dashboard.js")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DashboardPageTests(unittest.TestCase):
    def test_page_inlines_every_asset(self):
        page = render_page("tok", "https://beszel.example")
        for leftover in ("__TOKEN__", "__BESZEL__",
                         "/*__DASHBOARD_CSS__*/", "/*__DASHBOARD_JS__*/"):
            self.assertNotIn(leftover, page)
        self.assertIn('token: "tok"', page)
        self.assertIn('beszel: "https://beszel.example"', page)
        # 三段脚本：首屏防闪烁主题初始化、启动参数、页面逻辑。
        self.assertEqual(page.count("</script>"), 3)
        self.assertIn("/api/state", page)
        self.assertIn("/api/events", page)

    def test_token_cannot_break_out_of_script(self):
        page = render_page('x</script><script>alert(1)</script>')
        self.assertEqual(page.count("</script>"), 3)
        self.assertNotIn("<script>alert(1)", page)
        self.assertIn(r"x\u003c/script>", page)

    def test_page_loads_nothing_from_other_origins(self):
        page = render_page("")
        urls = set(re.findall(r"""https?://[^\s'"<>)]+""", page))
        # 唯一的绝对地址是 favicon 内联 SVG 的 XML 命名空间。
        self.assertEqual(urls, {"http://www.w3.org/2000/svg"})
        for tag in ('<link rel="stylesheet"', "<script src", "@import", "<img "):
            self.assertNotIn(tag, page)

    def test_page_supports_light_dark_and_reduced_motion(self):
        self.assertIn('data-theme="dark"', PAGE)
        self.assertIn("prefers-color-scheme: dark", PAGE)
        self.assertIn("prefers-reduced-motion", PAGE)
        self.assertIn('id="host-modal"', PAGE)
        self.assertIn('lang="zh-CN"', PAGE)

    def test_page_contains_no_product_intro_copy(self):
        for phrase in ("验证任务队列", "取号 · 排队 · 叫号", "叫号大屏",
                       "用 CLI 提交第一个任务", "会自动注册到这里"):
            self.assertNotIn(phrase, PAGE)

    def test_assets_are_packaged(self):
        for name in ASSET_NAMES:
            self.assertTrue((ASSETS / name).is_file(), name)
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        data = project["tool"]["setuptools"]["package-data"]["calltable"]
        self.assertIn("dashboard_assets/*", data)
        self.assertNotIn("hall_assets/*", data)

    @unittest.skipUnless(shutil.which("node"), "node 不在 PATH 上")
    def test_script_parses(self):
        proc = subprocess.run([shutil.which("node"), "--check", str(ASSETS / "dashboard.js")],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class DashboardRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.config = make_config(Path(cls.tmp.name), hosts={
            "h1": {"slots": {"heavy": 1, "light": 2}}})
        cls.config.raw["token"] = TOKEN
        cls.config.token = TOKEN
        cls.hub = Hub(cls.config)
        cls.hub.store.seed_host("h1", {"heavy": 1, "light": 2}, [])
        cls.hub.store.heartbeat("h1", "seed", [])
        cls.server = HubServer(("127.0.0.1", 0), Handler)
        cls.server.hub = cls.hub
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.hub.close()
        cls.hub.store.close()
        cls.tmp.cleanup()

    def _get(self, path: str):
        return urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10)

    def _api(self, path: str, body: dict | None = None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=None if body is None else json.dumps(body).encode(),
            method="GET" if body is None else "POST",
            headers={"Authorization": f"Bearer {TOKEN}",
                     "Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(request, timeout=10).read())

    def test_root_served_without_token_holds_none(self):
        response = self._get("/")
        self.assertEqual(response.status, 200)
        self.assertIn("text/html", response.headers["Content-Type"])
        page = response.read().decode()
        self.assertIn('token: ""', page)
        self.assertNotIn(TOKEN, page)

    def test_root_injects_only_matching_token(self):
        page = self._get(f"/?token={TOKEN}").read().decode()
        self.assertIn(f'token: "{TOKEN}"', page)
        wrong = self._get("/?token=not-the-token").read().decode()
        self.assertIn('token: ""', wrong)
        self.assertNotIn("not-the-token", wrong)

    def test_hall_redirects_to_root_preserving_query(self):
        opener = urllib.request.build_opener(_NoRedirect)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            opener.open(f"http://127.0.0.1:{self.port}/hall?token={TOKEN}", timeout=10)
        try:
            self.assertEqual(ctx.exception.code, 302)
            self.assertEqual(ctx.exception.headers["Location"], f"/?token={TOKEN}")
        finally:
            ctx.exception.close()

        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            opener.open(f"http://127.0.0.1:{self.port}/hall", timeout=10)
        try:
            self.assertEqual(ctx2.exception.code, 302)
            self.assertEqual(ctx2.exception.headers["Location"], "/")
        finally:
            ctx2.exception.close()

    def test_state_has_fields_dashboard_reads(self):
        job = self._api("/api/jobs", {"project": "demo", "host": "h1",
                                      "cmd": ["true"], "label": "smoke"})
        state = self._api("/api/state")
        for key in ("server_time", "version", "hosts", "running", "queued", "jobs"):
            self.assertIn(key, state)
        host = next(h for h in state["hosts"] if h["name"] == "h1")
        for key in ("online", "draining", "disk_low", "os", "slots", "used", "queue", "system"):
            self.assertIn(key, host)
        mine = next(j for j in state["queued"] + state["running"] + state["jobs"]
                    if j["id"] == job["id"])
        for key in ("status", "project", "label", "host", "created", "started",
                    "finished", "agent", "submitter"):
            self.assertIn(key, mine)


if __name__ == "__main__":
    unittest.main()
