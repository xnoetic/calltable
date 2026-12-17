"""端到端用例共用的日志辅助：读日志尾部，用例失败时把它们打出来。

``EndToEndTests`` / ``EndToEndM1Tests`` 把 hub 和执行器当子进程起，日志写在
类级临时目录的 ``hub.log`` / ``exec.log`` 里；tearDownClass 一删就什么都不
剩，失败之后只能猜。这里让每条用例在发现自己失败时，先把两份日志的末尾打到
stderr。
"""

from __future__ import annotations

import sys
from pathlib import Path

#: 用例失败时，每份日志打出末尾多少行。
FAILURE_LOG_LINES = 80
#: 用例失败时，再附上 hub 里最近的多少条任务。
FAILURE_JOB_ROWS = 15


def tail(path: Path, lines: int = 40) -> str:
    """读日志尾部；日志不存在/读不了都不要把测试的失败原因盖掉。"""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"<no log at {path}: {exc}>"
    return "\n".join(text.splitlines()[-lines:])


def _problems(result) -> int:
    """结果里已经记下的失败 + 出错条数（``failures`` / ``errors`` 是公开属性）。"""
    if result is None:
        return 0
    return len(getattr(result, "failures", ())) + len(getattr(result, "errors", ()))


class DumpLogsOnFailure:
    """混入 ``unittest.TestCase``（写在它前面）：用例失败或出错时，把
    ``self.root`` 下 hub / 执行器日志的末尾打到 stderr，并标上用例名。

    日志在类级临时目录里，用例刚跑完还在，比对 ``run()`` 前后结果里的
    failures / errors 条数就知道这条用例有没有出问题，不碰 unittest 的私有
    属性。

    类里有 ``_api``（访问 hub 的辅助）时，还附上 hub 里最近的任务：任务在
    准备阶段出的错（取包、clone 失败等）只记在任务的 error 字段里，两份日志
    里看不到。
    """

    #: 日志文件名，相对 ``self.root``。
    log_names = ("hub.log", "exec.log")

    def run(self, result=None):
        before = _problems(result)
        result = super().run(result)
        if _problems(result) > before:
            self._dump_logs()
        return result

    def _dump_logs(self) -> None:
        # 纯诊断：这里再抛出来会盖掉用例本身的失败，甚至中断整轮，所以吞掉。
        try:
            name = self.id()
            blocks = [f"===== {name} failed: tail of the e2e logs ====="]
            for log_name in self.log_names:
                blocks.append(f"--- {log_name} (last {FAILURE_LOG_LINES} lines) ---")
                blocks.append(tail(Path(self.root) / log_name, FAILURE_LOG_LINES))
            jobs = self._recent_jobs()
            if jobs is not None:
                blocks.append(f"--- recent jobs in the hub (newest first, "
                              f"up to {FAILURE_JOB_ROWS}) ---")
                blocks.append(jobs)
            blocks.append(f"===== end of the e2e logs for {name} =====")
            # 开头多一个换行：不带 -v 时进度字符 F/E 后面没有换行。
            print("\n" + "\n".join(blocks), file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"cannot print the e2e logs: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)

    def _recent_jobs(self) -> str | None:
        api = getattr(self, "_api", None)
        if api is None:
            return None
        try:
            jobs = api(f"/api/jobs?limit={FAILURE_JOB_ROWS}")["jobs"]
        except Exception as exc:  # hub 已经挂了也要把日志打出来
            return f"<cannot read the jobs: {type(exc).__name__}: {exc}>"
        return "\n".join(
            f"{job['id']} {job['status']:<9} exit={job.get('exit_code')} "
            f"{job.get('description', '')!r} "
            f"error={str(job.get('error') or '')[:300]!r}"
            for job in jobs) or "<no jobs>"
