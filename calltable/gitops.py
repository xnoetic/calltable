"""Git 相关操作：快照提交、增量 bundle、镜像与 worktree。

只依赖 git 命令行，不引入任何库。

设计要点
--------
* ``snapshot_commit`` 用临时 ``GIT_INDEX_FILE``（外加 ``git write-tree`` /
  ``commit-tree``）把工作区里**未提交、未跟踪且未被忽略**的改动做成一个
  独立提交；用户的 ``.git/index`` 与工作区文件都不被触碰。
* bundle 用一次性 ref ``refs/calltable/snapshots/<random>`` 打包，打完立刻删除，
  所以也不会在仓库里留下长期引用。
* 增量 bundle 用 ``<ref> --not <base>``，前提是 hub 镜像已有 ``base``；
  hub 侧 ``ingest_bundle`` 会把快照 ref 归并成 ``refs/calltable/keep/<sha>``，
  避免对象因为快照 ref 被删而变成不可达。
* 同一个镜像的写操作（``git init``、往里 fetch、改写 keep ref）按镜像路径
  串行：线程之间靠进程内的锁，进程之间靠镜像旁边的锁文件，见
  ``mirror_lock``；``has_commit`` / ``clone_shared`` / 打 bundle 这类只读
  操作不进锁。
"""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class GitError(RuntimeError):
    def __init__(self, message: str, stdout: str = "", stderr: str = ""):
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


class BundleError(GitError):
    """上传的 bundle 本身不合格（不是 bundle、缺前置提交、内容损坏）。"""


#: git 报错里说明「问题在本机」的字样：磁盘、权限、资源、镜像仓库本身。
_LOCAL_GIT_TROUBLE = (
    "no space left", "quota exceeded", "permission denied",
    "insufficient permission", "operation not permitted",
    "read-only file system", "input/output error", "too many open files",
    "cannot allocate memory", "out of memory", "unable to create",
    "cannot lock ref", "not a git repository", "cannot fork",
    "resource temporarily unavailable",
)
#: 包数据解不开时 git 的字样（``bundle verify`` 只看头部和前置提交，查不出来）。
_BAD_PACK = ("index-pack", "pack signature", "inflate", "early eof",
             "unresolved delta", "invalid object", "bad object")


#: 跨平台一致性：不让 autocrlf 改写 blob，长路径在 Windows 上可用。
GIT_CONFIG_OPTS = ["-c", "core.autocrlf=false", "-c", "core.longpaths=true",
                   "-c", "core.quotepath=false"]


def git(args: list[str], cwd: str | Path | None = None,
        env: dict | None = None, check: bool = True,
        input_data: bytes | None = None,
        timeout: float | None = None,
        config_opts: list[str] | None = None) -> subprocess.CompletedProcess:
    """跑一次 git。``config_opts=None`` 表示带上默认的 GIT_CONFIG_OPTS；
    传 ``[]`` 表示用仓库自己的配置（``git status`` 这类「用户视角」的判断必须
    这样，否则 Windows 上 autocrlf 检出的 CRLF 工作区会被误判成有改动）。"""
    opts = GIT_CONFIG_OPTS if config_opts is None else config_opts
    full_env = os.environ.copy()
    full_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if env:
        full_env.update(env)
    proc = subprocess.run(
        ["git", *opts, *args], cwd=str(cwd) if cwd else None,
        env=full_env, input=input_data, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}",
            proc.stdout, proc.stderr)
    return proc


def _identity_env(repo: Path) -> dict:
    env = {}
    email = git(["config", "user.email"], cwd=repo, check=False).stdout.strip()
    name = git(["config", "user.name"], cwd=repo, check=False).stdout.strip()
    if not email:
        env["GIT_AUTHOR_EMAIL"] = env["GIT_COMMITTER_EMAIL"] = "calltable@localhost"
    if not name:
        env["GIT_AUTHOR_NAME"] = env["GIT_COMMITTER_NAME"] = "calltable"
    return env


