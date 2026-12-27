"""执行器：常驻主机，按 host 名向 hub 领取任务并在本机跑完。

流程
----
启动 → 生成 worker 实例 id → 重放上次没送达的 finish → 循环（心跳 + claim）。
每个任务：下载 bundle（如有）→ fetch 进本机裸镜像 → ``git worktree add`` 到
``runs_root/<job_id>/work`` → 写 launcher（source profile 的 env 文件）→ 启动
（Linux 走 systemd scope，Windows 走 Job Object）→ 实时上传日志分块 → 每 10 秒
上传资源采样 → 收集产物（glob + sha256）→ 上报终态。

准备阶段（下载/fetch/worktree）也受同一个超时截止时间约束，并在每步前后检查
取消标记（I8）。取消时先礼貌终止再强杀整棵进程树。

终态在**上报之前**就原子写进 ``<data_dir>/pending/<job_id>.json``（临时文件 +
fsync + rename）：上报失败、任务线程被杀、执行器重启都不会丢结果（B1）。之后
指数退避重试（最长 10 分钟），仍然失败就留在 pending 里，由每一次心跳前的
有界重放接着送；写不进盘时结果退到内存副本，照样重放，退出才丢。同一个任务
同时只有一个线程在送这份结果，重放和任务线程不会把同一份发两遍。重启后的执行器
会先有界地（:data:`INHERITED_RESULT_GRACE`，默认 5 分钟）把上一个实例留下的结果
送出去，再发第一次心跳——hub 对 worker 变化是无条件回收的，心跳一发就晚了。
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

from . import __version__, changes, disk, gitops, proc, proc_init
from .client import HubClient, HubError
from .config import Config
from .util import now, parse_size, valid_project_name

LOG_CHUNK = 32 * 1024
LOG_FLUSH_SECONDS = 0.8
#: 任务的进程都收掉之后，最多再等这么久让日志管道读到头。还有进程占着管道
#: （脱离了进程组、没能杀掉的后代）就不等了：任务照常结算，见 LogPump.finish。
LOG_DRAIN_SECONDS = 15.0
#: 本地用的收尾原因，不是 hub 的任务状态：hub 已经不认这条任务是本执行器在跑
#: （已结算 / 放回了队列 / 换了执行者），本地停掉，不上报。
REVOKED = "revoked"
#: hub 的终态（与 db.TERMINAL 相同；执行器不引用 hub 侧的模块）。
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled", "timeout", "error")
#: provider 预留任务时写在 worker 上的占位前缀（与 db.PENDING_WORKER_PREFIX 相同）。
PENDING_WORKER_PREFIX = "pending:"
MAX_ARTIFACTS = 200
MAX_ARTIFACT_BYTES = 512 * 1024 * 1024
ARTIFACT_SCAN_SECONDS = 60.0
# 产物收集不能把整个 node_modules 走一遍：在 Windows 上实测 >10 分钟，
# 主进程早就退出了，job 却一直挂着。命中这些目录名直接剪枝。
ARTIFACT_SKIP_DIRS = {
    ".git", "node_modules", ".pnpm", ".cache", ".turbo-build", ".build-cache",
    ".turbo", ".next", ".venv", "venv", "target", "dist", "coverage",
}
FINISH_BUDGET = 600.0
FINISH_MAX_DELAY = 30.0
#: 心跳前那一轮重放的上限：整轮最多这么久、最多试这么多份、最多看这么多候选。
#: 重放绝不能把心跳拖住，剩下的留给下一次心跳（默认 poll_interval 3 秒，通常
#: 一秒内就送完）。候选每轮从上一轮停下的位置开始轮转，所以积压的结果不会被
#: 前面那些正在退避的结果永远挡住。
REPLAY_BUDGET = 10.0
REPLAY_MAX_FILES = 50
REPLAY_MAX_WALK = 200
#: 一次性执行器（Cloud Run）退出前那一轮：容器马上要回收，给足时间。
REPLAY_FINAL_BUDGET = 120.0
#: 启动时继承的、还没送出去的终态：有界推迟第一次心跳（和领任务）最多这么久，
#: 好让这些结果先送达。hub 的 ``Store.heartbeat`` 对 worker 变化是无条件回收的
#: （先判 ``job["worker"] != worker``，之后才看 ``running``），所以只把
#: 任务报进 ``running`` 救不了它们。窗口必须小于 ``HOST_STALE_SECONDS``（900s）。
INHERITED_RESULT_GRACE = 300.0
#: 推迟期间两次重放之间等多久。
INHERITED_HOLD_PAUSE = 2.0
#: hub 明确答复、重试也不会变的失败（4xx，除 408/429）按任务退避：
#: 30s 起、翻倍、最长 10 分钟，免得每 3 秒打一次 hub。
REPLAY_BACKOFF = 30.0
REPLAY_BACKOFF_MAX = 600.0
#: 还没 rename 的 pending 临时文件后缀：``.<job id>.json.tmp``。
PENDING_TMP_SUFFIX = ".tmp"
#: 磁盘/runs 大小的全量扫描至少隔这么久（walk 巨型 node_modules 很贵）。
DISK_SCAN_INTERVAL = 60.0
#: 删不动的 run 目录（典型是容器以 root 写进来的文件）隔多久再试：每试一次都要
#: 把整棵树走一遍，而磁盘告急时清理几秒就来一轮。5 分钟起，翻倍，最长 1 小时。
DISK_STUCK_BACKOFF = 300.0
DISK_STUCK_BACKOFF_MAX = 3600.0
#: 一轮水位清理 / 一轮保留期清理最多删这么久；没删完的下一轮接着删。
DISK_CLEANUP_BUDGET = 300.0
JANITOR_BUDGET = 300.0
#: janitor 两轮之间的间隔；上一轮因为预算没干完时改用短间隔。
JANITOR_INTERVAL = 600.0
JANITOR_BUSY_INTERVAL = 30.0
#: ``git worktree prune`` 的超时：挂住的 git 不能把 janitor 线程永远占住。
GIT_PRUNE_TIMEOUT = 120.0
#: 调整任务进程 OOM 权重的 procfs 入口（只在 Linux 上存在）。
OOM_SCORE_ADJ_PATH = "/proc/self/oom_score_adj"
#: 只给执行器自己用的 hub 凭据：不随环境变量传给任务命令（Cloud Run 上它们
#: 由 Secret Manager 注入容器环境）。``CALLTABLE_GIT_TOKEN`` 是从远端仓库
#: （GitHub）取代码用的只读 token。
HUB_CREDENTIAL_ENV = ("CALLTABLE_TOKEN", "TS_AUTHKEY", "CALLTABLE_GIT_TOKEN")
#: 从远端仓库取 hub 推过去的临时 ref 的超时上限（秒）。另外最多只用剩余预算的
#: 一半：远端卡住时超时后还有时间回退到 hub bundle，而不是整个任务超时。
GIT_RELAY_FETCH_TIMEOUT = 300.0
#: 剩余预算的一半不到这么多秒就不试远端，直接走 hub bundle。
GIT_RELAY_MIN_TIMEOUT = 1.0
#: hub 推送的临时 ref 前缀（``refs/calltable/jobs/<job id>``）。
_GIT_RELAY_REFS_RE = re.compile(r"^refs/calltable/jobs/[A-Za-z0-9][A-Za-z0-9._-]*$")
#: 等镜像写锁时，每隔这么久（秒）回头看一次取消、超时和撤回。
MIRROR_LOCK_POLL = 1.0


def _fsync_dir(path: Path) -> None:
    """rename 之后把目录项也刷到盘上（POSIX）；Windows 上打不开目录，跳过。"""
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _hub_unavailable(exc: HubError) -> bool:
    """hub 这会儿收不了（连不上、超时、5xx、408、429）：这一轮重放立刻收手。

    这种情况下继续送下一份只是排队等超时，心跳会被拖住；等 hub 回来时，
    下一轮重放会把它们一起送出去。
    """
    return exc.status is None or exc.status >= 500 or exc.status in (408, 429)


def _finish_rejected(exc: HubError) -> bool:
    """hub 明确拒收这份终态（只在响应里带 ``finish_rejected`` 时才算）。

    代理或路由没对上的 404、401/403（修好 token 还能重放）、5xx 都不算，照旧
    留给重放；带标记的 4xx 重试也不会有别的结果，本地结果直接丢掉。没有这个
    标记的 hub（0.2、0.3）行为不变：一直留着重放。
    """
    payload = exc.payload if isinstance(exc.payload, dict) else None
    return (exc.status is not None and 400 <= exc.status < 500
            and bool(payload) and payload.get("finish_rejected") is True)


def _result_text(result: dict) -> str:
    """``succeeded (exit 0)`` 这样的一小段，写日志用；没有退出码写 ``exit -``。"""
    code = result.get("exit_code")
    return f"{result.get('status')} (exit {'-' if code is None else code})"


def _note_kept_result(job_id: str, outcome: dict, response) -> None:
    """hub 收到了这份终态却没有采用（它已经自己结算过这条任务）：留一行日志。

    只有 ``finish_reason == "conflict"`` 才说：``duplicate`` 是重试 / 重放的
    正常结果。没有这些字段的 hub（旧版本）什么都不打。
    """
    if not isinstance(response, dict) or response.get("finish_accepted") is not False:
        return
    if response.get("finish_reason") != "conflict":
        return
    recorded = " ".join(str(response.get("error") or "").split())[:200]
    print(f"[exec] hub kept its own result for {job_id}: recorded "
          f"{_result_text(response)}{': ' + recorded if recorded else ''}; "
          f"this executor reported {_result_text(outcome)}",
          file=sys.stderr, flush=True)


def _artifact_regex(pattern: str) -> re.Pattern[str]:
    """把产物 glob 转成正则（``**`` 跨目录，``**/`` 可匹配零层）。

    一段连续的 ``*`` 只生成一个通配，不再叠出会回溯的多个量词。匹配的集合与
    原来逐对翻译（``**`` -> ``.*``，``**/`` -> ``(?:.*/)?``，剩一个 ``*`` ->
    ``[^/]*``）完全相同：

    - ``*`` -> ``[^/]*``；两个及以上 -> ``.*``；
    - 后面紧跟 ``/`` 且个数为偶数时，最后一对原来是 ``**/``，``/`` 可以不出现：
      恰好两个 -> ``(?:.*/)?``，四个及以上 -> ``.*``（``.*(?:.*/)?`` 等于
      ``.*``），都把这个 ``/`` 一并吃掉；个数为奇数时 ``/`` 仍按字面匹配。
    """
    out = ["^"]
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "*":
            end = i
            while end < len(pattern) and pattern[end] == "*":
                end += 1
            run = end - i
            slash = pattern.startswith("/", end) and run % 2 == 0
            if run == 1:
                out.append("[^/]*")
            elif run == 2 and slash:
                out.append("(?:.*/)?")
            else:
                out.append(".*")
            i = end + 1 if slash else end
            continue
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def _normalize_artifact_pattern(pattern: str) -> str:
    """把产物 glob 规整成和扫描时的相对路径同一种写法。

    去掉 ``./`` 前缀、中间的 ``.`` 段和多余的 ``/``（相对路径里没有这些，原样
    拿去匹配一条都对不上）；以 ``/`` 结尾表示整个目录，补成 ``<目录>/**``。
    规整后为空（``.``、``./``）返回空串，调用方按无效模式处理。
    """
    text = pattern.strip()
    parts = [part for part in text.split("/") if part not in ("", ".")]
    normalized = "/".join(parts)
    if normalized and text.endswith("/"):
        normalized += "/**"
    return normalized


def _is_literal(segment: str) -> bool:
    return "*" not in segment and "?" not in segment


def _names_directory(segments: tuple[str, ...], parts: tuple[str, ...]) -> bool:
    """模式有没有把目录 ``parts`` **按字面**写出来。

    前面各级目录要和模式的前几段对得上（``**`` 可以跨零层或多层），最后一级
    目录名必须由一个不含通配符的段写明。``**/dist/*.js`` 写明了任意层下的
    ``dist``；``**/*.js``、``*/x``、``d*st/x`` 只是碰巧能匹配，不算。
    """
    last = len(parts) - 1
    # 记下走过的 (段, 层)：多个 ``**`` 叠在一起时不记忆的话，分支数随目录深度
    # 成倍增长，而这一步发生在扫描时限检查之前。
    seen: dict[tuple[int, int], bool] = {}

    def walk(si: int, pi: int) -> bool:
        if si >= len(segments):
            return False
        key = (si, pi)
        if key in seen:
            return seen[key]
        segment = segments[si]
        if segment == "**":
            # 跨零层：看下一段；跨一层：只有不是最后一级时才行（最后一级必须
            # 是字面写出来的）。
            found = walk(si + 1, pi) or (pi < last and walk(si, pi + 1))
        elif pi == last:
            found = _is_literal(segment) and segment == parts[pi]
        else:
            found = (_artifact_regex(segment).fullmatch(parts[pi]) is not None
                     and walk(si + 1, pi + 1))
        seen[key] = found
        return found

    return walk(0, 0)

class Aborted(Exception):
    """准备阶段被取消或超时。"""

    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


class Executor:
    def __init__(self, config: Config, *, once: bool = False,
                 client: HubClient | None = None, job_id: str | None = None):
        self.config = config
        #: ``--job-id``：一次性执行器（Cloud Run）只认领 hub 为它预留的这条任务。
        self.job_id = (job_id or "").strip() or None
        self.once = once or bool(self.job_id)
        #: 0 正常；attach 失败时非 0（让 Cloud Run execution 记为失败）。
        self.exit_code = 0
        self.host = config.exec_host
        self.worker_id = f"{self.host}-{uuid.uuid4().hex[:10]}"
        self.client = client or HubClient(config.hub_url, config.token_value,
                                          proxy=config.hub_proxy)
        self.runs_root = config.runs_root
        self.mirror_root = config.mirror_root
        self.pending_dir = config.data_dir / "pending"
        if os.name != "nt":
            # 执行器创建的所有目录/文件（含 git clone 的检出）都必须是
            # owner-only；LocalStorage 拒绝组可写的目录链。进程级 umask 比
            # 事后递归 chmod 便宜得多。
            os.umask(0o077)
        self.runs_root.mkdir(parents=True, exist_ok=True)
        self.mirror_root.mkdir(parents=True, exist_ok=True)
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        # 任务临时目录会被 LocalStorage 的 owner-only 检查拒绝，如果祖先目录
        # 组可写（某些发行版默认 umask 0002）。启动时把 runs 目录链收紧。
        self._tighten_private_dirs()

    @staticmethod
    def _tighten_private_dirs_for(path: Path) -> None:
        if os.name == "nt":
            return
        for target, mode in ((path, 0o700), (path.parent, 0o755)):
            try:
                if target.exists():
                    current = target.stat().st_mode & 0o777
                    if current & 0o022:
                        os.chmod(target, mode)
            except OSError:
                pass

    def _tighten_private_dirs(self) -> None:
        self._tighten_private_dirs_for(self.runs_root)
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._active: dict[str, threading.Thread] = {}
        self._active_jobs: set[str] = set()
        #: 已经跑完但终态还没送达 hub 的任务：仍要在心跳里报告，否则 hub 会把它
        #: 当成「丢失」回收，把成功改成 error（hub 重启窗口里真实发生过）。
        self._unreported: set[str] = set()
        #: 写不进 pending 目录（磁盘满、只读、序列化失败）的终态：只在内存里，
        #: 照样重放，执行器退出就丢（写失败时会打日志说明）。
        self._unpersisted: dict[str, dict] = {}
        #: 正在上报的 job id：任务线程和心跳前的重放不能同时送同一份结果。
        self._delivering: set[str] = set()
        #: hub 明确答复过的失败：job id → (下次可以重放的时刻, 当前退避秒数)。
        self._replay_after: dict[str, tuple[float, float]] = {}
        #: 重放候选的轮转游标：每轮从上一轮停下的位置开始，后面的结果也轮得到。
        self._replay_cursor = 0
        #: 半截临时文件的恢复只能在启动时、任何任务线程开始写 pending 之前做一次。
        self._pending_recovered = False
        #: 启动时盘上还没送出去的终态（上一个执行器实例留下的）：第一次心跳要等
        #: 它们送到（最多 INHERITED_RESULT_GRACE 秒）。
        self._inherited: set[str] = set()
        self._cancel_flags: dict[str, bool] = {}
        #: 被 hub 撤回的在跑任务：job id → 原因。见 :meth:`_revoked_reason`。
        self._revoked: dict[str, str] = {}
        self._watcher: threading.Thread | None = None
        self._disk_status: disk.DiskStatus = disk.DiskStatus()
        self._disk_checked_at = 0.0
        #: 已完成 run 目录的大小缓存：避免每分钟重新 walk node_modules。
        self._run_size_cache: dict[str, tuple[float, int]] = {}
        self._disk_warned_at = 0.0
        self._disk_cleanup_lock = threading.Lock()
        self._disk_cleanup_thread: threading.Thread | None = None
        #: janitor 和按需清理都会调 cleanup_disk；同一时刻只让一份在删。
        self._disk_cleanup_running = threading.Lock()
        self._disk_undeletable_logged: list[str] = []
        #: 删不动的 run 目录：名字 → (下次可以再试的时刻, 当前退避秒数)。
        self._disk_stuck: dict[str, tuple[float, float]] = {}

        self.use_systemd, self.systemd_reason = self._decide_systemd()

    # ------------------------------------------------------------ 启动
    def _decide_systemd(self) -> tuple[bool, str]:
        want = self.config.raw.get("use_systemd", None)
        if want is False:
            return False, "disabled by config"
        available, reason = proc.probe_systemd()
        if available:
            return True, "probe ok"
        if reason == "windows":
            return False, "windows"
        return False, f"probe failed: {reason}; falling back to direct mode"

    def run(self) -> None:
        # 先补完上次崩溃留下的半截临时文件，再开始读 pending / 起任务线程。
        self._recover_partial_pending_once()
        # 记下上一实例留下的结果：第一次心跳之前要尽量把它们送出去。
        self._snapshot_inherited_results()
        self._reclaim_orphans()
        print(f"calltable exec host={self.host} worker={self.worker_id} "
              f"hub={self.config.hub_url} runs={self.runs_root} "
              f"systemd={self.use_systemd} ({self.systemd_reason})", flush=True)
        if not self.use_systemd and self.systemd_reason.startswith("probe failed"):
            print(f"[exec] WARNING: {self.systemd_reason}", file=sys.stderr,
                  flush=True)
        # 继承了上一个实例的结果时，先有界地把它们送出去再发第一次心跳：
        # hub 对 worker 变化是无条件回收的，心跳一发结果就变成「迟到」。
        self._replay_pending_quietly()
        self._await_inherited_results()
        self._start_watcher()
        self._start_housekeeping()
        if self.once:
            self._run_once()
            return
        while not self._stop.is_set():
            try:
                if not self.heartbeat():
                    self._stop.wait(self.config.poll_interval)
                    continue
                self._claim_loop()
            except HubError as exc:
                print(f"[hub] {exc}", file=sys.stderr, flush=True)
            except Exception as exc:  # pragma: no cover - 常驻兜底
                print(f"[exec] {type(exc).__name__}: {exc}", file=sys.stderr,
                      flush=True)
            self._stop.wait(self.config.poll_interval)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            procs = list(self._running_procs.values())
        for tree in procs:
            tree.terminate(3)

    _running_procs: dict[str, proc.TreeProcess] = {}

    def _start_watcher(self) -> None:
        self._watcher = threading.Thread(target=self._watch_loop, daemon=True,
                                         name="exec-watcher")
        self._watcher.start()

    def _watch_loop(self) -> None:
        """每 3 秒查一次在跑任务是否被取消或撤回（准备阶段也用它）。"""
        while not self._stop.wait(3):
            with self._lock:
                jobs = list(self._active_jobs)
            for job_id in jobs:
                # hub 重启时会直接断开连接（RemoteDisconnected）或迟迟不答
                # （TimeoutError），这些不是 HubError；只跳过这一轮，不能让
                # 轮询线程就此退出、之后再也看不到取消。
                try:
                    state = self.client.get_json(f"/api/jobs/{job_id}")
                except (HubError, OSError, ValueError):
                    continue
                self._note_job_state(job_id, state)

    def _note_job_state(self, job_id: str, state) -> None:
        """把 hub 上这条任务的现状记下来：取消请求、是否已被撤回。"""
        if not isinstance(state, dict):
            return
        if state.get("cancel_requested"):
            self._cancel_flags[job_id] = True
        reason = self._revoked_reason(state)
        if reason:
            with self._lock:
                # 只记还在本地跑的：收尾之后才到的查询结果不留垃圾。
                if job_id in self._active_jobs:
                    self._revoked.setdefault(job_id, reason)

    def _revoked_reason(self, state: dict) -> str:
        """hub 眼里这条任务已经不是本执行器在跑：返回原因；仍然是就返回空串。

        hub 自己结算过（心跳对账、主机失联回收成 error）、把它放回了队列、或者
        记在别的主机 / 别的执行器实例名下。这之后本地继续跑只是白占资源——
        hub 已经放掉了它的槽位和锁，可能正往这台主机派下一个任务——结果也不会
        再被采用。回答里没有 ``status``（旧 hub）时不做判断。
        """
        status = state.get("status")
        if not status:
            return ""
        if status in TERMINAL_STATUSES:
            detail = " ".join(str(state.get("error") or "").split())[:200]
            return (f"the hub already settled it as {status}"
                    + (f" ({detail})" if detail else ""))
        if status != "running":
            return f"the hub put it back in the queue (status {status})"
        host = state.get("host")
        if host and host != self.host:
            return f"the hub now runs it on {host}"
        worker = str(state.get("worker") or "")
        if (worker and worker != self.worker_id
                and not worker.startswith(PENDING_WORKER_PREFIX)):
            return f"the hub now has it claimed by {worker}"
        return ""

    def _start_housekeeping(self) -> None:
        thread = threading.Thread(target=self._janitor_loop, daemon=True,
                                  name="exec-janitor")
        thread.start()

    def _janitor_loop(self) -> None:
        while not self._stop.is_set():
            unfinished = self._janitor_round()
            self._stop.wait(JANITOR_BUSY_INTERVAL if unfinished
                            else JANITOR_INTERVAL)

    def _janitor_round(self) -> bool:
        """跑一轮后台维护；返回是否还有活没干完（下一轮提早来）。

        三步互不相干：没送达的终态、磁盘水位、过期目录。每步单独兜底，一步
        抛异常不能让其余两步这一轮不跑（下一轮在 10 分钟之后）；重放排最前，
        它最便宜也最要紧，不该排在可能删上几分钟目录的后两步后面。
        """
        unfinished = False
        for name, step in (("pending replay", self._replay_if_unsent),
                           ("disk watermark", self._cleanup_disk_step),
                           ("retention", self.janitor)):
            if self._stop.is_set():
                break
            try:
                unfinished = bool(step()) or unfinished
            except Exception as exc:
                print(f"[exec] janitor: {name}: {type(exc).__name__}: {exc}",
                      file=sys.stderr, flush=True)
        return unfinished

    def _replay_if_unsent(self) -> bool:
        # 上次没送达的终态：定期重试，别等下一次重启。
        if self._has_unsent_results():
            self.replay_pending()
        return False

    def _cleanup_disk_step(self) -> bool:
        self.cleanup_disk()
        return False

    # ------------------------------------------------------------ 心跳/领取
    def heartbeat(self) -> bool:
        # 先送没送达的终态（B1）：hub 一恢复，结果在下一次心跳之前就到了，
        # 槽位和锁马上释放。有界重放，绝不因为重放把心跳拖住或抛异常。
        self._replay_pending_quietly()
        with self._lock:
            running = sorted(self._active_jobs | self._unreported)
        system = self._host_system()
        try:
            self.client.post_json("/api/hosts/heartbeat", {
                "host": self.host,
                "worker": self.worker_id,
                "running": running,
                "os": f"{sys.platform}-{os.name}",
                "version": __version__,
                "system": system,
            })
            return True
        except HubError as exc:
            print(f"[hub] heartbeat failed: {exc}", file=sys.stderr, flush=True)
            return False

    # ------------------------------------------------------------ 磁盘水位
    def disk_status(self, *, force: bool = False) -> disk.DiskStatus:
        """测量 runs_root 空闲与 runs 大小（只读，不删目录）。

        删除几十 GB 的 run 目录可能要好几分钟，绝不能放在心跳路径上，
        否则主机在 hub 眼里会失联。清理见 :meth:`cleanup_disk`。
        """
        now_ts = time.time()
        interval = 15.0 if force else DISK_SCAN_INTERVAL
        if (not self._disk_checked_at
                or now_ts - self._disk_checked_at >= interval):
            self._disk_status = disk.measure(
                self.runs_root,
                min_free_gb=self.config.min_free_gb,
                runs_max_gb=self.config.runs_max_gb,
                cache=self._run_size_cache,
                scan_budget=self.config.disk_scan_budget)
            self._disk_checked_at = now_ts
        return self._disk_status

    def cleanup_disk(self) -> disk.DiskStatus:
        """把 runs 清理到水位以下（慢操作；放在后台线程或 janitor 里跑）。

        janitor 和按需清理可能同时触发；已经有一份在删时直接返回上次的状态，
        不要两个线程抢着 rmtree 同一批目录。
        """
        if not self._disk_cleanup_running.acquire(blocking=False):
            return self._disk_status
        try:
            now_ts = time.monotonic()
            with self._lock:
                protected = set(self._active_jobs)
                # 上几轮删不动、还在退避里的目录这一轮不碰。
                backing_off = {name for name, (retry_at, _) in
                               self._disk_stuck.items() if retry_at > now_ts}
            status = disk.enforce(
                self.runs_root,
                min_free_gb=self.config.min_free_gb,
                runs_max_gb=self.config.runs_max_gb,
                protected=protected,
                cache=self._run_size_cache,
                scan_budget=self.config.disk_scan_budget,
                skip=backing_off,
                budget=DISK_CLEANUP_BUDGET)
            self._note_undeletable(status.undeletable, backing_off)
        finally:
            self._disk_cleanup_running.release()
        self._disk_status = status
        self._disk_checked_at = time.time()
        if status.reclaimed:
            print(f"[exec] disk watermark: removed "
                  f"{status.reclaimed} finished run dir(s), "
                  f"freed {status.reclaimed_bytes / disk.GB:.1f}G", flush=True)
        stuck = sorted(status.undeletable)
        if stuck and stuck != self._disk_undeletable_logged:
            shown = ", ".join(stuck[:5]) + (" ..." if len(stuck) > 5 else "")
            print(f"[exec] disk watermark: cannot fully remove {len(stuck)} "
                  f"run dir(s) under {self.runs_root} (files owned by another "
                  f"user?), skipped: {shown}", file=sys.stderr, flush=True)
        self._disk_undeletable_logged = stuck
        return status

    def _note_undeletable(self, undeletable: list[str],
                          backing_off: set[str]) -> None:
        """给这一轮真试过、又没删掉的目录记（或加长）退避；目录没了就忘掉。"""
        now_ts = time.monotonic()
        with self._lock:
            for name in undeletable:
                if name in backing_off:
                    continue
                previous = self._disk_stuck.get(name, (0.0, 0.0))[1]
                delay = min(DISK_STUCK_BACKOFF_MAX,
                            previous * 2 if previous else DISK_STUCK_BACKOFF)
                self._disk_stuck[name] = (now_ts + delay, delay)
            for name in list(self._disk_stuck):
                if not os.path.lexists(self.runs_root / name):
                    del self._disk_stuck[name]

    def request_disk_cleanup(self) -> bool:
        """单飞地启动一次后台清理；已在跑就返回 False。"""
        with self._disk_cleanup_lock:
            if self._disk_cleanup_thread and self._disk_cleanup_thread.is_alive():
                return False
            thread = threading.Thread(target=self._disk_cleanup_worker,
                                      daemon=True, name="exec-disk-cleanup")
            self._disk_cleanup_thread = thread
            thread.start()
            return True

    def _disk_cleanup_worker(self) -> None:
        try:
            self.cleanup_disk()
        except Exception as exc:  # pragma: no cover - 后台兜底
            print(f"[exec] disk cleanup: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)

    def _host_system(self) -> dict:
        status = self.disk_status()
        payload = status.to_dict()
        total, available = disk.memory_bytes()
        payload.update({
            "mem_total_gb": round(total / disk.GB, 1),
            "mem_free_gb": round(available / disk.GB, 1),
            "load1": disk.load_average(),
        })
        if not self.once:
            # 常驻执行器同时最多跑几个任务。hub 的槽位按类别计数，加起来可能
            # 比这个数大；执行器满了就不再来领，hub 据此不把它当首选成员。
            # 一次一任务的执行器（Cloud Run）同一主机名下有多个实例，不报。
            payload["max_jobs"] = self.config.max_jobs
        return payload

    def _claim_loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                live = {k: t for k, t in self._active.items() if t.is_alive()}
                self._active = live
                self._active_jobs = {k for k in self._active_jobs if k in live}
                at_capacity = len(live) >= self.config.max_jobs
            status = self.disk_status(force=bool(self._disk_status.low))
            if status.low:
                # 清理放到后台线程，心跳/对账不能被 rmtree 拖住。
                self.request_disk_cleanup()
                now_ts = time.time()
                if now_ts - self._disk_warned_at > 300:
                    self._disk_warned_at = now_ts
                    print(f"[exec] disk_low: {status.reason}; not claiming "
                          "new jobs", file=sys.stderr, flush=True)
                return
            if at_capacity:
                return
            if self.job_id:
                try:
                    job = self.client.post_json(
                        f"/api/exec/jobs/{self.job_id}/attach",
                        {"host": self.host, "worker": self.worker_id})
                except HubError as exc:
                    print(f"[exec] attach {self.job_id} failed: {exc}",
                          file=sys.stderr, flush=True)
                    self.exit_code = 3
                    return
                if not job:
                    self.exit_code = 3
                    return
            else:
                job = self.client.post_json("/api/exec/claim", {
                    "host": self.host, "worker": self.worker_id})
            if not job:
                return
            thread = threading.Thread(target=self._run_job, args=(job,),
                                      name=f"job-{job['id']}", daemon=True)
            with self._lock:
                self._active[job["id"]] = thread
                self._active_jobs.add(job["id"])
                # 领取和取消几乎同时发生：hub 返回的快照里已经带了取消请求，
                # 不等取消轮询（3 秒一次），准备阶段第一个检查点就中止。
                if job.get("cancel_requested"):
                    self._cancel_flags[job["id"]] = True
            thread.start()
            if self.once:
                thread.join()
                return

    def _reclaim_orphans(self) -> None:
        """执行器重启后，杀掉上一次进程留下的任务进程并结算。

        Python 进程被杀时，子进程（bash/dotnet）可能继续跑；hub 会把这些
        任务标成 needs_reconcile，但如果不主动清理，它们会一直占着槽位且
        永远不会触发超时。"""
        try:
            entries = list(self.runs_root.iterdir())
        except OSError:
            return
        for entry in entries:
            # runs 里的符号链接指向别处：不是上一个实例留下的任务目录。
            if disk.is_link(entry) or not entry.is_dir():
                continue
            marker = entry / ".running"
            if not marker.exists():
                continue
            try:
                owner = marker.read_text(encoding="utf-8").strip()
            except OSError:
                owner = ""
            if owner == self.worker_id:
                continue
            job_id = entry.name
            pid_text = ""
            try:
                pid_text = (entry / ".pid").read_text(encoding="utf-8").strip()
            except OSError:
                pass
            if pid_text.isdigit() and self._pid_matches(int(pid_text), job_id):
                self._kill_tree(int(pid_text), job_id)
            pending = self._pending_result(job_id)
            if pending is None:
                try:
                    self.client.post_json(
                        f"/api/exec/jobs/{job_id}/finish",
                        {"status": "error", "exit_code": None,
                         "error": "executor restarted; orphan job terminated"})
                except HubError:
                    pass
                self._schedule_cleanup(entry, "error")
            else:
                # 上一个实例已经把终态落盘：真实结果交给心跳前的重放去送，
                # 别再补一个 error 盖掉它。保留期按那份结果的状态算。
                self._schedule_cleanup(entry, str(pending.get("status") or "error"))
            try:
                marker.unlink()
            except OSError:
                pass

    def _pid_matches(self, pid: int, job_id: str) -> bool:
        """PID 可能被系统复用；只杀命令行里确实属于该任务的进程。"""
        try:
            if os.name == "nt":
                out = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\")"
                     ".CommandLine"],
                    capture_output=True, text=True, timeout=20)
                return job_id in (out.stdout or "")
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            return job_id in raw.replace(b"\0", b" ").decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            return False

    def _kill_tree(self, pid: int, job_id: str) -> None:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                               capture_output=True, timeout=30)
            else:
                from .proc_linux import unit_name
                subprocess.run(["systemctl", "--user", "stop",
                                unit_name(job_id) + ".scope"],
                               capture_output=True, timeout=30)
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    pass
        except (OSError, subprocess.SubprocessError):
            pass

    def _run_once(self) -> None:
        # 幂等：``run()`` 已经做过一次，直接调 ``_run_once``（测试、嵌入）时补上。
        self._recover_partial_pending_once()
        self.heartbeat()
        # 一次性执行器：任务跑多久就要心跳多久，否则 hub/provider 会当它失联。
        # 不带 --job-id 的 --once 也一样：没有心跳，15 分钟后 hub 就按主机失联
        # 把这条还在跑的任务回收成 error。
        done = threading.Event()
        interval = max(1.0, min(30.0, self.config.poll_interval * 10))

        def beat() -> None:
            while not done.wait(interval):
                self.heartbeat()

        beater = threading.Thread(target=beat, daemon=True, name="exec-beat")
        beater.start()
        try:
            self._claim_loop()
        finally:
            done.set()
            beater.join(timeout=5)
        # 终态没送达就再试一次（容器马上要回收，pending 文件留不下来）。
        if self._has_unsent_results():
            self._replay_pending_quietly(budget=REPLAY_FINAL_BUDGET)
        self.heartbeat()

    # ------------------------------------------------------------ 单个任务
    def _run_job(self, job: dict) -> None:
        job_id = job["id"]
        run_dir = self.runs_root / job_id
        work = run_dir / "work"
        tmp = run_dir / "tmp"
        run_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(run_dir, 0o700)
            except OSError:
                pass
        (run_dir / ".running").write_text(self.worker_id, encoding="utf-8")
        work.mkdir(parents=True, exist_ok=True)
        tmp.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            for private in (work, tmp):
                try:
                    os.chmod(private, 0o700)
                except OSError:
                    pass
        profile = job.get("profile_data") or {}
        timeout = int(job["timeout"]) if job.get("timeout") is not None else 3600
        deadline = time.time() + timeout
        outcome = {"status": "error", "exit_code": None, "error": ""}
        tree = None
        pump = None
        try:
            mirror = self._mirror_for(job["project"])
            sha = job.get("sha") or ""
            if not sha:
                raise RuntimeError("job has no commit sha")

            self._checkpoint(job_id, deadline)
            # Cloud Run + cloudrun.git：先从远端仓库取 hub 推过去的临时 ref；
            # 提交到手就不再从 hub 下载 bundle（hub 链路慢），否则照旧走 bundle。
            relayed = False
            if (os.environ.get("CALLTABLE_GIT_URL")
                    and os.environ.get("CALLTABLE_GIT_REFS")):
                relayed = self._fetch_git_relay(job_id, mirror, sha, deadline)
                self._checkpoint(job_id, deadline, "git relay fetch")
            if job.get("bundle_url") and not relayed:
                bundle = run_dir / "upload.bundle"
                self.client.download(job["bundle_url"], bundle)
                self._checkpoint(job_id, deadline, "bundle download")
                # 下载在锁外，只有 ingest 在镜像锁里；等锁时照样看取消和超时。
                try:
                    with self._mirror_locked(job_id, mirror, deadline):
                        gitops.ingest_bundle(mirror, bundle)
                except gitops.GitError:
                    # 增量包的前置提交不在本机镜像里（新执行器、Cloud Run 的全新
                    # 容器）：改取整包。先删掉增量包——download 见到同名文件会带
                    # Range 续传，把整包的后半段追加到增量包后面，文件头仍是增量包。
                    bundle.unlink(missing_ok=True)
                    self.client.download(job["bundle_url"] + "?full=1", bundle)
                    with self._mirror_locked(job_id, mirror, deadline):
                        gitops.ingest_bundle(mirror, bundle)
                bundle.unlink(missing_ok=True)
            if not gitops.has_commit(mirror, sha):
                bundle = run_dir / "full.bundle"
                self.client.download(f"/api/jobs/{job_id}/bundle?full=1", bundle)
                with self._mirror_locked(job_id, mirror, deadline):
                    gitops.ingest_bundle(mirror, bundle)
                bundle.unlink(missing_ok=True)
            self._checkpoint(job_id, deadline, "bundle fetch")
            if not gitops.has_commit(mirror, sha):
                raise RuntimeError(f"commit {sha} is not available in the executor mirror")

            # 每个任务独立 clone --shared：不用 worktree，避免并发任务共享镜像
            # refs 时互相覆盖 refs/remotes/origin/main。
            base_ref_sha = job.get("base_ref_sha") or ""
            if base_ref_sha and not gitops.has_commit(mirror, base_ref_sha):
                bundle = run_dir / "base.bundle"
                self.client.download(
                    f"/api/jobs/{job_id}/bundle?full=1&sha={base_ref_sha}", bundle)
                with self._mirror_locked(job_id, mirror, deadline):
                    gitops.ingest_bundle(mirror, bundle)
                bundle.unlink(missing_ok=True)
            gitops.clone_shared(mirror, work, sha)
            if os.name != "nt":
                # clone_shared 会重建 work，权限需要在 clone 之后再收紧一次。
                try:
                    os.chmod(work, 0o700)
                except OSError:
                    pass
            self._checkpoint(job_id, deadline, "checkout")
            if base_ref_sha and job.get("base_ref"):
                gitops.set_base_ref(work, job["base_ref"], base_ref_sha)

            script = self._write_launcher(run_dir, job, profile, work)
            env = self._build_env(job, profile, tmp, work)
            argv = self._argv(script)
            # 取消轮询 3 秒一次；拉起进程前直接问一次 hub，准备期间到达的
            # 取消不会让进程再跑起来。
            self._refresh_cancel(job_id)
            self._checkpoint(job_id, deadline, "before launch")

            tier = job.get("systemd") or {}
            tree = proc.spawn(
                argv=argv, cwd=work, env=env, job_id=job_id,
                use_systemd=self.use_systemd,
                memory_max=tier.get("memory_max"),
                cpu_weight=tier.get("cpu_weight"),
                slice=tier.get("slice"),
                cpu_rate_percent=(job.get("cpu_rate_percent")
                                  or self.config.cpu_rate_percent),
                soft_memory_bytes=parse_size(tier.get("memory_max")),
            )
            try:
                (run_dir / ".pid").write_text(str(tree.popen.pid), encoding="utf-8")
            except OSError:
                pass
            with self._lock:
                self._running_procs[job_id] = tree

            pump = LogPump(self.client, job_id, tree.popen.stdout)
            pump.start()
            sampler = threading.Thread(target=self._sample_loop,
                                       args=(job_id, tree), daemon=True)
            sampler.start()

            status, limit_error = self._supervise(job, tree, job_id)
            try:
                code = tree.wait(timeout=10)
            except subprocess.TimeoutExpired:
                # 主进程已退出但孙进程还继承着管道：给日志 10 秒收尾，
                # 然后结束整个进程组/Job，绝不能让它把任务拖住。
                tree.terminate(3)
                code = tree.wait(timeout=10)
            # 主进程已退出时，孙进程可能还活着并占着 stdout。无条件收掉
            # 整个进程组/Job，管道才会 EOF；不能让后台进程拖住收尾。
            tree.terminate(2)
            drained = pump.finish()
            sampler.join(timeout=5)
            outcome = {"status": status, "exit_code": code, "error": limit_error}

            notes = []
            if not drained:
                # 进程组、父子闭包和带 token 的后代都收过了，管道还没读到头：
                # 有认不出来的进程占着它。不等它，任务照常结算，留一句说明。
                notes.append("a process the executor could not find still holds "
                             "the job output; stopped reading the log after "
                             f"{LOG_DRAIN_SECONDS:.0f}s")
            # 被撤回的任务不收产物：hub 已经结算（或重新排队）了这条任务。看的
            # 是撤回标记本身——主进程先退出、收尾期间才被撤回的也算。
            if not self._revoked.get(job_id):
                notes += self._collect_artifacts(job_id, work,
                                                 profile.get("artifacts") or [])
                notes += self._capture_diff(job, run_dir, work, mirror, status)
            if notes:
                extra = "; ".join(notes)
                outcome["error"] = (f"{outcome['error']}; {extra}"
                                   if outcome["error"] else extra)
        except Aborted as exc:
            outcome = {"status": exc.status, "exit_code": None,
                       "error": "aborted during preparation"}
            if tree is not None:
                tree.terminate(3)
        except Exception as exc:
            # 已经收到取消请求时，准备阶段的失败（多半就是被取消打断的）
            # 照样报 cancelled，原始错误留在说明里。
            cancelled = bool(self._cancel_flags.get(job_id))
            outcome = {"status": "cancelled" if cancelled else "error",
                       "exit_code": None,
                       "error": (f"cancel requested; {type(exc).__name__}: {exc}"
                                 if cancelled
                                 else f"{type(exc).__name__}: {exc}")}
            if tree is not None:
                tree.terminate(3)
        finally:
            if tree is not None:
                # 日志管道已经放弃等了（还有进程占着写端）：读线程读到头时自己
                # 关，这里不再为它卡一个线程。
                tree.close(close_stdout=not (pump is not None
                                             and pump.abandoned.is_set()))
                with self._lock:
                    self._running_procs.pop(job_id, None)
            with self._lock:
                # hub 已经撤回的任务不上报（见 _revoked_reason）：不管本地是怎么
                # 结束的，这份结果要么被拒收，要么（旧 hub）会盖掉 hub 自己的记录。
                revoked = self._revoked.pop(job_id, "")
                # 先记「未上报」再移出 active：两者之间的心跳不能漏报这条任务，
                # 否则 hub 会按「心跳里没有」把它回收成 error。
                if not revoked:
                    self._unreported.add(job_id)
                self._active_jobs.discard(job_id)
                self._cancel_flags.pop(job_id, None)
            try:
                (run_dir / ".running").unlink()
            except OSError:
                pass
            if revoked:
                print(f"[exec] {job_id}: stopped local work and reported "
                      f"nothing: {revoked}", file=sys.stderr, flush=True)
                self._schedule_cleanup(run_dir, "error")
            else:
                self._finish(job_id, outcome)
                self._schedule_cleanup(run_dir, outcome["status"])

    # ------------------------------------------------------------ 准备阶段
    def _mirror_for(self, project: str) -> Path:
        """镜像路径必须在 mirror_root 之内（I4）。"""
        if not valid_project_name(project):
            raise RuntimeError(f"invalid project name: {project!r}")
        root = self.mirror_root.resolve()
        path = (root / f"{project}.git").resolve()
        if not path.is_relative_to(root):
            raise RuntimeError(f"mirror path escapes mirror_root: {path}")
        return path

    @contextlib.contextmanager
    def _mirror_locked(self, job_id: str, mirror: Path, deadline: float):
        """拿镜像写锁（``gitops.mirror_lock``）；等的时候不干等。

        持锁的可能是别的任务（正在做大 ingest，或者在等一次最长 300 秒的 relay
        fetch），也可能是同一台机器上 hub、``ct seed`` 的进程。每隔
        :data:`MIRROR_LOCK_POLL` 秒回头看一次取消、超时和撤回：检查点会抛
        :class:`Aborted`，这时锁还没拿到，什么都不用放。拿到之后在锁里做的是
        本地 git 操作（relay 的 fetch 自己有超时），不再检查。
        """
        lock = gitops.mirror_lock(mirror)
        while not lock.acquire(timeout=MIRROR_LOCK_POLL):
            self._checkpoint(job_id, deadline, "waiting for the mirror")
        try:
            yield
        finally:
            lock.release()

    def _fetch_git_relay(self, job_id: str, mirror: Path, sha: str,
                         deadline: float) -> bool:
        """``CALLTABLE_GIT_URL`` + ``CALLTABLE_GIT_REFS``：从远端仓库取临时 ref。

        返回任务提交是否已在镜像里。任何失败只记一行日志、返回 False，
        调用方照旧走 hub bundle。token 只经环境变量形式的 git 配置
        （``GIT_CONFIG_COUNT``）传给 git：不进 argv、不写镜像配置、不进日志。
        """
        url = os.environ.get("CALLTABLE_GIT_URL", "").strip()
        refs = os.environ.get("CALLTABLE_GIT_REFS", "").strip().rstrip("/")
        if not url or not refs:
            return False
        token = os.environ.get("CALLTABLE_GIT_TOKEN", "").strip()
        secrets = [token] if token else []
        try:
            if not _GIT_RELAY_REFS_RE.fullmatch(refs):
                raise RuntimeError(f"bad CALLTABLE_GIT_REFS {refs!r}")
            if url.startswith("-"):
                raise RuntimeError("bad CALLTABLE_GIT_URL")
            env = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
            if token:
                basic = base64.b64encode(
                    f"x-access-token:{token}".encode("utf-8")).decode("ascii")
                secrets.append(basic)
                index = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
                env.update({"GIT_CONFIG_COUNT": str(index + 1),
                            f"GIT_CONFIG_KEY_{index}": "http.extraheader",
                            f"GIT_CONFIG_VALUE_{index}":
                                f"Authorization: Basic {basic}"})
            # 建镜像和往里写 ref 的 fetch 在同一把镜像锁里（见
            # gitops.mirror_lock），和同一镜像上的 ingest 不交错；等锁时看取
            # 消和超时（_mirror_locked）。这是唯一在锁里等网络的地方：fetch
            # 有 budget 超时兜底，而且 relay 模式（环境变量里是这一个任务的
            # ref 前缀）一个进程只跑一个任务，没有别的任务排队等它。
            # has_commit 只读，放在锁外。
            with self._mirror_locked(job_id, mirror, deadline):
                # 等锁花掉的时间也要算进去：拿到锁之后再按剩下的预算定超时。
                budget = min(GIT_RELAY_FETCH_TIMEOUT, (deadline - time.time()) / 2)
                if budget < GIT_RELAY_MIN_TIMEOUT:
                    print(f"[exec] {job_id}: git relay skipped: not enough time "
                          "left; using hub bundles", flush=True)
                    return False
                gitops.ensure_mirror(mirror)
                started = time.time()
                gitops.git(["-C", str(mirror), "fetch", "--no-tags", "--quiet", url,
                            f"+{refs}/*:refs/calltable/relay/*"],
                           env=env, input_data="",
                           timeout=budget)
            if not gitops.has_commit(mirror, sha):
                print(f"[exec] {job_id}: git relay: commit {sha[:12]} not in "
                      f"{refs}; falling back to hub bundles", flush=True)
                return False
            print(f"[exec] {job_id}: git relay: fetched {refs} from {url} in "
                  f"{time.time() - started:.1f}s", flush=True)
            return True
        except Aborted:
            # 等镜像锁时被取消、超时或撤回：交给 _run_job 收尾，不能当成 fetch
            # 失败而回退到 hub bundle 接着往下跑。
            raise
        except Exception as exc:
            message = " ".join(str(exc).split())
            for secret in secrets:
                message = message.replace(secret, "***")
            print(f"[exec] {job_id}: git relay fetch failed, falling back to hub "
                  f"bundles: {type(exc).__name__}: {message[:500]}", flush=True)
            return False

    def _refresh_cancel(self, job_id: str) -> None:
        """向 hub 查一次这条任务是否已请求取消（查不到就沿用已知状态）。

        这一步只是提前发现取消，hub 出任何问题（断开连接、超时、返回的
        不是 JSON）都不能让没人取消的任务因此失败：照常拉起进程，之后的
        取消交给轮询线程。超时取短，慢吞吞的 hub 不能把拉起拖一分钟。
        """
        if self._cancel_flags.get(job_id):
            return
        try:
            state = self.client.get_json(f"/api/jobs/{job_id}", timeout=10)
        except (HubError, OSError, ValueError):
            return
        self._note_job_state(job_id, state)

    def _checkpoint(self, job_id: str, deadline: float, stage: str = "") -> None:
        if self._cancel_flags.get(job_id):
            raise Aborted("cancelled")
        if self._revoked.get(job_id):
            raise Aborted(REVOKED)
        # 用 >=：预算为 0（timeout=0）时必须立刻中止，不能靠时钟再走一格里。
        if time.time() >= deadline:
            raise Aborted("timeout")

    def _supervise(self, job: dict, tree, job_id: str) -> tuple[str, str]:
        timeout = int(job["timeout"]) if job.get("timeout") is not None else 3600
        started = job.get("started")
        if isinstance(started, (int, float)) and started > 0:
            # hub 记录的接收时间是预算起点；检出/安装已经花掉的时间要扣掉。
            timeout = max(0, timeout - max(0, time.time() - float(started)))
        deadline = time.time() + timeout
        status = "succeeded"
        error = ""
        while True:
            code = tree.poll()
            if code is not None:
                break
            if self._revoked.get(job_id):
                # hub 已经不认这条任务是本执行器在跑：停掉，不再占着主机。
                status = REVOKED
                error = self._revoked.get(job_id) or ""
                tree.terminate(5)
                break
            if getattr(tree, "soft_limit_exceeded", False):
                # direct 模式没有 cgroup：采样连续两次超限后执行器自己动手。
                status = "error"
                error = "memory limit exceeded (soft, direct mode)"
                tree.terminate(5)
                break
            if time.time() >= deadline or self._cancel_flags.get(job_id):
                status = "cancelled" if self._cancel_flags.get(job_id) else "timeout"
                tree.terminate(5)
                break
            time.sleep(0.4)
        if tree.poll() is None:
            tree.terminate(5)
        if status == "succeeded" and tree.poll() not in (0, None):
            status = "failed"
        return status, error

    def _sample_loop(self, job_id: str, tree) -> None:
        interval = self.config.sample_interval
        while tree.poll() is None and not self._stop.is_set():
            sample = tree.sample()
            try:
                self.client.post_json(f"/api/jobs/{job_id}/samples", {
                    "samples": [{
                        "cpu_usec": sample.cpu_usec,
                        "mem_current": sample.mem_current,
                        "mem_peak": sample.mem_peak,
                    }]})
            except HubError:
                pass
            time.sleep(interval)

    # ------------------------------------------------------------ 终态上报
    def _pending_path(self, job_id: str) -> Path:
        return self.pending_dir / f"{job_id}.json"

    def _has_unsent_results(self) -> bool:
        """本地还有没有没送达的终态（盘上的 pending，或写不进盘的内存副本）。"""
        with self._lock:
            if self._unpersisted:
                return True
        try:
            return any(self.pending_dir.glob("*.json"))
        except OSError:
            return False

    def _result_pending(self, job_id: str) -> bool:
        """这份终态还在本地（盘上的 pending 文件，或写不进盘时的内存副本）。"""
        with self._lock:
            if job_id in self._unpersisted:
                return True
        return self._pending_path(job_id).exists()

    def _pending_result(self, job_id: str) -> dict | None:
        """读一份还没送达的终态；盘上的优先，其次内存副本。"""
        with self._lock:
            outcome = self._unpersisted.get(job_id)
        if isinstance(outcome, dict):
            return outcome
        try:
            outcome = json.loads(self._pending_path(job_id).read_text(
                encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return outcome if isinstance(outcome, dict) else None

    def _persist_pending(self, job_id: str, outcome: dict) -> bool:
        """上报之前先把终态原子写进 ``pending/<job_id>.json``。

        先写 ``.<job_id>.json.tmp``、fsync、再 rename，最后刷目录项：崩溃或
        断电时盘上要么没有这份文件、要么是完整的一份，不会有半截 JSON。
        写不进去（磁盘满、只读、序列化失败）时结果退到内存副本，照样按心跳
        重放，只是执行器退出就没了——日志里写明这一点。
        """
        target = self._pending_path(job_id)
        partial = self.pending_dir / f".{job_id}.json{PENDING_TMP_SUFFIX}"
        try:
            payload = json.dumps(outcome, ensure_ascii=False)
            with open(partial, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(partial, target)
            _fsync_dir(self.pending_dir)
        except (OSError, TypeError, ValueError) as exc:
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass
            with self._lock:
                self._unpersisted[job_id] = outcome
            print(f"[exec] cannot persist pending finish for {job_id} ({exc}); "
                  "the result is kept in memory only and lost if the executor "
                  "exits", file=sys.stderr, flush=True)
            return False
        with self._lock:
            self._unpersisted.pop(job_id, None)
        return True

    def _settle(self, job_id: str) -> None:
        """这份终态已了结：删 pending、清内存副本与退避记录，心跳不再报告它。"""
        try:
            self._pending_path(job_id).unlink(missing_ok=True)
        except OSError as exc:
            print(f"[exec] cannot remove pending finish for {job_id}: {exc}",
                  file=sys.stderr, flush=True)
        with self._lock:
            self._unpersisted.pop(job_id, None)
            self._replay_after.pop(job_id, None)
            self._unreported.discard(job_id)

    def _deliver(self, job_id: str, outcome: dict,
                 timeout: float | None = None) -> str | None:
        """把一份终态送一次（任务线程和心跳前的重放共用一个入口）。

        返回 ``"reported"``（hub 收下了）、``"settled"``（这份结果已经了结，
        不必再送）或 ``None``（另一个线程正在送它）。没送到时抛 HubError，
        结果原样留在 pending 里。同一个任务同时只有一个线程在送，重放和任务
        线程不会把同一份结果发两遍。``timeout`` 是单次请求的超时：重放用它把
        一整轮限在预算内，免得一个卡住的请求把心跳拖过重放预算。
        """
        with self._lock:
            if job_id in self._delivering:
                return None
            if job_id not in self._unpersisted and not self._pending_path(
                    job_id).exists():
                return "settled"
            self._delivering.add(job_id)
        try:
            try:
                if timeout is None:
                    response = self.client.post_json(
                        f"/api/exec/jobs/{job_id}/finish", outcome)
                else:
                    response = self.client.post_json(
                        f"/api/exec/jobs/{job_id}/finish", outcome,
                        timeout=timeout)
            except HubError as exc:
                if _finish_rejected(exc):
                    # hub 明确拒收（响应带 finish_rejected）：重试没有别的结果。
                    # 结果就此丢掉，所以留一行说明是谁、为什么。
                    print(f"[exec] hub refused the result for {job_id} "
                          f"({exc.payload.get('finish_reason') or exc.status}): "
                          f"{exc.payload.get('error') or exc}; reported "
                          f"{_result_text(outcome)}; dropped",
                          file=sys.stderr, flush=True)
                    self._settle(job_id)
                    return "settled"
                raise
            _note_kept_result(job_id, outcome, response)
            self._settle(job_id)
            return "reported"
        finally:
            with self._lock:
                self._delivering.discard(job_id)

    def _finish(self, job_id: str, outcome: dict) -> bool:
        """终态先原子落盘，再指数退避重试上报（最长 10 分钟）。

        落盘在最前面：任务线程、心跳前的重放、以及重启后的下一个执行器都能
        接着送，短暂错误（连不上、超时、5xx）不丢结果。

        先登记 ``_unreported`` 再落盘：落盘会先把这份结果暴露给心跳前的重放，
        那个线程可能会抢先送达并在 :meth:`_settle` 里把它从 ``_unreported``
        摘掉。顺序反过来的话，这里会在送达之后又把它登记回去，心跳就会永远
        报一条早就结束的任务。
        """
        with self._lock:
            self._unreported.add(job_id)
        persisted = self._persist_pending(job_id, outcome)
        delay = 1.0
        started = time.time()
        while True:
            try:
                result = self._deliver(job_id, outcome)
            except HubError as exc:
                elapsed = time.time() - started
                if elapsed >= FINISH_BUDGET:
                    where = ("pending" if persisted else
                             "memory only (lost if the executor exits)")
                    print(f"[exec] finish for {job_id} failed after "
                          f"{int(elapsed)}s; queued for replay from {where}: "
                          f"{exc}", file=sys.stderr, flush=True)
                    return False
                print(f"[exec] finish for {job_id} failed ({exc}); "
                      f"retrying in {delay:.0f}s", file=sys.stderr, flush=True)
                time.sleep(min(delay, FINISH_MAX_DELAY))
                delay = min(delay * 2, FINISH_MAX_DELAY)
                continue
            if result is not None:
                return True
            # 另一个线程（心跳前的重放）正在送同一份结果：等它，别再发一遍。
            if not self._result_pending(job_id):
                return True
            if time.time() - started >= FINISH_BUDGET:
                return False
            time.sleep(0.2)

    # ------------------------------------------------------------ 终态重放
    def _recover_partial_pending_once(self) -> None:
        """启动时补完崩溃在 fsync 与 rename 之间的临时文件（只做一次）。

        只能在任何任务线程开始写 pending 之前跑：正在写入的 ``.tmp`` 既不完整
        也不能改名，混进重放会被挪成 ``.bad`` 或被提前 rename 掉。"""
        with self._lock:
            if self._pending_recovered:
                return
            self._pending_recovered = True
        self._recover_partial_pending()

    def _recover_partial_pending(self) -> None:
        """补完崩溃在 fsync 与 rename 之间的那份临时文件，清掉没用的残留。"""
        try:
            partials = sorted(self.pending_dir.glob(
                f".*.json{PENDING_TMP_SUFFIX}"))
        except OSError:
            return
        for partial in partials:
            job_id = partial.name[1:-len(".json" + PENDING_TMP_SUFFIX)]
            if not job_id:
                self._set_aside(partial, "bad temporary file name")
                continue
            target = self._pending_path(job_id)
            if target.exists():
                # 正式的 pending 已经在（写新的时旧的还没删）：临时文件没用。
                try:
                    partial.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            try:
                json.loads(partial.read_text(encoding="utf-8"))
                os.replace(partial, target)
            except (OSError, ValueError) as exc:
                self._set_aside(partial, f"unusable temporary file: {exc}")

    def _set_aside(self, path: Path, reason: str) -> None:
        """把读不了的 pending 改名成 ``*.bad``：留着查原因，但不再每轮重试。"""
        try:
            path.replace(path.with_name(path.name + ".bad"))
        except OSError:
            return
        print(f"[exec] pending {path.name} moved aside ({reason})",
              file=sys.stderr, flush=True)

    def _replay_wait(self, job_id: str) -> float:
        """这份结果还要等多久才能再试（只有 hub 明确答复过的失败才退避）。"""
        with self._lock:
            entry = self._replay_after.get(job_id)
        if not entry:
            return 0.0
        return max(0.0, entry[0] - time.monotonic())

    def _back_off(self, job_id: str) -> None:
        with self._lock:
            previous = self._replay_after.get(job_id, (0.0, 0.0))[1]
        delay = min(REPLAY_BACKOFF_MAX,
                    previous * 2 if previous else REPLAY_BACKOFF)
        with self._lock:
            self._replay_after[job_id] = (time.monotonic() + delay, delay)

    def _snapshot_inherited_results(self) -> set[str]:
        """记下启动时还没送出去的终态：这些是上一个执行器实例留下的任务。

        它们在 hub 上还绑着旧 worker。本实例的第一次心跳会按
        ``executor worker changed`` 无条件把它们结算成 error（hub 的
        ``Store.heartbeat`` 先判 worker，之后才看 ``running``），所以只把任务
        报进 ``running`` 保护不了，必须推迟第一次心跳。
        """
        try:
            paths = sorted(self.pending_dir.glob("*.json"))
        except OSError:
            paths = []
        with self._lock:
            self._inherited = ({path.stem for path in paths}
                               | set(self._unpersisted))
            return set(self._inherited)

    def _undelivered_inherited(self) -> set[str]:
        """继承的结果里还有哪些没送到（盘上的 pending 或内存副本）。"""
        with self._lock:
            inherited = set(self._inherited)
            memory = set(self._unpersisted)
        if not inherited:
            return set()
        present: set[str] = set()
        try:
            for path in self.pending_dir.glob("*.json"):
                present.add(path.stem)
        except OSError:
            pass
        return inherited & (memory | present)

    def _refused_results(self) -> set[str]:
        """hub 明确答复过拒收、正在退避的结果（见 :meth:`_back_off`）。"""
        with self._lock:
            return set(self._replay_after)

    def _await_inherited_results(self, grace: float | None = None) -> bool:
        """有界推迟第一次心跳/领任务，先把上一个实例留下的结果送出去。

        只对启动时继承的结果生效：本实例自己任务的终态不需要推迟心跳（它们
        还在 ``running`` 里）。窗口默认 :data:`INHERITED_RESULT_GRACE`，到点照常
        心跳——那时 hub 可能已经把旧任务回收成 error，真实结果只剩一条说明，
        但主机不能因此一直不心跳、不领任务。一次性执行器（Cloud Run 每次都是
        全新容器，没有上一个实例）不推迟，避免拖住 attach。

        只等「还可能送得出去」的结果：hub 已经明确答复拒收的（没有
        ``finish_rejected`` 标记的 4xx，例如旧 hub 对已清理任务回的 404）再等
        也不会变，留在 pending 里按退避重放，不为它推迟心跳——否则只要盘上有
        一份这样的旧结果，执行器每次重启都要白等满整个窗口。
        返回是否全部送达。
        """
        pending = self._undelivered_inherited()
        if not pending or self.once:
            return not pending
        window = float(INHERITED_RESULT_GRACE if grace is None else grace)
        deadline = time.monotonic() + max(0.0, window)
        announced = False
        while not self._stop.is_set():
            waiting = self._undelivered_inherited() - self._refused_results()
            if not waiting:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not announced:
                announced = True
                print(f"[exec] holding the first heartbeat until {len(waiting)} "
                      f"result(s) left by the previous executor are delivered "
                      f"(at most {window:.0f}s)", flush=True)
            self._replay_pending_quietly(budget=min(REPLAY_BUDGET, remaining))
            if not self._undelivered_inherited() - self._refused_results():
                break
            self._stop.wait(min(INHERITED_HOLD_PAUSE,
                                max(0.0, deadline - time.monotonic())))
        left = self._undelivered_inherited()
        refused = left & self._refused_results()
        if left - refused:
            print(f"[exec] {len(left - refused)} inherited result(s) still "
                  f"undelivered after {window:.0f}s; heartbeating anyway (the "
                  f"hub may reap those jobs as worker changed)",
                  file=sys.stderr, flush=True)
        if refused:
            print(f"[exec] the hub refused {len(refused)} inherited result(s); "
                  f"not holding the heartbeat for them (kept in pending and "
                  f"retried with backoff)", file=sys.stderr, flush=True)
        return not left

    def _replay_pending_quietly(self, budget: float | None = None) -> int:
        """重放一次，但绝不让重放把心跳、启动或退出弄挂。"""
        try:
            return self.replay_pending(budget=budget)
        except Exception as exc:  # pragma: no cover - 兜底：心跳/退出优先
            print(f"[exec] pending replay: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
            return 0

    def replay_pending(self, budget: float | None = None) -> int:
        """重放没送达的终态（心跳前、janitor、启动时各调一次）。

        有界：整轮不超过 ``budget`` 秒（默认 :data:`REPLAY_BUDGET`，单次请求也
        按剩余预算设超时，一个卡住的请求不能把心跳拖过预算）、最多真正试
        :data:`REPLAY_MAX_FILES` 份、最多看 :data:`REPLAY_MAX_WALK` 个候选。
        hub 这会儿用不了（连不上、超时、5xx）就立刻收手；hub 明确答复的失败按
        任务退避，且退避中的结果只是本轮跳过、不占尝试名额。候选从上一轮停下
        的位置轮转，所以积压的结果不会被前面那些退避中的结果永远挡住。
        """
        budget = REPLAY_BUDGET if budget is None else max(0.0, float(budget))
        deadline = time.monotonic() + budget
        # 这里**不**碰 ``.tmp``：恢复只在启动时做一次，活跃写入的临时文件
        # 不能被重放挪走或提前 rename。
        try:
            paths = sorted(self.pending_dir.glob("*.json"))
        except OSError:
            paths = []
        with self._lock:
            memory = dict(self._unpersisted)
        candidates: list[tuple[str, Path | None]] = [(p.stem, p) for p in paths]
        candidates += [(job_id, None) for job_id in memory]
        total = len(candidates)
        if not total:
            return 0
        with self._lock:
            start = self._replay_cursor % total
            self._replay_cursor = (start + 1) % total   # 至少前进一格
        rotated = candidates[start:] + candidates[:start]
        replayed = 0
        attempts = 0
        walked = 0
        for walked, (job_id, path) in enumerate(rotated[:REPLAY_MAX_WALK], start=1):
            if attempts >= REPLAY_MAX_FILES:
                break
            if time.monotonic() >= deadline:
                print(f"[exec] pending replay used its {budget:.0f}s budget; "
                      "the rest is left for the next heartbeat",
                      file=sys.stderr, flush=True)
                break
            if self._replay_wait(job_id) > 0:
                continue
            outcome = memory.get(job_id) if path is None else self._read_pending(path)
            if not isinstance(outcome, dict):
                continue
            attempts += 1
            remaining = deadline - time.monotonic()
            try:
                # 单次请求也不能超预算：预算不够时最多再多给 1 秒，而不是用
                # 客户端的默认 60 秒把心跳拖死。
                result = self._deliver(job_id, outcome,
                                       timeout=max(1.0, remaining))
            except HubError as exc:
                if _hub_unavailable(exc):
                    print(f"[exec] pending finish still failing for {job_id}: "
                          f"{exc}", file=sys.stderr, flush=True)
                    break
                self._back_off(job_id)
                print(f"[exec] pending finish for {job_id} was refused: {exc}; "
                      "retrying later", file=sys.stderr, flush=True)
                continue
            if result == "reported":
                replayed += 1
                print(f"[exec] replayed pending finish for {job_id}", flush=True)
        with self._lock:
            self._replay_cursor = (start + walked) % max(1, total)
        return replayed

    def _read_pending(self, path: Path) -> dict | None:
        """读一份 pending；读不了的挪成 ``*.bad``（留着查原因，不再每轮重试）。"""
        try:
            outcome = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            self._set_aside(path, f"unreadable pending finish: {exc}")
            return None
        except OSError as exc:
            print(f"[exec] cannot read pending finish {path.name}: {exc}",
                  file=sys.stderr, flush=True)
            return None
        return outcome if isinstance(outcome, dict) else None

    # ------------------------------------------------------------ 环境与脚本
    def _write_launcher(self, run_dir: Path, job: dict, profile: dict,
                        work: Path) -> Path:
        shell = self.config.shell
        if shell.lower().endswith("cmd.exe"):
            raise RuntimeError(
                "cmd.exe launcher is not supported on Windows; install Git Bash "
                "and set config.shell to bash.exe (see README)")
        env_files = [str(x) for x in (profile.get("env_files") or [])]
        command = shlex.join([str(x) for x in job.get("cmd") or []])
        script = run_dir / "run.sh"
        lines = [
            "set -e",
            # 任务里所有产物都必须是 owner-only：LocalStorage 会拒绝组可写的
            # 目录链。发行版默认 umask 0002 时会放开，这里显式收紧。
            "umask 077",
            f'cd {shlex.quote(str(work))}',
        ]
        score = self.config.task_oom_score_adj
        if score:
            # 让 OOM killer 优先选任务而不是执行器。只有该文件存在且可写时
            # 才写：Windows / Git Bash 上没有 procfs，而 `echo > 文件 2>/dev/null`
            # 挡不住重定向失败本身的报错（bash 从左到右处理重定向，打开目标
            # 失败时 stderr 还没被重定向），日志里会每任务刷一条
            # "No such file or directory"。Linux 上该文件对自己永远可写，
            # 行为不变。
            lines.append(f"if [ -w {shlex.quote(OOM_SCORE_ADJ_PATH)} ]; then "
                         f"echo {int(score)} > "
                         f"{shlex.quote(OOM_SCORE_ADJ_PATH)}; fi")
        for path in env_files:
            quoted = shlex.quote(path)
            lines.append(f'if [ ! -r {quoted} ]; then echo "calltable: env file '
                         f'not readable: {path}" >&2; exit 97; fi')
            lines.append(f'. {quoted}')
        for setup in (profile.get("setup") or []):
            # 用子 shell 隔离，setup 里的 cd 不能影响真正的任务命令。
            lines.append("( %s )" % setup)
        lines.append(command)
        script.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return script

    def _argv(self, script: Path) -> list[str]:
        return [self.config.shell, str(script)]

    def _build_env(self, job: dict, profile: dict, tmp: Path,
                   work: Path) -> dict[str, str]:
        env = os.environ.copy()
        # 任务代码和它打的日志不该读到 hub 的 bearer token。只动这份副本：
        # 执行器自己仍从 os.environ 取 token（config.token_value）。profile 的
        # env 在这之后合并，所以仍然可以显式设置同名变量。
        for name in HUB_CREDENTIAL_ENV:
            env.pop(name, None)
        env.update({str(k): str(v) for k, v in (profile.get("env") or {}).items()})
        env["TMPDIR"] = str(tmp)
        env["TMP"] = str(tmp)
        env["TEMP"] = str(tmp)
        env["CALLTABLE_JOB_ID"] = job["id"]
        env["CALLTABLE_PROJECT"] = job["project"]
        env["CALLTABLE_HOST"] = job["host"]
        env["CALLTABLE_WORKTREE"] = str(work)
        env["CALLTABLE_SHA"] = job.get("sha") or ""
        env["CALLTABLE_BASE_SHA"] = (job.get("base_sha") or job.get("sha")
                              or job.get("base_ref_sha") or "")
        env["CALLTABLE_DIRTY"] = "1" if job.get("dirty") else "0"
        env["CALLTABLE_BASE_REF_SHA"] = job.get("base_ref_sha") or ""
        env["CALLTABLE_SUBMITTER"] = job.get("submitter") or ""
        # 构建/工具链默认值：任务结束不留常驻 MSBuild / VBCSCompiler / 遥测进程。
        env["MSBUILDDISABLENODEREUSE"] = "1"
        env["DOTNET_CLI_USE_MSBUILD_SERVER"] = "0"
        env["UseSharedCompilation"] = "false"
        env["DOTNET_CLI_TELEMETRY_OPTOUT"] = "1"
        env["DOTNET_NOLOGO"] = "1"
        env["LC_ALL"] = env.get("LC_ALL") or "C.UTF-8"
        env.pop("GIT_DIR", None)
        env.pop("GIT_WORK_TREE", None)
        env.pop("GIT_INDEX_FILE", None)
        return env

    # ------------------------------------------------------------ 产物
    def _collect_artifacts(self, job_id: str, work: Path,
                           patterns: list[str]) -> list[str]:
        """收集产物；任何失败只记一条说明，绝不改 status / exit_code（B3）。

        不能依赖 ``Path.glob("**/...")``：它会遍历 node_modules 等巨型目录，
        实测在 Windows 上超过 10 分钟，导致主进程已退出而 job 仍显示 running。
        这里用 os.walk 剪枝 + 总时限，保证任务结束不被产物收集拖住。

        匹配规则：

        * 模式先规整（:func:`_normalize_artifact_pattern`）：``./out/a.txt`` 与
          ``out/a.txt`` 等价，``out/`` 是整个目录；
        * 不含通配符的模式如果指到一个目录，收它下面的所有文件；
        * :data:`ARTIFACT_SKIP_DIRS` 里的大目录照旧剪掉，除非某条模式把它按
          字面写了出来（``dist/*.whl``、``**/coverage/lcov.info``），那就是明说
          要从那里收（:func:`_names_directory`）。

        一个文件都没匹配到时往任务日志里补一行说明（:meth:`_explain_no_artifacts`），
        不进返回的 notes：notes 会并进任务的 ``error``，而零匹配不是错误。
        """
        notes: list[str] = []
        seen: set[str] = set()
        count = 0
        root = work.resolve()
        regexes = []
        segments: list[tuple[str, ...]] = []
        literal_dirs: set[str] = set()
        for pattern in patterns:
            normalized = _normalize_artifact_pattern(pattern)
            text = pattern.strip()
            # 只收工作区里的东西：`..`、绝对路径、盘符都不是相对工作区的写法。
            if (".." in re.split(r"[\\/]+", text) or not normalized
                    or text.startswith(("/", "\\"))
                    or re.match(r"[A-Za-z]:", text)):
                notes.append(f"artifact pattern rejected: {pattern}")
                continue
            regexes.append((pattern, _artifact_regex(normalized)))
            parts = tuple(normalized.split("/"))
            segments.append(parts)
            if all(_is_literal(part) for part in parts):
                literal_dirs.add(normalized)
        if not regexes:
            return notes
        deadline = time.monotonic() + ARTIFACT_SCAN_SECONDS
        truncated = False
        scanned = 0
        pruned: set[str] = set()
        for dirpath, dirnames, filenames in os.walk(root):
            try:
                here = Path(dirpath).relative_to(root).parts
            except ValueError:
                here = ()
            kept = []
            for name in sorted(dirnames):
                if disk.is_link(Path(dirpath) / name):
                    continue
                if name in ARTIFACT_SKIP_DIRS and not any(
                        _names_directory(parts, (*here, name))
                        for parts in segments):
                    pruned.add(name)
                    continue
                kept.append(name)
            dirnames[:] = kept
            here_text = "/".join(here)
            # 整个目录都要的情况：某条不含通配符的模式就是这个目录或它的上级。
            whole = next((item for item in literal_dirs
                          if here_text == item or here_text.startswith(item + "/")),
                         None)
            for name in sorted(filenames):
                # 用 >=：时间预算 0 表示「不允许扫描」，必须立即计为截断（
                # Windows 上 time.monotonic() 精度 ~15.6ms，用 > 会漏判）。
                if time.monotonic() >= deadline:
                    truncated = True
                    break
                scanned += 1
                path = Path(dirpath) / name
                try:
                    rel = path.relative_to(root).as_posix()
                except ValueError:
                    continue
                if rel == changes.ARTIFACT_NAME:
                    # 保留给 --capture-diff，避免任务自己伪造改动补丁被普通产物收走。
                    continue
                matched = whole or next(
                    (pattern for pattern, regex in regexes if regex.fullmatch(rel)),
                    None)
                if matched is None or rel in seen:
                    continue
                seen.add(rel)
                count += 1
                if count > MAX_ARTIFACTS:
                    notes.append(f"artifact limit reached ({MAX_ARTIFACTS})")
                    return notes
                try:
                    resolved = path.resolve()
                    if not resolved.is_relative_to(root):
                        notes.append(f"artifact outside worktree skipped: {path}")
                        continue
                    if resolved.stat().st_size > MAX_ARTIFACT_BYTES:
                        notes.append(f"artifact too large skipped: {rel}")
                        continue
                    self.client.upload_file(
                        f"/api/jobs/{job_id}/artifacts", resolved,
                        headers={"X-Calltable-Path": urllib.parse.quote(rel)})
                except Exception as exc:
                    notes.append(f"artifact upload failed: {name}: "
                                 f"{type(exc).__name__}: {exc}")
            if truncated:
                break
        if truncated:
            notes.append(f"artifact scan truncated after "
                         f"{ARTIFACT_SCAN_SECONDS:.0f}s")
        if not seen:
            self._explain_no_artifacts(job_id, [pattern for pattern, _ in regexes],
                                       scanned, sorted(pruned), truncated)
        return notes

    def _capture_diff(self, job: dict, run_dir: Path, work: Path,
                      mirror: Path, status: str) -> list[str]:
        """``--capture-diff``：把命令对工作区的改动作为产物回传。

        和收产物一样，失败只记一条说明，不改 status / exit_code。普通产物收集
        会跳过 :data:`changes.ARTIFACT_NAME`，只有这里会上传这份文件。
        """
        mode = job.get("capture_diff") or ""
        if not mode or (mode != changes.CAPTURE_ALWAYS
                        and status != "succeeded"):
            return []
        job_id = job["id"]
        patch = run_dir / "changes.patch"
        try:
            count = changes.capture(mirror, work, job["sha"], job_id, run_dir,
                                    patch, drop_env=HUB_CREDENTIAL_ENV)
            self.client.upload_file(
                f"/api/jobs/{job_id}/artifacts", patch,
                headers={"X-Calltable-Path":
                         urllib.parse.quote(changes.ARTIFACT_NAME)})
        except Exception as exc:
            return [f"changes were not captured: {exc}"]
        finally:
            patch.unlink(missing_ok=True)
        self._append_log_line(
            job_id, f"captured changes to {count} file(s)"
            + (f"; apply them with: ct apply {job_id}" if count else ""))
        return []

    def _append_log_line(self, job_id: str, text: str) -> None:
        """往任务日志末尾补一行 ``[calltable] ...``；发不出去就算了。"""
        try:
            self.client.request(
                "POST", f"/api/jobs/{job_id}/logs",
                data=f"\n[calltable] {text}\n".encode("utf-8"),
                headers={"Content-Type": "application/octet-stream"})
        except Exception:
            pass

    def _explain_no_artifacts(self, job_id: str, patterns: list[str],
                              scanned: int, pruned: list[str],
                              truncated: bool) -> None:
        """产物模式一个文件都没匹配到：在任务日志末尾补一行说明。

        只是给看日志的人一个交代（模式写错了？输出目录被剪枝了？），不改任务
        的状态、退出码和 error；发不出去就算了。
        """
        shown = ", ".join(repr(pattern) for pattern in patterns[:8])
        if len(patterns) > 8:
            shown += f", ... ({len(patterns)} patterns)"
        details = [f"scanned {scanned} file(s)"]
        if truncated:
            details.append("the scan was cut short")
        if pruned:
            details.append(
                "skipped director" + ("y " if len(pruned) == 1 else "ies ")
                + ", ".join(pruned[:8]) + (" ..." if len(pruned) > 8 else "")
                + " (name one in a pattern to collect from it)")
        self._append_log_line(job_id, f"artifacts: no files matched {shown} "
                                      f"({'; '.join(details)})")

    # ------------------------------------------------------------ 清理
    def _schedule_cleanup(self, run_dir: Path, status: str) -> None:
        retention = (self.config.retention_success if status == "succeeded"
                     else self.config.retention_failure)
        finished = now()
        marker = run_dir / ".retention"
        try:
            marker.write_text(str(finished + retention), encoding="utf-8")
        except OSError:
            pass
        # 磁盘水位保护按「完成时间从旧到新」清理，需要一个明确的完成时间。
        try:
            (run_dir / disk.FINISHED_MARKER).write_text(str(finished),
                                                        encoding="utf-8")
        except OSError:
            pass

    def janitor(self) -> bool:
        """清掉过期 run 目录；正在跑的（.running）不碰，最后统一 worktree prune。

        一轮最多删 :data:`JANITOR_BUDGET` 秒（至少删一个）；到点还有过期目录没
        删就返回 True，由 janitor 循环提早安排下一轮。runs 里的符号链接不是 run
        目录，不看也不删。
        """
        cutoff = now()
        deadline = time.monotonic() + JANITOR_BUDGET
        unfinished = False
        # 和水位清理共用同一份「删不动」的退避：过期了却删不掉的目录不必每轮
        # 都把整棵树再走一遍。
        with self._lock:
            backing_off = {name for name, (retry_at, _) in
                           self._disk_stuck.items() if retry_at > time.monotonic()}
        stuck: list[str] = []
        try:
            entries = sorted(self.runs_root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if disk.is_link(entry) or not entry.is_dir():
                continue
            if entry.name in backing_off:
                continue
            marker = entry / ".running"
            if marker.exists():
                owner = ""
                try:
                    owner = marker.read_text(encoding="utf-8").strip()
                except OSError:
                    pass
                # 只有「本执行器当前在跑」的任务才受保护；上次崩溃留下的
                # .running 目录要按普通残留处理，否则永远清不掉。
                if not owner or owner == self.worker_id:
                    continue
            marker = entry / ".retention"
            try:
                expires = float(marker.read_text().strip())
            except (OSError, ValueError):
                try:
                    age = cutoff - entry.stat().st_mtime
                except OSError:
                    continue
                if age < self.config.retention_failure:
                    continue
                expires = 0
            if expires > cutoff:
                continue
            if unfinished:
                break  # 预算用完之后只是确认「还有没删的」，不再删
            shutil.rmtree(entry, ignore_errors=True)
            if os.path.lexists(entry):
                stuck.append(entry.name)
            if time.monotonic() >= deadline:
                unfinished = True
        else:
            unfinished = False
        self._note_undeletable(stuck, backing_off)
        # 旧版本用 worktree 建检出；每轮 prune 一次，清掉历史遗留登记（I5）。
        for mirror in self.mirror_root.glob("*.git"):
            try:
                gitops.git(["-C", str(mirror), "worktree", "prune"], check=False,
                           timeout=GIT_PRUNE_TIMEOUT)
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"[exec] janitor: git worktree prune in {mirror.name}: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return unfinished


class LogPump:
    """把进程输出按块上传：读线程 + 定时 flush 线程。"""

    def __init__(self, client: HubClient, job_id: str, stream):
        self.client = client
        self.job_id = job_id
        self.stream = stream
        self.buffer = bytearray()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        #: finish() 等不到管道读到头：之后读到的数据直接丢。
        self.abandoned = threading.Event()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.writer = threading.Thread(target=self._write, daemon=True)

    def start(self) -> None:
        self.reader.start()
        self.writer.start()

    def _read(self) -> None:
        try:
            while True:
                chunk = self.stream.read1(8192) if hasattr(self.stream, "read1") \
                    else self.stream.read(8192)
                if not chunk:
                    break
                if self.abandoned.is_set():
                    # 没有人再上传了：接着读只是为了不让占着管道的进程被写满的
                    # 管道卡住，数据不留（留着就是无上限地攒内存）。
                    continue
                with self.lock:
                    self.buffer.extend(chunk)
        except (OSError, ValueError):
            pass
        finally:
            self.stop_event.set()
            if self.abandoned.is_set():
                # 没有人等这条管道了，调用方也不会再来关：读到头（或读出错）
                # 的时候自己关掉，把 fd 还回去。
                try:
                    self.stream.close()
                except (OSError, ValueError):
                    pass

    def _write(self) -> None:
        while True:
            finished = self.stop_event.is_set()
            with self.lock:
                data = bytes(self.buffer[:LOG_CHUNK])
                del self.buffer[:len(data)]
            if data:
                self._post(data)
            elif finished:
                return
            if not data:
                time.sleep(LOG_FLUSH_SECONDS)

    def _post(self, data: bytes) -> None:
        for attempt in range(3):
            try:
                self.client.request("POST", f"/api/jobs/{self.job_id}/logs",
                                    data=data,
                                    headers={"Content-Type": "application/octet-stream"})
                return
            except HubError as exc:
                if attempt == 2:
                    print(f"[exec] log upload for {self.job_id} failed: {exc}",
                          file=sys.stderr, flush=True)
                else:
                    time.sleep(0.5 * (attempt + 1))

    def finish(self) -> bool:
        """把已经读到的日志送完。返回管道是否读到了头。

        最多等 :data:`LOG_DRAIN_SECONDS`：任务自己的进程都已经收掉了，还读不到
        头说明有别的进程占着管道的写端。那就放弃——读线程留在后台把后续数据
        读掉丢弃，管道关了它自己结束——不能让任务挂在这里。
        """
        self.reader.join(timeout=LOG_DRAIN_SECONDS)
        drained = not self.reader.is_alive()
        if not drained:
            self.abandoned.set()
            # 正好在这一刻读到头了：照常算读完，由调用方关管道（读线程可能
            # 没看到标记；它看到了、已经关过也无妨）。
            if not self.reader.is_alive():
                drained = True
                self.abandoned.clear()
        self.stop_event.set()
        self.writer.join(timeout=20)
        with self.lock:
            leftover = bytes(self.buffer)
            self.buffer.clear()
        if leftover:
            self._post(leftover)
        return drained


def serve(config: Config, *, once: bool = False,
          job_id: str | None = None) -> int:
    # 容器里没有 init 时执行器就是 PID 1（Cloud Run 镜像）：先拆出一个只管
    # 回收孤儿进程的 init，否则任务留下的后台进程会变成僵尸越积越多。
    # 必须在起任何线程之前做；不是 PID 1 时什么都不发生。
    proc_init.split_if_pid1()
    executor = Executor(config, once=once, job_id=job_id)
    try:
        executor.run()
    except KeyboardInterrupt:
        executor.stop()
    return executor.exit_code
