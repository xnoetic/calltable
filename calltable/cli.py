"""``tb`` 命令行：提交任务、看状态、跟日志、取消、看主机。"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import shlex
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

from . import __version__, changes, gitops, repoconf
from .client import HubClient, HubError
from .config import (DEFAULT_HUB_URL, DEFAULT_OWNER_TAILNET, Config,
                     ConfigError, load_config)
from .profiles import find_profile, load_profiles, resolve_job, resolve_host
from .seed import SeedError, mirror_root_for, seed as seed_mirror
from .util import (KEY_RE, format_job_context, host_status_label, human_bytes,
                   human_duration, parse_duration, validate_job_metadata)
from .webhooks import validate_url

TERMINAL_STATUSES = ("succeeded", "failed", "cancelled", "timeout", "error")
#: 本地 --timeout 先到期（任务可能还在跑）：agent 可据此重试。
EXIT_WAIT_TIMEOUT = 75
#: 长轮询单次最长等待（服务端也会截到 60s）。
WAIT_CHUNK = 60
#: `ct run --wait` 要让日志尽快刷出来，用更小的块。
RUN_WAIT_CHUNK = 5
#: 长轮询请求的 socket 超时 = 本次 wait + 余量。服务端要等满 wait 才回包，
#: socket 超时若不比它长，总是客户端先超时（WAIT_CHUNK 与默认 timeout 都是 60s）。
WAIT_SOCKET_MARGIN = 15
#: hub 瞬时错误（断连、超时、5xx、重启中）的退避：从 base 起翻倍，封顶 max。
WAIT_RETRY_BASE = 0.5
WAIT_RETRY_MAX = 15.0
#: 一次都没联系上 hub（URL 配错、DNS/TLS 失败、长时间停机）时最多重试这么久；
#: 联系上过之后按等待截止时间重试。
WAIT_UNREACHED_MAX = 300
#: 任务结束后取剩余日志的尝试次数：hub 正好在这一刻抖动时补几次，仍不全就
#: 在 stderr 说明，不悄悄少打一段。
LOG_DRAIN_ATTEMPTS = 4

#: 超过这个大小的 bundle 会在慢链路上传很久，先提示去 seed。
SEED_WARN_BYTES = 20 * 1024 * 1024
#: 找共同祖先时回看的提交数。seed 进来的旧对象可能在几千个提交之前，
#: 需要覆盖整段历史（含分叉），否则祖先链判定会因截断而全部判为不安全。
CANDIDATE_DEPTH = 20000


def bundle_warning(size: int) -> str | None:
    if size <= SEED_WARN_BYTES:
        return None
    return (f"bundle is {human_bytes(size)} (> {human_bytes(SEED_WARN_BYTES)}); "
            "large uploads can take a long time on a slow link. Ask an admin to "
            "run `ct seed --project <p> --from <checkout>` on the hub and the "
            "executors first, or pass --yes to upload anyway.")


def _progress_printer():
    last = [0.0]

    def report(sent: int, total: int, elapsed: float) -> None:
        now = time.time()
        finishing = sent >= total
        if not finishing and now - last[0] < 1.0:
            return
        last[0] = now
        rate = sent / max(elapsed, 0.001)
        line = (f"upload {human_bytes(sent)}/{human_bytes(total)} "
                f"{human_bytes(rate)}/s")
        if sys.stderr.isatty():
            print("\r" + line + ("\n" if finishing else ""), end="",
                  file=sys.stderr, flush=True)
        elif finishing or sent == 0:
            print(line, file=sys.stderr, flush=True)

    return report


# ------------------------------------------------------------------ 输出

def _fmt_time(ts) -> str:
    if not ts:
        return "-"
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ts))


def _fmt_mem(n) -> str:
    n = int(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024
    return f"{n:.1f}TB"


def _job_line(job: dict) -> str:
    dur = (job.get("finished") or time.time()) - job["started"] if job.get("started") else None
    exit_code = job.get("exit_code")
    tail = f" ({exit_code})" if exit_code is not None else ""
    queue = ""
    if job.get("status") == "queued":
        queue = (f" [queued {human_duration(job.get('queued_seconds', 0))}, "
                 f"{job.get('ahead', 0)} ahead, "
                 f"est {_estimate_short(job.get('queue'))}]")
    return (f"{job['id']:<28} {job['project']:<10} {job['host']:<10} "
            f"{job['status']:<10}{tail:<6} {human_duration(dur):>8} "
            f"cpu={job.get('cpu_total_sec', 0):.1f}s/"
            f"{(job.get('cpu_peak_cores', 0)):.2f}c "
            f"mem={_fmt_mem(job.get('mem_peak'))} "
            f"{('[' + job['agent'] + '] ') if job.get('agent') else ''}"
            f"{format_job_context(job)}{queue}")


def _estimate_short(queue: dict | None) -> str:
    """排队行的一行式预计：`wait 3m20s / run 5m00s` 或 `unknown`。"""
    if not queue or not queue.get("known"):
        return "unknown"
    return (f"wait {human_duration(queue.get('wait_seconds'))} / "
            f"run {human_duration(queue.get('runtime_seconds'))}")


def _estimate_lines(job: dict) -> list[str]:
    """回执/详情里的预计说明，明确区分已知与未知（不猜）。"""
    queue = job.get("queue") or {}
    if job.get("status") != "queued":
        return []
    ahead = int(queue.get("ahead", job.get("ahead") or 0))
    where = job.get("group_name") or job.get("host")
    lines = [f"  queue: {ahead} ahead of you on {where} (slot {job.get('slot')}), "
             f"waiting {human_duration(job.get('queued_seconds', 0))}"]
    wait = queue.get("wait_seconds")
    runtime = queue.get("runtime_seconds")
    samples = int(queue.get("runtime_samples") or 0)
    blockers = int(queue.get("wait_unknown_blockers") or 0)
    basis = queue.get("runtime_basis") or ""
    detail = (f"median of {samples} recent succeeded run(s)"
              + (f" for {basis}" if basis else ""))
    if not queue:
        lines.append("  estimate: unknown (hub does not report estimates)")
    elif runtime is None:
        lines.append(
            f"  estimate: unknown (runtime history {samples} sample(s), "
            f"{blockers} blocker(s) without an estimate)")
    elif wait is None:
        lines.append(f"  estimate: wait unknown ({blockers} blocker(s) "
                     f"without an estimate), run {human_duration(runtime)} "
                     f"({detail})")
    else:
        lines.append(f"  estimate: wait {human_duration(wait)}, "
                     f"run {human_duration(runtime)} ({detail})")
    return lines


# ------------------------------------------------------------------ run

def make_submitter(repo: Path, agent: str = "") -> str:
    """默认提交人：<主机名>/<用户>/<仓库目录名>@<分支>。

    agent 单独存在 jobs.agent 里，不混进这个标识，避免 grep 时歧义。
    """
    host = socket.gethostname()
    try:
        user = getpass.getuser()
    except Exception:  # pragma: no cover - 极端环境
        user = os.environ.get("USER") or "unknown"
    branch = gitops.git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo,
                        check=False).stdout.strip()
    if not branch or branch == "HEAD":
        sha = gitops.rev_parse(repo, "HEAD") or "nogit"
        branch = sha[:8]
    return f"{host}/{user}/{Path(repo).name}@{branch}"


def prepare_submission(repo: Path, base_ref: str | None = "origin/main",
                       message: str = "calltable snapshot") -> dict:
    """决定这次提交要检出的提交、基线提交与基线 ref 的 sha。

    * 干净树：不造快照提交，``sha`` 就是 HEAD（证据可以指向真实提交）；
    * 有改动：``sha`` 是快照提交，``base_sha`` 是快照的父提交（原 HEAD）。

    ``base_ref_sha`` 是 ``base_ref`` 当前指向的提交，执行器会把它写成任务检出
    里的 ``origin/main``。
    """
    repo = Path(repo)
    dirty = gitops.is_dirty(repo)
    head = gitops.rev_parse(repo, "HEAD")
    if head is None:
        sha, _ = gitops.snapshot_commit(repo, message)
        dirty = True
        base_sha = None
    elif dirty:
        sha, _ = gitops.snapshot_commit(repo, message)
        base_sha = head
    else:
        sha, base_sha = head, head
    base_ref_sha = gitops.rev_parse(repo, base_ref) if base_ref else None
    return {
        "sha": sha,
        "dirty": dirty,
        "base_sha": base_sha or "",
        "base_ref": base_ref or "",
        "base_ref_sha": base_ref_sha or "",
    }


def check_base_merged(repo: Path, sha: str, base_ref: str,
                      base_ref_sha: str) -> tuple[str, str | None]:
    """提交必须已经包含基线（默认 ``origin/main``），否则拒绝验收。

    先用 ``git ls-remote`` 只读地问远端基线现在在哪（不改本地 ref）：本地的
    ``origin/main`` 可能好几天没 fetch。远端连不上时退回本地 ref。返回
    ``(要送给 hub 的基线 sha, 拒绝提示或 None)``。
    """
    if not base_ref or not base_ref_sha or not sha:
        return base_ref_sha, None
    fresh = base_ref_sha
    target = gitops.split_remote_ref(repo, base_ref)
    if target is not None:
        remote, ref = target
        remote_sha = gitops.ls_remote(repo, remote, ref)
        if remote_sha is None:
            print(f"note: could not reach {remote} to refresh {base_ref}; "
                  f"checking against the local {base_ref} "
                  f"{base_ref_sha[:12]}", file=sys.stderr)
        elif remote_sha != base_ref_sha:
            if gitops.rev_parse(repo, remote_sha) is None:
                # 本地连这个提交都没有，分支自然不可能包含它。
                return base_ref_sha, gitops.base_not_merged_message(
                    sha, base_ref, remote_sha,
                    where=f"current {ref} on {remote}; your local {base_ref} "
                          f"{base_ref_sha[:12]} is out of date")
            fresh = remote_sha
    if gitops.is_ancestor(repo, fresh, sha) is False:
        return fresh, gitops.base_not_merged_message(sha, base_ref, fresh)
    return fresh, None


def plan_bundle(repo: Path, sha: str, base_ref_sha: str,
                hub_commits: set[str]) -> tuple[list[tuple[str, str]], list[str]] | None:
    """算出要上传哪些 tip、排除哪些已有提交；返回 None 表示 hub 已经全有。

    排除点用 ``gitops.safe_ancestor`` 选「自身和全部祖先都在 hub」的提交，
    避免 seed 镜像的洞导致 fetch 因缺少前置提交而失败。
    """
    include_base = bool(base_ref_sha) and base_ref_sha not in hub_commits
    if sha in hub_commits and not include_base:
        return None
    tips = [(sha, "snapshots")]
    if include_base:
        tips.append((base_ref_sha, "bases"))
    tip_shas = {tip for tip, _ in tips}
    excludes: list[str] = []
    for tip in tip_shas:
        if tip in hub_commits:
            continue
        common = gitops.newest_common(repo, tip, hub_commits,
                                      depth=CANDIDATE_DEPTH)
        if common and common not in tip_shas and common not in excludes:
            excludes.append(common)
    return tips, excludes


def cmd_run(config: Config, args) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        notify = _validated_webhooks(getattr(args, "notify", None) or [])
        hold_seconds = _hold_seconds(args)
        meta = validate_job_metadata(
            issue_url=getattr(args, "issue_url", ""),
            pr_url=getattr(args, "pr_url", ""),
            description=getattr(args, "description", ""),
            note=getattr(args, "note", ""),
            label=getattr(args, "label", ""),
            require_context=not dry_run,
        )
        supersede_key, supersede_mode = _supersede_options(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        repo = gitops.repo_root(args.repo or ".")
    except gitops.GitError:
        if not dry_run:
            raise
        # --dry-run 只做规则判定，不需要 git 仓库。
        repo = Path(args.repo or ".").resolve()
    profiles = load_profiles(config.profiles_dir)
    decl = getattr(args, "declaration", None)
    try:
        # 命令行 > 仓库声明 .calltable.json > hub profile 推断。
        host, host_source = repoconf.choose_host(
            args.project, args.host, args.platform, decl, profiles, resolve_host)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    agent = (args.agent or os.environ.get("CALLTABLE_AGENT", "") or "").strip()

    client = HubClient(args.hub or config.hub_url, args.token or config.token_value)
    # 组名展开成成员列表，用首个（最高优先级）成员的 profile 作为默认值。
    try:
        groups = client.get_json("/api/groups").get("groups", {})
    except HubError:
        groups = {}
    targets = groups.get(host, [host])
    profile = (find_profile(profiles, args.project, targets[0])
               or find_profile(profiles, args.project, host))
    if profile is not None and profile.unsupported:
        print(f"error: profile {profile.key} is unsupported: {profile.note}",
              file=sys.stderr)
        return 2
    # 最终生效的 slot / locks / timeout 由规则决定；命令行显式值优先，其次是
    # 仓库声明（以显式值送给 hub），hub 会用同一套规则再算一次（以 hub 的
    # profile 为准）。
    explicit = repoconf.explicit_values(
        decl, args.command,
        slot=args.slot,
        locks=list(args.lock or []),
        timeout=(parse_duration(args.timeout) if args.timeout else None),
        no_lock=bool(getattr(args, "no_lock", False)))
    resolution = resolve_job(
        profile, args.command,
        slot=explicit.slot,
        locks=explicit.locks,
        timeout=explicit.timeout,
        no_lock=explicit.no_lock,
        default_slot=config.default_slot,
    )
    timeout = resolution.timeout
    artifact_patterns = decl.artifacts if decl is not None else None
    if dry_run:
        print("dry-run (nothing submitted)")
        print(f"  project={args.project} host={host} "
              f"targets={','.join(targets)}")
        print(f"  profile={profile.name if profile else '-'}")
        print(f"  {resolution.describe()}")
        print(f"  command={' '.join(args.command)}")
        if meta["issue_url"]:
            print(f"  issue={meta['issue_url']}")
        if meta["pr_url"]:
            print(f"  pr={meta['pr_url']}")
        if meta["description"]:
            print(f"  description={meta['description']}")
        if meta["note"]:
            print(f"  note={meta['note']}")
        if supersede_key:
            print(f"  supersede={supersede_mode} key={supersede_key}")
        if getattr(args, "capture_diff", ""):
            print(f"  capture-diff={args.capture_diff}")
        if not (meta["issue_url"] or meta["pr_url"] or meta["description"]):
            print("  note: submitting without --dry-run requires --issue <url> "
                  "and/or --pr <url>, or --description <text>")
        _print_sources(args, decl, host, host_source, profile, resolution,
                       explicit, artifact_patterns)
        return 0
    submitter = args.submitter or make_submitter(repo, agent)
    base_ref = "" if args.no_base_ref else (args.base_ref or "")
    submission = prepare_submission(repo, base_ref,
                                    f"calltable snapshot ({submitter})")
    sha = submission["sha"]
    dirty = submission["dirty"]
    # 内容身份：干净树用 commit sha，脏树用快照的 tree hash（重试内容不变
    # 时 tree hash 不变，commit 时间戳不会导致幂等 key 冲突）。
    code_tree = gitops.tree_sha(repo, sha) if sha else ""
    if base_ref and not submission["base_ref_sha"]:
        print(f"warning: base ref {base_ref!r} not found locally; "
              f"submitting without it", file=sys.stderr)
        base_ref = ""
        submission["base_ref"] = ""

    if base_ref:
        fresh, problem = check_base_merged(repo, sha, base_ref,
                                           submission["base_ref_sha"])
        if problem:
            print(f"error: {problem}", file=sys.stderr)
            return 2
        submission["base_ref_sha"] = fresh

    base = submission["base_ref_sha"] or None
    hub_commits = set(client.get_json(
        f"/api/projects/{args.project}/commits",
        params={"limit": 20000}).get("commits", []))
    plan = plan_bundle(repo, sha, submission["base_ref_sha"], hub_commits)
    bundle_path = None
    tmpdir = tempfile.mkdtemp(prefix="calltable-bundle-")
    try:
        if plan is not None:
            bundle_path = Path(tmpdir) / "upload.bundle"
            tips, excludes = plan
            gitops.create_bundle_multi(repo, tips, excludes, bundle_path)
        server_bundle = ""
        if bundle_path is not None:
            size = bundle_path.stat().st_size
            print(f"  bundle={human_bytes(size)}", flush=True)
            warning = bundle_warning(size)
            if warning and not args.yes:
                print(f"error: {warning}", file=sys.stderr)
                return 2
            started = time.time()
            result = client.upload_bundle(args.project, bundle_path,
                                          on_progress=_progress_printer())
            elapsed = time.time() - started
            if elapsed > 0:
                print(f"  uploaded {human_bytes(size)} in "
                      f"{human_duration(elapsed)} "
                      f"({human_bytes(size / elapsed)}/s)", flush=True)
            server_bundle = result["bundle_id"]
        else:
            print("  bundle=none (hub already has these commits)", flush=True)
        idempotency_key = (getattr(args, "idempotency_key", "") or "").strip()
        body = {
            "project": args.project,
            "host": host,
            # 只送显式值（命令行 + 仓库声明）；规则与 profile 默认值交给
            # hub 统一算。
            "slot": explicit.slot,
            "locks": explicit.locks,
            "no_lock": explicit.no_lock,
            "client_version": __version__,
            "cmd": args.command,
            "profile": profile.name if profile else "",
            "submitter": submitter,
            "agent": agent,
            "issue_url": meta["issue_url"],
            "pr_url": meta["pr_url"],
            "description": meta["description"],
            "note": meta["note"],
            "sha": sha,
            "base_ref": base_ref,
            "base_ref_sha": submission["base_ref_sha"],
            "base_sha": submission["base_sha"],
            "dirty": dirty,
            "tree_sha": code_tree,
            "timeout": explicit.timeout,
            "bundle_id": server_bundle,
            "webhooks": notify,
            "hold_seconds": hold_seconds,
        }
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        if supersede_key:
            body["supersede_key"] = supersede_key
            body["supersede"] = supersede_mode
        if artifact_patterns is not None:
            body["artifact_patterns"] = artifact_patterns
        if getattr(args, "capture_diff", ""):
            body["capture_diff"] = args.capture_diff
        try:
            job, response_headers = client.request(
                "POST", "/api/jobs", json_body=body,
                headers={"Idempotency-Key": idempotency_key}
                if idempotency_key else None)
        except HubError as exc:
            detail = None
            if isinstance(exc.payload, dict):
                detail = exc.payload.get("error")
            print(f"error: {detail or exc}", file=sys.stderr)
            return 2 if exc.status and 400 <= exc.status < 500 else 1
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    replay = bool(job.get("idempotent_replay")
                  or response_headers.get("X-Calltable-Idempotent-Replay"))
    print(("already queued " if replay else "queued ") + job["id"])
    if replay:
        print("  idempotency: replayed an existing job; no new ticket taken")
    for old_id in job.get("superseded") or []:
        print(f"  superseded {old_id}")
    print(f"  project={job['project']} host={job['host']} slot={job['slot']} "
          f"locks={','.join(job.get('locks_display') or job['locks']) or '-'} "
          f"timeout={human_duration(job.get('timeout'))}")
    print(f"  rule={resolution.rule.match if resolution.rule else '(profile default)'}")
    if (job.get("slot") != resolution.slot
            or (job.get("locks") or []) != resolution.locks
            or int(job.get("timeout") or 0) != resolution.timeout):
        print(f"  note: hub resolved slot={job['slot']} "
              f"locks={','.join(job.get('locks_display') or job['locks']) or '-'} "
              f"timeout={human_duration(job.get('timeout'))} "
              "(hub profile differs from the local one)", file=sys.stderr)
    if decl is not None:
        task = getattr(args, "task", "")
        print(f"  declaration={decl.path}" + (f" task={task}" if task else ""))
        if (artifact_patterns is not None
                and job.get("artifact_patterns") is None):
            print("  warning: this hub ignores artifact_patterns; artifacts "
                  f"from {repoconf.DECLARATION_FILE} are not collected "
                  "(upgrade the hub)", file=sys.stderr)
    print(f"  submitter={submitter}" + (f" agent={agent}" if agent else ""))
    if meta["issue_url"]:
        print(f"  issue={meta['issue_url']}")
    if meta["pr_url"]:
        print(f"  pr={meta['pr_url']}")
    if meta["description"]:
        print(f"  description={meta['description']}")
    if meta["note"]:
        print(f"  note={meta['note']}")
    print(f"  sha={sha[:12]}{' (dirty)' if dirty else ''} "
          f"base={base[:12] if base else '-'} timeout={human_duration(timeout)}")
    if base_ref:
        print(f"  {base_ref}={submission['base_ref_sha'][:12] or '-'} "
              f"(baseline {submission['base_sha'][:12] or '-'})")
    for line in _estimate_lines(job):
        print(line)
    _warn_old_hub(args, job, hold_seconds)
    if getattr(args, "capture_diff", ""):
        if job.get("capture_diff"):
            print(f"  capture-diff: when the job is done, preview with "
                  f"`ct apply {job['id']} --stat`")
        else:
            print("warning: hub ignored --capture-diff (upgrade the hub); "
                  "changes made by the job will be lost", file=sys.stderr)
    if job.get("webhooks"):
        print(f"  notify: {len(job['webhooks'])} webhook(s) on job.started/"
              "job.finished (Standard Webhooks signature)")
    if hold_seconds and job.get("hold_seconds"):
        print(f"  hold: ticket is cancelled if no heartbeat arrives for "
              f"{human_duration(job['hold_seconds'])} while queued; "
              f"`ct wait {job['id']}` keeps it alive automatically")
    if not args.wait:
        print(f"  follow: {_cli_prefix(args)} wait {job['id']} "
              "--until done   (or: logs -f)")
        return 0

    return _follow(client, job["id"], timeout=timeout + 120,
                   until="done", chunk=RUN_WAIT_CHUNK, stream_logs=True,
                   job=job)


def _print_sources(args, decl, host, host_source, profile, resolution,
                   explicit, artifact_patterns) -> None:
    """`ct run --dry-run`：每个生效值和它的来源。"""
    sources = getattr(args, "value_sources", {}) or {}
    fallback = repoconf.fallback_source(resolution, profile)
    task = getattr(args, "task", "")
    if artifact_patterns is not None:
        artifacts = ",".join(artifact_patterns) or "-"
        artifacts_source = f"{repoconf.DECLARATION_FILE} artifacts"
    elif profile is not None:
        artifacts = ",".join(profile.artifacts) or "-"
        artifacts_source = f"hub profile {profile.name}"
    else:
        artifacts, artifacts_source = "-", "hub profile (no local copy)"
    rows = [
        ("project", args.project, sources.get("project", "--project")),
        ("host", host, host_source),
        ("command", " ".join(args.command),
         f"task {task!r} in {repoconf.DECLARATION_FILE}" if task
         else "command line"),
        ("slot", resolution.slot, explicit.sources.get("slot", fallback)),
        ("locks", ",".join(resolution.locks) or "-",
         explicit.sources.get("locks", fallback)),
        ("timeout", f"{resolution.timeout}s",
         explicit.sources.get("timeout", fallback)),
        ("artifacts", artifacts, artifacts_source),
    ]
    print(f"  declaration={decl.path if decl is not None else '-'}")
    print("  effective values (value <- source):")
    for name, value, source in rows:
        print(f"    {name:<9} {value}  <- {source}")


def _prepare_run(args, argv: list[str]) -> int | None:
    """读仓库声明 .calltable.json，展开任务名、补上 project。

    返回退出码表示应当就此结束；None 表示继续。没有声明文件时什么都不改。
    """
    args.declaration = None
    args.task = ""
    args.value_sources = {}
    command = list(args.command or [])
    if command[:1] == ["--"]:
        command = command[1:]
    separator = "--" in argv
    try:
        decl = repoconf.load_declaration(args.repo or ".")
    except repoconf.DeclarationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if decl is not None:
        args.declaration = decl
        expanded, task = repoconf.expand_task(decl, command, separator)
        if task:
            args.command = expanded
            args.task = task
        elif decl.tasks and not separator and len(command) == 1:
            print(f"note: {command[0]!r} is not a task in {decl.path} "
                  f"(tasks: {', '.join(sorted(decl.tasks))}); running it as "
                  "a command", file=sys.stderr)
        elif not separator and len(command) > 1 and command[0] in decl.tasks:
            # 任务名后面又跟了词：argparse 已把它们都收进命令。带 - 的词多半是
            # 写错位置的选项（ct run verify --slot heavy），不能悄悄当命令提交。
            if any(word.startswith("-") for word in command[1:]):
                print(f"error: {command[0]!r} is a task in {decl.path}, but "
                      f"options after a task name are not parsed: "
                      f"`{shlex.join(command)}`. Put options before the task "
                      f"name (ct run [options] {command[0]}), or use -- to run "
                      "these words as a literal command", file=sys.stderr)
                return 2
            print(f"note: `{shlex.join(command)}` was not treated as the task "
                  f"{command[0]!r} in {decl.path} (a task name must be the only "
                  "word); running it as a command", file=sys.stderr)
        if not args.project and decl.project:
            args.project = decl.project
            args.value_sources["project"] = (
                f"{repoconf.DECLARATION_FILE} project")
    if not args.project:
        # 与原来 argparse required=True 的报错一致。
        args.run_parser.error("the following arguments are required: --project")
    return None


def _validated_webhooks(urls: list[str]) -> list[str]:
    result: list[str] = []
    for value in urls:
        url = validate_url(value)
        if url not in result:
            result.append(url)
    return result


def _supersede_options(args) -> tuple[str, str]:
    """(key, 模式)；没用这个功能时两个都是空串。"""
    raw = getattr(args, "supersede_key", None)
    key = (raw or "").strip()
    mode = getattr(args, "supersede", None) or ""
    if raw is not None and not key:
        # 多半是脚本里的变量没赋值：悄悄忽略的话旧任务不会被取消。
        raise ValueError("--supersede-key must not be empty")
    if not key:
        if mode:
            raise ValueError("--supersede requires --supersede-key")
        return "", ""
    if not KEY_RE.fullmatch(key):
        raise ValueError(
            "--supersede-key must be 1-200 characters of A-Z a-z 0-9 . _ : -")
    return key, mode or "queued"


def _hold_seconds(args) -> int:
    if not getattr(args, "hold_while_alive", False):
        return 0
    try:
        seconds = parse_duration(getattr(args, "hold_timeout", None), 180)
    except ValueError as exc:
        raise ValueError(f"--hold-timeout: {exc}") from None
    return max(1, int(seconds))


def _warn_old_hub(args, job: dict, hold_seconds: int) -> None:
    """新客户端连旧 hub：功能不可用时明确告警，而不是默默失效。"""
    if (getattr(args, "notify", None) or []) and not job.get("webhooks"):
        print("warning: hub did not accept webhooks (hub older than 0.3); "
              "no notifications will be sent", file=sys.stderr)
    if getattr(args, "idempotency_key", "") and not job.get("idempotency_key"):
        print("warning: hub did not echo idempotency_key (hub older than 0.3); "
              "a retry may take a second ticket", file=sys.stderr)
    if getattr(args, "supersede_key", None) and "supersede_key" not in job:
        print("warning: hub ignored --supersede-key (upgrade the hub); older "
              "jobs with this key were not cancelled", file=sys.stderr)
    if hold_seconds and not job.get("hold_seconds"):
        print("warning: hub ignored --hold-while-alive (hub older than 0.3); "
              "the ticket will not expire while queued", file=sys.stderr)
    if (any(getattr(args, field, "") for field in
            ("issue_url", "pr_url", "description", "note"))
            and "issue_url" not in job):
        print("warning: hub ignored issue/pr/description/note fields "
              "(upgrade the hub)", file=sys.stderr)


def _cli_prefix(args) -> str:
    prefix = "python -m calltable cli"
    config = getattr(args, "config", None)
    if config:
        prefix += f" --config {config}"
    return prefix


def _follow(client: HubClient, job_id: str, timeout: float | None,
            until: str = "done", chunk: float = WAIT_CHUNK,
            stream_logs: bool = True, job: dict | None = None) -> int:
    """用长轮询等到条件满足；旧 hub 忽略 wait 时降级为 2s 轮询。

    hub 的瞬时错误（断连、超时、5xx、重启中）在截止时间内退避重试；每一轮
    （含 503 与重试期间）都按 hold/3 的间隔发排队心跳。截止时 hub 仍在出错
    返回 1，否则按本地超时返回 75；从没联系上 hub 时最多重试
    WAIT_UNREACHED_MAX 秒。``timeout`` 为 None 时按任务自己的 timeout + 5 分钟。
    ``job`` 是调用方已经拿到的任务；没有时先发一次普通查询拿 hold_seconds。
    """
    started = time.time()
    deadline = started + (timeout if timeout is not None
                          else _default_wait_timeout(job))
    offset = 0
    last_progress = None
    # known：至少拿到过一次任务。还不知道 hold_seconds 时不能发整块长轮询：
    # 长轮询块不能长于 hold/3，否则阻塞期间无法心跳，会被 hub 当成弃号取消。
    known = bool(job)
    hold = int((job or {}).get("hold_seconds") or 0)
    status = (job or {}).get("status")
    next_beat = 0.0
    failures = 0
    last_error: HubError | None = None
    while True:
        now_ts = time.time()
        remaining = deadline - now_ts
        if last_error is not None and (
                remaining <= 0
                or (not known and now_ts - started >= WAIT_UNREACHED_MAX)):
            # hub 一直出错到截止时间，或者从来没连上（URL 配错、DNS/TLS 失败）。
            print(f"\n[hub] {last_error}", file=sys.stderr)
            return 1
        if remaining <= 0:
            print("\n[calltable] local wait timed out; job may still be running",
                  file=sys.stderr)
            return EXIT_WAIT_TIMEOUT
        beat_every = max(1.0, hold / 3.0) if hold else 0.0
        if not known:
            step = 0.0  # 先用普通查询拿到 hold_seconds / status
        else:
            step = min(chunk, beat_every) if hold else chunk
        # 下一次轮询结束前心跳就会到期时先发：长轮询按整秒截断，常比到期时刻
        # 早一点结束，只看「已到期」会隔一轮才发，间隔变成 2×hold/3。
        if hold and status in (None, "queued") and now_ts + step >= next_beat:
            next_beat = now_ts + beat_every
            try:
                client.post_json(f"/api/jobs/{job_id}/heartbeat", {})
            except HubError as exc:
                if exc.status is None or exc.status >= 500:
                    # hub 暂时不可达：下一轮（退避之后）接着发，不等满一个心跳
                    # 间隔。hub 一恢复就会巡检 hold，这一下必须赶在它前面。
                    next_beat = 0.0
        try:
            job, headers = _poll_job(client, job_id, until, min(step, remaining))
        except HubError as exc:
            if exc.status is not None and exc.status < 500:
                print(f"\n[hub] {exc}", file=sys.stderr)
                # 404 = 没有这个任务（首次查询赶上 hub 重启时是在这里才发现的）。
                return 2 if exc.status == 404 else 1
            # 断连、超时、5xx、hub 重启中：不退出，截止前退避重试。
            failures += 1
            last_error = exc
            if failures == 1:
                print(f"[hub] {exc}; retrying until the wait deadline",
                      file=sys.stderr, flush=True)
            # 指数先封顶：离线很久时 2 ** (failures - 1) 会在 min() 之前溢出。
            delay = min(WAIT_RETRY_BASE * 2 ** min(failures - 1, 16),
                        WAIT_RETRY_MAX)
            if hold:
                delay = min(delay, beat_every)
            time.sleep(max(0.0, min(delay, deadline - time.time())))
            continue
        failures = 0
        last_error = None
        if job is None:
            print(f"[hub] no such job: {job_id}", file=sys.stderr)
            return 2
        if not known and timeout is None:
            # 首次查询失败时的截止时间是按默认值估的：拿到任务后按它自己的
            # timeout 重算。
            deadline = started + _default_wait_timeout(job)
        probed = not known
        known = True
        status = job.get("status")
        hold = int(job.get("hold_seconds") or 0)
        result = headers.get("X-Calltable-Wait-Result")
        if status == "queued":
            progress = (job.get("ahead"), int(job.get("queued_seconds") or 0) // 60)
            if progress != last_progress:
                last_progress = progress
                print(f"queued {human_duration(job.get('queued_seconds', 0))}, "
                      f"{job.get('ahead', 0)} ahead, "
                      f"est {_estimate_short(job.get('queue'))}", flush=True)
        if stream_logs:
            offset = _fetch_logs(client, job_id, offset)
        if _satisfied(job, until):
            if stream_logs:
                _drain_logs(client, job_id, offset, job)
            _report_wait_result(job, until)
            if until == "started" and job.get("status") not in TERMINAL_STATUSES:
                return 0
            return _exit_code(job)
        if probed:
            continue  # 普通查询只为拿 hold：马上开始长轮询
        if result is None:
            # 0.2 hub 没有 X-Calltable-Wait-Result，说明 wait 被忽略（或旧 hub
            # 名额满回 503 后改发的普通查询）：按文档降级成 2s 轮询，避免空转。
            pause = 2.0
            if hold:  # 停顿也不能长过心跳间隔
                pause = min(pause, max(1.0, hold / 3.0))
            time.sleep(min(pause, max(0.2, remaining)))


def _default_wait_timeout(job: dict | None) -> float:
    """没给 --timeout：等到任务自己的 timeout 再加 5 分钟（未知时按 1 小时）。"""
    return float((job or {}).get("timeout") or 3600) + 300


def _poll_job(client: HubClient, job_id: str, until: str,
              chunk: float) -> tuple[dict | None, dict]:
    """一轮查询。旧 hub 名额满回 503 时，改发一次不带 wait 的查询拿当前状态。"""
    try:
        return _wait_call(client, job_id, until, chunk)
    except HubError as exc:
        if exc.status != 503:
            raise
    return _wait_call(client, job_id, until, 0)


def _wait_call(client: HubClient, job_id: str, until: str,
               chunk: float) -> tuple[dict | None, dict]:
    """一次长轮询；chunk 为 0 时是普通查询（不带 wait/until）。"""
    params: dict | None = None
    socket_timeout = None
    if chunk and chunk > 0:
        params = {"until": until, "wait": max(1, int(chunk))}
        # socket 超时必须比本次长轮询长并留余量：服务端等满 wait 才回包。
        socket_timeout = max(float(getattr(client, "timeout", 0) or 0),
                             params["wait"] + WAIT_SOCKET_MARGIN)
    payload, headers = client.request("GET", f"/api/jobs/{job_id}",
                                      params=params, timeout=socket_timeout)
    return payload, headers


def _fetch_logs(client: HubClient, job_id: str, offset: int) -> int:
    """增量拉日志；hub 暂时不可达时保留 offset，下一轮再补（不影响退出码）。"""
    try:
        payload, headers = client.request(
            "GET", f"/api/jobs/{job_id}/logs", params={"offset": offset},
            raw=True)
    except HubError:
        return offset
    if payload:
        sys.stdout.write(payload.decode("utf-8", "replace"))
        sys.stdout.flush()
        return int(headers.get("X-Calltable-Next", offset + len(payload)))
    return offset


def _drain_logs(client: HubClient, job_id: str, offset: int, job: dict) -> int:
    """任务结束后把剩下的日志取完。

    ``_fetch_logs`` 取不到时只是原样返回 offset；最后这一次没有「下一轮」可以
    补，所以对照任务记录的 ``log_bytes`` 重试几次，仍然不全就在 stderr 说明
    （退出码不变）。日志已随任务清理（``purged``）或 hub 不报 ``log_bytes`` 时
    只取一次。
    """
    total = 0 if job.get("purged") else int(job.get("log_bytes") or 0)
    for attempt in range(LOG_DRAIN_ATTEMPTS):
        offset = _fetch_logs(client, job_id, offset)
        if offset >= total:
            return offset
        if attempt + 1 < LOG_DRAIN_ATTEMPTS:
            time.sleep(min(WAIT_RETRY_BASE * 2 ** attempt, 2.0))
    print(f"\n[hub] log output is incomplete ({offset} of {total} bytes "
          f"received); read the rest with `ct logs {job_id}`", file=sys.stderr)
    return offset


def _satisfied(job: dict, until: str) -> bool:
    if job.get("status") in TERMINAL_STATUSES:
        return True
    if until == "started":
        return job.get("started") is not None
    return False


def _report_wait_result(job: dict, until: str) -> None:
    if until == "started" and job.get("status") not in TERMINAL_STATUSES:
        print(f"[started] {job['id']} host={job.get('host')} "
              f"slot={job.get('slot')}")
        return
    duration = 0
    if job.get("started"):
        duration = (job.get("finished") or time.time()) - job["started"]
    print(f"\n[{job['status']}] exit={job.get('exit_code')} "
          f"duration={human_duration(duration)}")
    if job.get("error"):
        print(f"error: {job['error']}", file=sys.stderr)


def _exit_code(job: dict) -> int:
    if job["status"] == "cancelled":
        return 130
    if job["status"] == "timeout":
        return 124
    code = job.get("exit_code")
    if code is None:
        return 1
    return int(code)


# ------------------------------------------------------------------ 其他命令

def cmd_ls(config: Config, args) -> int:
    client = _client(config, args)
    params = {"limit": args.limit}
    if args.running:
        params["status"] = "running"
    if args.queued:
        params["status"] = "queued"
    jobs = client.get_json("/api/jobs", params=params)["jobs"]
    if args.json:
        print(json.dumps(jobs, ensure_ascii=False, indent=2))
        return 0
    if not jobs:
        print("no jobs")
        return 0
    for job in jobs:
        print(_job_line(job))
    return 0


def cmd_show(config: Config, args) -> int:
    client = _client(config, args)
    job = client.get_json(f"/api/jobs/{args.id}")
    if args.json:
        print(json.dumps(job, ensure_ascii=False, indent=2))
        return 0
    print(f"id        {job['id']}")
    group = job.get("group_name") or "-"
    print(f"project   {job['project']}   host {job['host']}   slot {job['slot']}   "
          f"group {group}")
    print(f"status    {job['status']}" +
          (f" (exit {job['exit_code']})" if job.get("exit_code") is not None else ""))
    print(f"submitter {job['submitter']}")
    print(f"agent     {job.get('agent') or '-'}")
    print(f"issue     {job.get('issue_url') or '-'}")
    print(f"pr        {job.get('pr_url') or '-'}")
    print(f"desc      {job.get('description') or '-'}")
    print(f"note      {job.get('note') or '-'}")
    if job.get("label") and job.get("label") != job.get("note"):
        print(f"label     {job['label']}")
    print(f"sha       {job.get('sha') or '-'}{'  (dirty)' if job.get('dirty') else ''}")
    if job.get("base_ref"):
        print(f"base      {job['base_ref']} = "
              f"{(job.get('base_ref_sha') or '-')[:12]}"
              f"  (snapshot baseline {(job.get('base_sha') or '-')[:12]})")
    print(f"locks     "
          f"{', '.join(job.get('locks_display') or job.get('locks') or []) or '-'}")
    print(f"cmd       {' '.join(job.get('cmd') or [])}")
    print(f"created   {_fmt_time(job['created'])}")
    if job.get("status") == "queued":
        print(f"queued    {human_duration(job.get('queued_seconds', 0))} "
              f"({job.get('ahead', 0)} ahead of it for the same slot/locks)")
        for line in _estimate_lines(job):
            print(line.strip())
    if job.get("supersede_key"):
        print(f"supersede key {job['supersede_key']}")
    if job.get("superseded_by"):
        print(f"superseded by {job['superseded_by']}")
    if job.get("capture_diff"):
        print(f"capture   {job['capture_diff']}")
    if job.get("hold_seconds"):
        print(f"hold      {human_duration(job['hold_seconds'])} without a "
              "queue heartbeat cancels it; `ct wait` heartbeats automatically")
    print(f"started   {_fmt_time(job.get('started'))}")
    print(f"finished  {_fmt_time(job.get('finished'))}")
    if job.get("started"):
        end = job.get("finished") or time.time()
        print(f"duration  {human_duration(end - job['started'])}")
    print(f"peak      cpu={job.get('cpu_total_sec', 0):.3f}s "
          f"({job.get('cpu_peak_cores', 0):.2f} cores) "
          f"mem={_fmt_mem(job.get('mem_peak'))}")
    if job.get("requeue_note"):
        print(f"requeued  {job['requeue_note']}")
    if job.get("error"):
        print(f"error     {job['error']}")
    deliveries = job.get("webhook_deliveries") or []
    if deliveries:
        print("webhooks")
        for entry in deliveries:
            print(f"  {entry['url']}")
            for event in entry.get("events") or []:
                detail = (f"    {event['event']:<13} {event['status']:<10} "
                          f"attempts={event.get('attempts', 0)} "
                          f"last={event.get('last_status') or '-'}")
                if event.get("last_error"):
                    detail += f" error={event['last_error']}"
                print(detail)
    artifacts = job.get("artifacts") or []
    if artifacts:
        print("artifacts")
        for art in artifacts:
            print(f"  {art['name']}  {_fmt_mem(art['size'])}  "
                  f"sha256={art['sha256'][:16]}…")
    return 0


def cmd_apply(config: Config, args) -> int:
    """取回 ``--capture-diff`` 捕获的改动，应用到工作区或一个新分支。"""
    client = _client(config, args)
    job = client.get_json(f"/api/jobs/{args.id}")
    try:
        artifact = _captured_changes(job)
        with tempfile.TemporaryDirectory(prefix="calltable-apply-") as tmp:
            patch = Path(tmp).resolve() / "changes.patch"
            client.download(f"/api/jobs/{job['id']}/artifacts/"
                            f"{changes.ARTIFACT_NAME}", patch)
            with patch.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            if digest != artifact["sha256"]:
                raise changes.ChangesError("the download does not match its "
                                           "sha256; try again")
            header = changes.read_header(patch)
            if header.get("job") != job["id"]:
                raise changes.ChangesError("the captured changes belong to "
                                           "another job")
            if header["base-commit"] != job.get("sha"):
                raise changes.ChangesError("the captured changes belong to "
                                           "another commit")
            return _apply_changes(args, job, patch, header)
    except (changes.ChangesError, gitops.GitError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _captured_changes(job: dict) -> dict:
    """任务的改动产物；没有时说清楚原因。"""
    if job["status"] not in TERMINAL_STATUSES:
        raise changes.ChangesError(f"job {job['id']} is still {job['status']}")
    if not job.get("capture_diff"):
        raise changes.ChangesError(f"job {job['id']} was submitted without "
                                   "--capture-diff")
    for artifact in job.get("artifacts") or []:
        if artifact["name"] == changes.ARTIFACT_NAME:
            return artifact
    why = f"job {job['id']} has no captured changes (status={job['status']}"
    if job.get("error"):
        why += f", error={job['error']}"
    why += ")"
    if (job["status"] != "succeeded"
            and job["capture_diff"] != changes.CAPTURE_ALWAYS):
        why += "; use --capture-diff=always to keep changes of failed jobs"
    elif not job.get("error"):
        why += "; they may have expired, or the executor needs an upgrade"
    raise changes.ChangesError(why)


def _apply_changes(args, job: dict, patch: Path, header: dict) -> int:
    if header["base-tree"] == header["result-tree"]:
        print(f"job {job['id']} changed no files")
        return 0
    print(changes.stat(patch))
    if args.stat:
        return 0
    if job["status"] != "succeeded":
        print(f"warning: job {job['id']} ended as {job['status']}; its changes "
              "may be incomplete", file=sys.stderr)
    repo = gitops.repo_root(args.repo or ".")
    if args.branch:
        message = (f"calltable job {job['id']}\n\n"
                   f"Host: {job['host']}\nCommand: {shlex.join(job['cmd'])}\n")
        sha = changes.apply_to_branch(repo, patch, header, args.branch,
                                      message, dry_run=args.dry_run)
        done = f"created branch {args.branch} at {sha[:12]} (not checked out)"
    else:
        changes.apply_to_worktree(repo, patch, header, dry_run=args.dry_run)
        done = f"applied to {repo} (not staged)"
    print("dry-run: applies cleanly; nothing was changed" if args.dry_run
          else done)
    return 0


def cmd_logs(config: Config, args) -> int:
    client = _client(config, args)
    offset = int(args.offset or 0)
    while True:
        job = client.get_json(f"/api/jobs/{args.id}")
        payload, headers = client.request(
            "GET", f"/api/jobs/{args.id}/logs", params={"offset": offset}, raw=True)
        if payload:
            sys.stdout.write(payload.decode("utf-8", "replace"))
            sys.stdout.flush()
            offset = int(headers.get("X-Calltable-Next", offset + len(payload)))
        terminal = job["status"] in ("succeeded", "failed", "cancelled",
                                     "timeout", "error")
        if not args.follow:
            return 0
        if terminal and not payload:
            return 0
        time.sleep(0.7)


def cmd_seed(config: Config, args) -> int:
    root = mirror_root_for(config, args.mirror_root)
    try:
        result = seed_mirror(args.project, args.source, root)
    except SeedError as exc:
        print(f"seed failed: {exc}", file=sys.stderr)
        return 2
    print(f"seeded {result['project']} into {result['mirror']}")
    print(f"  source {result['source']}")
    print(f"  refs {len(result['refs'])} under refs/calltable/seed")
    print(f"  commits {result['objects_before']} -> {result['objects_after']}")
    return 0


def cmd_wait(config: Config, args) -> int:
    """等一个任务：长轮询到 started/done，并以任务的退出码退出。"""
    client = _client(config, args)
    job = None
    try:
        job = client.get_json(f"/api/jobs/{args.id}")
    except HubError as exc:
        if exc.status is not None and exc.status < 500:
            print(f"[hub] {exc}", file=sys.stderr)
            return 2 if exc.status == 404 else 1
        # hub 重启中 / 断连：不急着退出，交给 _follow 在截止前重试。
    until = getattr(args, "until", "done") or "done"
    timeout = None  # 没给 --timeout：_follow 按任务自己的 timeout + 5 分钟
    if getattr(args, "timeout", None):
        try:
            timeout = float(parse_duration(args.timeout))
        except ValueError as exc:
            print(f"error: --timeout: {exc}", file=sys.stderr)
            return 2
    return _follow(client, args.id, timeout=timeout, until=until,
                   chunk=WAIT_CHUNK, stream_logs=(until == "done"), job=job)


def cmd_doctor(config: Config | None, args) -> int:
    from . import doctor

    hub = args.hub or (config.hub_url if config else DEFAULT_HUB_URL)
    token = args.token or (config.token_value if config else
                           os.environ.get("CALLTABLE_TOKEN", ""))
    owner = getattr(args, "tailnet", None) or (
        config.owner_tailnet if config else DEFAULT_OWNER_TAILNET)
    if getattr(args, "json", False):
        from .client_view import doctor_payload
        result = doctor.report(hub_url=hub, token=token, owner_tailnet=owner)
        print(json.dumps(doctor_payload(
            result, config=config, explicit=getattr(args, "config", None),
            config_error=getattr(args, "config_error", None), token=token,
            token_override=args.token), ensure_ascii=False, indent=2))
        return result["code"]
    code, line, details = doctor.run(hub_url=hub, token=token,
                                     owner_tailnet=owner)
    if config is not None:
        details.insert(0, f"config: {config.path} (source={config.source or '?'})")
        for path in config.shadowed:
            details.insert(1, f"config: ignoring {path} (lower priority)")
    for detail in details:
        print(detail, file=sys.stderr)
    print(line)
    return code


def cmd_config(config: Config | None, args) -> int:
    from .client_view import config_show, format_config_text

    code, payload = config_show(getattr(args, "config", None))
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for line in format_config_text(payload):
            print(line)
    return code


def cmd_setup(config: Config | None, args) -> int:
    from . import setup as setup_module

    try:
        path, data = setup_module.setup(
            hub=args.hub, token=args.token, owner_tailnet=args.tailnet,
            path=args.config, token_file=args.token_file)
    except setup_module.SetupError as exc:
        print(f"setup failed: {exc}", file=sys.stderr)
        return 2
    print(f"wrote {path}")
    print(f"hub   {data['hub_url']}")
    print("next: ct doctor")
    return 0


def cmd_self_update(config: Config | None, args) -> int:
    from . import setup as setup_module

    try:
        code, output = setup_module.self_update()
    except setup_module.SetupError as exc:
        print(f"self-update failed: {exc}", file=sys.stderr)
        return 2
    if output:
        print(output)
    return code


def cmd_cancel(config: Config, args) -> int:
    client = _client(config, args)
    job = client.post_json(f"/api/jobs/{args.id}/cancel", {})
    print(f"{job['id']} {job['status']}"
          + (" (cancel requested)" if job.get("cancel_requested") else ""))
    return 0


def cmd_hosts(config: Config, args) -> int:
    client = _client(config, args)
    state = client.get_json("/api/state")
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    groups = state.get("groups") or {}
    group_queue = state.get("group_queue") or {}
    for name, members in groups.items():
        queued = group_queue.get(name, 0)
        print(f"group {name:<10} -> {', '.join(members)}"
              + (f"   queued={queued}" if queued else ""))
    membership = {member: name for name, members in groups.items()
                  for member in members}
    for host in sorted(state["hosts"], key=lambda h: (not h["online"], h["name"])):
        alive = host_status_label(host)
        slot_text = " ".join(
            f"{name}:{host['used'].get(name, 0)}/{limit}"
            for name, limit in (host["slots"] or {}).items()) or "no-slots"
        locks = ",".join(host["locks"]) or "-"
        group = membership.get(host["name"], "-")
        flags = ""
        if host.get("draining"):
            flags += " DRAINING"
        if host.get("disk_low"):
            flags += " DISK_LOW"
        print(f"{host['name']:<10} {alive:<12} group={group:<8} "
              f"{slot_text:<28} locks={locks} "
              f"queue={host.get('queue', 0)}{flags}")
        system = host.get("system") or {}
        detail = []
        cloudrun = host.get("cloudrun") or {}
        if cloudrun and cloudrun.get("monthly_budget_usd") is not None:
            detail.append(
                f"spend=${float(cloudrun.get('month_spend_usd') or 0):.2f}/"
                f"${float(cloudrun['monthly_budget_usd']):.2f}"
            )
            if host.get("status") == "over_budget" and cloudrun.get("on_budget_exceeded"):
                detail.append(f"on_budget_exceeded={cloudrun['on_budget_exceeded']}")
            if host.get("status") == "cooling_down" and cloudrun.get("cooldown_reason"):
                detail.append(f"cooldown_reason={cloudrun['cooldown_reason']}")
        if system and (not host.get("on_demand") or host.get("running")):
            if system.get("disk_free_gb") is not None:
                detail.append(f"disk_free={system['disk_free_gb']}G")
            if system.get("disk_runs_gb") is not None:
                prefix = "≥" if system.get("disk_runs_partial") else ""
                detail.append(f"runs={prefix}{system['disk_runs_gb']}G")
            if system.get("mem_free_gb"):
                detail.append(f"mem={system['mem_free_gb']}G/"
                              f"{system.get('mem_total_gb', 0)}G")
            if system.get("load1"):
                detail.append(f"load={system['load1']}")
            if system.get("max_jobs"):
                detail.append(f"max_jobs={system['max_jobs']}")
            if system.get("disk_reason"):
                detail.append(f"disk_low_reason={system['disk_reason']}")
        if detail:
            print(f"    {' '.join(detail)}")
        for job in host["running"]:
            print(f"    > {job['id']} {job['project']} {format_job_context(job)}")
    if state["queued"]:
        print("\nqueued:")
        for job in state["queued"]:
            print(f"    {job['id']} {job['project']}@{job['host']} "
                  f"slot={job['slot']} "
                  f"locks={','.join(job.get('locks_display') or job['locks']) or '-'} "
                  f"waited={human_duration(job.get('queued_seconds', 0))} "
                  f"ahead={job.get('ahead', 0)} "
                  f"{format_job_context(job)}")
    return 0


def _set_drain(config: Config, args, drain: bool) -> int:
    client = _client(config, args)
    host = client.post_json(f"/api/hosts/{args.host}/drain", {"drain": drain})
    state = "drained" if host.get("draining") else "active"
    running = len(host.get("running") or [])
    print(f"{host['name']} {state}"
          + (f" (still running: {running})" if drain and running else ""))
    if drain and running:
        print("  wait for the running jobs to finish before restarting the "
              "executor")
    return 0


def cmd_drain(config: Config, args) -> int:
    return _set_drain(config, args, True)


def cmd_undrain(config: Config, args) -> int:
    return _set_drain(config, args, False)


def cmd_dashboard(config: Config, args) -> int:
    url = (args.hub or config.hub_url).rstrip("/")
    print(f"{url}/?token={args.token or config.token_value}")
    return 0


def _client(config: Config, args) -> HubClient:
    return HubClient(args.hub or config.hub_url, args.token or config.token_value)


# ------------------------------------------------------------------ 入口

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="calltable",
                                     description="calltable CLI / hub / executor")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="mode", required=True)

    hub = sub.add_parser("hub", help="run the hub")
    hub.add_argument("--config")
    hub.add_argument("--bind")
    hub.add_argument("--port", type=int)

    ex = sub.add_parser("exec", help="run an executor on this host")
    ex.add_argument("--config")
    ex.add_argument("--host")
    ex.add_argument("--once", action="store_true", help="claim at most one job then exit")
    ex.add_argument("--job-id", dest="job_id",
                    help="attach to this job reserved by a provider host "
                         "(Cloud Run), run it, then exit; implies --once")

    cli = sub.add_parser("cli", help="client commands (ct ...)")
    cli.add_argument("--version", action="version", version=__version__)
    csub = cli.add_subparsers(dest="command_name", required=True)

    run = csub.add_parser("run", help="snapshot the worktree and submit a job")
    _add_cli_options(run)
    run.add_argument("--host",
                     help="target host; omitted => inferred from project/platform")
    run.add_argument("--platform", choices=["linux", "windows", "macos"],
                     help="platform hint used to pick a host from the profiles")
    run.add_argument("--project",
                     help="calltable project; omitted => \"project\" from "
                          ".calltable.json at the repository root")
    run.add_argument("--slot")
    run.add_argument("--lock", action="append", default=[],
                     help="named lock (repeatable); profile/rule locks are added")
    run.add_argument("--no-lock", action="store_true",
                     help="drop the locks that the profile/rules add")
    run.add_argument("--dry-run", action="store_true",
                     help="print the effective slot/locks/timeout and exit")
    run.add_argument("--timeout", help="e.g. 3h, 90m, 3600")
    run.add_argument("--base-ref", default="origin/main",
                     help="baseline ref shipped into the checkout (default "
                          "origin/main); the submitted commit must already "
                          "contain it, otherwise the job is rejected")
    run.add_argument("--no-base-ref", action="store_true",
                     help="do not ship any baseline ref (also skips the "
                          "contains-baseline check)")
    run.add_argument("--yes", action="store_true",
                     help="upload even when the bundle is larger than 20MB")
    run.add_argument("--wait", action="store_true", help="stream logs and exit with job code")
    run.add_argument("--detach", action="store_true", help="return immediately (default)")
    run.add_argument("--notify", action="append", default=[], metavar="URL",
                     help="webhook URL for job.started/job.finished (repeatable; "
                          "http/https only, Standard Webhooks signature)")
    run.add_argument("--idempotency-key", metavar="KEY",
                     help="reuse one job for repeated submissions within the hub "
                          "window instead of taking a new ticket")
    run.add_argument("--supersede-key", metavar="KEY",
                     help="cancel older unfinished jobs submitted with the same "
                          "key, project and --host in favour of this one")
    run.add_argument("--supersede", choices=["queued", "all"],
                     help="which older jobs --supersede-key cancels: only "
                          "queued ones (default), or running ones as well")
    run.add_argument("--capture-diff", nargs="?", choices=changes.CAPTURE_MODES,
                     const=changes.CAPTURE_SUCCESS, default="",
                     help="send the files the command changed back to the hub "
                          "for `ct apply`; =always also when it fails, times "
                          "out or is cancelled")
    run.add_argument("--hold-while-alive", action="store_true",
                     help="cancel the ticket if the client stops heartbeating "
                          "while the job is queued (ct wait heartbeats for you)")
    run.add_argument("--hold-timeout", default="180", metavar="DURATION",
                     help="silence before a --hold-while-alive ticket expires "
                          "(default 180s; e.g. 90s, 5m)")
    run.add_argument("--issue", "--issue-url", dest="issue_url", default="",
                     metavar="URL",
                     help="issue URL this job works on (provide --issue and/or "
                          "--pr, or --description when neither applies)")
    run.add_argument("--pr", "--pr-url", dest="pr_url", default="",
                     metavar="URL",
                     help="pull request URL this job verifies (provide --issue "
                          "and/or --pr, or --description when neither applies)")
    run.add_argument("--description", "--desc", dest="description", default="",
                     metavar="TEXT",
                     help="natural-language description of what this job is "
                          "for (required when neither --issue nor --pr is "
                          "provided; replaces --label)")
    run.add_argument("--note", default="", metavar="TEXT",
                     help="optional note for this job")
    run.add_argument("--label", default="", help=argparse.SUPPRESS)
    run.add_argument("--submitter", default="")
    run.add_argument("--agent", default="",
                     help="agent/session name (or CALLTABLE_AGENT); shown on the board")
    run.add_argument("--repo", help="git repository (default: cwd)")
    run.add_argument("command", nargs=argparse.REMAINDER,
                     help="-- <command...>, or a task name from .calltable.json")
    run.set_defaults(func=cmd_run, run_parser=run)

    ls = csub.add_parser("ls", help="list jobs")
    _add_cli_options(ls)
    ls.add_argument("--running", action="store_true")
    ls.add_argument("--queued", action="store_true")
    ls.add_argument("--limit", type=int, default=30)
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=cmd_ls)

    show = csub.add_parser("show", help="show one job")
    _add_cli_options(show)
    show.add_argument("id")
    show.add_argument("--json", action="store_true")
    show.set_defaults(func=cmd_show)

    apply = csub.add_parser(
        "apply", help="apply the changes captured by ct run --capture-diff")
    _add_cli_options(apply)
    apply.add_argument("id")
    apply.add_argument("--stat", action="store_true",
                       help="only list what the job changed")
    apply.add_argument("--dry-run", action="store_true",
                       help="run every check but change nothing")
    apply.add_argument("--branch", metavar="NAME",
                       help="commit the result to this new branch instead of "
                            "touching the working tree")
    apply.add_argument("--repo", help="git repository (default: cwd)")
    apply.set_defaults(func=cmd_apply)

    logs = csub.add_parser("logs", help="print logs")
    _add_cli_options(logs)
    logs.add_argument("id")
    logs.add_argument("-f", "--follow", action="store_true")
    logs.add_argument("--offset", type=int, default=0)
    logs.set_defaults(func=cmd_logs)

    seed = csub.add_parser("seed", help="pre-fill a local mirror from a checkout")
    _add_cli_options(seed)
    seed.add_argument("--project", required=True)
    seed.add_argument("--from", dest="source", required=True,
                      help="path to a git checkout to fetch from")
    seed.add_argument("--mirror-root",
                      help="override the mirror directory (hub: data/mirrors, "
                           "executor: mirror_root)")
    seed.set_defaults(func=cmd_seed)

    wait = csub.add_parser(
        "wait", help="block until a job starts/finishes and exit with its code",
        epilog=("exit codes: the job's own code when done (0 = success), 0 for "
                "--until started, 130 = cancelled, 124 = job timeout, "
                "75 = local --timeout expired while the job may still run, "
                "1 = hub/API error (transient errors such as a hub restart are "
                "retried until --timeout; a hub that never answers gives up "
                "after 5 minutes), 2 = unknown job or bad usage. "
                "Uses the hub's long poll (no sleep loop); against a 0.2 hub it "
                "falls back to a 2s poll."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    _add_cli_options(wait)
    wait.add_argument("id")
    wait.add_argument("--until", choices=["started", "done"], default="done",
                      help="return as soon as the job starts, or wait for the "
                           "terminal state (default: done)")
    wait.add_argument("--timeout", metavar="DURATION",
                      help="give up after this long (e.g. 30m); exits 75 "
                           "while the job may still be running (default: the "
                           "job's timeout + 5m)")
    wait.set_defaults(func=cmd_wait)

    doctor = csub.add_parser("doctor", help="check this machine can use calltable")
    _add_cli_options(doctor)
    doctor.add_argument("--tailnet", help="owner tailnet name")
    doctor.add_argument("--json", action="store_true",
                        help="print one JSON object (spec/client-config.md); "
                             "same exit codes")
    doctor.set_defaults(func=cmd_doctor)

    config_cmd = csub.add_parser("config", help="inspect the client config")
    config_sub = config_cmd.add_subparsers(dest="config_command", required=True)
    config_show = config_sub.add_parser(
        "show", help="which config file is in use, hub, token presence, machines "
                     "(never prints the token)")
    config_show.add_argument("--config")
    config_show.add_argument("--json", action="store_true",
                             help="print one JSON object (spec/client-config.md)")
    config_show.set_defaults(func=cmd_config)

    setup = csub.add_parser("setup", help="write the client config")
    _add_cli_options(setup)
    setup.add_argument("--tailnet", help="owner tailnet name")
    setup.add_argument("--token-file",
                       help="read the token from a local file (no ssh needed)")
    setup.set_defaults(func=cmd_setup)

    update = csub.add_parser("self-update", help="git pull the installed checkout")
    _add_cli_options(update)
    update.set_defaults(func=cmd_self_update)

    cancel = csub.add_parser("cancel", help="cancel a job")
    _add_cli_options(cancel)
    cancel.add_argument("id")
    cancel.set_defaults(func=cmd_cancel)

    drain = csub.add_parser("drain", help="stop dispatching new jobs to a host")
    _add_cli_options(drain)
    drain.add_argument("host")
    drain.set_defaults(func=cmd_drain)

    undrain = csub.add_parser("undrain", help="resume dispatching to a host")
    _add_cli_options(undrain)
    undrain.add_argument("host")
    undrain.set_defaults(func=cmd_undrain)

    hosts = csub.add_parser("hosts", help="hosts, slots and locks")
    _add_cli_options(hosts)
    hosts.add_argument("--json", action="store_true")
    hosts.set_defaults(func=cmd_hosts)

    from .cloudrun_cli import add_parser as add_cloudrun_parser
    add_cloudrun_parser(csub, _add_cli_options)

    dash = csub.add_parser("dashboard", help="print the dashboard URL with token")
    _add_cli_options(dash)
    dash.set_defaults(func=cmd_dashboard)
    return parser


def _add_cli_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config")
    parser.add_argument("--hub", help="override hub URL")
    parser.add_argument("--token", help="override token")


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    # 管理命令也支持 `calltable seed ...`（等价于 `calltable cli seed ...`）。
    if argv and argv[0] == "seed":
        argv = ["cli", *argv]
    # Windows 控制台常见 GBK 代码页；日志与表格里可能有非 GBK 字符，宁可替换也不要崩。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    name = getattr(args, "command_name", None)
    if getattr(args, "mode", None) == "cli" and name == "run":
        code = _prepare_run(args, argv)
        if code is not None:
            return code

    # setup 不需要已有配置；doctor/self-update 允许没有配置也能跑。
    if name == "setup":
        return int(cmd_setup(None, args) or 0)
    if name == "self-update":
        return int(cmd_self_update(None, args) or 0)
    if name == "config":
        return int(cmd_config(None, args) or 0)
    try:
        config = load_config(getattr(args, "config", None),
                             require_token=(name not in ("doctor", "seed")))
    except ConfigError as exc:
        if name == "doctor":
            if not getattr(args, "json", False):
                print(f"config: {exc}", file=sys.stderr)
            args.config_error = str(exc)
            config = None
        else:
            print(f"config error: {exc}", file=sys.stderr)
            return 2
    if args.mode == "hub":
        from . import hub as hub_module
        if getattr(args, "bind", None):
            config.raw["hub_bind"] = args.bind
        if getattr(args, "port", None):
            config.raw["hub_port"] = args.port
        hub_module.serve(config)
        return 0
    if args.mode == "exec":
        from . import executor as exec_module
        if getattr(args, "host", None):
            config.raw["exec_host"] = args.host
        job_id = getattr(args, "job_id", None) or None
        return int(exec_module.serve(config, once=bool(getattr(args, "once", False)),
                                     job_id=job_id) or 0)
    # cli
    if getattr(args, "command", None) and args.command[:1] == ["--"]:
        args.command = args.command[1:]
    if args.command_name == "run" and not args.command:
        print("missing command; usage: ct run ... -- <command...>", file=sys.stderr)
        return 2
    try:
        return int(args.func(config, args) or 0)
    except HubError as exc:
        # 兜底：命令里没单独处理的 hub 错误（含断连、超时）给一行说明并以 1
        # 退出，不打 traceback。
        print(f"[hub] {exc}", file=sys.stderr)
        return 1