def repo_root(path: str | Path = ".") -> Path:
    proc = git(["rev-parse", "--show-toplevel"], cwd=path, check=False)
    if proc.returncode != 0:
        raise GitError(f"not a git repository: {path}")
    return Path(proc.stdout.strip())


def rev_parse(repo: Path, rev: str) -> str | None:
    proc = git(["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
               cwd=repo, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def tree_sha(repo: Path, rev: str) -> str:
    """提交（或快照提交）的 tree hash：内容相同则相同，与 commit 时间无关。"""
    proc = git(["rev-parse", "--verify", "--quiet", f"{rev}^{{tree}}"],
               cwd=repo, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def is_dirty(repo: Path) -> bool:
    """工作区/index 是否有任何改动（含未跟踪、未忽略文件）。

    这里**不能**套 GIT_CONFIG_OPTS：它把 ``core.autocrlf`` 钉成 false，而
    Windows 上 autocrlf 检出的工作区是 CRLF（Python 写文件也会变成 CRLF），
    对照 LF blob 就会被判成「已修改」——一个干净仓库被当成脏树。判断
    「有没有改动」必须用仓库自己的换行转换规则，也就是用户 ``git status``
    看到的结果。
    """
    out = git(["status", "--porcelain", "--untracked-files=normal"], cwd=repo,
              config_opts=[]).stdout
    return bool(out.strip())


def snapshot_commit(repo: Path, message: str = "calltable snapshot") -> tuple[str, bool]:
    """把当前工作区快照成一个提交，返回 (sha, 是否已有 HEAD)。

    不修改 .git/index，也不修改任何工作区文件。
    """
    repo = repo_root(repo)
    tmpdir = Path(tempfile.mkdtemp(prefix="calltable-snapshot-"))
    index = tmpdir / "index"
    env = {"GIT_INDEX_FILE": str(index)}
    try:
        head = rev_parse(repo, "HEAD")
        if head:
            git(["read-tree", "HEAD"], cwd=repo, env=env)
        else:
            git(["read-tree", "--empty"], cwd=repo, env=env)
        # -A：新增/修改/删除；被 .gitignore 忽略的文件不会进来。
        git(["add", "-A", "--", "."], cwd=repo, env=env)
        tree = git(["write-tree"], cwd=repo, env=env).stdout.strip()
        args = ["commit-tree", tree]
        if head:
            args += ["-p", head]
        args += ["-m", message]
        sha = git(args, cwd=repo, env={**env, **_identity_env(repo)}).stdout.strip()
        return sha, bool(head)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def commit_tree(repo: Path, tree: str, parent: str, message: str) -> str:
    """用现成的 tree 建一个提交，返回 sha；不动任何 ref、index 和工作区。"""
    return git(["commit-tree", tree, "-p", parent, "-m", message], cwd=repo,
               env=_identity_env(repo)).stdout.strip()


def candidates(repo: Path, limit: int = 200) -> list[str]:
    """本地可能已被 hub 拥有的提交，按从新到旧。"""
    out = git(["rev-list", f"--max-count={limit}", "HEAD"], cwd=repo, check=False)
    return [line for line in out.stdout.splitlines() if line.strip()]


def create_bundle(repo: Path, sha: str, base: str | None, out_path: Path) -> bool:
    """生成 sha（相对 base）的 bundle。返回 False 表示没有增量（sha == base）。"""
    if base == sha:
        return False
    return create_bundle_multi(repo, [(sha, "snapshots")], [base] if base else [],
                               out_path)


def newest_common(repo: Path, tip: str, hub_commits: set[str],
                  depth: int = 20000) -> str | None:
    """tip 的历史上最新的、hub 已经有的提交。

    用它作为 ``--not`` 的排除点，bundle 只带增量。不要用「祖先链完整」那种
    更严格的判定：镜像可能来自部分 checkout，祖先链有洞，但排除点本身存在
    就足以让 fetch 校验通过（bundles 只要求列出的前置提交存在）。
    """
    out = git(["rev-list", f"--max-count={depth}", tip], cwd=repo, check=False)
    for line in out.stdout.splitlines():
        commit = line.strip()
        if commit and commit in hub_commits:
            return commit
    return None


def create_bundle_multi(repo: Path, tips: list[tuple[str, str]],
                        excludes: list[str], out_path: Path) -> bool:
    """把多个提交作为独立 tip 打进一个 bundle（可选排除已有提交）。

    ``tips`` 是 ``(sha, 分类名)``；每个 tip 用一次性 ref
    ``refs/calltable/<分类>/<uuid>`` 打包，打完立刻删除，不在仓库里留引用。
    """
    repo = repo_root(repo)
    refs: list[str] = []
    try:
        for sha, kind in tips:
            ref = f"refs/calltable/{kind}/{uuid.uuid4().hex}"
            git(["update-ref", ref, sha], cwd=repo)
            refs.append(ref)
        args = ["bundle", "create", str(out_path), *refs]
        cleaned = [sha for sha in excludes if sha and sha not in
                   {tip_sha for tip_sha, _ in tips}]
        if cleaned:
            args += ["--not", *cleaned]
        git(args, cwd=repo)
        return True
    finally:
        for ref in refs:
            git(["update-ref", "-d", ref], cwd=repo, check=False)


def bundle_prerequisites(path: Path) -> list[str]:
    """读 bundle 声明的前置提交（为了测试与诊断）。"""
    out = git(["bundle", "list-heads", str(path)], check=False)
    if out.returncode != 0:
        raise GitError(f"not a bundle: {path}: {out.stderr.strip()}")
    # git bundle list-heads 只列 refs；前置提交要解析 bundle 头部注释。
    # 只读头部（到空行为止）：pack 数据是二进制的，按行解码会随机产生
    # 以 "-" 开头的垃圾行（历史上偶发把二进制当成了前置提交）。
    header = b""
    with open(path, "rb") as handle:
        while b"\n\n" not in header and len(header) < 1024 * 1024:
            chunk = handle.read(4096)
            if not chunk:
                break
            header += chunk
    text = header.split(b"\n\n", 1)[0].decode("utf-8", "replace")
    result = []
    for line in text.splitlines():
        if line.startswith("-"):
            token = line[1:].split()
            if token:
                result.append(token[0])
    return result


# --------------------------------------------------------------- 镜像与检出

#: 抢文件锁时两次尝试之间睡多久（秒）。
_FILE_LOCK_POLL = 0.05
#: 排他锁被别的进程占着时，非阻塞加锁报的错误码：POSIX 的 flock 是 EWOULDBLOCK
#: （EAGAIN），Windows 的 msvcrt.locking 是 EACCES。
_LOCK_BUSY = frozenset(
    getattr(errno, name) for name in ("EACCES", "EAGAIN", "EWOULDBLOCK", "EDEADLK")
    if hasattr(errno, name))

if os.name == "nt":
    def _lock_nb(fd: int) -> None:
        # msvcrt.locking 锁的是当前位置起的字节：位置钉在 0，只锁第 0 个字节
        # （空文件也行，锁区可以越过文件尾）。LK_LOCK 重试 10 秒就放弃，所以
        # 用 LK_NBLCK，等多久由调用方轮询决定。
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    def _lock_nb(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _try_lock(fd: int) -> bool:
    """非阻塞地加排他锁：加上了返回 True，被别的进程占着返回 False。"""
    try:
        _lock_nb(fd)
    except OSError as exc:
        if exc.errno in _LOCK_BUSY:
            return False
        raise
    return True


def _lock_file(path: str, timeout: float | None) -> int | None:
    """打开锁文件（没有就建）并加排他锁，返回打开的文件描述符。

    ``timeout`` 秒（``None`` 是不限）内没拿到就返回 None，文件不留着打开。
    至少试一次，``timeout=0`` 就是只试一次。
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    deadline = None if timeout is None else time.monotonic() + timeout
    locked = False
    try:
        while True:
            locked = _try_lock(fd)
            if locked:
                return fd
            wait = _FILE_LOCK_POLL
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                wait = min(wait, left)
            time.sleep(wait)
    finally:
        if not locked:
            os.close(fd)


def _close_lock(fd: int) -> None:
    """放掉排他锁、关文件；锁文件留在盘上。"""
    try:
        _unlock(fd)
    except OSError:
        pass  # 关文件一样会放锁
    finally:
        os.close(fd)


class MirrorLock:
    """一个镜像的写锁：进程内的线程锁，加锁文件上的 OS 排他锁。

    先拿线程锁；线程从第 0 层进到第 1 层时才去拿文件锁，退回第 0 层时放掉，
    释放顺序和获取相反。同一个线程里可以重入。线程之间靠线程锁排队，同一时刻
    最多一条线程在抢文件锁；进程被杀时 OS 会放锁，不会留下谁也解不开的锁。
    """

    def __init__(self, path: str):
        #: 锁文件。镜像可能还不存在（锁要保护的就是建镜像），所以放在镜像旁边。
        self.path = path
        self._thread_lock = threading.RLock()
        # 下面三项只在持有 _thread_lock 时读写。
        self._depth = 0
        self._owner: int | None = None
        self._fd: int | None = None

    def acquire(self, timeout: float = -1) -> bool:
        """拿锁。``timeout`` 秒内没拿到返回 False；负数是一直等，0 是只试一次。

        线程锁和文件锁共用这一个时限；拿到线程锁、没拿到文件锁时，先把线程锁
        放掉再返回 False。
        """
        if timeout < 0:
            timeout, deadline = -1, None
        else:
            timeout = min(timeout, threading.TIMEOUT_MAX)
            deadline = time.monotonic() + timeout
        if not self._thread_lock.acquire(timeout=timeout):
            return False
        held = False
        try:
            if self._depth == 0:
                left = (None if deadline is None
                        else max(0.0, deadline - time.monotonic()))
                fd = _lock_file(self.path, left)
                if fd is None:
                    return False
                self._fd = fd
                self._owner = threading.get_ident()
            self._depth += 1
            held = True
            return True
        finally:
            if not held:
                self._thread_lock.release()

    def release(self) -> None:
        """放锁；只能由拿着锁的线程调，退回第 0 层时一并放掉文件锁。"""
        if self._owner != threading.get_ident():
            raise RuntimeError("cannot release an un-acquired mirror lock")
        self._depth -= 1
        try:
            if self._depth == 0:
                fd, self._fd, self._owner = self._fd, None, None
                _close_lock(fd)
        finally:
            self._thread_lock.release()

    def __enter__(self) -> MirrorLock:
        self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()


#: 镜像写锁表：键是镜像目录（解析、规范化后的路径），值是这个镜像的锁。
#: 条目数不超过镜像数，不回收。
_MIRROR_LOCKS: dict[str, MirrorLock] = {}
_MIRROR_LOCKS_GUARD = threading.Lock()


def mirror_lock(mirror: str | Path) -> MirrorLock:
    """这个镜像的写锁：``with mirror_lock(mirror): ...``。

    对一个镜像的写操作——``git init``、往里 fetch、改写
    ``refs/calltable/keep/*``——必须一个一个来：

    * 同一个项目的两个任务同时在全新镜像上 ``git init --bare`` 会互相
      撞（拷模板、锁 config 时报 ``File exists``，#31）；
    * ingest 先 fetch 进共用的 ``refs/mirror/*`` 再收束成 keep ref，并发
      时会收走对方的临时 ref，返回的 heads 也混着对方的。

    一个镜像一把锁，不同镜像（项目）互不等待；可重入（``ingest_bundle``
    在锁里再调 ``ensure_mirror``）。只读的 ``has_commit`` /
    ``have_commits`` / ``clone_shared`` / 打 bundle 不进锁；下载 bundle
    这类等网络的事也别放进锁里。

    线程之间、进程之间都互斥：hub、执行器和 ``ct seed`` 可能在同一台机器上
    写同一个镜像目录（``config.example.json`` 里两边都是 ``./data/mirrors``）。
    进程之间用镜像旁边的锁文件 ``<镜像>.lock``（比如 ``data/mirrors/
    demo.git.lock``）：镜像还没建出来时也能锁，名字不以 ``.git`` 结尾，列镜像
    用的 ``glob("*.git")`` 看不到它。锁文件**不要删**：删了，持锁的进程和新来的
    进程会各锁一个文件，互斥就破了。

    返回的对象除了 ``with``，还有 ``acquire(timeout=-1) -> bool`` 和
    ``release()``：等锁时要看取消、超时的调用方，用带时限的 ``acquire`` 轮询。
    """
    real = os.path.realpath(mirror)
    key = os.path.normcase(real)
    with _MIRROR_LOCKS_GUARD:
        lock = _MIRROR_LOCKS.get(key)
        if lock is None:
            lock = _MIRROR_LOCKS[key] = MirrorLock(real + ".lock")
        return lock


def ensure_mirror(mirror: str | Path) -> Path:
    mirror = Path(mirror)
    # 先拿锁再看 HEAD，不能先无锁地看：git init 里 HEAD 比 objects/ 等先
    # 出现，无锁看到 HEAD 就当镜像建好了，会赶上还没建完的仓库。
    with mirror_lock(mirror):
        if not (mirror / "HEAD").exists():
            mirror.mkdir(parents=True, exist_ok=True)
            git(["init", "--bare", "-q", str(mirror)])
    return mirror


def has_commit(mirror: str | Path, sha: str) -> bool:
    proc = git(["-C", str(mirror), "cat-file", "-e", f"{sha}^{{commit}}"], check=False)
    return proc.returncode == 0


def have_commits(mirror: str | Path, shas: list[str]) -> list[str]:
    """一次 ``git cat-file --batch-check`` 判定多个提交是否存在（I9）。

    输入按行喂给 git，输出每行形如 ``<sha> commit <size>`` 或 ``<sha> missing``。
    """
    wanted = [sha for sha in shas if sha and all(c in "0123456789abcdef" for c in sha.lower())]
    if not wanted or not (Path(mirror) / "HEAD").exists():
        return []
    payload = chr(10).join(f"{sha}^{{commit}}" for sha in wanted) + chr(10)
    proc = git(["-C", str(mirror), "cat-file", "--batch-check"],
               input_data=payload, check=False)
    if proc.returncode != 0:
        return []
    present = set()
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "commit":
            present.add(parts[0])
    return [sha for sha in wanted if sha in present]


def keep_refs(mirror: str | Path) -> list[dict]:
    """列出 refs/calltable/keep/*，带提交时间（unix 秒）。读不了抛 GitError。"""
    proc = git(["-C", str(mirror), "for-each-ref",
                "--format=%(refname) %(objectname) %(committerdate:unix)",
                "refs/calltable/keep/"])
    result = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3:
            try:
                result.append({"ref": parts[0], "sha": parts[1],
                               "committed": int(parts[2])})
            except ValueError:
                continue
    return result


def prune_keep_refs(mirror: str | Path, older_than: float) -> int:
    """删掉早于 ``older_than`` 的 keep ref，返回删掉的个数。

    个别 ref 删不掉时先把其余的删完，最后抛 GitError 说明第一个原因。
    """
    removed = 0
    errors: list[GitError] = []
    with mirror_lock(mirror):
        for entry in keep_refs(mirror):
            if entry["committed"] < older_than:
                try:
                    git(["-C", str(mirror), "update-ref", "-d", entry["ref"]])
                    removed += 1
                except GitError as exc:
                    errors.append(exc)
    if errors:
        raise GitError(f"{len(errors)} keep ref(s) not deleted "
                       f"({removed} deleted); first error: {errors[0]}",
                       errors[0].stdout, errors[0].stderr)
    return removed


def _fetch_bundle(mirror: Path, bundle: str | Path) -> None:
    """把 bundle 收进镜像；是 bundle 的错抛 :class:`BundleError`，其余 GitError。

    分不清时算本机的问题：说成「bundle 不合格」会让人去查一份好的 bundle。
    """
    # 要按报错内容判断，固定成英文。
    env = {"LC_ALL": "C", "LANGUAGE": ""}
    try:
        git(["-C", str(mirror), "fetch", "--no-tags", str(bundle),
             "+refs/*:refs/mirror/*"], env=env)
    except GitError as exc:
        text = exc.stderr.lower()
        if any(sign in text for sign in _LOCAL_GIT_TROUBLE):
            raise
        # 文件已经不在 / 读不了（OSError）同样不是 bundle 的错。
        with open(bundle, "rb"):
            pass
        verify = git(["-C", str(mirror), "bundle", "verify", str(bundle)],
                     env=env, check=False)
        detail = verify.stderr.lower()
        if any(sign in detail for sign in _LOCAL_GIT_TROUBLE):
            raise
        if verify.returncode != 0 or any(sign in text for sign in _BAD_PACK):
            raise BundleError(str(exc), exc.stdout, exc.stderr) from exc
        raise


def ingest_bundle(mirror: str | Path, bundle: str | Path) -> list[dict]:
    """把 bundle fetch 进镜像；快照 ref 收束为 refs/calltable/keep/<sha>。

    返回 ``[{"ref": ..., "sha": ...}]``。整个过程在镜像锁里（见
    ``mirror_lock``）：fetch 落在共用的 ``refs/mirror/*``，别的 ingest
    同时进来会互相收走对方的临时 ref。
    """
    with mirror_lock(mirror):
        mirror = ensure_mirror(mirror)
        _fetch_bundle(mirror, bundle)
        heads = git(["-C", str(mirror), "for-each-ref",
                     "--format=%(refname) %(objectname)", "refs/mirror/"]).stdout
        kept: list[dict] = []
        for line in heads.splitlines():
            ref, _, sha = line.partition(" ")
            if not sha:
                continue
            kept.append({"ref": ref, "sha": sha})
            # 所有一次性 ref（快照、基线）都收束成 refs/calltable/keep/<sha>，
            # 保证对象可达，并且 hub 之后还能为任意 sha 现打 thick bundle。
            if ref.startswith("refs/mirror/calltable/"):
                git(["-C", str(mirror), "update-ref", f"refs/calltable/keep/{sha}",
                     sha])
                git(["-C", str(mirror), "update-ref", "-d", ref], check=False)
        return kept


def worktree_add(mirror: str | Path, path: str | Path, sha: str) -> Path:
    path = Path(path)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    git(["-C", str(mirror), "worktree", "add", "--detach", "--force", str(path), sha])
    return path


def worktree_remove(mirror: str | Path, path: str | Path) -> None:
    git(["-C", str(mirror), "worktree", "remove", "--force", str(path)], check=False)
    shutil.rmtree(str(path), ignore_errors=True)
    git(["-C", str(mirror), "worktree", "prune"], check=False)


def clone_shared(mirror: str | Path, path: str | Path, sha: str) -> Path:
    """每个任务独立的检出：``git clone --shared --no-checkout`` + detach checkout。

    不用 ``git worktree``：worktree 与镜像共享 refs，两个并发任务各自的
    ``refs/remotes/origin/main`` 会互相覆盖。clone 出来的仓库有独立 refs。
    """
    path = Path(path)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    git(["clone", "--shared", "--no-checkout", "-q", str(mirror), str(path)])
    git(["-C", str(path), "checkout", "--detach", "-q", sha])
    return path


def remote_ref_name(base_ref: str) -> str:
    """``origin/main`` → ``refs/remotes/origin/main``；``refs/...`` 原样保留。"""
    if base_ref.startswith("refs/"):
        return base_ref
    if base_ref.startswith("origin/"):
        return "refs/remotes/" + base_ref
    return "refs/remotes/origin/" + base_ref


def set_base_ref(checkout: str | Path, base_ref: str, sha: str) -> str:
    """在任务检出里把 ``origin/main`` 指向本次提交的基线 sha。

    同时写 ``refs/remotes/origin/HEAD``，让 ``git rev-parse origin/main`` 与
    ``git merge-base HEAD origin/main`` 都能正常工作；``origin`` remote 在
    clone 时已指向本机镜像，因此 ``git fetch origin`` 也是离线可用的。
    """
    ref = remote_ref_name(base_ref)
    git(["-C", str(checkout), "update-ref", ref, sha])
    if ref.startswith("refs/remotes/origin/"):
        try:
            git(["-C", str(checkout), "symbolic-ref",
                 "refs/remotes/origin/HEAD", ref], check=False)
        except GitError:
            pass
    return ref


def is_ancestor(repo: str | Path, ancestor: str, descendant: str) -> bool | None:
    """``ancestor`` 是否包含在 ``descendant`` 的历史里（自身也算）。

    返回 None 表示判断不了（缺对象等）。
    """
    proc = git(["-C", str(repo), "merge-base", "--is-ancestor",
                ancestor, descendant], check=False, timeout=120)
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None


def split_remote_ref(repo: str | Path, base_ref: str) -> tuple[str, str] | None:
    """``origin/main`` → ``("origin", "refs/heads/main")``；不是远端跟踪分支返回 None。"""
    ref = remote_ref_name(base_ref)
    if not ref.startswith("refs/remotes/"):
        return None
    remote, _, branch = ref[len("refs/remotes/"):].partition("/")
    if not remote or not branch or branch == "HEAD":
        return None
    remotes = git(["-C", str(repo), "remote"], check=False).stdout.split()
    if remote not in remotes:
        return None
    return remote, "refs/heads/" + branch


def ls_remote(repo: str | Path, remote: str, ref: str,
              timeout: float = 20.0) -> str | None:
    """远端 ``ref`` 现在指向的 sha（只读，不改本地 ref）；连不上返回 None。"""
    try:
        proc = git(["-C", str(repo), "ls-remote", "--exit-code", remote, ref],
                   check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        sha, _, name = line.partition("\t")
        if name.strip() == ref and len(sha.strip()) == 40:
            return sha.strip()
    return None


def base_not_merged_message(sha: str, base_ref: str, base_sha: str,
                            where: str = "") -> str:
    """任务提交不包含基线时给提交方（通常是 agent 会话）的提示。

    客户端和 hub 用同一段文字，老客户端也能原样打印出来。
    """
    if base_ref.startswith("refs/remotes/"):
        base_ref = base_ref[len("refs/remotes/"):]
    remote = ("origin" if base_ref.startswith("refs/") or "/" not in base_ref
              else base_ref.split("/", 1)[0])
    source = f" ({where})" if where else ""
    return (
        f"verification rejected: commit {sha[:12]} does not contain "
        f"{base_ref} {base_sha[:12]}{source}. Calltable only verifies branches "
        f"that already include the latest {base_ref}, so the result reflects "
        f"what would land.\n"
        f"  Recommended: merge {base_ref} into your branch and resubmit "
        f"the same ct run command:\n"
        f"    git fetch {remote} && git merge {base_ref}\n"
        f"  (commit or stash uncommitted changes first; resolve any conflicts "
        f"and run the related tests before resubmitting)\n"
        f"  If this run deliberately verifies a commit without {base_ref} "
        f"(for example a release branch or an old commit), resubmit with "
        f"--no-base-ref.")
