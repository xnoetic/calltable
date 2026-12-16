"""单页控制室看板：将 ``dashboard_assets/`` 内联拼装成单个零依赖 HTML 响应。

对外保持 ``PAGE`` 与 ``render_page(token, beszel_url="")`` 契约不变。
所有注入的 JSON 均转义 ``<``，防止任意 token 逃出 ``<script>``。
"""

from __future__ import annotations

import json
from pathlib import Path

ASSETS = Path(__file__).resolve().parent / "dashboard_assets"

_PARTS = (
    ("/*__DASHBOARD_CSS__*/", "dashboard.css"),
    ("/*__DASHBOARD_JS__*/", "dashboard.js"),
)


def _read(name: str) -> str:
    return (ASSETS / name).read_text(encoding="utf-8")


def _safe_json(value: str) -> str:
    return json.dumps(value).replace("<", "\\u003c")


def _assemble(template: str) -> str:
    out = template
    for placeholder, name in _PARTS:
        out = out.replace(placeholder, _read(name))
    return out


PAGE = _assemble(_read("index.html"))


def render_page(token: str, beszel_url: str = "") -> str:
    """先在骨架中替换启动参数，再内联 CSS 与 JS，避免 token 内容误伤脚本正文。"""
    shell = (
        _read("index.html")
        .replace("__TOKEN__", _safe_json(token))
        .replace("__BESZEL__", _safe_json(beszel_url or ""))
    )
    return _assemble(shell)
