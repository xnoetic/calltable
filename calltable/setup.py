"""``ct setup``：一条命令在新机器上配好客户端配置。

token 获取顺序：``--token`` → ``--token-file <path>`` → 环境变量
``CALLTABLE_TOKEN`` → 报错并提示。没有任何隐式的远端读取：token 必须由用户
显式提供（文件本机读取），这样安装脚本不依赖 ssh 别名或固定路径。

写到哪里：``--config`` 给了就写那里；否则新装写 ``~/.calltable/config.json``，
已经只有旧位置 ``~/.config/calltable/config.json`` 的机器就地更新旧文件（不
悄悄多出一份新文件把它遮住）。见 :func:`default_target`。
文件权限：Unix 上文件一创建就是 0600；目录只有本次新建的（以及旧位置
``~/.config/calltable``）才设为 0700，已有的 ``~/.calltable`` 不改权限。
Windows 用 icacls 把继承权限去掉、只留当前用户。
"""

from __future__ import annotations

import getpass
import json
import os
import subprocess
from pathlib import Path

from .config import (DEFAULT_HUB_URL, DEFAULT_OWNER_TAILNET, ConfigError,
                     legacy_user_config_path, user_config_path)

TOKEN_ENV = "CALLTABLE_TOKEN"


class SetupError(RuntimeError):
    pass


def resolve_token(explicit: str | None = None,
                  environ: dict | None = None,
                  runner=None,
                  token_file: str | None = None) -> str:
    """按 --token → --token-file → CALLTABLE_TOKEN 的顺序取 token。

    ``runner`` 仅为兼容旧的调用签名保留，不再执行任何外部命令。
    """
    if explicit and explicit.strip():
        return explicit.strip()
    if token_file:
        path = Path(token_file).expanduser()
        try:
            token = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SetupError(
                f"cannot read --token-file {path}: {exc}; pass --token or set "
                f"{TOKEN_ENV}") from exc
        if not token:
            raise SetupError(f"--token-file {path} is empty")
        return token.splitlines()[0].strip()
    env_token = ((environ or os.environ).get(TOKEN_ENV) or "").strip()
    if env_token:
        return env_token
    raise SetupError(
        f"no token given; pass --token, --token-file <path>, or set {TOKEN_ENV}")


def _restrict_windows(path: Path) -> None:
    user = os.environ.get("USERNAME") or getpass.getuser()
    # 去掉继承 ACE，只给当前用户完全控制；失败不致命（文件本身已经写好）。
    try:
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r",
                        f"{user}:F"], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def _owns_parent(path: Path, created: bool) -> bool:
    """目录要不要收紧到 0700：本次新建的，或旧位置 ``~/.config/calltable``
    （那是 calltable 专用的目录，沿用以前的做法）。已有的 ``~/.calltable`` 里
    还放着源码检出等别的东西，``--config`` 指向的目录也不归 setup 管，都不动。"""
    return created or path.parent == legacy_user_config_path().parent


def write_config(path: str | Path, data: dict) -> Path:
    path = Path(path).expanduser()
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    created = not path.parent.is_dir()
    if os.name == "nt":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        _restrict_windows(path)
        return path
    # POSIX：目录和文件一创建就是仅本人可读写，不留按 umask 可读的空窗。
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if _owns_parent(path, created):
        os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)  # 已有文件：写入新内容前先收紧
        handle.write(text)
    return path


def merge_config(path: Path, updates: dict) -> dict:
    """已有配置加上 ``updates``；文件不存在就只有 ``updates``。

    已有的文件读不了或不是 JSON 对象时抛 SetupError，不当成空配置：接着写下去
    会把里面的 hosts、groups 等设置全部丢掉。
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as exc:
        raise SetupError(
            f"cannot read existing config {path}: {exc}; it was left unchanged. "
            "Fix it or move it away, or pass --config <path>") from exc
    if not isinstance(data, dict):
        raise SetupError(
            f"existing config {path} is not a JSON object; it was left "
            "unchanged. Fix it or move it away, or pass --config <path>")
    data.update(updates)
    return data


def default_target() -> Path:
    """``ct setup`` 不带 ``--config`` 时写的文件。

    新位置已存在、或两处都没有（新装）→ ``~/.calltable/config.json``；
    只有旧位置 → 就地更新 ``~/.config/calltable/config.json``，行为与以前一致。
    """
    preferred = user_config_path()
    legacy = legacy_user_config_path()
    # 与 locate_config 一致只认普通文件：新位置上是目录时更新旧文件。
    if not preferred.is_file() and legacy.is_file():
        return legacy
    return preferred


def setup(*, hub: str | None = None, token: str | None = None,
          owner_tailnet: str | None = None,
          path: str | Path | None = None,
          environ: dict | None = None,
          runner=None,
          token_file: str | None = None) -> tuple[Path, dict]:
    hub_url = (hub or DEFAULT_HUB_URL).rstrip("/")
    resolved = resolve_token(token, environ=environ, runner=runner,
                             token_file=token_file)
    if not resolved:
        raise SetupError("empty token")
    target = Path(path).expanduser() if path else default_target()
    updates = {"hub_url": hub_url, "token": resolved}
    if owner_tailnet or DEFAULT_OWNER_TAILNET:
        updates["owner_tailnet"] = owner_tailnet or DEFAULT_OWNER_TAILNET
    data = merge_config(target, updates)
    try:
        write_config(target, data)
    except OSError as exc:
        raise SetupError(f"cannot write config {target}: {exc}; remove or fix "
                         "that path, or pass --config <path>") from exc
    return target, data


def repo_root() -> Path:
    """当前安装所在的 git 仓库根（``ct self-update`` 用）。"""
    return Path(__file__).resolve().parents[1]


def self_update(root: str | Path | None = None,
                runner=subprocess.run) -> tuple[int, str]:
    root = Path(root) if root else repo_root()
    if not (root / ".git").exists():
        raise SetupError(f"{root} is not a git checkout; reinstall with bin/install.sh")
    try:
        proc = runner(["git", "-C", str(root), "pull", "--ff-only"],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=180)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SetupError(f"git pull failed: {exc}") from exc
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode, output


__all__ = ["SetupError", "resolve_token", "write_config", "merge_config",
           "default_target", "setup", "self_update", "repo_root", "ConfigError", "TOKEN_ENV"]
