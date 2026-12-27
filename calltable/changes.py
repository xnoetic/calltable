"""任务改动的捕获（执行器）与应用（``ct apply``）。

改动作为一个普通产物 :data:`ARTIFACT_NAME` 回传。它是一份 git 补丁，前面多了
几行说明，``git apply`` 会跳过它们::

    calltable-diff: 1
    job: <任务 id>
    base-commit: <任务检出的提交>
    base-tree: <该提交的 tree>
    result-tree: <命令跑完后工作区的 tree>

选补丁而不是 bundle：下载下来就能读、能审。``--binary --full-index`` 已经覆盖
二进制文件、权限位和符号链接；应用前还会在临时 index 里重放一遍，得到的 tree
必须等于 ``result-tree``，所以不会悄悄丢掉什么。
"""

from __future__ import annotations

import os
import re
import shutil
import stat as stat_mod
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import gitops

ARTIFACT_NAME = ".calltable/changes.patch"
#: 什么时候捕获：只在命令成功时 / 只要命令启动过（失败、超时、取消也算）。
CAPTURE_SUCCESS = "success"
CAPTURE_ALWAYS = "always"
CAPTURE_MODES = (CAPTURE_SUCCESS, CAPTURE_ALWAYS)
#: 补丁大小上限。源码改动远小于它；超过多半是没被忽略的构建输出。
MAX_PATCH_BYTES = 64 * 1024 * 1024
#: 整个捕获过程最多占用槽位多久（秒）。
CAPTURE_SECONDS = 120.0
#: 应用到干净工作区时保留的 git 配置：不覆盖仓库自己的 core.autocrlf，但仍保留
#: Windows 长路径与非 ASCII 路径显示。
_CLEAN_APPLY_OPTS = ["-c", "core.longpaths=true", "-c", "core.quotepath=false"]

_FORMAT = "1"
_OID = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_HEADER_SPLIT = re.compile(rb"\r?\n\r?\n", re.MULTILINE)


class ChangesError(Exception):
    """改动没法捕获或没法应用；消息直接给人看。"""


# ---------------------------------------------------------------- 执行器：捕获

def capture(mirror: Path, work: Path, sha: str, job_id: str, scratch: Path,
            out: Path, drop_env: tuple[str, ...] = ()) -> int:
    """把 ``work`` 相对 ``sha`` 的改动写成补丁 ``out``，返回改动的文件数。

    ``work/.git`` 是任务命令能改的，里面的配置（``core.fsmonitor``、filter）会
    让 git 执行任意程序，所以这里不用它：在 ``scratch`` 下另建一个空仓库，对象
    从镜像借，用户级和系统级 git 配置也不读。``drop_env`` 里的变量不传给 git。
    """
    mirror = Path(mirror).resolve()
    work = Path(work).resolve()
    scratch = Path(scratch).resolve()
    out = Path(out).resolve()
    deadline = time.monotonic() + CAPTURE_SECONDS
    scratch.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="capture-", dir=scratch))
    try:
        empty = tmp / "gitconfig"
        empty.write_bytes(b"")
        env = {key: value for key, value in os.environ.items()
               if key not in drop_env and not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(empty),
                   GIT_TERMINAL_PROMPT="0", LC_ALL="C")

        def run(*args: str, stdout=subprocess.PIPE) -> bytes:
            left = deadline - time.monotonic()
            try:
                if left <= 0:
                    raise subprocess.TimeoutExpired("git", CAPTURE_SECONDS)
                proc = subprocess.run(
                    ["git", *gitops.GIT_CONFIG_OPTS, *args], cwd=str(work),
                    env=env, stdin=subprocess.DEVNULL, stdout=stdout,
                    stderr=subprocess.PIPE, timeout=left)
            except subprocess.TimeoutExpired:
                raise ChangesError(
                    f"gave up after {CAPTURE_SECONDS:.0f}s") from None
            if proc.returncode != 0:
                detail = proc.stderr.decode("utf-8", "replace").strip()[-500:]
                raise ChangesError(f"git {args[0]} failed: {detail}")
            return proc.stdout or b""

        repo = tmp / "repo.git"
        run("init", "-q", "--bare", "--template=", str(repo))
        # core.bare 必须关掉，否则 git 不认 GIT_WORK_TREE。
        run("--git-dir", str(repo), "config", "core.bare", "false")
        if os.name == "nt":
            # Windows 不支持 POSIX 可执行位；明确关闭 filemode，避免未动的
            # 100755 文件在 git add -A 时被误判为权限变更。
            run("--git-dir", str(repo), "config", "core.filemode", "false")
        alternates = repo / "objects" / "info" / "alternates"
        alternates.parent.mkdir(parents=True, exist_ok=True)
        # 必须写 LF：Windows 上 write_text 会写成 CRLF，git 把 \r 当成路径末尾。
        alternates.write_bytes(((mirror / "objects").as_posix() + "\n").encode("utf-8"))
        env.update(GIT_DIR=str(repo), GIT_WORK_TREE=str(work))
        base = run("rev-parse", "--verify", f"{sha}^{{tree}}").decode().strip()
        run("read-tree", base)
        run("add", "-A", "--", ".")
        result = run("write-tree").decode().strip()
        names = run("diff-tree", "-r", "-z", "--name-only", "--no-renames",
                    base, result)
        header = (f"calltable-diff: {_FORMAT}\njob: {job_id}\n"
                  f"base-commit: {sha}\nbase-tree: {base}\n"
                  f"result-tree: {result}\n\n").encode("utf-8")
        _write_patch_bounded(
            ["git", *gitops.GIT_CONFIG_OPTS, "diff-tree", "-r", "-p",
             "--binary", "--full-index", "--no-renames", "--no-color",
             "--no-ext-diff", "--no-textconv", "--src-prefix=a/",
             "--dst-prefix=b/", base, result],
            cwd=work, env=env, header=header, out=out,
            err_path=tmp / "diff.err", deadline=deadline)
        return names.count(b"\0")
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    finally:
        _rmtree(tmp)


