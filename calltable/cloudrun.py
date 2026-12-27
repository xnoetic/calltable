"""Cloud Run provider：把 Cloud Run jobs 当成一台按需拉起的 calltable 主机。

模型
----
* 配置里 ``provider: "cloudrun"`` 的主机没有常驻执行器。hub 的 provider
  线程每轮调用 :class:`Provisioner`，在**同一套** slot / 锁规则下替这台主机 claim
  任务（worker 先写成 ``pending:<id>`` 占位），然后执行一次 Cloud Run job
  execution，把任务 id 通过环境变量传进去。
* 容器里跑 ``calltable exec --once --job-id <id>``：通过
  ``POST /api/exec/jobs/<id>/attach`` 认领这条预留任务，之后与普通执行器完全
  一样（拉 bundle、跑命令、传日志/产物、上报终态），跑完即退出，容器回收。
* 每个 (项目, slot) 对应一个 Cloud Run job 定义（镜像按项目配置，CPU/内存按
  slot 档位），``maxRetries=0``：calltable 已经记过终态的任务不能被 Cloud Run
  再跑一遍。
* 对账：execution 结束但任务还在 running → 记 error；任务已终结但 execution
  还在跑 → 取消 execution；拉起后 ``attach_timeout`` 内没人认领 → 取消并记
  error；认领后超过 ``heartbeat_timeout`` 没心跳 → 同上。
* 溢出组：这台主机排在主机组最后时，组任务只有在项目写了
  ``<project>@<这台主机>`` profile 时才会溢出过来（见 ``Hub.create_job``）。
  还没有执行器 attach 就失败（拉起报错、execution 提前结束、attach 超时、
  ``pending:`` 占位超时）的组任务放回队列、去掉这台主机，由其余成员领取；
  之后 ``launch_cooldown`` 内不再为这台主机预留新任务（只有真的放回了
  队列才冷却；只发给这台主机的任务失败照旧记 error，不触发冷却）。
* 花费封顶：按 execution 的存活时间 × (vCPU 单价 × vCPU + 内存单价 × GiB) 估算
  本自然月（UTC）花费，最少按 60 秒计；达到 ``monthly_budget_usd`` 后不再拉起
  新 execution，任务继续排队（``on_budget_exceeded: "queue"``，默认）或直接
  失败（``"fail"``）。这是保守的上限估算，不读真实账单、也不扣免费额度。

只用标准库：对 Cloud Run 的调用通过 ``gcloud`` 命令行完成（hub 所在机器上的
ADC / 服务账号身份），测试里替换成假的 :class:`CloudRunAPI`。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime

# 这些名字搬到了 gitrelay / provider；老的导入路径继续可用。要打桩请直接
# patch 定义所在的模块。
from .gitrelay import (  # noqa: F401
    _SECRET_NAME_RE, BAKED_MIRROR_ROOT, GIT_CLEANUP_BATCH, GIT_CLEANUP_MAX_AGE,
    GIT_CLEANUP_RETRY, GIT_DELETE_TIMEOUT, GIT_LS_REMOTE_TIMEOUT,
    GIT_PUSH_TIMEOUT, PRIVATE, PUBLIC, UNCHECKED, UNKNOWN, VISIBILITY_TIMEOUT,
    VISIBILITY_TTL, VISIBILITY_UNKNOWN_TTL, GitRelay, ProviderError,
    anonymous_ls_remote, is_http_url, is_local_url, job_git_prefix, redact_url,
    repo_identity, repo_visibility, run_bounded, run_git, url_kind)
from .provider import (EphemeralDriver, EphemeralProvisioner,  # noqa: F401
                       EphemeralSettings, ExecutionStatus, LaunchSpec,
                       memory_gib, month_start)
from .util import now, parse_duration  # noqa: F401

PROVIDER = "cloudrun"

#: us-central1 Tier 1 默认单价（USD，https://cloud.google.com/run/pricing，
#: jobs / instance-based billing）。别的区域在 host 配置里覆盖。
DEFAULT_CPU_PRICE = 0.000018      # per vCPU-second
DEFAULT_MEMORY_PRICE = 0.000002   # per GiB-second
#: Cloud Run jobs 计费的最小时长。
MIN_BILLED_SECONDS = 60

#: slot 档位默认资源：light 适合单元测试，heavy 是 Cloud Run jobs 的上限附近
#: （8 vCPU / 32 GiB），给大型项目的全量构建和集成测试用。
DEFAULT_RESOURCES = {
    "light": {"cpu": 2, "memory": "8Gi"},
    "heavy": {"cpu": 8, "memory": "32Gi"},
}

DEFAULTS = {
    "region": "us-central1",
    "monthly_budget_usd": 120.0,
    "on_budget_exceeded": "queue",
    "max_task_timeout": "3h",
    "timeout_grace": "5m",
    "attach_timeout": "15m",
    "launch_cooldown": "5m",
    "heartbeat_timeout": "15m",
    "reconcile_interval": "60s",
    "job_prefix": "ct",
    "repository": "calltable",
    "hub_token_secret": "calltable-hub-token",
    "tailscale_authkey_secret": "calltable-tailscale-authkey",
}


class CloudRunError(ProviderError):
    pass


def sanitize_name(text: str, limit: int = 63) -> str:
    """Cloud Run 资源名：小写字母开头，只含 ``[a-z0-9-]``，≤63 字符。"""
    name = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    name = re.sub(r"-{2,}", "-", name)
    if not name or not name[0].isalpha():
        name = "x-" + name
    return name[:limit].rstrip("-")


@dataclass(kw_only=True)
class CloudRunSettings(EphemeralSettings):
    """一台 ``provider: cloudrun`` 主机的配置（``hosts.<name>.cloudrun``）。"""

    project: str
    region: str
    service_account: str = ""
    registry: str = ""
    job_prefix: str = "ct"
    cpu_price: float = DEFAULT_CPU_PRICE
    memory_price: float = DEFAULT_MEMORY_PRICE
    hub_token_secret: str = "calltable-hub-token"
    tailscale_authkey_secret: str = "calltable-tailscale-authkey"
    #: profile ``cloudrun.git`` 没写 ``token_secret`` 键时用的默认 secret 名
    #: （多个项目共用一个只读 token）。
    git_token_secret: str = ""
    #: hub 机器上的 gcloud 可执行文件（默认在 PATH 里找）。
    gcloud: str = ""

    @classmethod
    def from_host(cls, host: str, raw: dict, *, hub_url: str = "") -> "CloudRunSettings":
        data = dict(DEFAULTS)
        data.update(raw or {})
        project = str(data.get("project") or "").strip()
        if not project:
            raise ValueError(f"host {host}: cloudrun.project is required")
        region = str(data.get("region") or DEFAULTS["region"]).strip()
        resources = {slot: dict(spec) for slot, spec in DEFAULT_RESOURCES.items()}
        for slot, spec in (data.get("resources") or {}).items():
            resources.setdefault(str(slot), {}).update(dict(spec or {}))
        action = str(data.get("on_budget_exceeded") or "queue").lower()
        if action not in ("queue", "fail"):
            raise ValueError(f"host {host}: on_budget_exceeded must be queue or fail")
        git_token_secret = str(data.get("git_token_secret") or "").strip()
        if git_token_secret and not _SECRET_NAME_RE.fullmatch(git_token_secret):
            raise ValueError(f"host {host}: git_token_secret {git_token_secret!r} "
                             "is not a valid Secret Manager secret name")
        repository = str(data.get("repository") or DEFAULTS["repository"])
        registry = str(data.get("registry") or
                       f"{region}-docker.pkg.dev/{project}/{repository}")
        return cls(
            host=host, project=project, region=region,
            service_account=str(data.get("service_account") or ""),
            registry=registry.rstrip("/"),
            hub_url=str(data.get("hub_url") or hub_url or "").rstrip("/"),
            job_prefix=sanitize_name(str(data.get("job_prefix") or "ct"), 20),
            resources=resources,
            monthly_budget_usd=(None if data.get("monthly_budget_usd") is None
                                else float(data["monthly_budget_usd"])),
            on_budget_exceeded=action,
            cpu_price=float(data.get("cpu_price", DEFAULT_CPU_PRICE)),
            memory_price=float(data.get("memory_price", DEFAULT_MEMORY_PRICE)),
            max_task_timeout=parse_duration(data.get("max_task_timeout")),
            timeout_grace=parse_duration(data.get("timeout_grace")),
            attach_timeout=parse_duration(data.get("attach_timeout")),
            launch_cooldown=max(0, parse_duration(data.get("launch_cooldown"))),
            heartbeat_timeout=parse_duration(data.get("heartbeat_timeout")),
            reconcile_interval=parse_duration(data.get("reconcile_interval")),
            hub_token_secret=str(data.get("hub_token_secret")),
            tailscale_authkey_secret=str(data.get("tailscale_authkey_secret")),
            git_token_secret=git_token_secret,
            enabled=bool(data.get("enabled", True)),
            gcloud=str(data.get("gcloud") or ""),
        )

    # ---- 资源 / 命名
    def slot_resources(self, slot: str) -> tuple[float, float]:
        spec = self.resources.get(slot) or self.resources.get("light") or {}
        return float(spec.get("cpu", 2)), memory_gib(spec.get("memory", "8Gi"))

    def job_name(self, project: str, slot: str) -> str:
        return sanitize_name(f"{self.job_prefix}-{project}-{slot}")

    def cost(self, seconds: float, vcpu: float, mem_gib: float,
             disk_gib: float = 0.0) -> float:
        billed = max(float(MIN_BILLED_SECONDS), float(seconds))
        return billed * (vcpu * self.cpu_price + mem_gib * self.memory_price)


def project_image(settings: CloudRunSettings, project: str,
                  profile_cloudrun: dict | None) -> str:
    """项目镜像：profile ``cloudrun.image`` 优先，否则 ``<registry>/<project>:latest``。"""
    image = str((profile_cloudrun or {}).get("image") or "").strip()
    if image:
        return image
    return f"{settings.registry}/{sanitize_name(project)}:latest"


# ------------------------------------------------------------------ API 层
class CloudRunAPI:
    """Cloud Run 调用的最小接口；默认实现走 ``gcloud``。"""

    def run_job(self, settings: CloudRunSettings, job_name: str, *,
                env: dict[str, str], task_timeout: int) -> str:
        raise NotImplementedError

    def describe_execution(self, settings: CloudRunSettings,
                           execution: str) -> dict:
        raise NotImplementedError

    def cancel_execution(self, settings: CloudRunSettings, execution: str) -> None:
        raise NotImplementedError


class GcloudCloudRunAPI(CloudRunAPI):
    """用 hub 机器上的 ``gcloud``（ADC 或服务账号登录）调用 Cloud Run Admin API。"""

    def __init__(self, gcloud: str | None = None, timeout: float = 120):
        self.gcloud = gcloud or shutil.which("gcloud") or "gcloud"
        self.timeout = timeout

    def _run(self, settings: CloudRunSettings, args: list[str], *,
             with_stderr: bool = False) -> str:
        binary = settings.gcloud or self.gcloud
        try:
            proc = subprocess.run([binary, *args], capture_output=True,
                                  text=True, timeout=self.timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise CloudRunError(f"gcloud failed to start: {exc}") from exc
        if proc.returncode != 0:
            raise CloudRunError(
                f"gcloud {' '.join(args[:4])} exited {proc.returncode}: "
                f"{(proc.stderr or proc.stdout).strip()[:500]}")
        if with_stderr:
            return (proc.stdout or "") + "\n" + (proc.stderr or "")
        return proc.stdout

    def run_job(self, settings, job_name, *, env, task_timeout):
        args = ["run", "jobs", "execute", job_name,
                f"--project={settings.project}", f"--region={settings.region}",
                "--async", f"--task-timeout={int(task_timeout)}s",
                "--format=json"]
        if env:
            args.append("--update-env-vars=" + ",".join(
                f"{key}={value}" for key, value in sorted(env.items())))
        out = self._run(settings, args, with_stderr=True)
        data = {}
        start = out.find("{")
        if start >= 0:
            try:
                data, _ = json.JSONDecoder().raw_decode(out[start:])
            except ValueError:
                data = {}
        name = (data.get("metadata") or {}).get("name") or data.get("name") or ""
        if not name:
            match = re.search(r"[Ee]xecution \[?([a-z0-9-]+)\]?", out or "")
            name = match.group(1) if match else ""
        if not name:
            raise CloudRunError(f"could not parse execution name from: {out[:300]}")
        return name.rsplit("/", 1)[-1]

    def describe_execution(self, settings, execution):
        out = self._run(settings, ["run", "jobs", "executions", "describe", execution,
                         f"--project={settings.project}",
                         f"--region={settings.region}", "--format=json"])
        return json.loads(out or "{}")

    def cancel_execution(self, settings, execution):
        self._run(settings, ["run", "jobs", "executions", "cancel", execution,
                   f"--project={settings.project}", f"--region={settings.region}",
                   "--quiet"])


def execution_finished(info: dict) -> tuple[bool, str]:
    """从 execution 描述里判断是否结束；返回 (结束, 状态说明)。"""
    status = info.get("status") or {}
    if status.get("completionTime"):
        succeeded = int(status.get("succeededCount") or 0)
        failed = int(status.get("failedCount") or 0)
        cancelled = int(status.get("cancelledCount") or 0)
        return True, (f"succeeded={succeeded} failed={failed} "
                      f"cancelled={cancelled}")
    for condition in status.get("conditions") or []:
        if (condition.get("type") == "Completed"
                and condition.get("status") in ("True", "False")):
            return True, str(condition.get("reason") or condition.get("message")
                             or "completed")
    return False, ""


def parse_rfc3339(value: str | None) -> float | None:
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    text = re.sub(r"\.(\d{6})\d+", r".\1", text)
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


# ------------------------------------------------------------------ driver
class CloudRunDriver(EphemeralDriver):
    """Cloud Run jobs。凭据由 Secret Manager 挂在 job 定义上，hub 不传。"""

    provider_name = PROVIDER
    display_name = "Cloud Run"
    label = "cloud run"
    execution_label = "cloud run execution"

    def __init__(self, api: CloudRunAPI | None = None):
        self.api = api or GcloudCloudRunAPI()

    def parse_settings(self, host, raw, *, hub_url):
        return CloudRunSettings.from_host(host, raw, hub_url=hub_url)

    def launch_spec(self, settings, job, profile):
        vcpu, mem = settings.slot_resources(job["slot"])
        return LaunchSpec(settings.job_name(job["project"], job["slot"]), vcpu, mem)

    def launch(self, settings, job, profile, *, env, task_timeout, on_created,
               is_closing):
        return self.api.run_job(
            settings, settings.job_name(job["project"], job["slot"]), env=env,
            task_timeout=task_timeout)

    def describe(self, settings, execution):
        info = self.api.describe_execution(settings, execution)
        finished, detail = execution_finished(info)
        return ExecutionStatus(finished, detail, parse_rfc3339(
            (info.get("status") or {}).get("completionTime")))

    def cancel(self, settings, execution):
        self.api.cancel_execution(settings, execution)

    def git_relay(self, settings, profile):
        return GitRelay.from_profile(profile.cloudrun if profile else None)

    def summary_extra(self, settings):
        return {"project": settings.project, "region": settings.region}


class Provisioner(EphemeralProvisioner):
    """Cloud Run 的编排入口（通用状态机 + :class:`CloudRunDriver`）。"""

    def __init__(self, hub, api: CloudRunAPI | None = None):
        super().__init__(hub, CloudRunDriver(api))

    @property
    def api(self) -> CloudRunAPI:
        return self.driver.api


def create_provider(hub, api: CloudRunAPI | None = None) -> Provisioner:
    return Provisioner(hub, api)
