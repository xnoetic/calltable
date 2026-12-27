"""``provider: "kibotos"``：每个任务一台 Kibotos Workspace（microVM）。

拉起分两步：控制面建 Workspace（``wks_...``），等它可用后，通过数据面在里面启动
执行器入口。Workspace 建出来就计费，停机后根盘也继续计费，所以每条路径最后都要
``DELETE``；状态机在 :mod:`calltable.provider`，这里只有配置、传输和诊断。

传输层只用标准库和 ``curl``：控制面是 HTTP/1.1 JSON（``urllib``）；启动进程是
HTTP/2 上的 Connect 流式 RPC，标准库没有 HTTP/2，交给 ``curl``。密钥不进
``argv``、日志、SQLite 和 API 响应。
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import queue
import re
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .gitrelay import GitRelay
from .provider import (EphemeralDriver, EphemeralProvisioner, EphemeralSettings,
                       ExecutionStatus, LaunchSpec, ProviderError, memory_gib)
from .util import parse_duration

PROVIDER = "kibotos"
DEFAULT_API_URL = "https://api.kibo.to"
DEFAULT_ENTRYPOINT = "calltable-kibotos-entrypoint"
#: 一个 Workspace 最多挂几个 Pack（平台上限）。
MAX_PACKS = 4

#: NRT-1 官网价（USD，按秒计）：https://kibo.to/pricing
DEFAULT_CPU_PRICE = 0.0010 / 3600           # per vCPU-second
DEFAULT_MEMORY_PRICE = 0.0008 / 3600        # per GiB-second
DEFAULT_DISK_PRICE = 0.04 / (720 * 3600)    # per GiB-second，超出免费额度的根盘
DEFAULT_FREE_DISK_GIB = 10.0

DEFAULT_RESOURCES = {
    "light": {"cpu": 2, "memory": "4Gi", "disk": "10Gi"},
    "heavy": {"cpu": 8, "memory": "16Gi", "disk": "20Gi"},
}

DEFAULTS = {
    "api_url": DEFAULT_API_URL,
    "api_key_env": "KIBOTOS_API_KEY",
    "entrypoint": DEFAULT_ENTRYPOINT,
    "monthly_budget_usd": 120.0,
    "on_budget_exceeded": "queue",
    "max_task_timeout": "3h",
    "timeout_grace": "5m",
    "ready_timeout": "3m",
    "attach_timeout": "15m",
    "heartbeat_timeout": "15m",
    "cleanup_grace": "10s",
    "launch_cooldown": "5m",
    "reconcile_interval": "30s",
    "process_start_timeout": "30s",
}

#: 单次控制面请求的 socket 超时（秒）。
REQUEST_TIMEOUT = 30.0
#: 一次长轮询最多挂多久（平台上限 60）；短一些，hub 关闭时能早点退出。
WAIT_CHUNK = 20
#: 结果不明的写请求用同一个 Idempotency-Key 重试前的等待（秒）。
RETRY_DELAYS = (1.0, 3.0)
MAX_RESPONSE = 4 * 1024 * 1024
#: Connect 单帧上限。
MAX_FRAME = 16 * 1024 * 1024

_LABEL_BAD_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,254}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class KibotosError(ProviderError):
    """Kibotos 调用失败。``status`` 是 HTTP 状态码（没有响应时为 0）。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "",
                 details: dict | None = None, maybe_created: bool = False):
        super().__init__(message, maybe_created=maybe_created)
        self.status = status
        self.code = code
        self.details = details or {}


# ------------------------------------------------------------------ 配置
def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: str, what: str) -> str:
    """密钥只发给 https；明文 http 只允许回环地址（测试用）。"""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        _ = parts.port
    except ValueError as exc:
        raise ValueError(f"{what} is not a valid URL") from exc
    if (not host or parts.username or parts.password or parts.query
            or parts.fragment or re.search(r"[\s\x00-\x1f\"\\]", url)):
        raise ValueError(f"{what} must be a plain https:// URL")
    if parts.scheme != "https" and not (parts.scheme == "http"
                                        and _is_loopback(host)):
        raise ValueError(f"{what} must use https://")
    return url.rstrip("/")


