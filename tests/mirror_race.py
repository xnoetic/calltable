"""测试辅助：让几段代码同时跑，并记录 gitops 对镜像的写操作（#31）。

靠两条线程让 git 自己撞车来证明「串行」，要看时机的运气（本机上七成左右的
轮次才撞得上）。这里把 ``gitops.git`` 包一层：每次写镜像（init / fetch /
update-ref）先记一笔，``init`` 与 ``fetch`` 开始前再睡一小会儿——没有锁时，
另一条线程必然在这段时间里闯进来，串行与否直接从记录里读出来，不依赖 git
的时序。

跨进程的部分用 :class:`LockChild`：另一个 Python 进程里拿镜像锁、试着拿锁，
或者做一次带记录的 ingest；同样不靠 git 撞不撞车，从记录里读互斥。
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

from calltable import gitops

REPO_ROOT = Path(__file__).resolve().parents[1]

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


def grab(lock, timeout: float) -> bool:
    """当前线程试着拿一下锁，拿到就放；在别的线程里调它，就能知道锁有没有被占着。"""
    got = lock.acquire(timeout=timeout)
    if got:
        lock.release()
    return got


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


# ------------------------------------------------------------------ 跨进程

#: 子进程里跑的脚本：对一个镜像锁做一件事，靠文件和退出码跟测试进程对话。
#: 参数：模式、镜像、ready 标记、release 标记、模式自己的参数、事件日志。
#:
#: * ``hold``：拿着锁，打出 ready 标记，等 release 标记出现才放；
#: * ``acquire``：打出 ready 标记，再用 ``arg`` 秒去拿锁，没拿到退出码 3；
#: * ``ingest``：打出 ready 标记，等 release 标记出现再把 ``arg`` 这个 bundle
#:   灌进镜像，镜像上每次写操作的开始和结束记进事件日志，``init`` 与 ``fetch``
#:   开始前睡一会儿（和 :class:`MirrorWrites` 一样把临界区撑开）。
_CHILD_SCRIPT = r"""
import json, os, sys, time
from pathlib import Path
from calltable import gitops

mode, mirror, ready, release, arg, events = sys.argv[1:7]


def wait_for_release():
    deadline = time.monotonic() + 60
    while not os.path.exists(release):
        if time.monotonic() > deadline:
            sys.exit(4)
        time.sleep(0.001)


if mode == "hold":
    with gitops.mirror_lock(mirror):
        Path(ready).touch()
        wait_for_release()
elif mode == "acquire":
    Path(ready).touch()
    lock = gitops.mirror_lock(mirror)
    if not lock.acquire(timeout=float(arg)):
        sys.exit(3)
    lock.release()
elif mode == "ingest":
    real = gitops.git

    def log(target, op, phase):
        with open(events, "a", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\t{target}\t{op}\t{phase}\n")

    def traced(args, *a, **kw):
        if args and args[0] == "init":
            target, op = str(args[-1]), "init"
        elif len(args) > 2 and args[0] == "-C" and args[2] in ("fetch", "update-ref"):
            target, op = str(args[1]), args[2]
        else:
            return real(args, *a, **kw)
        log(target, op, "start")
        try:
            if op != "update-ref":
                time.sleep(0.05)
            return real(args, *a, **kw)
        finally:
            log(target, op, "end")

    gitops.git = traced
    Path(ready).touch()
    wait_for_release()
    heads = gitops.ingest_bundle(mirror, arg)
    print(json.dumps(sorted(head["sha"] for head in heads)))
"""


class LockChild:
    """另一个进程里的镜像锁：模式见 ``_CHILD_SCRIPT``。

    进程在 ``test.addCleanup`` 里收掉，断言失败也不会留下孤儿；``stdout`` /
    ``stderr`` 在结束时一并拿回，出错时能看到子进程的 traceback。
    """

    def __init__(self, test, mode: str, mirror, arg: str = "",
                 events: Path | None = None):
        self.work = Path(tempfile.mkdtemp(prefix="lock-child-"))
        self.ready = self.work / "ready"
        self.release_marker = self.work / "release"
        #: ``ingest`` 模式的写操作记到这份日志里；几个子进程共用一份，记录才有
        #: 全局的先后顺序。
        self.events = Path(events) if events else self.work / "events"
        # 脚本放进文件再跑：不用把一大段多行代码塞进命令行参数（Windows 上的引号
        # 规则不好说）。
        script = self.work / "child.py"
        script.write_text(_CHILD_SCRIPT, encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")]))
        self.proc = subprocess.Popen(
            [sys.executable, str(script), mode, str(mirror),
             str(self.ready), str(self.release_marker), str(arg),
             str(self.events)],
            env=env, cwd=str(REPO_ROOT), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace")
        test.addCleanup(self.close)

    def wait_ready(self, timeout: float = 60.0) -> LockChild:
        """等子进程打出 ready 标记（``hold`` 是已经拿到了锁）。"""
        deadline = time.monotonic() + timeout
        while not self.ready.exists():
            if self.proc.poll() is not None:
                raise AssertionError(
                    f"child exited ({self.proc.returncode}) before it was "
                    f"ready: {self._output()}")
            if time.monotonic() > deadline:
                raise AssertionError(f"child not ready after {timeout:.0f}s")
            time.sleep(0.01)
        return self

    def release(self) -> None:
        """让子进程接着往下走（``hold`` 放锁，``ingest`` 开始灌 bundle）。"""
        self.release_marker.touch()

    def finish(self, timeout: float = 60.0) -> tuple[int, str, str]:
        """等子进程结束：``(退出码, stdout, stderr)``。"""
        try:
            out, err = self.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"child still running after {timeout:.0f}s")
        return self.proc.returncode, out, err

    def running(self) -> bool:
        return self.proc.poll() is None

    def _output(self) -> str:
        if self.proc.poll() is None:
            return "(still running)"
        out, err = self.proc.communicate()
        return f"stdout={out!r} stderr={err!r}"

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        try:
            self.proc.communicate(timeout=30)
        except (subprocess.TimeoutExpired, ValueError):
            pass
        shutil.rmtree(self.work, ignore_errors=True)


def read_events(path: Path) -> MirrorWrites:
    """读 ``ingest`` 子进程记下的写操作，格式和 :class:`MirrorWrites` 一样：
    用它的 ``writers`` / ``overlapped`` / ``interleaved``。进程号当线程号。"""
    writes = MirrorWrites()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        pid, mirror, op, phase = line.split("\t")
        writes.events.append((mirror, int(pid), op, phase))
    return writes
