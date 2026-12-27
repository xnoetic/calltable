"""子进程管理：统一的进程树接口 + 取消时杀干净整个进程树。

Linux：可选 ``systemd-run --user --scope``（cgroup v2 采样 + MemoryMax/CPUWeight），
        不可用时回退到 ``setsid`` 进程组，采样走 /proc。
Windows：Job Object（``KILL_ON_JOB_CLOSE`` + 进程树终止），采样走
        ``QueryInformationJobObject``；拿不到时回退 ``tasklist``。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .proc_types import Sample, TreeProcess  # noqa: F401  (对外统一从这里取)

# 平台实现按需导入：macOS/Windows 上 import calltable.proc 不能碰另一个平台的
# ctypes/WinDLL，否则客户端在 macOS 上连 CLI 都起不来。

__all__ = ["Sample", "TreeProcess", "enabled_systemd", "spawn",
           "kill_leftover", "kill_pid_tree", "pid_alive"]


def _linux():
    from . import proc_linux
    return proc_linux


def _windows():
    from . import proc_windows
    return proc_windows


def _direct():
    """direct 模式的实现：有 /proc 就用它，macOS/BSD 退回 ps。"""
    if os.path.isdir("/proc"):
        return _linux()
    from . import proc_posix
    return proc_posix


def probe_systemd() -> tuple[bool, str]:
    """真跑一次 systemd-run 探测；返回 (可用, 原因)。"""
    if os.name == "nt":
        return False, "windows"
    return _linux().probe()


def spawn(*, argv: list[str], cwd: str | Path, env: dict[str, str],
          job_id: str, use_systemd: bool = False,
          memory_max: str | None = None, cpu_weight: str | None = None,
          slice: str | None = None,
          cpu_rate_percent: int | None = None,
          soft_memory_bytes: int | None = None) -> TreeProcess:
    """启动任务进程。``argv`` 已经是可以直接 exec 的命令行。

    ``soft_memory_bytes`` 只在没有 systemd 的降级路径上生效：进程树内存
    （Linux 按 PSS）连续两次采样超过它就杀掉整棵树。
    """
    if os.name == "nt":
        return _windows().spawn(argv=argv, cwd=cwd, env=env, job_id=job_id,
                                cpu_rate_percent=cpu_rate_percent)
    if use_systemd:
        return _linux().spawn_systemd(
            argv=argv, cwd=cwd, env=env, job_id=job_id,
            memory_max=memory_max, cpu_weight=cpu_weight, slice=slice)
    return _direct().spawn_direct(argv=argv, cwd=cwd, env=env, job_id=job_id,
                                  soft_limit_bytes=soft_memory_bytes)


def kill_pid_tree(pid: int) -> None:
    if os.name == "nt":
        _windows().kill_tree(pid)
    else:
        _direct().kill_tree(pid)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows().pid_alive(pid)
    return _direct().pid_alive(pid)


def kill_leftover(pid: int | None, job_id: str) -> bool:
    """杀掉上一个执行器实例留下的任务进程；返回有没有按 ``pid`` 杀到。

    ``pid`` 是当时记下来的，现在可能已经是别的进程：只有命令行里带着这个
    ``job_id`` 的才算（任务的启动脚本在 ``runs/<job_id>/`` 下）。进程已退出、
    命令行读不到时都不动。systemd scope 的名字由 job id 得来，不靠 PID，所以
    Linux 上总会停一次，主进程先退出、后代还在的情况也收得掉。

    不往外抛：执行器启动时逐个清理，一个失败不能挡住后面的。
    """
    platform = _windows() if os.name == "nt" else _direct()
    if not job_id:
        return False
    try:
        stop_scope = getattr(platform, "stop_scope", None)
        if stop_scope is not None:
            stop_scope(job_id)
        # 停 scope 可能等上一阵，归属在它之后、动手之前才核实。
        if pid is None or pid <= 1:
            return False
        if job_id not in (platform.command_line(pid) or ""):
            return False
        if os.name != "nt" and os.getpgid(pid) != pid:
            # 任务主进程一定是自己那个进程组的组长（start_new_session）；不是
            # 就不是我们拉起的那个，按组杀会伤到别人。
            return False
        platform.kill_tree(pid)
        return True
    except (OSError, subprocess.SubprocessError):
        return False
