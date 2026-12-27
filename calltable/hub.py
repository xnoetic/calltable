"""hub：任务队列、主机、锁、日志、采样与产物的权威服务。

默认只监听 127.0.0.1（配置里显式写内网地址也可以）。
所有 /api/* 都需要 ``Authorization: Bearer <token>``；唯一例外是看板的产物
下载（``GET /api/jobs/<id>/artifacts/<name>?token=``），因为 <a download> 带不了
请求头；看板本身改用 fetch + header 下载，保留 query 入口只为兼容旧链接。

调度原子性见 :func:`calltable.db.Store.claim`；执行器对账见
:func:`calltable.db.Store.heartbeat`。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import select
import socket
import socketserver
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import RULES_CLIENT_VERSION, __version__, gitops
from .changes import CAPTURE_MODES
from .config import Config
from .dashboard import render_page
from .db import (FINISH_BAD_REQUEST, FINISH_CANCELLED, FINISH_CONFLICT,
                 FINISH_NOT_RUNNING, FINISH_OTHER_OWNER, FINISH_RECORDED,
                 FINISH_UNKNOWN, QUEUED, SUPERSEDE_MODES, SUPERSEDE_QUEUED,
                 TERMINAL, IdempotencyConflict, Store)
from .profiles import (Profile, find_profile, load_profiles, match_rule,
                       resolve_job)
from .provider import ProviderManager
from .util import (KEY_RE, MAX_ARTIFACT_PATTERNS, ON_DEMAND_STATUS_READY,
                   artifact_pattern_problem, iso, json_dumps, now,
                   parse_duration, validate_job_metadata, valid_project_name,
                   version_tuple)
from .webhooks import (WebhookDispatcher, deliveries_for_display,
                       validate_url)

MAX_JSON = 8 * 1024 * 1024
MAX_BUNDLE = 1024 * 1024 * 1024
MAX_ARTIFACT = 512 * 1024 * 1024
IO_BLOCK = 1024 * 1024
#: 写响应时一次交给 socket 的最大字节数。写超时按「一次 sendall」算：块小，慢
#: 链路上只要还有进度，就不会因为一大块没发完而被当成停顿。
WRITE_BLOCK = 64 * 1024
#: 响应已经发出、请求体还没读完时，关连接之前最多再读掉这么多字节、等这么久
#: （见 Handler._linger）。够一个 bundle 分块（客户端默认 4 MiB）和所有 JSON。
LINGER_BYTES = 8 * 1024 * 1024
LINGER_SECONDS = 5.0
#: lingering 期间单次 recv 的等待上限：对端发完了（或不发了）就不再等。
LINGER_PAUSE = 1.0
UPLOAD_SLOTS = 2
#: 单任务最多几个 webhook（防止误提交一个巨大的列表）。
MAX_JOB_WEBHOOKS = 10
#: 幂等 key 和 supersede key 的合法字符与长度。
IDEMPOTENCY_RE = KEY_RE
#: 0.3 新增能力的自述（客户端据此判断是否降级）。
CAPABILITIES = ["queue_eta", "wait_longpoll", "events_sse", "webhooks",
                "idempotency", "queue_hold", "exec_attach", "cloudrun", "providers",
                "base_check", "job_context", "supersede", "capture_diff",
                "kibotos"]


class BaseNotMerged(ValueError):
    """要验证的提交不包含基线（origin/main）：拒绝验收，HTTP 409。"""

    code = "base_not_merged"

    def __init__(self, message: str, *, sha: str, base_ref: str, base_sha: str):
        super().__init__(message)
        self.sha = sha
        self.base_ref = base_ref
        self.base_sha = base_sha

    def payload(self) -> dict:
        return {"error": str(self), "code": self.code, "sha": self.sha,
                "base_ref": self.base_ref, "base_ref_sha": self.base_sha}


class Hub:
    def __init__(self, config: Config, store: Store | None = None, *,
                 cloudrun_api=None, provider_apis: dict | None = None):
        self.config = config
        #: 连接上读写停顿的时限（见 Handler.setup）。启动时就读出来，而且在打开
        #: 数据库之前：配置写错了要在这里报错，不是等每来一条连接才在处理线程里炸。
        self.io_stall_seconds = config.io_stall_seconds
        self.data_dir = config.data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.bundles = self.data_dir / "bundles"
        self.artifact_dir = self.data_dir / "artifacts"
        self.mirror_dir = self.data_dir / "mirrors"
        self.upload_dir = self.data_dir / "uploads"
        for path in (self.bundles, self.artifact_dir, self.mirror_dir,
                     self.upload_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.store = store or Store(self.data_dir / "hub.sqlite3",
                                    log_cap=config.log_cap_bytes,
                                    estimate_window=config.estimate_window,
                                    estimate_min_samples=config.estimate_min_samples)
        # 预计时间 / webhook / 幂等 / 心跳的 hub 级配置。
        self.store.estimate_window = config.estimate_window
        self.store.estimate_min_samples = config.estimate_min_samples
        self.store.webhook_urls = (list(config.webhook_urls)
                                   if config.webhook_secret else [])
        self.store.dashboard_base_url = config.public_url
        self.store.idempotency_window = config.idempotency_window_seconds
        # hub 自己结算的任务（对账回收、hold 过期、排队中取消）按这两个保留期
        # 定清理时间；旧库里没有清理时间的终态任务在这里补上。
        self.store.retention_success = config.retention_success
        self.store.retention_failure = config.retention_failure
        backfilled = self.store.backfill_cleanup()
        if backfilled:
            print(f"[hub] {backfilled} finished job(s) had no cleanup time; "
                  "they now follow the retention settings", flush=True)
        self.profiles = load_profiles(config.profiles_dir)
        self.store.member_filter = self.member_can_run
        self.upload_slots = threading.BoundedSemaphore(UPLOAD_SLOTS)
        self.wait_slots = threading.BoundedSemaphore(config.max_waiters)
        self.event_slots = threading.BoundedSemaphore(config.max_event_streams)
        self._thick_locks: dict[str, threading.Lock] = {}
        self._thick_guard = threading.Lock()
        self._stop = threading.Event()
        self._janitor: threading.Thread | None = None
        self._webhooks: WebhookDispatcher | None = None
        self._warned: set[str] = set()
        self.keep_ref_seconds = int(config.raw.get("keep_ref_days", 14) * 86400)

        # 配置里的主机先落库；seed_host 不会刷新 last_seen，否则会掩盖失联。
        for name, spec in config.hosts.items():
            self.store.seed_host(name, spec.slots, spec.labels, spec.note)
        for group, members in config.groups.items():
            for member in members:
                if member not in config.hosts:
                    self.warn(f"group {group} lists {member}, but it is not in "
                               "hosts; it will never receive jobs")
            providers = [member for member in members
                         if member in config.hosts
                         and config.hosts[member].ephemeral]
            if len(providers) > 1:
                kinds = sorted({config.hosts[member].provider
                                for member in providers})
                kind = kinds[0] if len(kinds) == 1 else "on-demand"
                self.warn(f"group {group} lists several {kind} hosts "
                           f"({', '.join(providers)}); a job keeps only the first "
                           "one its project has a profile for")
        # hub 重启：遗留 running 任务进入「待对账」，由心跳或超时回收。
        self.store.mark_running_for_reconcile()
        # 排队中带 hold 的号从现在起重新计时：停机期间心跳送不进来。
        self.store.grant_hold_grace()
        # 按需拉起的 provider 主机；只加载配置里用到的。
        apis = dict(provider_apis or {})
        if cloudrun_api is not None:
            apis["cloudrun"] = cloudrun_api
        self.providers = ProviderManager(self, apis)
        for name, spec in config.hosts.items():
            if spec.provider != "static" and not spec.ephemeral:
                self.warn(f"host {name} has unknown provider {spec.provider!r}; "
                           "it is treated as a static host")
        if self.config.webhook_urls and not self.config.webhook_secret:
            self.warn("webhook_urls is configured but webhook_secret is empty; "
                       "webhooks are disabled until a signing secret is set")

    # ------------------------------------------------------------ 生命周期
    def start_janitor(self) -> None:
        if self._janitor is None:
            self._janitor = threading.Thread(target=self._janitor_loop,
                                             daemon=True, name="hub-janitor")
            self._janitor.start()
        self.providers.start()
        self.start_webhooks()

    @property
    def cloudrun(self):
        """Cloud Run provider；没有配置时是 None。"""
        return self.providers.get("cloudrun")

    @property
    def _cloudrun_thread(self) -> threading.Thread | None:
        return self.providers.threads.get("cloudrun")

    def start_webhooks(self) -> None:
        """后台投递线程：不阻塞调度；单独抽出来方便测试直接调 run_once。"""
        if self._webhooks is not None:
            return
        if not self.config.webhook_secret:
            return
        self._webhooks = WebhookDispatcher(self.store, self.config, self._stop)
        self._webhooks.start()

    def start_upstreams(self) -> None:
        """按配置后台拉取只读上游的 main，让客户端增量只剩自己的改动。"""
        for project, url in self.config.upstreams.items():
            if not valid_project_name(project):
                self.warn(f"upstream {project}: invalid project name")
                continue
            threading.Thread(target=self._upstream_loop, args=(project, url),
                             daemon=True,
                             name=f"hub-upstream-{project}").start()

    def upstream_once(self, project: str, url: str | None = None) -> str:
        if not valid_project_name(project):
            raise ValueError(f"invalid project name: {project!r}")
        url = url or self.config.upstreams.get(project)
        if not url:
            raise ValueError(f"no upstream configured for {project}")
        mirror = self.mirror_for(project)
        gitops.git(["-C", str(mirror), "fetch", "--prune", "--no-tags", url,
                    "+refs/heads/main:refs/calltable/upstream/main"], timeout=180)
        out = gitops.git(["-C", str(mirror), "rev-parse",
                          "refs/calltable/upstream/main"], timeout=30, check=False)
        return out.stdout.strip()

    def _upstream_loop(self, project: str, url: str) -> None:
        interval = self.config.upstream_interval
        failures = 0
        while not self._stop.is_set():
            try:
                sha = self.upstream_once(project, url)
                print(f"[hub] upstream {project}: {sha[:12] if sha else '?'}",
                      flush=True)
                failures = 0
                delay = interval
            except Exception as exc:  # 网络失败：指数退避，最长 1h
                failures += 1
                delay = min(interval * (2 ** min(failures, 5)), 3600.0)
                print(f"[hub] upstream {project} fetch failed "
                      f"(attempt {failures}, retry in {delay:.0f}s): {exc}",
                      flush=True)
            if self._stop.wait(delay):
                return

    def _janitor_loop(self) -> None:
        # 首次清理放到后台线程里跑，不阻塞 hub 启动（A12）。
        time.sleep(min(2.0, self.config.janitor_interval))
        while not self._stop.wait(self.config.janitor_interval):
            try:
                self.janitor_once()
            except Exception as exc:  # pragma: no cover - 常驻兜底
                print(f"[hub] janitor: {type(exc).__name__}: {exc}", flush=True)

    def cloudrun_once(self) -> None:
        """只跑一轮 Cloud Run 对账 + 拉起（测试可直接调用）。"""
        if self.cloudrun is not None:
            self.providers.tick(self.cloudrun)

    def providers_once(self) -> None:
        """每个按需 provider 各跑一轮对账 + 拉起（测试可直接调用）。"""
        self.providers.tick_all()

    def ephemeral_hosts(self) -> list[str]:
        return [name for name, spec in self.config.hosts.items()
                if spec.ephemeral]

    def janitor_once(self) -> None:
        # 不在这里调云端 API：按需 provider 的 tick 在自己的线程里。
        for job in self.store.reap_stale_hosts(skip_hosts=self.ephemeral_hosts()):
            print(f"[hub] reaped {job['id']}: {job.get('error', '')}", flush=True)
        for job in self.store.reap_queue_holds():
            print(f"[hub] queue hold expired: {job['id']}: "
                  f"{job.get('error', '')}", flush=True)
        for job in self.store.expired_jobs(now()):
            files = self.store.purge_job(job["id"])
            self._unlink(files)
            artifact_dir = self.artifact_dir / job["id"]
            for path in artifact_dir.glob("*") if artifact_dir.exists() else []:
                self._unlink([str(path)])
            try:
                artifact_dir.rmdir()
            except OSError:
                pass
        for path in self.store.purge_orphan_bundles(now()):
            self._unlink([path])
        self._prune_keep_refs()
        self.store.prune_events(self.config.event_retention)
        self.store.prune_webhook_deliveries(
            now() - self.config.webhook_retention_seconds)
        self.store.prune_idempotency(self.config.idempotency_window_seconds)
        self.store.checkpoint()

    @property
    def stopping(self) -> bool:
        """hub 正在关闭（``close()`` 已经开始）：常驻循环和长连接据此收尾。"""
        return self._stop.is_set()

    def wait_stop(self, timeout: float) -> bool:
        """等 hub 关闭信号，最多等 ``timeout`` 秒；已关闭返回 True。"""
        return self._stop.wait(timeout)

    def _prune_keep_refs(self) -> None:
        cutoff = now() - self.keep_ref_seconds
        for mirror in self.mirror_dir.glob("*.git"):
            try:
                gitops.prune_keep_refs(mirror, cutoff)
            except Exception as exc:  # 一个镜像坏了不影响后面的
                print(f"[hub] prune keep refs of {mirror.name} failed: "
                      f"{type(exc).__name__}: {exc}", flush=True)

    @staticmethod
    def _unlink(paths: list[str]) -> None:
        for path in paths:
            try:
                Path(path).unlink()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        if self._webhooks is not None:
            self._webhooks.stop()

    # ------------------------------------------------------------ 项目/bundle
    def mirror_for(self, project: str) -> Path:
        if not valid_project_name(project):
            raise ValueError(f"invalid project name: {project!r}")
        path = self.mirror_dir / f"{project}.git"
        gitops.ensure_mirror(path)
        self.store.ensure_project(project, str(path))
        return path

    def ingest_bundle(self, project: str, bundle_path: Path) -> list[dict]:
        mirror = self.mirror_for(project)
        return gitops.ingest_bundle(mirror, bundle_path)

    def have_commits(self, project: str, commits: list[str]) -> list[str]:
        if not valid_project_name(project):
            raise ValueError(f"invalid project name: {project!r}")
        mirror = self.mirror_dir / f"{project}.git"
        if not (mirror / "HEAD").exists():
            return []
        return gitops.have_commits(mirror, commits)

    def bundle_path(self, bundle_id: str) -> Path | None:
        """只接受登记过的 bundle id，并确认解析后的路径在 bundles 目录内（B4）。"""
        row = self.store.bundle(bundle_id)
        if row is None:
            return None
        path = Path(row["path"]).resolve()
        root = self.bundles.resolve()
        if not path.is_relative_to(root):
            return None
        return path if path.exists() else None

    def thick_bundle(self, project: str, sha: str) -> Path | None:
        """从镜像现打一个自足 bundle（A4：临时文件 + os.replace + 每 sha 一把锁）。"""
        mirror = self.mirror_dir / f"{project}.git"
        if not sha or not (mirror / "HEAD").exists() or not gitops.has_commit(mirror, sha):
            return None
        target = self.bundles / f"full-{project}-{sha}.bundle"
        if target.exists():
            return target
        with self._thick_guard:
            lock = self._thick_locks.setdefault(sha, threading.Lock())
        with lock:
            if target.exists():
                return target
            ref = f"refs/calltable/keep/{sha}"
            gitops.git(["-C", str(mirror), "update-ref", ref, sha], check=False)
            tmp = self.bundles / f".{uuid.uuid4().hex}.tmp"
            try:
                gitops.git(["-C", str(mirror), "bundle", "create", str(tmp), ref])
                tmp.replace(target)
            except gitops.GitError:
                tmp.unlink(missing_ok=True)
                return None
            finally:
                with self._thick_guard:
                    self._thick_locks.pop(sha, None)
        return target

    # ------------------------------------------------------------ 入队
    def create_job(self, body: dict) -> dict:
        """校验并创建任务；失败抛 ValueError（HTTP 层转 400）。"""
        requested_project = str(body.get("project") or "").strip()
        project = requested_project
        host = str(body.get("host") or "").strip()
        cmd = body.get("cmd") or []
        if not valid_project_name(project):
            raise ValueError(f"invalid project name: {requested_project!r}")
        if not host:
            raise ValueError("host is required")
        if not isinstance(cmd, list) or not cmd:
            raise ValueError("cmd must be a non-empty array")
        groups = self.config.groups
        group_name = ""
        if host in groups:
            group_name = host
            targets = list(groups[host])
        else:
            targets = [host]
        if self.config.hosts and not any(member in self.config.hosts
                                        for member in targets):
            raise ValueError(f"unknown host or group: {host} (configured hosts: "
                             f"{', '.join(sorted(self.config.hosts))}; groups: "
                             f"{', '.join(sorted(groups)) or '-'})")
        if group_name:
            targets = self._group_targets(group_name, project, targets)
        host_spec = self.config.hosts.get(targets[0])
        locks = [str(x) for x in (body.get("locks") or [])]
        # profile 由 hub 按「项目 + 组内首选主机」解析；执行时再按实际主机
        # 重新解析，这样 project@<actual host> 的按主机覆盖才生效。
        profile = find_profile(self.profiles, project, targets[0])
        if profile is not None and profile.unsupported:
            raise ValueError(f"profile {profile.key} is unsupported: {profile.note}")
        # *@host / *@* 是给任意项目的通配 profile，归属校验只放行它们。
        if profile is not None and profile.project not in (project, "*"):
            raise ValueError("profile does not belong to this project")
        timeout_value = body.get("timeout")
        # 老客户端（没有 rules 逻辑）会把 profile 默认值当成「显式值」发上来，
        # 结果就是门禁被提交成 light。请求里没带版本、或版本低于引入 rules 的
        # 那个版本时，忽略它的 slot/locks/timeout，完全按 rules 重算。
        client_version = str(body.get("client_version") or "")
        legacy_client = (version_tuple(client_version)
                         < version_tuple(RULES_CLIENT_VERSION))
        if legacy_client:
            if body.get("slot") or locks or timeout_value is not None:
                self.warn(f"legacy client {client_version or '(unknown)'} "
                           "sent slot/locks/timeout; ignoring them and "
                           "applying the profile rules instead")
            locks = []
            timeout_value = None
        # 命令行显式写的值才覆盖；规则/profile 默认值在这里统一算出，
        # 客户端只负责把同样的规则结果打印出来。
        resolution = resolve_job(
            profile, [str(x) for x in cmd],
            slot=(None if legacy_client
                  else (str(body["slot"]) if body.get("slot") else None)),
            locks=locks,
            timeout=(None if legacy_client or timeout_value is None
                     else parse_duration(timeout_value)),
            no_lock=bool(body.get("no_lock")),
            default_slot=self.config.default_slot)
        slot = resolution.slot
        locks = resolution.locks
        schedulable = [member for member in targets
                       if member in self.config.hosts
                       and int((self.config.hosts[member].slots or {}).get(slot, 0)) > 0]
        if self.config.hosts and not schedulable:
            raise ValueError(f"slot {slot!r} is not available on any host of "
                             f"{host!r} ({', '.join(targets)})")
        if len(set(locks)) != len(locks):
            raise ValueError("duplicate locks")
        for lock in locks:
            if not re.fullmatch(r"[A-Za-z0-9._{}-]+(@[A-Za-z0-9._{}-]+)?", lock):
                raise ValueError(f"bad lock name: {lock!r}")
        if host_spec and host_spec.slots and slot not in host_spec.slots:
            raise ValueError(f"unknown slot {slot!r} on {host}; "
                             f"available: {', '.join(sorted(host_spec.slots))}")
        timeout = resolution.timeout
        bundle_id = str(body.get("bundle_id") or "")
        if bundle_id:
            row = self.store.bundle(bundle_id)
            if row is None:
                raise ValueError("unknown bundle_id")
            if row["project"] != project:
                raise ValueError("bundle belongs to another project")
            if self.bundle_path(bundle_id) is None:
                raise ValueError("bundle path rejected")
        self._check_base_merged(project, str(body.get("sha") or ""),
                                str(body.get("base_ref") or ""),
                                str(body.get("base_ref_sha") or ""))
        meta = validate_job_metadata(
            issue_url=body.get("issue_url"),
            pr_url=body.get("pr_url"),
            description=body.get("description"),
            note=body.get("note"),
            label=body.get("label"),
            require_context=True)
        webhooks = self._job_webhooks(body)
        hold_seconds = self._job_hold_seconds(body)
        artifact_patterns = self._job_artifact_patterns(body)
        capture_diff = self._job_capture_diff(body)
        idempotency = self._job_idempotency(
            body, project=project, host=host, cmd=cmd,
            sha=str(body.get("sha") or ""),
            tree_sha=str(body.get("tree_sha") or "").strip(),
            base_ref=str(body.get("base_ref") or ""),
            dirty=bool(body.get("dirty")), slot=slot, locks=locks,
            timeout=timeout, issue_url=meta["issue_url"],
            pr_url=meta["pr_url"], description=meta["description"],
            note=meta["note"], artifact_patterns=artifact_patterns,
            capture_diff=capture_diff)
        supersede = self._job_supersede(body)
        job = self.store.create_job(
            project=project, host=host, slot=slot, locks=locks, cmd=cmd,
            profile=(profile.name if profile else ""),
            submitter=str(body.get("submitter") or ""),
            agent=str(body.get("agent") or ""),
            issue_url=meta["issue_url"],
            pr_url=meta["pr_url"],
            description=meta["description"],
            note=meta["note"],
            sha=str(body.get("sha") or ""),
            base_ref=str(body.get("base_ref") or ""),
            base_ref_sha=str(body.get("base_ref_sha") or ""),
            base_sha=str(body.get("base_sha") or ""),
            dirty=bool(body.get("dirty")),
            timeout=timeout, bundle_id=bundle_id, group_name=group_name,
            targets=targets, webhooks=webhooks, hold_seconds=hold_seconds,
            idempotency=idempotency, artifact_patterns=artifact_patterns,
            supersede=supersede, capture_diff=capture_diff)
        return job

    def _check_base_merged(self, project: str, sha: str, base_ref: str,
                           base_ref_sha: str) -> None:
        """要验证的提交必须已经包含基线，否则拒绝验收（BaseNotMerged → 409）。

        基线有两个来源：客户端送来的 ``base_ref_sha``（它本地的 origin/main），
        以及配置了 ``upstreams`` 时 hub 自己拉的上游 main（客户端的
        origin/main 可能好几天没 fetch）。只在基线是 origin/main 时才拿上游
        main 比。镜像里缺提交（判断不了）时放行，由客户端那一侧的检查兜底；
        ``--no-base-ref``（没有 base_ref）不检查。
        """
        if not sha or not base_ref:
            return
        mirror = self.mirror_dir / f"{project}.git"
        if not (mirror / "HEAD").exists() or not gitops.has_commit(mirror, sha):
            return
        candidates: list[tuple[str, str]] = []
        if base_ref_sha:
            candidates.append((base_ref_sha, ""))
        if (gitops.remote_ref_name(base_ref) == "refs/remotes/origin/main"
                and project in self.config.upstreams):
            upstream = gitops.rev_parse(mirror, "refs/calltable/upstream/main")
            if upstream and upstream != base_ref_sha:
                candidates.append((upstream, "upstream main as fetched by the "
                                   "hub; your local origin/main may be "
                                   "out of date"))
        for base, where in candidates:
            if not gitops.has_commit(mirror, base):
                continue
            if gitops.is_ancestor(mirror, base, sha) is False:
                raise BaseNotMerged(
                    gitops.base_not_merged_message(sha, base_ref, base, where),
                    sha=sha, base_ref=base_ref, base_sha=base)

    @staticmethod
    def _job_artifact_patterns(body: dict) -> list[str] | None:
        """仓库声明的产物 glob：缺省（None）表示沿用 hub profile。"""
        raw = body.get("artifact_patterns")
        if raw is None:
            return None
        if not isinstance(raw, list) or len(raw) > MAX_ARTIFACT_PATTERNS:
            raise ValueError("artifact_patterns must be an array of at most "
                             f"{MAX_ARTIFACT_PATTERNS} strings")
        patterns: list[str] = []
        for index, item in enumerate(raw):
            if not isinstance(item, str) or not item.strip():
                raise ValueError("artifact_patterns must be non-empty strings")
            pattern = item.strip()
            # 和客户端 repoconf 同一套检查（相对路径、长度、通配段数）。
            problem = artifact_pattern_problem(pattern)
            if problem:
                raise ValueError(f"artifact_patterns[{index}] {problem}")
            patterns.append(pattern)
        return patterns

    @staticmethod
    def _job_capture_diff(body: dict) -> str:
        raw = body.get("capture_diff")
        if raw is None or raw == "":
            return ""
        if not isinstance(raw, str) or raw not in CAPTURE_MODES:
            raise ValueError("capture_diff must be one of "
                             + ", ".join(CAPTURE_MODES))
        return raw

    def _group_targets(self, group: str, project: str,
                       members: list[str]) -> list[str]:
        """组任务的目标：按需 provider 主机只有在项目为它单独写了
        ``<project>@<该主机>`` profile（且不是 unsupported）时才保留。

        没有为它准备镜像 / 模板的项目溢出过去只会拉起失败；通配 profile
        （``<project>@*``、``*@<host>``）不算数。直接写 ``--host <provider 主机>``
        的提交不经过这里，行为不变。

        一个组任务最多保留**一台** provider 主机（第一台符合条件的）：
        ``cloud_executions`` 按任务 id 记一条，第二台的拉起会覆盖第一台的
        花费和待删 git ref 记录。

        其余成员按 :meth:`member_can_run` 过滤：项目在这台主机上的 profile 是
        ``unsupported`` 的不要；任务带 profile（首选成员能解析出 profile）时，
        找不到自己 profile 的成员也不要——它只能借用首选成员的 profile，里面的
        env 文件和路径属于另一台主机。
        """
        kept, dropped = [], []
        provider_kept = False
        for member in members:
            spec = self.config.hosts.get(member)
            if spec is not None and spec.ephemeral:
                if provider_kept or not self._has_host_profile(project, member):
                    dropped.append(f"{member} (no {project}@{member} profile)")
                    continue
                provider_kept = True
            elif not self.member_can_run(project, member, ""):
                dropped.append(f"{member} ({project} is unsupported there)")
                continue
            kept.append(member)
        if kept:
            first = find_profile(self.profiles, project, kept[0])
            job_profile = first.name if first is not None else ""
            usable = []
            for member in kept:
                if self.member_can_run(project, member, job_profile):
                    usable.append(member)
                else:
                    dropped.append(f"{member} (no {project} profile)")
            kept = usable
        if not kept:
            raise ValueError(
                f"no host of group {group!r} can run project {project!r}: "
                f"{', '.join(dropped)}; group jobs only go to members with "
                f"their own {project}@<host> profile")
        return kept

    def member_can_run(self, project: str, member: str, job_profile: str) -> bool:
        """组任务能不能交给成员 ``member``（提交与 claim 用同一条判断）。

        * 项目在这台主机上能解析出 profile（``project@member``、``project@*``、
          ``*@member``、``*@*``）：不是 ``unsupported`` 就行；
        * 解析不出：执行时只能借用任务提交时记下的 profile ``job_profile``
          （首选成员的，env 文件和路径属于那台主机，例如在别的主机上
          ``env_files`` 读不到、以 97 退出），所以只有任务本来就不带 profile
          时才行。
        """
        profile = find_profile(self.profiles, project, member)
        if profile is not None:
            return not profile.unsupported
        return not job_profile

    def _has_host_profile(self, project: str, host: str) -> bool:
        profile = self.profiles.get(f"{project}@{host}")
        return (profile is not None and not profile.unsupported
                and profile.project == project and profile.host == host)

    # ------------------------------------------------------------ 0.3 提交扩展
    def _job_webhooks(self, body: dict) -> list[str]:
        raw = body.get("webhooks") or []
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            raise ValueError("webhooks must be an array of URLs")
        urls: list[str] = []
        for value in raw:
            url = validate_url(value)
            if url not in urls:
                urls.append(url)
        if len(urls) > MAX_JOB_WEBHOOKS:
            raise ValueError(f"at most {MAX_JOB_WEBHOOKS} webhooks per job")
        if urls and not self.config.webhook_secret:
            raise ValueError(
                "this hub has no webhook signing secret configured "
                "(webhook_secret); --notify is unavailable")
        return urls

    def _job_hold_seconds(self, body: dict) -> int:
        try:
            hold = int(body.get("hold_seconds") or 0)
        except (TypeError, ValueError):
            raise ValueError("hold_seconds must be an integer") from None
        if hold < 0:
            raise ValueError("hold_seconds must be >= 0")
        return min(hold, 7 * 86400)

    @staticmethod
    def _job_supersede(body: dict) -> dict | None:
        """``supersede_key`` + ``supersede``（queued / all）；没给 key 返回 None。"""
        raw_key = body.get("supersede_key")
        raw_mode = body.get("supersede")
        if raw_key is not None and not isinstance(raw_key, str):
            raise ValueError("supersede_key must be a string")
        if raw_mode is not None and not isinstance(raw_mode, str):
            raise ValueError("supersede must be a string")
        key = (raw_key or "").strip()
        mode = (raw_mode or "").strip()
        if not key:
            if raw_key is not None and raw_key != "":
                raise ValueError(
                    "supersede key must be 1-200 characters of A-Z a-z 0-9 . _ : -")
            if mode:
                raise ValueError("supersede requires supersede_key")
            return None
        if not IDEMPOTENCY_RE.fullmatch(key):
            raise ValueError(
                "supersede key must be 1-200 characters of A-Z a-z 0-9 . _ : -")
        mode = mode or SUPERSEDE_QUEUED
        if mode not in SUPERSEDE_MODES:
            raise ValueError(f"supersede must be one of "
                             f"{', '.join(SUPERSEDE_MODES)}: {mode!r}")
        return {"key": key, "mode": mode}

    def _job_idempotency(self, body: dict, *, project: str, host: str,
                         cmd: list[str], sha: str, tree_sha: str,
                         base_ref: str, dirty: bool,
                         slot: str, locks: list[str], timeout: int,
                         issue_url: str, pr_url: str, description: str,
                         note: str,
                         artifact_patterns: list[str] | None = None,
                         capture_diff: str = "") -> dict | None:
        key = str(body.get("idempotency_key") or "").strip()
        if not key:
            return None
        if not IDEMPOTENCY_RE.fullmatch(key):
            raise ValueError(
                "idempotency key must be 1-200 characters of A-Z a-z 0-9 . _ : -")
        if tree_sha and not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
            raise ValueError("tree_sha must be a 40-character hex object id")
        # 代码身份也进入指纹：干净树 = commit sha；脏树 = 快照 tree hash。
        # 重试同样的内容会复用，内容一变就 409，避免把旧结果当成新代码的结果。
        if dirty and tree_sha:
            code_identity = "tree:" + tree_sha
        else:
            code_identity = "commit:" + sha
        extra = ({} if artifact_patterns is None
                 else {"artifact_patterns": list(artifact_patterns)})
        if capture_diff:
            extra["capture_diff"] = capture_diff
        fingerprint = submission_fingerprint(
            project=project, host=host, cmd=list(cmd), base_ref=base_ref,
            dirty=bool(dirty), code_identity=code_identity, slot=slot,
            locks=list(locks), timeout=timeout, issue_url=issue_url,
            pr_url=pr_url, description=description, note=note, **extra)
        return {"key": key, "fingerprint": fingerprint,
                "window": self.config.idempotency_window_seconds}

    def register_bundle(self, project: str, path: Path, size: int) -> dict:
        """登记一次已落盘的上传，执行 ingest 并返回 bundle id（B4）。"""
        if not valid_project_name(project):
            raise ValueError(f"invalid project name: {project!r}")
        heads = self.ingest_bundle(project, path)
        bundle_id = path.stem
        self.store.add_bundle(bundle_id, project, str(path), size)
        return {"bundle_id": bundle_id, "heads": heads, "size": size}

    # ------------------------------------------------------------ 心跳对账
    def hosts_view(self) -> list[dict]:
        """对外展示的主机列表：按需主机没有常驻心跳，
        ``online`` 与 ``status`` 反映它现在能不能接任务及不可用原因。"""
        hosts = self.store.hosts()
        at = now()
        for host in hosts:
            provider = self.providers.provider_of(host["name"])
            if provider is not None:
                info = provider.host_state(host["name"], at=at)
                status = info["status"]
                host["on_demand"] = True
                host["status"] = status
                host["online"] = status == ON_DEMAND_STATUS_READY
                host["provider"] = provider.provider_name
                host["provider_display"] = provider.display_name
                host["provider_state"] = {
                    "month_spend_usd": info["month_spend_usd"],
                    "monthly_budget_usd": info["monthly_budget_usd"],
                    "on_budget_exceeded": info["on_budget_exceeded"],
                    "cooldown_until": info["cooldown_until"],
                    "cooldown_reason": info["cooldown_reason"],
                }
                if provider.provider_name == "cloudrun":
                    # 0.3 的 CLI / 看板 / 脚本读这个字段。
                    host["cloudrun"] = dict(host["provider_state"])
        return hosts

    def heartbeat(self, host: str, worker: str, running: list[str],
                  os_name: str = "", version: str = "",
                  system: dict | None = None) -> dict:
        if not host or not worker:
            raise ValueError("host and worker are required")
        spec = self.config.hosts.get(host)
        if spec is None:
            self.warn(f"host {host} is not configured; it will get 0 slots")
        reaped = self.store.heartbeat(
            host, worker, running, os_name, version, system=system,
            ephemeral=bool(spec is not None and spec.ephemeral))
        return {"reaped": reaped, "host": self.store.host(host)}

    def claim(self, host: str, worker: str) -> dict | None:
        spec = self.config.hosts.get(host)
        if spec is not None and spec.ephemeral:
            # provider 主机的任务由 hub 预留，执行器只能 attach 指定任务。
            self.warn(f"host {host} uses provider {spec.provider!r}; executors "
                       "must use `exec --once --job-id`, refusing plain claim")
            return None
        limits = spec.slots if spec else {}
        if not limits:
            self.warn(f"host {host} has no slots configured; refusing to dispatch "
                       "(limits are 0)")
            return None
        job = self.store.claim(host, worker)
        if job is None:
            return None
        return self._exec_payload(job)

    def attach(self, job_id: str, host: str, worker: str) -> dict | None:
        """一次性执行器认领 provider 为它预留的任务。"""
        spec = self.config.hosts.get(host)
        if spec is None or not spec.ephemeral:
            return None
        job = self.store.attach_job(job_id, host, worker)
        if job is None:
            return None
        return self._exec_payload(job)

    def warn(self, message: str) -> None:
        """往 hub 日志写一条告警；同样的内容只写一次。"""
        if message in self._warned:
            return
        self._warned.add(message)
        print(f"[hub] WARNING: {message}", flush=True)

    # ------------------------------------------------------------ 队列可见性
    def with_queue_info(self, jobs: list[dict]) -> list[dict]:
        """给排队中的任务补上位置、预计等待与预计耗时（见 spec §3）。"""
        if not any(job.get("status") == QUEUED for job in jobs):
            return jobs
        info = self.store.queue_info()
        estimates = self.store.queue_estimates()
        for job in jobs:
            if job.get("status") != QUEUED:
                continue
            extra = info.get(job["id"]) or {"queued_seconds": 0, "ahead": 0}
            est = estimates.get(job["id"]) or {}
            wait = est.get("wait_seconds")
            job["ahead"] = int(extra.get("ahead", 0))
            job["queued_seconds"] = int(extra.get("queued_seconds", 0))
            job["queue"] = {
                "ahead": job["ahead"],
                "queued_seconds": job["queued_seconds"],
                "targets": list(job.get("targets") or []),
                "group": job.get("group_name") or "",
                "wait_seconds": wait,
                "runtime_seconds": est.get("runtime_seconds"),
                "starts_in_seconds": wait,
                "known": bool(est.get("known")),
                "runtime_samples": int(est.get("runtime_samples") or 0),
                "runtime_basis": est.get("runtime_basis") or "",
                "wait_unknown_blockers": int(est.get("wait_unknown_blockers") or 0),
            }
        return jobs

    def with_webhook_info(self, job: dict) -> dict:
        """详情接口：每个 webhook 的两条事件投递状态。"""
        job["webhook_deliveries"] = deliveries_for_display(
            self.store.webhook_deliveries(job["id"]))
        return job

    # ------------------------------------------------------------ 长轮询
    @staticmethod
    def _wait_satisfied(job: dict, until: str) -> bool:
        if job.get("status") in TERMINAL:
            return True
        if until == "started":
            return job.get("started") is not None
        return False

    def wait_for_job(self, job_id: str, until: str = "done",
                     timeout: float = 0.0) -> tuple[dict | None, str]:
        """阻塞到状态变化/条件满足/超时；返回 (job, done|timeout|missing)。"""
        deadline = now() + max(0.0, float(timeout))
        while True:
            # 先取 seq 再读状态：如果期间有变化，wait_change 会立即返回。
            seq = self.store.change_seq
            job = self.store.job(job_id)
            if job is None:
                return None, "missing"
            if self._wait_satisfied(job, until):
                return job, "done"
            remaining = deadline - now()
            if remaining <= 0:
                return job, "timeout"
            self.store.wait_change(seq, remaining)

    # ------------------------------------------------------------ 执行器载荷
    def _exec_payload(self, job: dict) -> dict:
        profile = self.hub_profile(job)
        bundle = self.store.job_bundle(job["id"])
        payload = dict(job)
        payload["bundle_url"] = (f"/api/jobs/{job['id']}/bundle" if bundle else "")
        payload["profile_data"] = profile_to_dict(profile, job["cmd"]) if profile else {}
        if job.get("artifact_patterns") is not None:
            # 仓库声明的产物 glob 取代 hub profile 的（命令行 > 声明 > profile）。
            payload["profile_data"]["artifacts"] = list(job["artifact_patterns"])
        # 按实际执行主机取档位（与 hub_profile 同一台）：主机级覆盖 hub 级。
        tier = self.config.host_resource_tier(job["host"], job["slot"])
        rule, _ = match_rule(profile, job.get("cmd") or [])
        profile_memory = None
        if profile is not None and profile.slot == job["slot"]:
            profile_memory = profile.memory_max
        payload["systemd"] = {
            "memory_max": ((rule.memory_max if rule else None)
                           or profile_memory
                           or tier.get("memory_max")),
            "cpu_weight": (str((profile.cpu_weight if profile else None)
                               or tier.get("cpu_weight") or "")),
            "slice": ((profile.slice if profile else None)
                      or tier.get("slice")),
        }
        payload["cpu_rate_percent"] = self.config.cpu_rate_percent
        payload["server_time"] = now()
        payload["hub_time"] = iso(now())
        return payload

    def hub_profile(self, job: dict) -> Profile | None:
        """按实际执行主机解析 profile，优先 project@<actual host>。"""
        profile = find_profile(self.profiles, job["project"], job["host"])
        if profile is None and job.get("profile"):
            profile = self.profiles.get(job["profile"])
            # *@<另一台主机> 只管那台主机（env_files 往往只在那里存在），
            # 不能跟着组任务套到实际执行的主机上。
            if profile is not None and profile.project == "*":
                profile = None
        return profile


def submission_fingerprint(**fields) -> str:
    """幂等指纹：只覆盖语义参数（bundle_id/传输身份不参与，见 spec §8）。"""
    payload = json_dumps({key: fields[key] for key in sorted(fields)})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def profile_to_dict(profile: Profile | None, command: list[str] | None = None) -> dict:
    if profile is None:
        return {}
    return {
        "name": profile.name,
        "project": profile.project,
        "host": profile.host,
        "slot": profile.slot,
        "locks": profile.locks,
        "env_files": profile.env_files,
        "env": profile.env,
        "setup": [step for step in profile.setup if not any(
            (command or [])[:len(prefix)] == prefix for prefix in profile.setup_skip_for.get(step, []))],
        "artifacts": profile.artifacts,
        "timeout": profile.timeout,
        "memory_max": profile.memory_max,
        "cpu_weight": profile.cpu_weight,
        "slice": profile.slice,
    }


# ------------------------------------------------------------------ HTTP

class QueryError(Exception):
    """查询参数不合规：回 400。"""


#: ``limit`` 的上限。只为挡住 SQLite / git 收不下的数，不是分页大小。
MAX_QUERY_LIMIT = 2 ** 31 - 1
#: 字节偏移的上限（SQLite 的 64 位整数）。
MAX_QUERY_OFFSET = 2 ** 63 - 1


class BodyError(Exception):
    """请求体不合规或没读完；``status`` 是要回的 HTTP 状态码。

    抛出时请求体里还有没读走的字节（或者根本不知道它在哪结束），所以回完这个
    响应连接就关掉，见 :meth:`Handler._end_headers`。故意不从 ValueError 派生：
    各路由里把 ValueError 统一转成 400 的 ``except`` 不该把 413 / 408 也吞成 400。
    """

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"calltable/{__version__}"
    #: 本次请求声明的请求体里还没读走的字节数；-1 表示长度不合法、不知道请求体
    #: 在哪结束。响应发出时不为 0 就不再复用这条连接：剩下的字节不是下一个请求。
    _body_left = 0

    def setup(self):
        # 读写停顿的时限：socket 超时按每次 recv、每一小块 send 各自计时，慢但
        # 一直有进度的上传 / 下载不受影响；空闲的 keep-alive 连接到点关掉。
        stall = self.hub.io_stall_seconds
        self.timeout = stall if stall > 0 else None
        super().setup()

    @property
    def hub(self) -> Hub:
        return self.server.hub  # type: ignore[attr-defined]

    # ---- 基础 -------------------------------------------------------
    def log_message(self, fmt, *args):
        """日志里把 query 脱敏：token 可能出现在产物下载链接里（A9）。"""
        message = fmt % args
        message = re.sub(r"(token=)[^&\s\"]+", r"\1***", message)
        # 只打 4xx / 5xx 的访问日志；log_error（连接空闲超时等）只带一个参数。
        if len(args) > 1 and str(args[1]).startswith(("4", "5")):
            print(f"[hub] {self.address_string()} {message}", flush=True)

    def _send(self, status: int, body: bytes | str = b"",
              ctype: str = "application/json", headers: dict | None = None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self._end_headers()
        if body:
            self._write(body)

    def _end_headers(self) -> None:
        """结束响应头。请求体没读完时声明并执行「这条连接不再复用」。"""
        if self._body_left:
            # send_header 见到 Connection: close 会顺带置 close_connection。
            self.send_header("Connection", "close")
        self.end_headers()

    def _write(self, data) -> None:
        """按 WRITE_BLOCK 分块写响应体（每一块各自受写超时约束）。"""
        view = memoryview(data)
        for start in range(0, len(view), WRITE_BLOCK):
            self.wfile.write(view[start:start + WRITE_BLOCK])

    def _json(self, status: int, payload, headers: dict | None = None):
        self._send(status, json.dumps(payload, ensure_ascii=False), headers=headers)

    def _error(self, status: int, message: str):
        self._json(status, {"error": message})

    def _fail(self, status: int, message: str) -> None:
        """处理请求时出了错：回一个错误响应；对端已经不在了就只关连接。

        给 do_GET / do_POST 的 ``except`` 用：在 ``except`` 里再抛出的异常不会被
        同一个 ``try`` 的其它分支接住，会一路冒到 socketserver 去打一屏栈。
        """
        try:
            self._error(status, message)
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def _stream_file(self, path: Path, ctype: str = "application/octet-stream",
                     headers: dict | None = None):
        """流式发送文件；支持 ``Range: bytes=<start>-`` 断点续传（206）。"""
        try:
            size = path.stat().st_size
            handle = path.open("rb")
        except OSError:
            return self._error(404, "file not found")
        start = 0
        range_header = self.headers.get("Range", "") if self.headers else ""
        match = re.fullmatch(r"bytes=(\d+)-\d*", (range_header or "").strip())
        if match:
            start = int(match.group(1))
            if start >= size:
                handle.close()
                return self._error(416, "range not satisfiable")
        with handle:
            handle.seek(start)
            self.send_response(206 if start else 200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size - start))
            if start:
                self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self._end_headers()
            while True:
                block = handle.read(IO_BLOCK)
                if not block:
                    break
                try:
                    self._write(block)
                except (ConnectionError, TimeoutError):
                    # 对端断开，或者一直不收（写停顿超时）：响应只发了一半，
                    # 这条连接不能再用。
                    self.close_connection = True
                    return

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        return header.startswith("Bearer ") and \
            header[7:].strip() == self.hub.config.token_value

    def _authorized_artifact_query(self) -> bool:
        """唯一允许 query token 的端点：GET 产物下载（A9）。"""
        token = (self.query.get("token") or [""])[0]
        return token == self.hub.config.token_value

    def _query_int(self, name: str, default: int, *, maximum: int) -> int:
        """查询参数里的非负整数；没传或为空用 ``default``，不合规抛 400。"""
        raw = (self.query.get(name) or [""])[0].strip()
        if not raw:
            return default
        # 先看长度：Python 拒绝转换过长的数字串，报错内容也不适合给客户端。
        if re.fullmatch(r"\+?[0-9]{1,19}", raw):
            value = int(raw)
            if value <= maximum:
                return value
        raise QueryError(f"{name} must be an integer between 0 and {maximum}")

    # ---- 请求体 -----------------------------------------------------
    def _declared_length(self) -> int:
        """请求体长度：只认一个合法的 ``Content-Length``（没有就是 0）。

        不支持 ``Transfer-Encoding``（分块的请求体会被当成没有请求体，剩下的
        字节接着被解析成下一个请求）；负数、非数字、互相矛盾的多个值都拒掉。
        """
        if self.headers.get("Transfer-Encoding") is not None:
            raise BodyError(411, "Transfer-Encoding is not supported; send the "
                                 "request body with Content-Length")
        # HTTP/0.9 的请求没有头，新版 http.server 给的是一个普通 dict。
        get_all = getattr(self.headers, "get_all", None)
        values = [value.strip() for value in
                  (get_all("Content-Length") if get_all else None) or []]
        if not values:
            return 0
        if len(set(values)) != 1 or not re.fullmatch(r"[0-9]{1,18}", values[0]):
            raise BodyError(400, "invalid Content-Length: "
                                 + ", ".join(repr(value) for value in values))
        return int(values[0])

    def _limit_body(self, limit: int) -> int:
        """声明的请求体长度；超过 ``limit`` 直接 413，一个字节都不读。"""
        if self._body_left > limit:
            raise BodyError(413, f"request body too large: {self._body_left} "
                                 f"> {limit} bytes")
        return self._body_left

    def _read_some(self, size: int) -> bytes:
        """从请求体里读一次（至多 ``size`` 字节，至少 1 字节）。

        一次底层 recv：先到的字节先交给调用方落盘，停顿时已经收到的不会跟着
        丢。对端提前断开是 400，超过停顿时限没有新数据是 408。
        """
        try:
            block = self.rfile.read1(min(size, self._body_left))
        except TimeoutError:
            raise BodyError(408, "request body stalled: no data for "
                                 f"{self.timeout:g}s") from None
        except OSError as exc:
            raise BodyError(400, "connection lost while reading the request "
                                 f"body: {exc}") from None
        if not block:
            raise BodyError(400, "incomplete request body")
        self._body_left -= len(block)
        return block

    def _read_full(self, size: int) -> bytes:
        """读满 ``size`` 字节（或读到请求体结束）。"""
        size = min(size, self._body_left)
        blocks: list[bytes] = []
        while size > 0:
            block = self._read_some(size)
            blocks.append(block)
            size -= len(block)
        return b"".join(blocks)

    def _discard_body(self, limit: int = MAX_JSON) -> None:
        """这条路由不看请求体：读掉它（有上限），连接才能接着用。"""
        if 0 < self._body_left <= limit:
            self._read_full(self._body_left)

    def _linger(self) -> None:
        """响应已发出、请求体没读完：把对端已经在发的字节读掉一部分再关连接。

        直接关掉一条还有未读数据的连接，内核会回 RST；对端这时多半还在发请求
        体，结果连刚才那个响应（401 / 404 / 409 / 413 …）都读不到，只看到连接
        被重置。分块上传靠 409 里的 ``received`` 续传，尤其不能丢。读多少、等
        多久都有上限，读掉的字节直接丢弃，连接照样不复用。
        """
        if not self._body_left:
            return
        self.close_connection = True
        budget = LINGER_BYTES if self._body_left < 0 else min(self._body_left,
                                                              LINGER_BYTES)
        deadline = time.monotonic() + LINGER_SECONDS
        try:
            self.connection.settimeout(LINGER_PAUSE)
            while budget > 0 and time.monotonic() < deadline:
                block = self.rfile.read1(min(IO_BLOCK, budget))
                if not block:
                    break
                budget -= len(block)
        except (OSError, ValueError):
            pass  # 读超时（对端不发了）、连接已断、读端已经因停顿作废

    def _body_json(self):
        raw = self._read_full(self._limit_body(MAX_JSON))
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _save_body(self, dest: Path, limit: int) -> int:
        """流式落盘（I7）：不把整个上传读进内存。返回字节数。

        没收全（对端断开、停顿超时）时把半截文件删掉再抛：bundles 目录里没
        登记进库的文件没有人清。
        """
        length = self._limit_body(limit)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with dest.open("wb") as handle:
                while self._body_left > 0:
                    handle.write(self._read_some(IO_BLOCK))
        except BaseException:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return length

    def _route(self):
        # 请求体长度校验通过之前按「不明」算：这期间出的任何响应（包括下面解析
        # 请求目标失败的 400）都要关连接。同一条连接上的上一个请求留下的值也在
        # 这里作废。
        self._body_left = -1
        parsed = urllib.parse.urlparse(self.path)
        self.query = urllib.parse.parse_qs(parsed.query)
        self._body_left = self._declared_length()
        return parsed.path

    # ---- GET --------------------------------------------------------
    def do_GET(self):
        try:
            path = self._route()
            if path == "/api/health":
                return self._json(200, {
                    "ok": True, "version": __version__,
                    "rules_client_version": RULES_CLIENT_VERSION,
                    "capabilities": list(CAPABILITIES),
                    "webhooks": {
                        "enabled": bool(self.hub.config.webhook_secret),
                        "signature_version": "v1" if self.hub.config.webhook_secret else "",
                    },
                    "time": iso(now())})
            if path == "/":
                token = (self.query.get("token") or [""])[0]
                injected = token if token == self.hub.config.token_value else ""
                page = render_page(injected, self.hub.config.beszel_url)
                return self._send(200, page, ctype="text/html; charset=utf-8")
            if path == "/hall":
                qs = urllib.parse.urlparse(self.path).query
                target = f"/?{qs}" if qs else "/"
                return self._send(302, b"", ctype="text/plain; charset=utf-8",
                                  headers={"Location": target})

            match = re.fullmatch(r"/api/jobs/([^/]+)/artifacts/(.+)", path)
            if match and not self._authorized():
                if not self._authorized_artifact_query():
                    return self._error(401, "unauthorized")
                return self._serve_artifact(match.group(1),
                                            urllib.parse.unquote(match.group(2)))
            if not self._authorized():
                return self._error(401, "unauthorized")

            if path == "/api/events":
                return self._stream_events()
            if path == "/api/state":
                day_start = None
                raw = (self.query.get("day_start") or [""])[0]
                if raw:
                    try:
                        day_start = float(raw)
                    except ValueError:
                        day_start = -1.0
                    if not (math.isfinite(day_start) and day_start >= 0):
                        return self._error(400, "day_start must be a unix time")
                return self._json(200, self._state(day_start))
            if path == "/api/hosts":
                return self._json(200, {"hosts": self.hub.hosts_view(),
                                        "groups": self.hub.config.groups})
            if path == "/api/cloudrun":
                # 旧接口：等同 /api/providers?provider=cloudrun，但不带
                # provider / display_name 字段，保持 0.3 的形状。
                summary = (self.hub.cloudrun.summary()
                           if self.hub.cloudrun is not None else {})
                return self._json(200, {"hosts": summary})
            if path == "/api/providers":
                name = (self.query.get("provider") or [""])[0]
                return self._json(200, {
                    "hosts": self.hub.providers.summary(name or None)})
            if path == "/api/groups":
                return self._json(200, {"groups": self.hub.config.groups,
                                        "hosts": self.hub.hosts_view()})
            if path == "/api/jobs":
                status = (self.query.get("status") or [None])[0]
                limit = self._query_int("limit", 100,
                                        maximum=MAX_QUERY_LIMIT)
                jobs = self.hub.store.jobs(status, limit)
                return self._json(200, {"jobs": self.hub.with_queue_info(jobs)})

            match = re.fullmatch(r"/api/jobs/([^/]+)", path)
            if match:
                return self._job_detail(match.group(1))

            match = re.fullmatch(r"/api/jobs/([^/]+)/logs", path)
            if match:
                offset = self._query_int("offset", 0,
                                         maximum=MAX_QUERY_OFFSET)
                data, next_offset = self.hub.store.read_logs(match.group(1), offset)
                return self._send(200, data, ctype="application/octet-stream",
                                  headers={"X-Calltable-Next": str(next_offset)})

            match = re.fullmatch(r"/api/jobs/([^/]+)/samples", path)
            if match:
                return self._json(200, {"samples": self.hub.store.samples(match.group(1))})

            match = re.fullmatch(r"/api/jobs/([^/]+)/artifacts", path)
            if match:
                return self._json(200, {"artifacts": self.hub.store.artifacts(match.group(1))})

            match = re.fullmatch(r"/api/jobs/([^/]+)/artifacts/(.+)", path)
            if match:
                return self._serve_artifact(match.group(1),
                                            urllib.parse.unquote(match.group(2)))

            match = re.fullmatch(r"/api/jobs/([^/]+)/bundle", path)
            if match:
                job = self.hub.store.job(match.group(1))
                if not job:
                    return self._error(404, "no such job")
                if (self.query.get("full") or [""])[0] == "1":
                    wanted = (self.query.get("sha") or [job["sha"]])[0]
                    bundle = self.hub.thick_bundle(job["project"], wanted)
                    if bundle is None:
                        return self._error(409, "hub mirror has no such commit")
                    return self._stream_file(bundle)
                bundle = self.hub.store.job_bundle(job["id"])
                if not bundle:
                    return self._send(204, b"", ctype="application/octet-stream")
                path_obj = Path(bundle["path"]).resolve()
                if not path_obj.is_relative_to(self.hub.bundles.resolve()):
                    return self._error(410, "bundle path rejected")
                if not path_obj.exists():
                    return self._error(410, "bundle no longer available")
                return self._stream_file(path_obj)

            match = re.fullmatch(r"/api/projects/([^/]+)/commits", path)
            if match:
                project = match.group(1)
                if not valid_project_name(project):
                    return self._error(400, "invalid project name")
                limit = self._query_int("limit", 500, maximum=MAX_QUERY_LIMIT)
                mirror = self.hub.mirror_dir / f"{project}.git"
                commits = []
                if (mirror / "HEAD").exists():
                    out = gitops.git(["-C", str(mirror), "rev-list",
                                      f"--max-count={limit}", "--all"], check=False)
                    commits = [line for line in out.stdout.splitlines() if line]
                return self._json(200, {"commits": commits})

            return self._error(404, "not found")
        except BodyError as exc:
            return self._fail(exc.status, str(exc))
        except QueryError as exc:
            return self._fail(400, str(exc))
        except (ConnectionError, TimeoutError):
            # 响应写到一半对端断开或不收了：没法再回错误，关连接了事。
            self.close_connection = True
        except Exception as exc:  # pragma: no cover - 兜底
            return self._fail(500, f"{type(exc).__name__}: {exc}")
        finally:
            self._linger()

    def _serve_artifact(self, job_id: str, name: str):
        art = self.hub.store.artifact(job_id, name)
        if not art:
            return self._error(404, "no such artifact")
        # 两边都要 resolve()：temp/data 目录本身可能就是符号链接（macOS 的
        # /var -> /private/var、Windows 的 8.3 短名），只 resolve 一边会让合法
        # 路径被当成越界，返回 410。
        path = Path(art["stored"]).resolve()
        if not path.is_relative_to(self.hub.artifact_dir.resolve()):
            return self._error(410, "artifact path rejected")
        if not path.exists():
            return self._error(404, "artifact removed")
        return self._stream_file(path, headers={"X-Calltable-SHA256": art["sha256"]})

    def _job_detail(self, job_id: str):
        """GET /api/jobs/<id>，支持 ``wait`` / ``until`` 长轮询。"""
        until = (self.query.get("until") or ["done"])[0] or "done"
        if until not in ("started", "done"):
            return self._error(400, "until must be started or done")
        wait_raw = (self.query.get("wait") or [""])[0]
        headers: dict[str, str] = {}
        if str(wait_raw).strip():
            try:
                seconds = float(wait_raw)
            except (TypeError, ValueError):
                return self._error(400, "wait must be a number of seconds")
            seconds = max(0.0, min(seconds, self.hub.config.max_wait_seconds))
            if self.hub.store.job(job_id) is None:
                return self._error(404, "no such job")
            if not self.hub.wait_slots.acquire(blocking=False):
                return self._send(
                    503, json.dumps({"error": "too many concurrent waits"}),
                    headers={"Retry-After": "1"})
            try:
                job, result = self.hub.wait_for_job(job_id, until, seconds)
            finally:
                self.hub.wait_slots.release()
            if job is None:
                return self._error(404, "no such job")
            headers = {"X-Calltable-Wait-Result": result,
                       "X-Calltable-Wait-Until": until}
        else:
            job = self.hub.store.job(job_id)
            if not job:
                return self._error(404, "no such job")
        job["artifacts"] = self.hub.store.artifacts(job["id"])
        job = self.hub.with_webhook_info(job)
        return self._json(200, self.hub.with_queue_info([job])[0],
                          headers=headers or None)

    # ---- SSE --------------------------------------------------------
    def _sse_write(self, text: str) -> None:
        self.wfile.write(text.encode("utf-8"))
        self.wfile.flush()

    def _client_gone(self) -> bool:
        """非阻塞探测客户端是否已经断开，及时释放流名额（不等下一次写）。"""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return not self.connection.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    def _stream_events(self):
        """GET /api/events：带事件 id 与心跳注释的 SSE 流。"""
        job_filter = (self.query.get("job") or [""])[0] or None
        if job_filter and self.hub.store.job(job_filter) is None:
            return self._error(404, "no such job")
        raw = (self.headers.get("Last-Event-ID")
               if self.headers else None) or (self.query.get("after") or [""])[0]
        try:
            after = int(str(raw).strip()) if str(raw or "").strip() else 0
        except ValueError:
            after = 0
        if after <= 0:
            # 不传游标 = 只看从现在开始的新事件，避免重放整个日志。
            after = self.hub.store.last_event_seq()
        if not self.hub.event_slots.acquire(blocking=False):
            return self._send(503, json.dumps(
                {"error": "too many event streams"}),
                headers={"Retry-After": "1"})
        try:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self._sse_write("retry: 1000\n\n")
            heartbeat = self.hub.config.event_heartbeat_seconds
            last_write = time.time()
            while not self.hub.stopping:
                if self._client_gone():
                    break
                events = self.hub.store.events_after(after, job_filter, limit=200)
                if events:
                    for event in events:
                        frame = (f"id: {event['seq']}\n"
                                 f"event: {event['type']}\n"
                                 f"data: {json_dumps(event['data'])}\n\n")
                        self._sse_write(frame)
                        after = int(event["seq"])
                    last_write = time.time()
                    continue
                if time.time() - last_write >= heartbeat:
                    self._sse_write(": keepalive\n\n")
                    last_write = time.time()
                seq = self.hub.store.change_seq
                self.hub.store.wait_change(seq, min(heartbeat, 1.0))
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except Exception as exc:  # pragma: no cover - 流已开始，不能再写 JSON 错
            print(f"[hub] event stream: {type(exc).__name__}: {exc}", flush=True)
        finally:
            self.hub.event_slots.release()

    def do_POST(self):
        try:
            path = self._route()
            if not self._authorized():
                return self._error(401, "unauthorized")

            if path == "/api/hosts/heartbeat":
                body = self._body_json()
                result = self.hub.heartbeat(
                    str(body.get("host") or "").strip(),
                    str(body.get("worker") or "").strip(),
                    [str(x) for x in (body.get("running") or [])],
                    body.get("os", ""), body.get("version", ""),
                    body.get("system") or None)
                return self._json(200, {"ok": True, "reaped": result["reaped"],
                                        "host": result["host"]})

            if path == "/api/exec/claim":
                body = self._body_json()
                host = str(body.get("host") or "").strip()
                worker = str(body.get("worker") or "").strip()
                if not host or not worker:
                    return self._error(400, "host and worker are required")
                self.hub.store.touch_host(host)
                job = self.hub.claim(host, worker)
                if job is None:
                    return self._send(204, b"", ctype="application/json")
                return self._json(200, job)

            match = re.fullmatch(r"/api/exec/jobs/([^/]+)/attach", path)
            if match:
                body = self._body_json()
                host = str(body.get("host") or "").strip()
                worker = str(body.get("worker") or "").strip()
                if not host or not worker:
                    return self._error(400, "host and worker are required")
                job = self.hub.attach(match.group(1), host, worker)
                if job is None:
                    return self._error(409, "job is not reserved for this "
                                            "executor (not running on this "
                                            "provider host, or already attached)")
                return self._json(200, job)

            match = re.fullmatch(r"/api/hosts/([^/]+)/drain", path)
            if match:
                body = self._body_json()
                drain = bool(body.get("drain", True))
                host = self.hub.store.set_draining(match.group(1), drain)
                if host is None:
                    return self._error(404, "no such host")
                return self._json(200, host)

            match = re.fullmatch(r"/api/exec/jobs/([^/]+)/finish", path)
            if match:
                return self._finish_job(match.group(1))

            match = re.fullmatch(r"/api/jobs/([^/]+)/logs", path)
            if match:
                job_id = match.group(1)
                if not self.hub.store.job(job_id):
                    return self._error(404, "no such job")
                return self._append_log_stream(job_id)

            match = re.fullmatch(r"/api/jobs/([^/]+)/samples", path)
            if match:
                job_id = match.group(1)
                if not self.hub.store.job(job_id):
                    return self._error(404, "no such job")
                body = self._body_json()
                for sample in body.get("samples") or []:
                    self.hub.store.add_sample(
                        job_id, int(sample.get("cpu_usec") or 0),
                        int(sample.get("mem_current") or 0),
                        int(sample.get("mem_peak") or 0))
                return self._json(200, {"ok": True})

            match = re.fullmatch(r"/api/jobs/([^/]+)/artifacts", path)
            if match:
                job_id = match.group(1)
                if not self.hub.store.job(job_id):
                    return self._error(404, "no such job")
                name = urllib.parse.unquote(self.headers.get("X-Calltable-Path", ""))
                if not name:
                    return self._error(400, "X-Calltable-Path is required")
                return self._receive_artifact(job_id, name)

            match = re.fullmatch(r"/api/jobs/([^/]+)/cancel", path)
            if match:
                self._discard_body()
                job = self.hub.store.request_cancel(match.group(1))
                if not job:
                    return self._error(404, "no such job")
                return self._json(200, job)

            match = re.fullmatch(r"/api/jobs/([^/]+)/heartbeat", path)
            if match:
                self._discard_body()
                job = self.hub.store.touch_hold(match.group(1))
                if not job:
                    return self._error(404, "no such job")
                hold = int(job.get("hold_seconds") or 0)
                last = float(job.get("last_hold") or job.get("created") or now())
                expires = max(0, int(hold - (now() - last))) if hold else 0
                ok = job["status"] == QUEUED and hold > 0
                return self._json(200, {
                    "ok": ok, "job_id": job["id"],
                    "status": job["status"], "hold_seconds": hold,
                    "expires_in": expires})

            match = re.fullmatch(r"/api/projects/([^/]+)/have", path)
            if match:
                project = match.group(1)
                if not valid_project_name(project):
                    return self._error(400, "invalid project name")
                body = self._body_json()
                commits = [str(x) for x in (body.get("commits") or [])]
                return self._json(200, {
                    "have": self.hub.have_commits(project, commits)})

            match = re.fullmatch(r"/api/projects/([^/]+)/bundle/part", path)
            if match:
                return self._receive_bundle_part(match.group(1))

            match = re.fullmatch(r"/api/projects/([^/]+)/bundle/finalize", path)
            if match:
                return self._finalize_bundle(match.group(1))

            match = re.fullmatch(r"/api/projects/([^/]+)/bundle", path)
            if match:
                return self._receive_bundle(match.group(1))

            if path == "/api/jobs":
                return self._create_job()

            return self._error(404, "not found")
        except BodyError as exc:
            return self._fail(exc.status, str(exc))
        except (QueryError, ValueError) as exc:
            return self._fail(400, str(exc))
        except (ConnectionError, TimeoutError):
            # 响应写到一半对端断开或不收了：没法再回错误，关连接了事。
            self.close_connection = True
        except Exception as exc:  # pragma: no cover - 兜底
            return self._fail(500, f"{type(exc).__name__}: {exc}")
        finally:
            self._linger()

    # ---- 终态上报 ---------------------------------------------------
    def _finish_job(self, job_id: str):
        """``POST /api/exec/jobs/<id>/finish``：写终态，或说清楚为何没写。

        判定见 :meth:`Store.finish_from_executor`。状态码就是执行器需要的信号
        （见 spec “Who may write a terminal state”）：

        * ``200``：记下了（``recorded`` / ``cancel_precedence``），或者任务本来
          就是同一个终态（``duplicate``）；已经是不**同**的终态（``conflict``）
          也是 200，body 里是库里原来的记录。body 永远带
          ``finish_accepted`` 与 ``finish_reason``。
        * ``409``：任务不归这个执行器（``other_owner``）或已经回到队列
          （``not_running``）。
        * ``400``：请求本身不可能成功（body 不是对象、status 不是终态、
          exit_code 不是整数）。
        * ``404``：任务不存在（正好被 janitor 清掉）。

        400 / 404 / 409 都带 ``finish_rejected: true`` 和 ``finish_reason``，
        执行器只凭这个标记清掉本地 pending 文件；普通路由的 404 没有这个
        标记，不能被当成“这条结果没用了”。拒收不写任务。
        """
        try:
            body = self._body_json()
        except BodyError as exc:
            if exc.status == 413:
                # 超过上限的结果重发多少次都一样：明确拒收。
                return self._finish_rejection(413, FINISH_BAD_REQUEST, str(exc))
            # 请求体没收全 / 停顿 / 分帧不对：传输层的问题，重发可能就好了，
            # 不能带 finish_rejected 让执行器把这份结果丢掉。
            raise
        except ValueError as exc:
            return self._finish_rejection(400, FINISH_BAD_REQUEST, str(exc))
        if not isinstance(body, dict):
            return self._finish_rejection(
                400, FINISH_BAD_REQUEST, "finish body must be a JSON object")
        status = body.get("status") or "error"
        if not isinstance(status, str) or status not in TERMINAL:
            return self._finish_rejection(
                400, FINISH_BAD_REQUEST, f"bad terminal status: {status!r}")
        exit_code = body.get("exit_code")
        # True/False 是 int 的子类：不拦住会把布尔存成退出码。
        if isinstance(exit_code, bool) or not (exit_code is None
                                               or isinstance(exit_code, int)):
            return self._finish_rejection(
                400, FINISH_BAD_REQUEST,
                f"exit_code must be an integer or null: {exit_code!r}")
        if not self.hub.store.job(job_id):
            return self._finish_rejection(404, FINISH_UNKNOWN, "no such job")
        # 已请求取消的任务一律记 cancelled（见 Store._finish_locked），保留期按
        # 最终状态算：取消可能在上面读快照之后才到，所以把失败保留期一并交给
        # store，在写终态的同一把锁里选。
        retention = (self.hub.config.retention_success if status == "succeeded"
                     else self.hub.config.retention_failure)
        outcome, finished = self.hub.store.finish_from_executor(
            job_id, status=status, exit_code=exit_code,
            error=str(body.get("error") or ""),
            host=str(body.get("host") or "").strip(),
            worker=str(body.get("worker") or "").strip(),
            cleanup_at=now() + retention,
            failure_cleanup_at=now() + self.hub.config.retention_failure)
        if outcome == FINISH_UNKNOWN or finished is None:
            return self._finish_rejection(404, FINISH_UNKNOWN, "no such job")
        if outcome in (FINISH_NOT_RUNNING, FINISH_OTHER_OWNER):
            reason = ("job is queued again; the result is not recorded"
                      if outcome == FINISH_NOT_RUNNING
                      else "job is not held by this executor; "
                           "the result is not recorded")
            return self._finish_rejection(409, outcome, reason)
        if outcome == FINISH_CONFLICT:
            # 迟到的结果不改任务（见上），但要留下痕迹：库里记的是什么、谁报了
            # 什么。执行器那边也会在自己的日志里记一行。
            recorded = " ".join(str(finished.get("error") or "").split())[:200]

            def code(value) -> str:
                return "-" if value is None else str(value)

            print(f"[hub] late finish for {job_id} ignored: recorded "
                  f"{finished.get('status')} (exit {code(finished.get('exit_code'))}"
                  f"{': ' + recorded if recorded else ''}), reported {status} "
                  f"(exit {code(exit_code)}) by "
                  f"{str(body.get('host') or '-').strip()}/"
                  f"{str(body.get('worker') or '-').strip()}", flush=True)
        payload = dict(finished)
        payload["finish_accepted"] = outcome in (FINISH_RECORDED,
                                                 FINISH_CANCELLED)
        payload["finish_reason"] = outcome
        return self._json(200, payload)

    def _finish_rejection(self, status: int, reason: str, message: str):
        """明确拒收：只有这里带 ``finish_rejected``（执行器据此清 pending）。"""
        return self._json(status, {"error": message,
                                   "finish_rejected": True,
                                   "finish_reason": reason})

    # ---- 上传 -------------------------------------------------------
    def _acquire_upload(self) -> bool:
        if not self.hub.upload_slots.acquire(timeout=30):
            self._error(503, "too many concurrent uploads")
            return False
        return True

    def _receive_bundle_part(self, project: str):
        """分块上传：按 offset 追加，断线后从服务端已有字节数续传。"""
        if not valid_project_name(project):
            return self._error(400, "invalid project name")
        upload_id = (self.query.get("upload_id") or [""])[0]
        if not re.fullmatch(r"[0-9a-f]{32}", upload_id):
            return self._error(400, "upload_id is required")
        offset = self._query_int("offset", 0, maximum=MAX_QUERY_OFFSET)
        if not self._acquire_upload():
            return
        target = self.hub.upload_dir / f"{upload_id}.part"
        try:
            current = target.stat().st_size if target.exists() else 0
            if offset != current:
                return self._json(409, {"upload_id": upload_id,
                                        "received": current})
            if current + self._body_left > MAX_BUNDLE:
                return self._error(413, "bundle too large")
            # 这一块没收全（断开、停顿）时，已经写进去的字节留着：客户端下次按
            # 服务端的 received 续传。
            with target.open("ab") as handle:
                while self._body_left > 0:
                    handle.write(self._read_some(IO_BLOCK))
            return self._json(200, {"upload_id": upload_id,
                                    "received": target.stat().st_size})
        finally:
            self.hub.upload_slots.release()

    def _register_bundle(self, project: str, target: Path):
        """登记一份已经收全的 bundle 并回执；两种上传方式共用。

        bundle 本身不合格 → 400，重传同一份也没用。其他失败是 hub 这边的事
        （磁盘、数据库、镜像）→ 500，并在日志里留下原因。两种情况都不留文件。
        """
        try:
            result = self.hub.register_bundle(project, target,
                                              target.stat().st_size)
        except Exception as exc:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            if isinstance(exc, gitops.BundleError):
                return self._error(400, f"bundle rejected: {exc}")
            print(f"[hub] bundle {target.stem} of {project} not registered: "
                  f"{type(exc).__name__}: {exc}", flush=True)
            return self._error(
                500, f"bundle not registered: {type(exc).__name__}: {exc}")
        return self._json(200, result)

    def _finalize_bundle(self, project: str):
        if not valid_project_name(project):
            return self._error(400, "invalid project name")
        body = self._body_json()
        upload_id = str(body.get("upload_id") or "")
        if not re.fullmatch(r"[0-9a-f]{32}", upload_id):
            return self._error(400, "upload_id is required")
        part = self.hub.upload_dir / f"{upload_id}.part"
        if not part.exists():
            return self._error(404, "upload not found")
        target = self.hub.bundles / f"{upload_id}.bundle"
        part.replace(target)
        return self._register_bundle(project, target)

    def _receive_bundle(self, project: str):
        if not valid_project_name(project):
            return self._error(400, "invalid project name")
        if not self._acquire_upload():
            return
        try:
            bundle_id = uuid.uuid4().hex
            target = self.hub.bundles / f"{bundle_id}.bundle"
            self._save_body(target, MAX_BUNDLE)
            return self._register_bundle(project, target)
        finally:
            self.hub.upload_slots.release()

    def _receive_artifact(self, job_id: str, name: str):
        if not self._acquire_upload():
            return
        try:
            import hashlib
            target = self.hub.artifact_dir / job_id / f"{uuid.uuid4().hex}.bin"
            size = self._save_body(target, MAX_ARTIFACT)
            digest = hashlib.sha256()
            with target.open("rb") as handle:
                for block in iter(lambda: handle.read(IO_BLOCK), b""):
                    digest.update(block)
            self.hub.store.add_artifact(job_id, name, size, digest.hexdigest(),
                                        str(target))
            return self._json(200, {"name": name, "sha256": digest.hexdigest(),
                                    "size": size})
        finally:
            self.hub.upload_slots.release()

    def _append_log_stream(self, job_id: str):
        length = self._limit_body(MAX_ARTIFACT)
        first = None
        truncated = False
        while self._body_left > 0:
            block = self._read_full(IO_BLOCK)
            start, cut = self.hub.store.append_log(job_id, block)
            if first is None:
                first = start
            truncated = truncated or cut
        return self._json(200, {"start": first or 0, "bytes": length,
                                "truncated": truncated})

    # ---- 业务 -------------------------------------------------------
    def _create_job(self):
        try:
            body = self._body_json()
            key = ""
            if self.headers:
                key = (self.headers.get("Idempotency-Key") or "").strip()
            if key and not body.get("idempotency_key"):
                body["idempotency_key"] = key
            job = self.hub.create_job(body)
            replay = bool(job.get("idempotent_replay"))
            payload = self.hub.with_queue_info([job])[0]
            headers = {"X-Calltable-Idempotent-Replay": "true"} if replay else None
            return self._json(200 if replay else 201, payload, headers=headers)
        except IdempotencyConflict as exc:
            return self._error(409, str(exc))
        except BaseNotMerged as exc:
            return self._json(409, exc.payload())
        except ValueError as exc:
            return self._error(400, str(exc))

    # ---- 看板聚合 ---------------------------------------------------
    def _state(self, day_start: float | None = None) -> dict:
        """看板和 ``ct hosts`` 用的全景。

        ``day_start``（unix 秒，看的人那边今天零点）给了就多返回 ``today``：
        从那一刻起结束的任务数，按终态分组。数在 hub 这边数，页面手里只有
        最近 100 条，一天超过 100 个任务时从列表里数出来的是错的。
        """
        hosts = self.hub.hosts_view()
        running = [job for host in hosts for job in host["running"]]
        queued = self.hub.with_queue_info(
            self.hub.store.jobs(status=QUEUED, limit=200))
        for host in hosts:
            host["queue"] = sum(
                1 for job in queued
                if host["name"] == job["host"]
                or host["name"] in (job.get("targets") or []))
        queues: dict[str, int] = {}
        for job in queued:
            key = job.get("group_name") or job["host"]
            queues[key] = queues.get(key, 0) + 1
        # 任务区：最近离开队列的 100 条。排队的在 queued 里，不占这 100 条；
        # 排了很久才开跑的任务创建得早，可能已经在 100 条之外，在跑的一条不能少。
        jobs = self.hub.store.recent_jobs(limit=100)
        listed = {job["id"] for job in jobs}
        jobs.extend(dict(job) for job in running if job["id"] not in listed)
        jobs.sort(key=lambda job: job.get("created") or 0, reverse=True)
        state = {
            "server_time": now(),
            "version": __version__,
            "beszel_url": self.hub.config.beszel_url,
            "hosts": hosts,
            "groups": self.hub.config.groups,
            "group_queue": queues,
            "running": running,
            "queued": queued,
            "jobs": jobs,
            "stats": self.hub.store.stats(),
        }
        if day_start is not None:
            state["today"] = self.hub.store.finished_since(day_start)
        return state


class HubServer(ThreadingHTTPServer):
    """跳过 ``HTTPServer.server_bind`` 里的 ``socket.getfqdn()``。

    那句反查在 macOS 上走 mDNSResponder，没有解析服务时会卡几十秒，hub 在
    这段时间里根本还没 listen（监听 backlog 未建立），客户端只能看到连接被
    拒。``server_name`` 只给 CGI 环境变量用，这里不需要。
    """

    daemon_threads = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def serve(config: Config) -> None:
    hub = Hub(config)
    hub.start_janitor()
    hub.start_upstreams()
    server = HubServer((config.hub_bind, config.hub_port), Handler)
    server.hub = hub  # type: ignore[attr-defined]
    extras = []
    for addr in config.hub_extra_binds:
        extra = HubServer((addr, config.hub_port), Handler)
        extra.hub = hub  # type: ignore[attr-defined]
        extras.append(extra)
    listening = ", ".join(f"{a}:{config.hub_port}"
                          for a in [config.hub_bind, *config.hub_extra_binds])
    print(f"calltable hub listening on {listening} "
          f"(version {__version__}, data {config.data_dir})", flush=True)
    threads = [threading.Thread(target=extra.serve_forever, daemon=True,
                                name=f"hub-listen-{extra.server_name}")
               for extra in extras]
    for thread in threads:
        thread.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for extra in extras:
            extra.shutdown()
            extra.server_close()
        hub.close()
        server.server_close()