def _rmtree(path: Path) -> None:
    """删除临时仓库：git 对象在 Windows 上带只读属性，先去掉只读位再删。"""
    def _force(func, target, exc) -> None:
        if isinstance(exc, PermissionError):
            try:
                os.chmod(target, stat_mod.S_IWRITE | stat_mod.S_IREAD)
                func(target)
            except OSError:
                pass

    try:
        shutil.rmtree(path, onexc=_force)
    except OSError:
        pass


def _write_patch_bounded(argv: list[str], *, cwd: Path, env: dict[str, str],
                         header: bytes, out: Path, err_path: Path,
                         deadline: float) -> None:
    """流式写出补丁：超过 :data:`MAX_PATCH_BYTES` 或超时立即杀掉 git，不把磁盘写爆。"""
    left = deadline - time.monotonic()
    if left <= 0:
        raise ChangesError(f"gave up after {CAPTURE_SECONDS:.0f}s")
    if len(header) > MAX_PATCH_BYTES:
        raise ChangesError(
            f"the patch exceeds the {MAX_PATCH_BYTES} byte limit; add "
            "build output to .gitignore")
    timed_out = threading.Event()
    oversized = False
    with out.open("wb") as handle, err_path.open("wb") as err_file:
        handle.write(header)
        written = len(header)
        proc = subprocess.Popen(
            argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=err_file)

        def on_timeout() -> None:
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(left, on_timeout)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_PATCH_BYTES:
                    oversized = True
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    break
                handle.write(chunk)
        finally:
            timer.cancel()
            if proc.stdout is not None:
                proc.stdout.close()
            proc.wait()
    if oversized:
        raise ChangesError(
            f"the patch exceeds the {MAX_PATCH_BYTES} byte limit; add "
            "build output to .gitignore")
    if timed_out.is_set():
        raise ChangesError(f"gave up after {CAPTURE_SECONDS:.0f}s")
    if proc.returncode != 0:
        detail = err_path.read_bytes().decode("utf-8", "replace").strip()[-500:]
        raise ChangesError(f"git diff-tree failed: {detail}")


# ---------------------------------------------------------------- 客户端：应用

def read_header(patch: Path) -> dict[str, str]:
    """读补丁开头的说明；格式不对抛 :class:`ChangesError`。"""
    with patch.open("rb") as handle:
        head = _HEADER_SPLIT.split(handle.read(2048), maxsplit=1)[0].decode(
            "utf-8", "replace")
    fields = dict(line.split(": ", 1) for line in head.splitlines()
                  if ": " in line)
    if fields.get("calltable-diff") != _FORMAT:
        raise ChangesError("the captured changes are in a format this client "
                           "does not know; upgrade calltable")
    for name in ("base-commit", "base-tree", "result-tree"):
        if not _OID.fullmatch(fields.get(name, "")):
            raise ChangesError(f"the captured changes have no valid {name}")
    return fields


