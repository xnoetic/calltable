"""任务终态：hub、执行器、CLI 共用的唯一一份定义。

只放常量，不引用别的模块：执行器和 CLI 用它时不会带进 hub 侧的代码。看板脚本
（``dashboard_assets/dashboard.js``）没法引用 Python，自己有一份同样的列表，
``tests/test_states.py`` 检查两边一致。
"""

from __future__ import annotations

SUCCEEDED = "succeeded"
CANCELLED = "cancelled"
#: 没跑成功（不含取消）。
FAILURES = ("failed", "timeout", "error")
#: 成功以外的全部终态，用失败的保留期。
FAILED_OR_CANCELLED = (*FAILURES, CANCELLED)
#: 全部终态：进入之后不再变化。
TERMINAL = (SUCCEEDED, *FAILED_OR_CANCELLED)
