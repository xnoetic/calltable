"""叫号大屏（``/hall``）：一块翻牌大屏加一台出票盖章的小台子，数据来自 ``/api/state``。

页面由 ``hall_assets/`` 里的四个文件拼成一个响应：``hall.html`` 是骨架，
``hall.css``、``engine.js``（手写的 WebGL2 渲染器）、``hall.js``（场景和数据）内联进去。
没有任何外部依赖，也不发任何对外请求。token 的注入规则和经典面板的 ``/`` 一样，
由调用方决定传不传。
"""

from __future__ import annotations

import json
from pathlib import Path

ASSETS = Path(__file__).resolve().parent / "hall_assets"

#: 占位符 -> 资源文件。
_PARTS = (
    ("/*__HALL_CSS__*/", "hall.css"),
    ("/*__ENGINE_JS__*/", "engine.js"),
    ("/*__HALL_JS__*/", "hall.js"),
)


def _read(name: str) -> str:
    return (ASSETS / name).read_text(encoding="utf-8")


def render_page(token: str) -> str:
    # 先填启动参数再内联脚本，脚本内容就不会被占位符替换误伤。
    # "<" 转义后，token 再怪也跳不出 <script>（"</script>" 和 "<!--" 都得以它开头）。
    boot = json.dumps({"token": token}).replace("<", "\\u003c")
    page = _read("hall.html").replace("__HALL_BOOT__", boot)
    for placeholder, name in _PARTS:
        page = page.replace(placeholder, _read(name))
    return page