def parse_selector(value, what: str) -> dict | None:
    """Template / Pack 选择器：``"id"`` 或 ``{"id", "tag"|"revision"}``。"""
    if value is None or value == "" or value == {}:
        return None
    if isinstance(value, str):
        value = {"id": value}
    if not isinstance(value, dict):
        raise ValueError(f"{what} must be an id or an object with id and tag/revision")
    unknown = set(value) - {"id", "tag", "revision"}
    if unknown:
        raise ValueError(f"{what} has unknown fields: {', '.join(sorted(unknown))}")
    result = {key: str(value[key]).strip() for key in ("id", "tag", "revision")
              if value.get(key) not in (None, "")}
    if not _RESOURCE_ID_RE.fullmatch(result.get("id", "")):
        raise ValueError(f"{what}.id is missing or invalid")
    if "tag" in result and "revision" in result:
        raise ValueError(f"{what}: tag and revision are mutually exclusive")
    return result


def describe_selector(selector: dict | None) -> str:
    if not selector:
        return ""
    if selector.get("revision"):
        return f"{selector['id']}@{selector['revision']}"
    return selector["id"] + (f":{selector['tag']}" if selector.get("tag") else "")


def parse_network(value, what: str) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not str(value.get("mode") or ""):
        raise ValueError(f"{what} must be an object with a mode "
                         "(public_internet or deny_all)")
    return dict(value)


def label_value(text: str) -> str:
    """Kibotos 标签值：≤63 字符，首尾是字母或数字。"""
    value = _LABEL_BAD_RE.sub("-", str(text)).strip("-_.")[:63].strip("-_.")
    return value or "x"


def _secret(data: dict, name: str, host: str) -> tuple[str, str]:
    """``name`` / ``name_env`` → (明文值, 环境变量名)。"""
    env = str(data.get(f"{name}_env") or "").strip()
    if env and not _ENV_NAME_RE.fullmatch(env):
        # 不回显：多半是把密钥本身填进了 *_env。
        raise ValueError(f"host {host}: {name}_env must be the name of an "
                         "environment variable")
    return str(data.get(name) or "").strip(), env


