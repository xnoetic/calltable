"""``ct kibotos ...``：执行器 Pack / 自包含 Template 的构建与主机状态。

``pack`` 和 ``template`` 在 **hub 所在机器**上用 hub 的配置运行（``--config``）。
默认只写出构建上下文并打印 ``kibo`` 命令；构建会在 Kibotos 上产生费用，所以要显式
``--apply`` 才执行。``kibo`` 用它自己的登录状态，这里不把密钥传给它。
"""

from __future__ import annotations

import re
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

from . import __version__
from .client import client_for
from .cloudrun_cli import UsageError, apply_commands, print_commands
from .config import Config
from .kibotos import PROVIDER, KibotosSettings
from .profiles import find_profile, load_profiles
from .util import iso, valid_project_name

PACKAGE = Path(__file__).resolve().parent
ASSETS = PACKAGE / "kibotos_assets"
DEFAULT_MOUNT = "calltable-exec"
DEFAULT_USER = "calltable"

_MOUNT_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_ENV_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


# ------------------------------------------------------------------ 解析
def kibotos_settings(config: Config, host: str | None = None) -> KibotosSettings:
    hosts = {name: spec for name, spec in config.hosts.items()
             if spec.provider == PROVIDER}
    if not hosts:
        raise UsageError("no host with provider \"kibotos\" in this config")
    if host is None:
        if len(hosts) > 1:
            raise UsageError("several kibotos hosts; pass --host "
                             f"({', '.join(sorted(hosts))})")
        host = next(iter(hosts))
    if host not in hosts:
        raise UsageError(f"{host} is not a kibotos host "
                         f"(kibotos hosts: {', '.join(sorted(hosts))})")
    return KibotosSettings.from_host(host, hosts[host].provider_config,
                                     hub_url=config.public_url)


# ------------------------------------------------------------------ 构建上下文
def render_pack(mount: str) -> str:
    if not _MOUNT_RE.fullmatch(mount):
        raise UsageError(f"invalid mount name {mount!r}: use lowercase letters, "
                         "digits and hyphens")
    text = (ASSETS / "Pack.Containerfile.template").read_text(encoding="utf-8")
    return text.replace("@@MOUNT@@", mount).replace("@@VERSION@@", __version__)


def template_user(section: dict) -> str:
    user = str(section.get("user") or DEFAULT_USER).strip()
    if user == "root" or re.fullmatch(r"0+", user):
        raise UsageError("kibotos.user: a Kibotos template cannot run as root")
    if not _USER_RE.fullmatch(user):
        raise UsageError(f"kibotos.user: {user!r} is not a plain account name")
    return user


def render_template(section: dict) -> str:
    """profile 的 ``kibotos`` 段 → Containerfile。只取构建要用的字段。"""
    base = str(section.get("base_image") or "python:3.12-slim").strip()
    if re.search(r"\s", base):
        raise UsageError("kibotos.base_image must not contain whitespace")
    install = section.get("install") or []
    if isinstance(install, str):
        install = [install]
    steps = [f"RUN {step}" for step in (str(x).strip() for x in install) if step]
    env = []
    for key, value in sorted((section.get("env") or {}).items()):
        if not _ENV_RE.fullmatch(str(key)) or re.search(r"[\r\n]", str(value)):
            raise UsageError(f"kibotos.env: {key!r} is not a valid single-line "
                             "variable")
        env.append(f"ENV {key}={shlex.quote(str(value))}")
    text = (ASSETS / "Template.Containerfile.template").read_text(encoding="utf-8")
    text = text.replace("ARG BASE_IMAGE=python:3.12-slim",
                        f"ARG BASE_IMAGE={base}", 1)
    # 先换掉模板自己的占位符，再填用户内容，免得用户内容被二次替换。
    text = text.replace("@@USER@@", template_user(section))
    text = text.replace("# @@ENV@@", "\n".join(env) or "# (no profile env)", 1)
    return text.replace("# @@INSTALL@@",
                        "\n".join(steps) or "# (no profile install steps)", 1)


