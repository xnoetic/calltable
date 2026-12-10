"""叫号大屏（/hall）：页面拼装、token 注入规则、打包清单，以及页面读的 /api/state 字段。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
import tomllib
import unittest
import urllib.request
from pathlib import Path

from calltable.hall import ASSETS, render_page
from calltable.hub import Handler, Hub, HubServer
from tests.helpers import make_config

TOKEN = "hall-token"
ROOT = Path(__file__).resolve().parents[1]
ASSET_NAMES = ("hall.html", "hall.css", "engine.js", "hall.js")


class HallPageTests(unittest.TestCase):
    def test_page_inlines_every_asset(self):
        page = render_page("tok")
        for leftover in ("__HALL_BOOT__", "/*__HALL_CSS__*/",
                         "/*__ENGINE_JS__*/", "/*__HALL_JS__*/"):
            self.assertNotIn(leftover, page)
        self.assertIn('window.__HALL__ = {"token": "tok"};', page)
        # 三段脚本：启动参数、渲染器、页面逻辑。多一个就说明某个资源提前闭合了 <script>。
        self.assertEqual(page.count("</script>"), 3)
        self.assertIn("Hall.Engine", page)
        self.assertIn("/api/state", page)

    def test_token_cannot_break_out_of_the_script(self):
        page = render_page('x</script><script>alert(1)</script>')
        self.assertEqual(page.count("</script>"), 3)
        self.assertNotIn("<script>alert(1)", page)
        self.assertIn(r"x\u003c/script>", page)

    def test_page_loads_nothing_from_other_origins(self):
        page = render_page("")
        urls = set(re.findall(r"""https?://[^\s'"<>)]+""", page))
        # 唯一的绝对地址是 favicon 里的 SVG 命名空间，不是请求。
        self.assertEqual(urls, {"http://www.w3.org/2000/svg"})
        for tag in ("<link rel=\"stylesheet\"", "<script src", "@import", "<img "):
            self.assertNotIn(tag, page)

    def test_assets_are_packaged(self):
        for name in ASSET_NAMES:
            self.assertTrue((ASSETS / name).is_file(), name)
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        data = project["tool"]["setuptools"]["package-data"]["calltable"]
        self.assertIn("hall_assets/*", data)

    def test_page_keeps_a_text_twin_and_reduced_motion(self):
        page = render_page("")
        # 3D 画面之外有一份同数据的 DOM 文本，键盘、读屏和没有 WebGL2 的浏览器都靠它。
        self.assertIn('id="mirror"', page)
        self.assertIn('aria-live="polite"', page)
        self.assertIn("prefers-reduced-motion", page)
        self.assertIn('lang="zh-CN"', page)

    @unittest.skipUnless(shutil.which("node"), "node 不在 PATH 上")
    def test_scripts_parse(self):
        for name in ("engine.js", "hall.js"):
            proc = subprocess.run([shutil.which("node"), "--check", str(ASSETS / name)],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)


class HallRouteTests(unittest.TestCase):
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

    def test_hall_is_served_without_a_token_and_holds_none(self):
        response = self._get("/hall")
        self.assertEqual(response.status, 200)
        self.assertIn("text/html", response.headers["Content-Type"])
        page = response.read().decode()
        self.assertIn('window.__HALL__ = {"token": ""};', page)
        self.assertNotIn(TOKEN, page)

    def test_hall_injects_only_the_right_token(self):
        page = self._get(f"/hall?token={TOKEN}").read().decode()
        self.assertIn('window.__HALL__ = {"token": "%s"};' % TOKEN, page)
        wrong = self._get("/hall?token=not-the-token").read().decode()
        self.assertIn('window.__HALL__ = {"token": ""};', wrong)
        self.assertNotIn("not-the-token", wrong)

    def test_classic_dashboard_stays_at_root_and_links_to_the_hall(self):
        page = self._get(f"/?token={TOKEN}").read().decode()
        self.assertIn('href="/hall"', page)
        self.assertNotIn("Hall.Engine", page)

    def test_state_has_the_fields_the_hall_reads(self):
        job = self._api("/api/jobs", {"project": "demo", "host": "h1",
                                      "cmd": ["true"], "label": "hall"})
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