@dataclass(kw_only=True)
class KibotosSettings(EphemeralSettings):
    """一台 ``provider: kibotos`` 主机的配置（``hosts.<name>.kibotos``）。

    密钥字段都不进 repr。``*_env`` 在使用时才读环境变量。
    """

    api_url: str = DEFAULT_API_URL
    api_key_value: str = field(default="", repr=False)
    api_key_env: str = ""
    zone: str = ""
    template: dict | None = None
    exec_pack: dict | None = None
    entrypoint: str = DEFAULT_ENTRYPOINT
    user: str = ""
    hub_token: str = field(default="", repr=False)
    tailscale_authkey_value: str = field(default="", repr=False)
    tailscale_authkey_env: str = ""
    git_token_value: str = field(default="", repr=False)
    git_token_env: str = ""
    network: dict | None = None
    cpu_price: float = DEFAULT_CPU_PRICE
    memory_price: float = DEFAULT_MEMORY_PRICE
    disk_price: float = DEFAULT_DISK_PRICE
    free_disk_gib: float = DEFAULT_FREE_DISK_GIB
    min_billed_seconds: int = 1
    ready_timeout: int = 180
    process_start_timeout: int = 30
    curl: str = ""
    kibo: str = ""

    @classmethod
    def from_host(cls, host: str, raw: dict, *, hub_url: str = "") -> "KibotosSettings":
        data = {**DEFAULTS, **(raw or {})}
        where = f"host {host}: kibotos"
        target = str(data.get("hub_url") or hub_url or "").strip().rstrip("/")
        if not target:
            raise ValueError(f"{where}.hub_url is required (the hub has no "
                             "public_url either)")
        resources = {slot: dict(spec) for slot, spec in DEFAULT_RESOURCES.items()}
        for slot, spec in (data.get("resources") or {}).items():
            resources.setdefault(str(slot), dict(DEFAULT_RESOURCES["light"])
                                 ).update(dict(spec or {}))
        action = str(data.get("on_budget_exceeded") or "queue").lower()
        if action not in ("queue", "fail"):
            raise ValueError(f"host {host}: on_budget_exceeded must be queue or fail")
        entrypoint = str(data.get("entrypoint") or "").strip()
        if not entrypoint:
            raise ValueError(f"{where}.entrypoint is empty")
        api_key, api_key_env = _secret(data, "api_key", host)
        ts_key, ts_env = _secret(data, "tailscale_authkey", host)
        git_token, git_env = _secret(data, "git_token", host)
        budget = data.get("monthly_budget_usd")
        settings = cls(
            host=host, enabled=bool(data.get("enabled", True)), hub_url=target,
            resources=resources,
            monthly_budget_usd=None if budget is None else float(budget),
            on_budget_exceeded=action,
            max_task_timeout=parse_duration(data["max_task_timeout"]),
            timeout_grace=parse_duration(data["timeout_grace"]),
            attach_timeout=parse_duration(data["attach_timeout"]),
            launch_cooldown=max(0, parse_duration(data["launch_cooldown"])),
            heartbeat_timeout=parse_duration(data["heartbeat_timeout"]),
            reconcile_interval=parse_duration(data["reconcile_interval"]),
            cleanup_grace=parse_duration(data["cleanup_grace"]),
            api_url=check_url(str(data["api_url"]).strip(), f"{where}.api_url"),
            api_key_value=api_key, api_key_env=api_key_env,
            zone=str(data.get("zone") or "").strip(),
            template=parse_selector(data.get("template"), f"{where}.template"),
            exec_pack=parse_selector(data.get("exec_pack"), f"{where}.exec_pack"),
            entrypoint=entrypoint, user=str(data.get("user") or "").strip(),
            hub_token=str(data.get("hub_token") or ""),
            tailscale_authkey_value=ts_key, tailscale_authkey_env=ts_env,
            git_token_value=git_token, git_token_env=git_env,
            network=parse_network(data.get("network"), f"{where}.network"),
            cpu_price=float(data.get("cpu_price", DEFAULT_CPU_PRICE)),
            memory_price=float(data.get("memory_price", DEFAULT_MEMORY_PRICE)),
            disk_price=float(data.get("disk_price", DEFAULT_DISK_PRICE)),
            free_disk_gib=float(data.get("free_disk_gib", DEFAULT_FREE_DISK_GIB)),
            min_billed_seconds=int(data.get("min_billed_seconds", 1)),
            ready_timeout=parse_duration(data["ready_timeout"]),
            process_start_timeout=parse_duration(data["process_start_timeout"]),
            curl=str(data.get("curl") or ""), kibo=str(data.get("kibo") or ""),
        )
        for slot in resources:
            settings.slot_resources(slot)
        return settings

    # ---- 密钥
    @staticmethod
    def _resolve(value: str, env: str) -> str:
        return value or (os.environ.get(env, "").strip() if env else "")

    @property
    def api_key(self) -> str:
        return self._resolve(self.api_key_value, self.api_key_env)

    @property
    def tailscale_authkey(self) -> str:
        return self._resolve(self.tailscale_authkey_value, self.tailscale_authkey_env)

    @property
    def git_token(self) -> str:
        return self._resolve(self.git_token_value, self.git_token_env)

    # ---- 资源 / 计费
    def slot_resources(self, slot: str) -> tuple[int, float, float]:
        """(vCPU, 内存 GiB, 根盘 GiB)；不合平台要求抛 ValueError。"""
        spec = self.resources.get(slot) or self.resources["light"]
        where = f"host {self.host}: kibotos.resources.{slot}"
        cpu = float(spec["cpu"])
        if cpu < 1 or not cpu.is_integer():
            raise ValueError(f"{where}.cpu must be a whole number of vCPUs (>= 1)")
        memory, disk = memory_gib(spec["memory"]), memory_gib(spec["disk"])
        if memory * 1024 < 128:
            raise ValueError(f"{where}.memory must be at least 128Mi")
        if disk * 1024 < 1:
            raise ValueError(f"{where}.disk must be positive")
        return int(cpu), memory, disk

    def cost(self, seconds: float, vcpu: float, mem_gib: float,
             disk_gib: float = 0.0) -> float:
        billed = max(float(self.min_billed_seconds), float(seconds))
        return billed * (vcpu * self.cpu_price + mem_gib * self.memory_price
                         + max(0.0, disk_gib - self.free_disk_gib) * self.disk_price)


# ------------------------------------------------------------------ 组合请求
def resolve_template(settings: KibotosSettings, section: dict) -> dict:
    template = (parse_selector(section.get("template"), "kibotos.template")
                or settings.template)
    if not template:
        raise ValueError("no kibotos template: set kibotos.template in the "
                         "profile or on the host")
    return template


