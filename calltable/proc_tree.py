"""进程树采样的公共部分：哪些 pid 属于这棵树、CPU/内存怎么累加。

具体「进程表从哪来」由子类提供：

* Linux 有 ``/proc``（``calltable.proc_linux.DirectImpl``）；
* macOS 没有 ``/proc``，用 ``ps``（``calltable.proc_posix.PsImpl``）。

采样口径：按 session id（``setsid`` 后整棵树同一个 session）加上父子关系闭包
找出全部后代，累加各进程的内存与 utime+stime；峰值取历史最大值。内存在 Linux
上取 PSS（共享页按共享进程数分摊），读不到时退回 RSS；macOS 的 ``ps`` 只有
RSS。连续两次采样都超过 ``soft_limit_bytes`` 时置 ``exceeded``，由执行器杀掉
整棵树并记为 error。

进程表条目的字段固定为 ``state`` / ``ppid`` / ``session`` / ``utime`` /
``stime``（utime+stime 用 tick 表示）。

终止时除了进程组和父子闭包，还要找「掉队」的进程：自己 ``setsid`` 出去、父进程
又已经退出的后代，既不在任务的进程组里，也接不上父子关系。任务启动时环境里带
一个只属于这一次启动的 token（:data:`TREE_TOKEN_ENV`），后代默认继承；能读到
别的进程环境的平台（Linux 的 ``/proc/<pid>/environ``）靠它把这些进程认出来。
token 每次启动随机生成，别的任务（包括 job id 相同的另一次执行）的进程不会被
认成自己的。
"""

from __future__ import annotations

import os
import signal
import time

from .proc_types import Sample

SIGTERM = getattr(signal, "SIGTERM", 15)
SIGKILL = getattr(signal, "SIGKILL", 9)

#: 任务进程环境里的启动 token：只用来在收尾时认出这一次启动留下的进程。
TREE_TOKEN_ENV = "CALLTABLE_TREE_TOKEN"


def clock_ticks() -> int:
    """``sysconf(_SC_CLK_TCK)``；拿不到时退回 100（Linux/macOS 的常见值）。"""
    try:
        return int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        return 100


class TreeSampler:
    """整棵进程树的 CPU / RSS 采样 + 软内存上限 + 兜底 kill。"""

    CLK_TCK = clock_ticks()
    #: 连续多少次采样超过软上限才动手（避免构建尖峰误杀）。
    MEMORY_LIMIT_STRIKES = 2

    def __init__(self, pid: int, soft_limit_bytes: int | None = None,
                 token: str = ""):
        self.pid = pid
        #: 这一次启动的 token（见模块文档）；空串表示不按 token 找掉队进程。
        self.token = token
        self.soft_limit_bytes = int(soft_limit_bytes or 0)
        self.exceeded = False
        self._over_strikes = 0
        self._peak = 0
        self._last_cpu_usec = 0

    # ---------------------------------------------------------- 进程表
    def _proc_table(self) -> dict[int, dict]:
        """当前进程表：``{pid: {...}}``；拿不到时返回空 dict。"""
        raise NotImplementedError

    def _rss_bytes(self, pid: int) -> int:
        """单个进程计入整棵树的内存（字节）。"""
        return 0

    def _rss_of(self, table: dict[int, dict], pid: int) -> int:
        """某个进程的内存。默认逐 pid 去读（/proc）；ps 版直接查表。"""
        return self._rss_bytes(pid)

    def _pids(self, table: dict[int, dict] | None = None) -> list[int]:
        table = table if table is not None else self._proc_table()
        selected = {pid for pid, entry in table.items()
                    if entry["session"] == self.pid}
        selected.add(self.pid)
        children: dict[int, list[int]] = {}
        for pid, entry in table.items():
            children.setdefault(entry["ppid"], []).append(pid)
        # 父子闭包：兜住自己 setsid 出去的子进程。
        frontier = list(selected)
        while frontier:
            pid = frontier.pop()
            for child in children.get(pid, ()):
                if child not in selected:
                    selected.add(child)
                    frontier.append(child)
        return [pid for pid in selected if pid in table]

    # ---------------------------------------------------------- 采样
    def sample(self) -> Sample:
        table = self._proc_table()
        if not table:
            return Sample()
        pids = self._pids(table)
        ticks = 0
        for pid in pids:
            entry = table.get(pid)
            if entry:
                ticks += entry["utime"] + entry["stime"]
        cpu_usec = int(ticks * 1_000_000 / self.CLK_TCK)
        if cpu_usec < self._last_cpu_usec:
            cpu_usec = self._last_cpu_usec  # 子进程被回收时计数器不能倒退
        self._last_cpu_usec = cpu_usec
        current = sum(self._rss_of(table, pid) for pid in pids)
        self._peak = max(self._peak, current)
        if self.soft_limit_bytes:
            if current > self.soft_limit_bytes:
                self._over_strikes += 1
                if self._over_strikes >= self.MEMORY_LIMIT_STRIKES:
                    self.exceeded = True
            else:
                self._over_strikes = 0
        return Sample(cpu_usec=cpu_usec, mem_current=current,
                      mem_peak=max(self._peak, current),
                      tasks=len(pids))

    # ---------------------------------------------------------- 终止
    def _strays(self) -> list[int]:
        """带着本次启动 token、却已经不在进程组和父子闭包里的进程。

        默认没有办法找（macOS 的 ``ps`` 读不到别的进程的环境）；Linux 的
        direct 模式在 ``proc_linux.DirectImpl`` 里实现。
        """
        return []

    def _gone(self, pid: int) -> bool:
        """这个进程已经不在跑了（不存在，或者只剩僵尸）。"""
        return not alive(pid)

    def _targets(self, strays: list[int] | None = None) -> list[int]:
        """进程组之外还要逐个发信号的进程：父子闭包 + 掉队的。

        ``strays`` 给了就用它，不再扫一遍所有进程的环境（一次 terminate 的两轮
        信号之间不重扫）。
        """
        found: set[int] = set(strays or ())
        for finder in ((self._pids,) if strays is not None
                       else (self._pids, self._strays)):
            try:
                found.update(finder())
            except Exception:  # pragma: no cover - 兜底：能杀多少杀多少
                pass
        found.discard(os.getpid())
        return sorted(found)

    def terminate(self, grace: float) -> None:
        try:
            strays = list(self._strays())
        except Exception:  # pragma: no cover - 兜底
            strays = []
        for sig in (SIGTERM, SIGKILL):
            targets = self._targets(strays)
            group = True
            try:
                os.killpg(self.pid, sig)
            except ProcessLookupError:
                # 主进程已经退出、进程组空了：掉队的后代仍然要处理，不能就此返回。
                group = False
            except PermissionError:
                break
            for pid in targets:
                try:
                    os.kill(pid, sig)
                except (ProcessLookupError, PermissionError):
                    pass
            if not group and not targets:
                return
            deadline = time.time() + grace
            while time.time() < deadline:
                if self._gone(self.pid) and all(self._gone(pid) for pid in targets):
                    return
                time.sleep(0.1)

    def close(self) -> None:
        try:
            os.killpg(self.pid, SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        for pid in self._targets():
            try:
                os.kill(pid, SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