def stat(patch: Path) -> str:
    """改动摘要。在仓库外面跑：在仓库子目录里 git apply 只看该目录下的文件。"""
    patch = Path(patch).resolve()
    return gitops.git(
        ["apply", "--stat", "--summary", str(patch)], cwd=patch.parent,
        env={"GIT_CEILING_DIRECTORIES": str(patch.parent.parent)}
    ).stdout.rstrip()


def _replay(repo: Path, patch: Path, header: dict[str, str]) -> None:
    """在临时 index 里把补丁打到 ``base-tree`` 上，核对得到的 tree。

    ``result-tree`` 的对象会留在仓库里，建分支时直接用。
    """
    if header["base-tree"] == header["result-tree"]:
        return  # 没有改动；空补丁 git apply 不收
    with tempfile.TemporaryDirectory(prefix="calltable-apply-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        gitops.git(["read-tree", header["base-tree"]], cwd=repo, env=env)
        gitops.git(["apply", "--cached", "--whitespace=nowarn",
                    "--no-ignore-whitespace", str(patch)], cwd=repo, env=env)
        tree = gitops.git(["write-tree"], cwd=repo, env=env).stdout.strip()
    if tree != header["result-tree"]:
        raise ChangesError("the patch does not reproduce the tree the job "
                           "produced; nothing was changed")


def _diverged(repo: Path, base_tree: str, current: str) -> str:
    listing = gitops.git(["diff-tree", "-r", "--name-only", "--no-renames",
                          base_tree, current], cwd=repo, check=False)
    names = listing.stdout.splitlines() if listing.returncode == 0 else []
    text = "this working tree is not what the job ran on"
    if names:
        text += (f" ({len(names)} file(s) differ: {', '.join(names[:5])}"
                 + (", ..." if len(names) > 5 else "") + ")")
    return (text + ". Nothing was changed. Use --branch <name> to put the "
            "result on a new branch and merge it from there")


def apply_to_worktree(repo: Path, patch: Path, header: dict[str, str],
                      dry_run: bool = False) -> None:
    """把补丁应用到工作区（不动 index）。

    只有工作区内容和任务跑的那份完全一致时才应用；判断方式和 ``ct run`` 打快照
    时相同（干净树看 HEAD，有改动看快照的 tree）。
    """
    repo = gitops.repo_root(repo)
    patch = Path(patch).resolve()
    dirty = gitops.is_dirty(repo)
    current = gitops.tree_sha(
        repo, gitops.snapshot_commit(repo)[0] if dirty else "HEAD")
    if current != header["base-tree"]:
        raise ChangesError(_diverged(repo, header["base-tree"], current))
    _replay(repo, patch, header)
    if header["base-tree"] == header["result-tree"]:
        return
    # 干净树按仓库自己的换行规则写（autocrlf 检出的是 CRLF），仍保留长路径和
    # 非 ASCII 路径支持；有改动的快照是按原始字节打的，也按原始字节写回去。
    # git apply 先检查全部文件再写：会盖掉已有文件（比如被忽略的）时整体拒绝。
    config_opts = None if dirty else _CLEAN_APPLY_OPTS
    base = ["apply", "--whitespace=nowarn", "--no-ignore-whitespace"]
    gitops.git([*base, "--check", str(patch)], cwd=repo, config_opts=config_opts)
    if not dry_run:
        gitops.git([*base, str(patch)], cwd=repo, config_opts=config_opts)


def apply_to_branch(repo: Path, patch: Path, header: dict[str, str],
                    branch: str, message: str, dry_run: bool = False) -> str:
    """在任务跑的那个提交上建一个提交和新分支；不切换分支，不碰工作区。"""
    repo = gitops.repo_root(repo)
    patch = Path(patch).resolve()
    ref = f"refs/heads/{branch}"
    if gitops.git(["check-ref-format", "--branch", branch], cwd=repo,
                  check=False).returncode != 0:
        raise ChangesError(f"invalid branch name: {branch!r}")
    if gitops.rev_parse(repo, ref):
        raise ChangesError(f"branch {branch!r} already exists")
    commit = header["base-commit"]
    if gitops.tree_sha(repo, commit) != header["base-tree"]:
        raise ChangesError(
            f"commit {commit[:12]} that the job ran on is not in this "
            "repository; run ct apply in the checkout that submitted the job")
    _replay(repo, patch, header)
    if dry_run:
        return ""
    sha = gitops.commit_tree(repo, header["result-tree"], commit, message)
    # 旧值给全 0：分支在这期间被别人建了就失败，不覆盖。
    gitops.git(["update-ref", ref, sha, "0" * len(sha)], cwd=repo)
    return sha