def resolve_packs(settings: KibotosSettings, section: dict) -> list[dict]:
    """``exec_pack`` 在前，按 id 去重（profile 的 tag / revision 优先），最多 4 个。"""
    raw = section.get("packs") or []
    if not isinstance(raw, list):
        raise ValueError("kibotos.packs must be a list")
    packs: dict[str, dict] = {}
    if section.get("use_exec_pack", True) and settings.exec_pack:
        packs[settings.exec_pack["id"]] = settings.exec_pack
    for index, item in enumerate(raw):
        pack = parse_selector(item, f"kibotos.packs[{index}]")
        if pack is None:
            raise ValueError(f"kibotos.packs[{index}] is empty")
        packs[pack["id"]] = pack
    if len(packs) > MAX_PACKS:
        raise ValueError(f"{len(packs)} kibotos packs requested; a workspace takes "
                         f"at most {MAX_PACKS} (exec_pack included)")
    return list(packs.values())


def workspace_payload(settings: KibotosSettings, job: dict, section: dict,
                      task_timeout: int) -> dict:
    vcpu, memory, disk = settings.slot_resources(job["slot"])
    payload = {
        "template": resolve_template(settings, section),
        "resources": {"vcpus": vcpu, "memory_mib": int(memory * 1024),
                      "disk_mib": int(disk * 1024)},
        # 云端兜底：hub 永久失联时到期自动删除，不会一直计费。
        "timeout": {"seconds": int(task_timeout), "action": "delete"},
        "labels": {
            "managed-by": "calltable",
            "calltable.host": label_value(settings.host),
            "calltable.project": label_value(job["project"]),
            "calltable.slot": label_value(job["slot"]),
            "calltable.job": label_value(job["id"]),
        },
    }
    packs = resolve_packs(settings, section)
    if packs:
        payload["packs"] = packs
    network = (parse_network(section.get("network"), "kibotos.network")
               or settings.network)
    if network:
        payload["network"] = network
    if settings.zone:
        payload["zone"] = settings.zone
    return payload


# ------------------------------------------------------------------ API 层
class KibotosAPI:
    """Kibotos 调用的最小接口；测试注入假实现。"""

    def create_workspace(self, settings: KibotosSettings, payload: dict, *,
                         idempotency_key: str,
                         is_closing: Callable[[], bool] = lambda: False) -> dict:
        raise NotImplementedError

    def wait_workspace(self, settings: KibotosSettings, workspace_id: str, *,
                       statuses: tuple[str, ...], timeout: float,
                       is_closing: Callable[[], bool]) -> dict:
        raise NotImplementedError

    def get_workspace(self, settings: KibotosSettings,
                      workspace_id: str) -> dict | None:
        raise NotImplementedError

    def list_workspaces(self, settings: KibotosSettings, *,
                        labels: dict[str, str]) -> list[dict]:
        """按标签列出；有可用区查不到时抛错（不能当成没有）。"""
        raise NotImplementedError

    def delete_workspace(self, settings: KibotosSettings, workspace_id: str) -> None:
        raise NotImplementedError

    def create_session(self, settings: KibotosSettings, workspace_id: str, *,
                       idempotency_key: str,
                       is_closing: Callable[[], bool] = lambda: False) -> dict:
        raise NotImplementedError

    def start_process(self, settings: KibotosSettings, endpoint: str,
                      credential: str, *, argv: list[str], env: dict[str, str],
                      user: str = "", workdir: str = "",
                      timeout: float = 30.0) -> dict:
        raise NotImplementedError


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """``urllib`` 默认会带着 Authorization 跟随重定向；这里一律当错误。"""

    def redirect_request(self, *args, **kwargs):
        return None


def _definitely_not_sent(exc: BaseException) -> bool:
    """连接都没建立：请求不可能已经生效。"""
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror,
                               ssl.SSLCertVerificationError))


def api_error(action: str, status: int, body: bytes, *,
              maybe_created: bool = False) -> KibotosError:
    """把统一错误包 ``{"error": {...}}`` 变成异常，保留 code 与 request_id。"""
    error: dict = {}
    try:
        data = json.loads(body.decode("utf-8", "replace") or "{}")
        # Connect 的错误体没有外层 error。
        inner = data.get("error", data)
        error = inner if isinstance(inner, dict) else {"message": str(inner)}
    except (ValueError, AttributeError):
        pass
    code = str(error.get("code") or "")
    message = " ".join(str(error.get("message") or "").split())[:300]
    request_id = str(error.get("request_id") or "")
    text = f"{action}: HTTP {status}"
    if code:
        text += f" {code}"
    if message:
        text += f": {message}"
    if request_id:
        text += f" (request_id {request_id})"
    details = error.get("details")
    return KibotosError(text, status=status, code=code,
                        details=details if isinstance(details, dict) else None,
                        maybe_created=maybe_created)


