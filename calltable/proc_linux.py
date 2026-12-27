"""Linux 进程控制：systemd-run --user --scope 或 setsid 进程组。

实测结论（systemd 257 / Debian 13）
------------------------------------------------
* ``systemd-run --user --scope --unit X --collect --quiet -- ...`` 退出码正确透传；
* ``systemctl --user kill --signal=SIGKILL X.scope`` 能杀掉整棵进程树；
* **不能读 cgroup 文件**：在某些容器化部署里（例如 runc 容器），
  ``ControlGroup`` 返回的是从宿主根开始的长路径，容器内 ``/sys/fs/cgroup`` 下
  并不存在。因此采样一律走 ``systemctl --user show`` 的四个属性：
  ``MemoryCurrent`` / ``MemoryPeak`` / ``CPUUsageNSec`` / ``TasksCurrent``。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid

from .proc_tree import (SIGKILL, SIGTERM, TREE_TOKEN_ENV, TreeSampler,
                        alive as _alive)
from .proc_types import Sample, TreeProcess

UNIT_SAFE = re.compile(r"[^A-Za-z0-9_.-]")
PROBE_PREFIX = "calltable-probe-"


def unit_name(job_id: str) -> str:
    return "calltable-" + UNIT_SAFE.sub("-", job_id)[:80]


def parse_systemd_show(text: str) -> Sample:
    """解析 ``systemctl --user show -p ...`` 的 key=value 输出。"""
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, raw = line.partition("=")
        if not sep:
            continue
        raw = raw.strip()
        if not raw or raw in ("infinity", "[not set]", "n/a"):
            continue
        try:
            number = int(raw)
        except ValueError:
            continue
        if number < 0:
            continue
        values[key] = number
    return Sample(
        cpu_usec=values.get("CPUUsageNSec", 0) // 1000,
        mem_current=values.get("MemoryCurrent", 0),
        mem_peak=values.get("MemoryPeak", 0) or values.get("MemoryCurrent", 0),
        tasks=values.get("TasksCurrent", 0),
    )


def _systemd_run(argv: list[str], timeout: float = 15) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def probe() -> tuple[bool, str]:
    """真正跑一次 systemd-run 探测（B2）。返回 (可用, 原因)。"""
    if not shutil.which("systemd-run"):
        return False, "systemd-run not found"
    unit = PROBE_PREFIX + str(os.getpid())
    full_unit = unit + ".scope"
    try:
        proc = _systemd_run([
            "systemd-run", "--user", "--scope", "--unit", unit, "--collect",
            "--quiet", "--", "true",
        ])
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        try:
            _systemd_run(["systemctl", "--user", "reset-failed", full_unit])
        except (OSError, subprocess.SubprocessError):
            pass
    if proc.returncode == 0:
        return True, "ok"
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    return False, (detail[-1] if detail else f"rc={proc.returncode}")


class SystemdImpl:
    def __init__(self, unit: str, pid: int):
        # systemd-run --unit X 实际创建的是 X.scope；systemctl 不会自动补
        # .scope 后缀（缺省按 .service 找），所以这里保存完整 unit 名。
        self.unit = unit if unit.endswith(".scope") else unit + ".scope"
        self.pid = pid

    def sample(self) -> Sample:
        try:
            proc = _systemd_run(
                ["systemctl", "--user", "show",
                 "-p", "MemoryCurrent", "-p", "MemoryPeak",
                 "-p", "CPUUsageNSec", "-p", "TasksCurrent", self.unit],
                timeout=10)
        except (OSError, subprocess.SubprocessError):
            return Sample()
        if proc.returncode != 0:
            return Sample()
        return parse_systemd_show(proc.stdout)

    def terminate(self, grace: float) -> None:
        ok = False
        try:
            result = _systemd_run(
                ["systemctl", "--user", "kill", "--signal", "SIGTERM", self.unit],
                timeout=10)
            ok = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        if ok:
            deadline = time.time() + max(grace, 0.5)
            while time.time() < deadline and _alive(self.pid):
                time.sleep(0.1)
        # 无论 systemctl 成不成功，都兜底打进程组（spawn 时 setsid）。
        try:
            os.killpg(self.pid, SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            _systemd_run(["systemctl", "--user", "kill", "--signal", "SIGKILL",
                          self.unit], timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass

    def close(self) -> None:
        # 任务正常结束后 scope 里可能还留着后台进程（例如原生 PG）。
        # 无条件 kill 一次再 reset-failed，避免 scope 与子进程泄漏。
        try:
            _systemd_run(["systemctl", "--user", "kill", "--signal", "SIGKILL",
                          self.unit], timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            _systemd_run(["systemctl", "--user", "reset-failed", self.unit],
                         timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass


class DirectImpl(TreeSampler):
    """没有 systemd 时的退路：setsid 进程组 + /proc 整棵进程树采样。

    采样口径见 :mod:`calltable.proc_tree`；这里负责从 ``/proc`` 取进程表和每个
    进程的内存。
    """

    #: 读 ``<proc_root>/<pid>/...``；测试里换成临时目录。
    proc_root = "/proc"

    # ---------------------------------------------------------- /proc 扫描
    @staticmethod
    def _proc_table() -> dict[int, dict]:
        table: dict[int, dict] = {}
        try:
            entries = os.listdir("/proc")
        except OSError:
            return table
        for name in entries:
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                with open(f"/proc/{pid}/stat", encoding="ascii",
                          errors="replace") as handle:
                    text = handle.read()
            except OSError:
                continue
            _, _, rest = text.rpartition(")")
            fields = rest.split()
            if len(fields) < 22:
                continue
            try:
                table[pid] = {
                    "state": fields[0],
                    "ppid": int(fields[1]),
                    "session": int(fields[3]),
                    "utime": int(fields[11]),
                    "stime": int(fields[12]),
                }
            except (IndexError, ValueError):
                continue
        return table

    # ---------------------------------------------------------- 掉队进程
    def _strays(self) -> list[int]:
        """环境里带着本次启动 token 的进程（``/proc/<pid>/environ``）。

        ``setsid`` 之后父进程又退出的后代不在进程组里、也接不上父子关系，
        但环境是启动时继承下来的。读不了的（别的用户的进程、不可 dump 的
        进程）跳过；自己换掉环境再 exec 的进程找不到，收尾有界由执行器保证。
        """
        if not self.token:
            return []
        wanted = f"{TREE_TOKEN_ENV}={self.token}".encode("ascii")
        me = os.getpid()
        found: list[int] = []
        try:
            names = os.listdir(self.proc_root)
        except OSError:
            return found
        for name in names:
            if not name.isdigit() or int(name) == me:
                continue
            try:
                with open(f"{self.proc_root}/{name}/environ", "rb") as handle:
                    entries = handle.read().split(b"\0")
            except OSError:
                continue
            if wanted in entries:
                found.append(int(name))
        return found

    def _gone(self, pid: int) -> bool:
        """不存在，或者已经是僵尸（杀掉之后等着被收养它的进程回收）。"""
        try:
            with open(f"{self.proc_root}/{pid}/stat", encoding="ascii",
                      errors="replace") as handle:
                text = handle.read()
        except OSError:
            return True
        _, _, rest = text.rpartition(")")
        return rest.split()[:1] == ["Z"]

    def _rss_bytes(self, pid: int) -> int:
        """单个进程计入软上限的内存：优先 PSS，读不到时退回 VmRSS。

        整棵树按 VmRSS 相加会把共享页按进程数重复计算：同一批文件的 mmap
        （Lean 的 ``.olean``、.NET 运行时与程序集）、fork 后没改写的页，每个
        进程的 RSS 里都有一份。并行 ``lake build`` 的每个 ``lean`` 进程都映射
        约 1 GB 的核心 ``.olean``，worker 一多，RSS 之和就是实际占用的数倍，
        任务被误杀。PSS（``smaps_rollup``）把共享页按共享进程数分摊，整棵树
        相加才接近它实际占用的内存。
        """
        base = f"{self.proc_root}/{pid}"
        pss = _kb_field(f"{base}/smaps_rollup", "Pss:")
        if pss is not None:
            return pss
        return _kb_field(f"{base}/status", "VmRSS:") or 0


def _kb_field(path: str, key: str) -> int | None:
    """``/proc`` 文件里 ``<key> <n> kB`` 一行的字节数；没有这一行或读不了时 None。"""
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            for line in handle:
                if line.startswith(key):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def pid_alive(pid: int) -> bool:
    return _alive(pid)


def command_line(pid: int) -> str | None:
    """进程的命令行；已退出（含僵尸）或读不到时 None。"""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            raw = handle.read()
    except OSError:
        return None
    return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip() or None


def stop_scope(job_id: str) -> None:
    """停掉这个任务的 systemd scope；没有 systemd 或没有这个 scope 时什么都不做。"""
    try:
        _systemd_run(["systemctl", "--user", "stop", unit_name(job_id) + ".scope"],
                     timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def kill_tree(pid: int) -> None:
    try:
        os.killpg(pid, SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def spawn_systemd(*, argv: list[str], cwd, env, job_id: str,
                  memory_max: str | None, cpu_weight: str | None,
                  slice: str | None = None) -> TreeProcess:
    unit = unit_name(job_id)
    cmd = ["systemd-run", "--user", "--scope", "--unit", unit, "--collect",
           "--quiet"]
    if slice:
        cmd += ["--slice", slice]
    if memory_max:
        cmd += ["-p", f"MemoryMax={memory_max}"]
    if cpu_weight:
        cmd += ["-p", f"CPUWeight={cpu_weight}"]
    cmd += ["--", *argv]
    popen = subprocess.Popen(
        cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=True,
    )
    proc = TreeProcess(popen, job_id)
    proc.attach_impl(SystemdImpl(unit + ".scope", popen.pid))
    return proc


def spawn_direct(*, argv: list[str], cwd, env, job_id: str,
                 soft_limit_bytes: int | None = None) -> TreeProcess:
    # 没有 cgroup 可以兜底：给这一次启动一个随机 token，收尾时按它找出已经
    # 脱离进程组的后代（见 proc_tree 的模块文档）。
    token = uuid.uuid4().hex
    popen = subprocess.Popen(
        argv, cwd=str(cwd), env={**env, TREE_TOKEN_ENV: token},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
    )
    proc = TreeProcess(popen, job_id)
    proc.attach_impl(DirectImpl(popen.pid, soft_limit_bytes=soft_limit_bytes,
                                token=token))
    return proc
