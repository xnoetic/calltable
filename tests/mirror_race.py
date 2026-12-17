"""测试辅助：让几段代码同时跑，并记录 gitops 对镜像的写操作（#31）。

靠两条线程让 git 自己撞车来证明「串行」，要看时机的运气（本机上七成左右的
轮次才撞得上）。这里把 ``gitops.git`` 包一层：每次写镜像（init / fetch /
update-ref）先记一笔，``init`` 与 ``fetch`` 开始前再睡一小会儿——没有锁时，
另一条线程必然在这段时间里闯进来，串行与否直接从记录里读出来，不依赖 git
的时序。
"""

from __future__ import annotations

import itertools
import threading
import time
from unittest import mock

from calltable import gitops

#: 会改动镜像的 git 子命令。
WRITE_OPS = frozenset({"init", "fetch", "update-ref"})
#: 开始前停一小会儿的子命令：init 与 fetch 是最容易互相撞的两步。
SLOW_OPS = frozenset({"init", "fetch"})


class Background:
    """在后台线程里跑一个函数，记下结果或异常。

    线程是 daemon：万一锁写坏了卡死，测试报错收场，不会拖住解释器退出。
    """

    def __init__(self, func, gate: threading.Barrier | None = None,
                 timeout: float = 60.0):
        self.result = None
        self.error: BaseException | None = None

        def run():
            try:
                if gate is not None:
                    gate.wait(timeout)
                self.result = func()
            except BaseException as exc:  # noqa: BLE001 - 异常交给测试断言
                self.error = exc

        self._thread = threading.Thread(target=run, daemon=True,
                                        name="mirror-race")
        self._thread.start()

    def running(self) -> bool:
        return self._thread.is_alive()

    def wait(self, timeout: float = 60.0) -> Background:
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise AssertionError(f"thread still running after {timeout:.0f}s "
                                 "(deadlock?)")
        return self


def run_together(*funcs, timeout: float = 60.0) -> list[Background]:
    """每个函数各占一条线程，等所有线程就位后同时放行；返回已结束的任务。"""
    gate = threading.Barrier(len(funcs), timeout=timeout)
    jobs = [Background(func, gate, timeout) for func in funcs]
    return [job.wait(timeout) for job in jobs]


def _target(args: list[str]) -> tuple[str, str] | None:
    """``(镜像路径, 子命令)``；不是对某个镜像的写操作就返回 None。"""
    if args and args[0] == "init":
        return str(args[-1]), "init"
    if len(args) > 2 and args[0] == "-C" and args[2] in WRITE_OPS:
        return str(args[1]), args[2]
    return None


class MirrorWrites:
    """``with MirrorWrites() as writes:`` 期间记录 gitops 对镜像的写操作。"""

    def __init__(self, delay: float = 0.05):
        self.delay = delay
        self._real = gitops.git
        self._guard = threading.Lock()
        #: 写操作的开始 / 结束记录：``(镜像路径, 线程号, 子命令, "start" | "end")``，
        #: 按发生的先后。
        self.events: list[tuple[str, int, str, str]] = []
        self._patch = mock.patch.object(gitops, "git", new=self._git)

    def __enter__(self) -> MirrorWrites:
        self._patch.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self._patch.stop()

    def _log(self, mirror: str, op: str, phase: str) -> None:
        with self._guard:
            self.events.append((mirror, threading.get_ident(), op, phase))

    def _git(self, args, *a, **kw):
        target = _target(args)
        if target is None:
            return self._real(args, *a, **kw)
        mirror, op = target
        self._log(mirror, op, "start")
        try:
            if op in SLOW_OPS:
                time.sleep(self.delay)
            return self._real(args, *a, **kw)
        finally:
            self._log(mirror, op, "end")

    def writers(self, mirror: str) -> int:
        """写过这个镜像的线程数。"""
        return len({ident for path, ident, _op, _phase in self.events
                    if path == mirror})

    def overlapped(self, mirror: str) -> bool:
        """这个镜像上，是否有两条线程的写操作同时在跑（互斥被破坏）。"""
        running: dict[int, int] = {}
        for path, ident, _op, phase in self.events:
            if path != mirror:
                continue
            if phase == "start":
                if any(other != ident for other in running):
                    return True
                running[ident] = running.get(ident, 0) + 1
            else:
                running[ident] -= 1
                if not running[ident]:
                    del running[ident]
        return False

    def interleaved(self, mirror: str) -> bool:
        """某条线程的写操作是否被别的线程插进来过。

        只适合每条线程恰好做一次「整个锁在手里」的操作（一次 ``ingest_bundle``、
        一次 relay 抓取）：持锁做完整次操作时，它的所有开始、结束记录在时间线上
        连成一段。hub 的 ``mirror_for`` 与 ``ingest_bundle`` 是前后两段各自持锁
        的操作，中间别的线程完全可以插进来，那里只该看 ``overlapped``。
        """
        order = [ident for path, ident, _op, _phase in self.events
                 if path == mirror]
        runs = [ident for ident, _ in itertools.groupby(order)]
        return len(runs) != len(set(runs))