class HttpKibotosAPI(KibotosAPI):
    """默认实现：``urllib`` 控制面 + ``curl`` 数据面。"""

    def __init__(self, *, retry_delays: tuple[float, ...] = RETRY_DELAYS):
        self.retry_delays = retry_delays
        self._opener = urllib.request.build_opener(_NoRedirect)

    # ---- 控制面
    def _request(self, settings: KibotosSettings, action: str, method: str,
                 path: str, *, body: dict | None = None,
                 query: list[tuple[str, str]] | None = None,
                 idempotency_key: str = "",
                 timeout: float = REQUEST_TIMEOUT) -> dict:
        api_key = settings.api_key
        if not api_key:
            raise KibotosError(f"{action}: no API key (set {settings.api_key_env or 'api_key'} "
                               "for the hub process)")
        if not api_key.isascii() or not api_key.isprintable():
            raise KibotosError(f"{action}: the API key contains invalid characters")
        url = settings.api_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Authorization": f"Bearer {api_key}",
                   "Accept": "application/json",
                   "User-Agent": f"calltable/{__version__}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method=method)
        try:
            with self._opener.open(request, timeout=timeout) as resp:
                raw = resp.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as exc:
            with exc:
                try:
                    raw = exc.read(MAX_RESPONSE)
                except (OSError, http.client.HTTPException):
                    raw = b""
            raise api_error(action, exc.code, raw,
                            maybe_created=exc.code >= 500) from None
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", None) or exc
            raise KibotosError(f"{action}: {type(reason).__name__}: {reason}",
                               maybe_created=not _definitely_not_sent(exc)) from None
        if not raw.strip():
            return {}
        try:
            if len(raw) > MAX_RESPONSE:
                raise ValueError("response too large")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError("not an object")
        except ValueError as exc:
            raise KibotosError(f"{action}: unreadable response ({exc})",
                               maybe_created=True) from None
        return result

    def _write(self, settings: KibotosSettings, action: str, path: str, body: dict,
               *, idempotency_key: str, is_closing: Callable[[], bool]) -> dict:
        """POST；结果不明或被限流时用同一个 Idempotency-Key 重试。"""
        ambiguous = False
        for delay in (*self.retry_delays, None):
            try:
                return self._request(settings, action, "POST", path, body=body,
                                     idempotency_key=idempotency_key)
            except KibotosError as exc:
                ambiguous = ambiguous or exc.maybe_created
                again = exc.maybe_created or exc.status == 429 or not exc.status
                if not again or delay is None or is_closing():
                    # 前面某次可能已经生效，哪怕最后一次被明确拒绝。
                    exc.maybe_created = ambiguous
                    raise
                time.sleep(delay)
        raise AssertionError("unreachable")

    def create_workspace(self, settings, payload, *, idempotency_key,
                         is_closing=lambda: False):
        return self._write(settings, "create workspace", "/v1/workspaces", payload,
                           idempotency_key=idempotency_key, is_closing=is_closing)

    @staticmethod
    def _path(workspace_id: str, suffix: str = "") -> str:
        return f"/v1/workspaces/{urllib.parse.quote(workspace_id, safe='')}{suffix}"

    def wait_workspace(self, settings, workspace_id, *, statuses, timeout,
                       is_closing):
        action = f"wait for workspace {workspace_id}"
        deadline = time.monotonic() + timeout
        last = ""
        while True:
            if is_closing():
                raise KibotosError(f"{action}: the hub is shutting down")
            left = deadline - time.monotonic()
            if left <= 0:
                raise KibotosError(f"workspace {workspace_id} was not ready within "
                                   f"{int(timeout)}s{f' ({last})' if last else ''}")
            chunk = max(1, min(WAIT_CHUNK, int(left)))
            query = [("status", status) for status in statuses]
            query.append(("timeout", str(chunk)))
            try:
                return self._request(settings, action, "GET",
                                     self._path(workspace_id, "/wait"), query=query,
                                     timeout=chunk + 15)
            except KibotosError as exc:
                if exc.status == 408:
                    continue
                workspace = exc.details.get("workspace")
                if exc.status == 409 and isinstance(workspace, dict):
                    return workspace
                if exc.status and exc.status < 500 and exc.status != 429:
                    raise
                last = str(exc)
            time.sleep(min(max(self.retry_delays, default=0.0),
                           max(0.0, deadline - time.monotonic())))

    def get_workspace(self, settings, workspace_id):
        try:
            return self._request(settings, f"get workspace {workspace_id}", "GET",
                                 self._path(workspace_id))
        except KibotosError as exc:
            if exc.status == 404:
                return None
            raise

    def list_workspaces(self, settings, *, labels):
        found: list[dict] = []
        incomplete: list[str] = []
        token = ""
        for _ in range(100):
            query = [("limit", "100")]
            query += [(f"label.{key}", value) for key, value in labels.items()]
            if token:
                query.append(("page_token", token))
            page = self._request(settings, "list workspaces", "GET",
                                 "/v1/workspaces", query=query)
            found += [item for item in page.get("data") or []
                      if isinstance(item, dict)]
            incomplete += [str(zone) for zone in page.get("unavailable_zones") or []]
            token = str(page.get("next_page_token") or "")
            if not token:
                break
        else:
            raise KibotosError("list workspaces: too many pages")
        if incomplete and not found:
            raise KibotosError("list workspaces: zones unavailable: "
                               + ", ".join(sorted(set(incomplete)))[:200])
        return found

    def delete_workspace(self, settings, workspace_id):
        try:
            self._request(settings, f"delete workspace {workspace_id}", "DELETE",
                          self._path(workspace_id))
        except KibotosError as exc:
            if exc.status != 404:
                raise

    def create_session(self, settings, workspace_id, *, idempotency_key,
                       is_closing=lambda: False):
        return self._write(settings, f"open session on {workspace_id}",
                           self._path(workspace_id, "/sessions"), {},
                           idempotency_key=idempotency_key, is_closing=is_closing)

    # ---- 数据面
    def start_process(self, settings, endpoint, credential, *, argv, env, user="",
                      workdir="", timeout=30.0):
        """启动进程，收到 ``attached`` 就断开；进程归 Workspace，会继续运行。"""
        action = "start executor"
        try:
            endpoint = check_url(endpoint, "session endpoint")
        except ValueError as exc:
            raise KibotosError(f"{action}: {exc}") from None
        if not credential or not re.fullmatch(r"[\x21-\x7e]+", credential):
            raise KibotosError(f"{action}: the session has no usable credential")
        message: dict = {"argv": list(argv), "environment": dict(env), "pipe": {}}
        if user:
            message["user"] = user
        if workdir:
            message["workingDirectory"] = workdir
        payload = json.dumps(message).encode("utf-8")
        frame = struct.pack(">BI", 0, len(payload)) + payload
        secure = endpoint.startswith("https:")
        # mkdtemp 是 0700；凭据经配置文件给 curl，环境变量（含 token）走 stdin。
        with tempfile.TemporaryDirectory(prefix="calltable-kibotos-",
                                         ignore_cleanup_errors=True) as tmp:
            config, headers = Path(tmp) / "curl.cfg", Path(tmp) / "headers"
            quoted = credential.replace("\\", "\\\\").replace('"', '\\"')
            fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(f'header = "Authorization: Bearer {quoted}"\n'
                             'header = "Content-Type: application/connect+json"\n'
                             'header = "Connect-Protocol-Version: 1"\n'
                             'header = "Expect:"\n')
            command = [
                settings.curl or shutil.which("curl") or "curl",
                "-q", "--http2" if secure else "--http2-prior-knowledge",
                "--proto", "=https" if secure else "=http",
                "--no-buffer", "--silent", "--show-error", "--max-redirs", "0",
                "--max-time", str(int(timeout) + 5), "-D", str(headers),
                "-K", str(config), "-X", "POST", "--data-binary", "@-",
                f"{endpoint}/kibotos.ctrl.v1.ProcessService/Start"]
            with open(Path(tmp) / "stderr", "w+b") as stderr:
                return self._stream(action, command, frame, headers, stderr, timeout)

    def _stream(self, action: str, command: list[str], frame: bytes, headers: Path,
                stderr, timeout: float) -> dict:
        posix = os.name != "nt"
        try:
            proc = subprocess.Popen(command, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=stderr,
                                    start_new_session=posix)
        except OSError as exc:
            raise KibotosError(f"{action}: curl failed to start: {exc}") from None
        events: queue.Queue = queue.Queue()
        reader = threading.Thread(target=_read_frames, args=(proc, frame, events),
                                  daemon=True, name="kibotos-start")
        reader.start()
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    kind, value = events.get(
                        timeout=max(0.0, deadline - time.monotonic()))
                except queue.Empty:
                    raise KibotosError(f"{action}: no confirmation within "
                                       f"{int(timeout)}s") from None
                if kind == "message":
                    if isinstance(value.get("attached"), dict):
                        return value["attached"]
                    if "exited" in value:
                        raise KibotosError(
                            f"{action}: the process exited at once: "
                            f"{json.dumps(value['exited'])[:300]}")
                    continue  # 输出、保活等
                if kind == "end":
                    if value.get("error"):
                        raise api_error(action, 200,
                                        json.dumps(value).encode("utf-8"))
                    raise KibotosError(f"{action}: the stream ended before the "
                                       "process started")
                if kind == "bad":
                    raise KibotosError(f"{action}: {value}")
                # 没有（更多）帧：等 curl 退出，响应头和 stderr 才写完整。
                try:
                    proc.wait(max(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass
                status = _http_status(headers)
                if status and status != 200:
                    raise api_error(action, status, value)
                stderr.seek(0)
                detail = stderr.read(2000).decode("utf-8", "replace").strip()
                raise KibotosError(f"{action}: connection closed before the process "
                                   f"started{f': {detail[:300]}' if detail else ''}")
        finally:
            _kill(proc)
            reader.join(5)
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass


def _kill(proc: subprocess.Popen) -> None:
    if os.name != "nt" and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    proc.kill()
    proc.wait()


def _http_status(headers: Path) -> int:
    """最后一个响应头块的状态码（前面可能有代理的 ``200`` / ``100 Continue``）。"""
    try:
        text = headers.read_text(encoding="latin-1")
    except OSError:
        return 0
    found = re.findall(r"^HTTP/[\d.]+ (\d{3})", text, re.MULTILINE)
    return int(found[-1]) if found else 0


def _read_frames(proc: subprocess.Popen, request: bytes,
                 events: queue.Queue) -> None:
    """后台线程：送出请求帧，再把响应拆成 Connect 帧（1 字节 flag + 4 字节长度）。"""
    try:
        try:
            proc.stdin.write(request)
            proc.stdin.close()
        except OSError:
            pass  # curl 先退出了；原因在响应头 / stderr 里
        while True:
            head = proc.stdout.read(5)
            if len(head) < 5 or head[0] == 0x7B:  # "{"：不是帧，是 JSON 错误体
                events.put(("eof", head + proc.stdout.read(MAX_RESPONSE)))
                return
            flag, size = struct.unpack(">BI", head)
            if flag & ~2:
                # 非 200 的响应体可以是任意内容（例如网关的 HTML 错误页）。
                events.put(("eof", head + proc.stdout.read(MAX_RESPONSE)))
                return
            if size > MAX_FRAME:
                events.put(("bad", f"oversized frame ({size} bytes)"))
                return
            data = proc.stdout.read(size)
            if len(data) < size:
                events.put(("eof", b""))
                return
            try:
                value = json.loads(data or b"{}")
                if not isinstance(value, dict):
                    raise ValueError
            except ValueError:
                events.put(("bad", "unreadable frame"))
                return
            events.put(("end" if flag & 2 else "message", value))
            if flag & 2:
                return
    except (OSError, ValueError):
        events.put(("eof", b""))


# ------------------------------------------------------------------ 诊断
def workspace_detail(workspace: dict) -> str:
    """Workspace 为什么不在了：状态、失败码、停机原因、内存与存储观测。"""
    parts = [f"status={workspace.get('status') or 'unknown'}"]
    failure = workspace.get("failure") or {}
    if failure:
        parts.append(f"failure={failure.get('code') or 'unknown'}"
                     + (f": {failure['message']}" if failure.get("message") else ""))
    stop = workspace.get("last_stop") or {}
    if stop:
        parts.append(f"stopped by {stop.get('cause') or 'unknown'}"
                     + (f": {stop['message']}" if stop.get("message") else ""))
    guest = workspace.get("guest_observation") or {}
    if guest.get("memory_kill_count"):
        parts.append(f"out of memory: {guest['memory_kill_count']} process(es) killed")
    if guest.get("memory_condition") == "saturated":
        parts.append("memory saturated")
    storage = [str(item.get("target") or item.get("volume_id") or "disk")
               for item in workspace.get("storage_observations") or []
               if isinstance(item, dict)]
    if storage:
        parts.append(f"storage problem on {', '.join(storage)}")
    return "; ".join(" ".join(part.split()) for part in parts)[:480]


# ------------------------------------------------------------------ driver
class KibotosDriver(EphemeralDriver):
    provider_name = PROVIDER
    display_name = "Kibotos"
    label = "kibotos"
    execution_label = "kibotos workspace"
    retry_cancel = True
    can_find = True

    def __init__(self, api: KibotosAPI | None = None):
        self.api = api or HttpKibotosAPI()

    @staticmethod
    def _section(profile) -> dict:
        return profile.kibotos if profile else {}

    def parse_settings(self, host, raw, *, hub_url):
        return KibotosSettings.from_host(host, raw, hub_url=hub_url)

    def launch_spec(self, settings, job, profile):
        # 拼一遍请求：配置有错就在建任何东西之前报出来。
        payload = workspace_payload(settings, job, self._section(profile), 60)
        vcpu, memory, disk = settings.slot_resources(job["slot"])
        return LaunchSpec(describe_selector(payload["template"]), vcpu, memory, disk)

    def launch(self, settings, job, profile, *, env, task_timeout, on_created,
               is_closing):
        section = self._section(profile)
        workspace = self.api.create_workspace(
            settings, workspace_payload(settings, job, section, task_timeout),
            idempotency_key=f"ct-ws-{job['id']}", is_closing=is_closing)
        workspace_id = str(workspace.get("id") or "")
        if not workspace_id:
            raise KibotosError("create workspace: the response has no id",
                               maybe_created=True)
        on_created(workspace_id)
        if workspace.get("status") != "available":
            workspace = self.api.wait_workspace(
                settings, workspace_id, statuses=("available", "failed"),
                timeout=settings.ready_timeout, is_closing=is_closing)
        if workspace.get("status") != "available":
            raise KibotosError(f"workspace {workspace_id} did not start: "
                               f"{workspace_detail(workspace)}")
        session = self.api.create_session(
            settings, workspace_id, idempotency_key=f"ct-sess-{job['id']}",
            is_closing=is_closing)
        self.api.start_process(
            settings, str(session.get("endpoint") or ""),
            str(session.get("credential") or ""), argv=[settings.entrypoint],
            env=env, user=str(section.get("user") or settings.user),
            timeout=settings.process_start_timeout)
        return workspace_id

    def describe(self, settings, execution):
        workspace = self.api.get_workspace(settings, execution)
        if workspace is None:
            return ExecutionStatus(True, "workspace no longer exists")
        status = workspace.get("status")
        if status in ("deleting", "deleted"):
            return ExecutionStatus(True, workspace_detail(workspace))
        if status in ("stopping", "stopped", "failed"):
            # 停机不等于停止计费：根盘还在，必须删。
            return ExecutionStatus(True, workspace_detail(workspace),
                                   needs_cleanup=True)
        return ExecutionStatus(False)

    def cancel(self, settings, execution):
        self.api.delete_workspace(settings, execution)

    def find_execution(self, settings, job_id):
        for workspace in self.api.list_workspaces(
                settings, labels={"calltable.job": label_value(job_id)}):
            if (workspace.get("id")
                    and workspace.get("status") not in ("deleting", "deleted")):
                return str(workspace["id"])
        return ""

    def git_relay(self, settings, profile):
        section = self._section(profile)
        relay = GitRelay.from_profile(section, section=PROVIDER)
        if relay is None:
            return None
        raw = section["git"]
        token, env = _secret(raw, "token", settings.host)
        if token or env:
            relay.token = settings._resolve(token, env)
        elif "token" not in raw and "token_env" not in raw:
            relay.token = settings.git_token
        return relay

    def extra_launch_env(self, settings, job, profile, *, relay, hub_token):
        env = {"CALLTABLE_TOKEN": settings.hub_token or hub_token}
        if settings.tailscale_authkey:
            env["TS_AUTHKEY"] = settings.tailscale_authkey
        if relay is not None and relay.token:
            env["CALLTABLE_GIT_TOKEN"] = relay.token
        return env

    def summary_extra(self, settings):
        return {"zone": settings.zone, "api_url": settings.api_url,
                "template": describe_selector(settings.template)}


def create_provider(hub, api: KibotosAPI | None = None) -> EphemeralProvisioner:
    provisioner = EphemeralProvisioner(hub, KibotosDriver(api))
    if api is None:
        for host, settings in provisioner.settings.items():
            if not settings.enabled:
                continue
            if not settings.api_key:
                hub.warn(f"kibotos host {host}: no API key (set "
                         f"{settings.api_key_env or 'api_key'}); launches will fail")
            if not shutil.which(settings.curl or "curl"):
                hub.warn(f"kibotos host {host}: curl not found; it is needed to "
                         "start executors")
    return provisioner