def write_context(containerfile: str, dest: Path) -> Path:
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "Containerfile").write_text(containerfile, encoding="utf-8", newline="\n")
    entry = dest / "entrypoint.sh"
    # Windows 检出可能是 CRLF，``#!/bin/sh\r`` 在 Workspace 里跑不起来。
    entry.write_bytes((ASSETS / "entrypoint.sh").read_bytes()
                      .replace(b"\r\n", b"\n"))
    entry.chmod(0o755)
    target = dest / "calltable"
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(PACKAGE, target,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (dest / ".dockerignore").write_text("**/__pycache__\n", encoding="utf-8")
    return dest


def build_command(settings: KibotosSettings, kind: str, context: Path, *,
                  resource_id: str, display_name: str, tag: str) -> list[str]:
    """``kibo pack|template build``；给了 id 就给它加一个新 Revision。"""
    command = [settings.kibo or "kibo", kind]
    if resource_id:
        command += ["revision", "build", resource_id, str(context)]
    else:
        # 非交互构建没有名字就会退出；可用区只在新建时选。
        command += ["build", str(context), "--display-name", display_name]
        if settings.zone:
            command += ["--zone", settings.zone]
    return [*command, "--tag", tag, "--no-input", "--json"]


# ------------------------------------------------------------------ 命令
def _money(value) -> str:
    return "no limit" if value is None else f"${value:.2f}"


def _status(config: Config, args) -> int:
    data = client_for(config, args).get_json("/api/providers?provider=kibotos") or {}
    hosts = data.get("hosts") or {}
    if not hosts:
        print("no kibotos hosts on this hub")
        return 0
    for name, info in sorted(hosts.items()):
        print(f"{name}: zone={info.get('zone') or 'default'} "
              f"status={info['status']} "
              f"spend={_money(info['month_spend_usd'])} / "
              f"{_money(info['monthly_budget_usd'])} this month"
              f"{' (OVER BUDGET)' if info.get('over_budget') else ''} "
              f"active={info['active_executions']}")
        if info.get("cooling_down"):
            print(f"  cooling down until {iso(info['cooldown_until'])}: "
                  f"{info.get('cooldown_reason') or '-'}")
        for row in info.get("executions") or []:
            print(f"  {row['job_id']}  {row['cloud_job']}  "
                  f"{row['execution'] or '-'}  {row['state']}")
    return 0


def _build(config: Config, args) -> int:
    kind = args.kibotos_action
    settings = kibotos_settings(config, args.host)
    if kind == "pack":
        containerfile = render_pack(args.mount)
        resource_id, name = args.pack_id, args.display_name or "calltable executor"
        prefix = "ct-kibotos-pack-"
    else:
        if not valid_project_name(args.project):
            raise UsageError(f"invalid project name: {args.project!r}")
        profile = find_profile(load_profiles(config.profiles_dir), args.project,
                               settings.host)
        containerfile = render_template(profile.kibotos if profile else {})
        resource_id = args.template_id
        name = args.display_name or f"calltable {args.project}"
        prefix = f"ct-kibotos-{args.project}-"
    kibo = settings.kibo or "kibo"
    if args.apply and not shutil.which(kibo):
        raise UsageError(f"{kibo} not found; install the Kibotos CLI and log in "
                         "(https://docs.kibo.to)")
    context = write_context(containerfile, Path(
        args.context or tempfile.mkdtemp(prefix=prefix)).resolve())
    commands = [build_command(settings, kind, context,
                              resource_id=resource_id or "", display_name=name,
                              tag=args.tag)]
    print(f"build context: {context}")
    print_commands(commands)
    if not args.apply:
        print("(dry run; add --apply to build on Kibotos)")
        return 0
    code = apply_commands(commands)
    if code == 0 and not resource_id:
        field = ("exec_pack in the host config" if kind == "pack"
                 else "kibotos.template in the project profile "
                      "(with \"use_exec_pack\": false)")
        print(f"put the returned id into {field}")
    return code


def cmd_kibotos(config: Config, args) -> int:
    try:
        if args.kibotos_action == "status":
            return _status(config, args)
        return _build(config, args)
    except (UsageError, ValueError) as exc:
        print(f"kibotos: {exc}", file=sys.stderr)
        return 2


def add_parser(csub, add_cli_options) -> None:
    parser = csub.add_parser(
        "kibotos", help="Kibotos host: executor pack, templates, status")
    sub = parser.add_subparsers(dest="kibotos_action", required=True)

    status = sub.add_parser("status", help="month-to-date spend and workspaces")
    add_cli_options(status)

    pack = sub.add_parser("pack", help="build the shared executor pack")
    add_cli_options(pack)
    pack.add_argument("--mount", default=DEFAULT_MOUNT,
                      help="mount name; keep it the same for every revision")
    pack.add_argument("--pack-id", help="add a revision to this pack (pck_...)")

    template = sub.add_parser("template",
                              help="build a project's self-contained template")
    add_cli_options(template)
    template.add_argument("--project", required=True)
    template.add_argument("--template-id",
                          help="add a revision to this template (tpl_...)")

    for sp in (pack, template):
        sp.add_argument("--host")
        sp.add_argument("--display-name", help="name for a new pack / template")
        sp.add_argument("--tag", default="latest",
                        help="tag to move to the new revision (default: latest)")
        sp.add_argument("--context", help="write the build context here")
        sp.add_argument("--apply", action="store_true",
                        help="run the kibo command (costs money)")
    for sp in (status, pack, template):
        sp.set_defaults(func=cmd_kibotos)
