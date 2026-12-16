"""单页控制室看板：将 ``dashboard_assets/`` 内联拼装成单个零依赖 HTML 响应。

对外保持 ``PAGE`` 与 ``render_page(token, beszel_url="")`` 契约不变。
所有注入的 JSON 均转义 ``<``，防止任意 token 逃出 ``<script>``。
"""

from __future__ import annotations

import json
import re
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


_PLACEHOLDER = re.compile(
    "|".join(re.escape(mark) for mark, _ in _PARTS) + "|__TOKEN__|__BESZEL__")


def _assemble(params: dict[str, str] | None = None) -> str:
    """一遍扫描把骨架里的占位符换掉；没给值的占位符原样留着。

    换进去的内容不会再被扫第二遍：token 或监控地址里就算恰好带着占位符文本，
    也只是原样留在 JSON 字符串里，不会再被展开成一份 CSS / JS。
    """
    values = {mark: _read(name) for mark, name in _PARTS}
    values.update(params or {})
    return _PLACEHOLDER.sub(
        lambda match: values.get(match.group(0), match.group(0)),
        _read("index.html"))


# 样式和脚本已内联、启动参数占位符（__TOKEN__ / __BESZEL__）还在的整页。
PAGE = _assemble()


def render_page(token: str, beszel_url: str = "") -> str:
    return _assemble({"__TOKEN__": _safe_json(token),
                      "__BESZEL__": _safe_json(beszel_url or "")})
