"""按需 provider 的通用层：主机没有常驻执行器，由 hub 按任务拉起。

分工
----
* :class:`EphemeralProvisioner` 是与厂商无关的状态机：预留任务、封顶、拉起、
  对账、冷却、放回队列、清理临时 git ref；
* :class:`EphemeralDriver` 是每家云的最小驱动：解析配置、建实例、查实例、删实例；
* :class:`ProviderManager` 按 ``hosts.<name>.provider`` 加载用到的 provider，
  每个 provider 一条线程，互不拖累，也不拖累 janitor。

``cloud_executions`` 的状态
---------------------------
``launching`` → （``creating``）→ ``launched`` → ``attached`` → ``ended`` /
``cancelled`` / ``failed``。``creating`` 表示实例已经建出来、名字已经落盘，但
执行器还没启动。``cleanup`` 表示任务这边已经了结，云端实例还没确认删掉：记录
不关闭（继续计入估算花费），每轮重试删除。

``on_created`` 是「建出来就落盘」的约定：分多步拉起的 driver 拿到实例名的第一
时间必须回调，之后任何一步失败、hub 崩溃重启，对账都能凭它把实例删掉。
"""

from __future__ import annotations

import importlib
import re
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

from .db import (ALREADY_ATTACHED, PENDING_WORKER_PREFIX, QUEUED, REQUEUED,
                 RUNNING, TERMINAL)
from .gitrelay import GitRelay, GitRelayManager, ProviderError
from .util import (ON_DEMAND_STATUS_COOLING_DOWN, ON_DEMAND_STATUS_DISABLED,
                   ON_DEMAND_STATUS_OVER_BUDGET, ON_DEMAND_STATUS_READY, now)

__all__ = ["DRIVER_MODULES", "EphemeralDriver", "EphemeralProvisioner",
           "EphemeralSettings", "ExecutionStatus", "LaunchSpec", "Provider",
           "ProviderError", "ProviderManager", "memory_gib", "month_start"]

#: provider 名 → 实现模块。模块要有 ``create_provider(hub, api=None)``。只有配置里
#: 用到的才导入；与 ``config.EPHEMERAL_PROVIDERS`` 保持一致（有测试）。
DRIVER_MODULES = {
    "cloudrun": "calltable.cloudrun",
    "kibotos": "calltable.kibotos",
}

#: 云端实例还没确认删掉的记录状态（见模块说明）。
STATE_CLEANUP = "cleanup"


_MEMORY_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(gi|g|mi|m)?\s*$", re.IGNORECASE)


def memory_gib(text: str | int | float) -> float:
    """``"32Gi"`` / ``"512Mi"`` / ``8`` (GiB) → GiB。"""
    if isinstance(text, (int, float)):
        return float(text)
    match = _MEMORY_RE.match(str(text))
    if not match:
        raise ValueError(f"bad memory size {text!r} (use e.g. 8Gi, 512Mi)")
    value = float(match.group(1))
    unit = (match.group(2) or "gi").lower()
    if unit in ("mi", "m"):
        return value / 1024.0
    return value


def month_start(ts: float) -> float:
    """``ts`` 所在自然月（UTC）的起点。"""
    moment = datetime.fromtimestamp(ts, tz=timezone.utc)
    return moment.replace(day=1, hour=0, minute=0, second=0,
                          microsecond=0).timestamp()


# ------------------------------------------------------------------ 契约
class Provider(Protocol):
    """hub 对一类非常驻主机的全部要求。"""

    provider_name: str
    display_name: str
    settings: dict

    @property
    def hosts(self) -> list[str]: ...
    def tick(self) -> None: ...
    def host_state(self, host: str, at: float | None = None) -> dict: ...
    def status(self, host: str, at: float | None = None) -> str: ...
    def available(self, host: str) -> bool: ...
    def summary(self) -> dict[str, dict]: ...


@dataclass(kw_only=True)
class EphemeralSettings:
    """一次性主机的公共配置；各 provider 继承后加自己的字段。"""

    host: str
    enabled: bool = True
    hub_url: str = ""
    resources: dict = field(default_factory=dict)
    #: ``None`` 表示不封顶。
    monthly_budget_usd: float | None = 120.0
    on_budget_exceeded: str = "queue"
    max_task_timeout: int = 3 * 3600
    timeout_grace: int = 300
    attach_timeout: int = 900
    #: 拉起失败 / 没人 attach 之后，这么久（秒）不再为这台主机预留新任务；0 关闭。
    launch_cooldown: int = 300
    heartbeat_timeout: int = 900
    reconcile_interval: int = 60
    #: 任务终结后等多久才删云端实例；``None`` 表示沿用 ``timeout_grace``。
    cleanup_grace: int | None = None

    def task_timeout(self, job_timeout: int | None) -> int:
        wanted = int(job_timeout or self.max_task_timeout) + self.timeout_grace
        return max(60, min(wanted, self.max_task_timeout))

    def cleanup_delay(self) -> int:
        return (self.timeout_grace if self.cleanup_grace is None
                else self.cleanup_grace)

    def over_budget(self, spend: float) -> bool:
        return (self.monthly_budget_usd is not None
                and spend >= self.monthly_budget_usd)

    def cost(self, seconds: float, vcpu: float, mem_gib: float,
             disk_gib: float = 0.0) -> float:
        raise NotImplementedError


@dataclass(frozen=True)
class ExecutionStatus:
    finished: bool
    detail: str = ""
    ended_at: float | None = None
    #: 执行器已经不在了，但实例还占着资源（例如停机后根盘仍计费），需要删除。
    needs_cleanup: bool = False


@dataclass(frozen=True)
class LaunchSpec:
    cloud_job: str
    vcpu: float
    memory_gib: float
    disk_gib: float = 0.0


class EphemeralDriver:
    """一家云的最小驱动。所有方法都可能很慢，只在 provider 自己的线程里调用。"""

    provider_name = ""
    display_name = ""
    #: 出现在任务 error 里的叫法，例如 ``cloud run`` / ``cloud run execution``。
    label = ""
    execution_label = ""
    #: 删除失败时是否保留记录继续重试。为假时记一条日志就关闭记录。
    retry_cancel = False
    #: 能否按任务 id 找回没来得及落盘的实例（:meth:`find_execution`）。
    can_find = False

    def parse_settings(self, host: str, raw: dict, *,
                       hub_url: str) -> EphemeralSettings:
        raise NotImplementedError

    def launch_spec(self, settings, job: dict, profile) -> LaunchSpec:
        raise NotImplementedError

    def launch(self, settings, job: dict, profile, *, env: dict[str, str],
               task_timeout: int, on_created: Callable[[str], None],
               is_closing: Callable[[], bool]) -> str:
        """拉起并返回实例名。

        分多步的实现必须在实例建出来后立刻调 ``on_created``；之后失败直接抛错，
        实例由调用方删除。建实例的请求结果不明时抛 ``maybe_created=True`` 的
        :class:`ProviderError`。
        """
        raise NotImplementedError

    def describe(self, settings, execution: str) -> ExecutionStatus:
        raise NotImplementedError

    def cancel(self, settings, execution: str) -> None:
        """停掉并删除实例；实例已经不在也算成功。"""
        raise NotImplementedError

    def find_execution(self, settings, job_id: str) -> str:
        """按任务 id 找实例；确认没有返回空串，查不清楚抛错。"""
        return ""

    def git_relay(self, settings, profile) -> GitRelay | None:
        return None

    def extra_launch_env(self, settings, job: dict, profile, *,
                         relay: GitRelay | None, hub_token: str) -> dict[str, str]:
        return {}

    def summary_extra(self, settings) -> dict:
        """附加到 ``summary()`` 的厂商信息；不得包含任何密钥。"""
        return {}


# ------------------------------------------------------------------ 编排
class EphemeralProvisioner(GitRelayManager):
    """hub 侧：为一类按需主机拉起、对账、封顶云端实例。"""

    def __init__(self, hub, driver: EphemeralDriver):
        super().__init__(hub)
        self.driver = driver
        self.provider_name = driver.provider_name
        self.display_name = driver.display_name
        self.log_tag = driver.provider_name
        self._lock = threading.Lock()
        self._last_reconcile: dict[str, float] = {}
        self._budget_warned: dict[str, float] = {}
        #: 主机 → (冷却截止时间, 原因)：拉起失败 / 没人 attach 之后暂停预留。
        self._cooldowns: dict[str, tuple[float, str]] = {}
        self.settings: dict[str, EphemeralSettings] = {}
        for name, spec in hub.config.hosts.items():
            if spec.provider != self.provider_name:
                continue
            try:
                self.settings[name] = driver.parse_settings(
                    name, spec.provider_config, hub_url=hub.config.public_url)
            except ValueError as exc:
                hub.warn(f"{self.provider_name} host {name} disabled: {exc}")

    def _log(self, message: str) -> None:
        print(f"[{self.log_tag}] {message}", flush=True)

    @property
    def hosts(self) -> list[str]:
        return list(self.settings)

    def host_state(self, host: str, at: float | None = None) -> dict:
        """按需主机在 ``at`` 时刻的状态与预算/冷却摘要（一次计算，保持字段一致）。"""
        current = now() if at is None else at
        settings = self.settings.get(host)
        if settings is None:
            return {
                "status": ON_DEMAND_STATUS_DISABLED,
                "month_spend_usd": 0.0,
                "monthly_budget_usd": 0.0,
                "on_budget_exceeded": "queue",
                "cooling_down": False,
                "cooldown_until": None,
                "cooldown_reason": "",
            }
        spend = self.month_spend(host, current)
        until, reason = self._cooldowns.get(host, (0.0, ""))
        cooling = until > current
        if not settings.enabled:
            status = ON_DEMAND_STATUS_DISABLED
        elif cooling:
            status = ON_DEMAND_STATUS_COOLING_DOWN
        elif settings.over_budget(spend):
            status = ON_DEMAND_STATUS_OVER_BUDGET
        else:
            status = ON_DEMAND_STATUS_READY
        return {
            "status": status,
            "month_spend_usd": spend,
            "monthly_budget_usd": settings.monthly_budget_usd,
            "on_budget_exceeded": settings.on_budget_exceeded,
            "cooling_down": cooling,
            "cooldown_until": until if cooling else None,
            "cooldown_reason": reason if cooling else "",
        }

    def status(self, host: str, at: float | None = None) -> str:
        """按需主机现在处于什么状态。

        ``ready``：可以接任务；``over_budget``：本月估算花费到了上限，
        下月 1 日（UTC）恢复；``cooling_down``：拉起失败后的冷却期；
        ``disabled``：配置里关掉了。看板、``ct hosts`` 与 ``ct doctor`` 用这个结果，
        不再把按需主机简单显示成离线。
        """
        return self.host_state(host, at)["status"]

    def available(self, host: str) -> bool:
        """这台按需主机现在能不能接任务。

        它没有常驻执行器，``last_seen`` 只在预留任务时刷新；看板和 ``ct hosts``
        的「可用」用这个结果，调度仍按 ``last_seen``。
        """
        return self.status(host) == ON_DEMAND_STATUS_READY

    # ---- 花费
    def month_spend(self, host: str, at: float | None = None) -> float:
        settings = self.settings[host]
        at = at or now()
        start = month_start(at)
        total = 0.0
        for row in self.store.cloud_executions(since=start):
            if row["host"] != host:
                continue
            begin = max(float(row["launched"]), start)
            end = float(row["ended"]) if row["ended"] else at
            if end < start:
                continue
            total += settings.cost(end - begin, row["vcpu"], row["memory_gib"],
                                   row["disk_gib"])
        return round(total, 4)

    def summary(self) -> dict:
        result = {}
        at = now()
        rows = self.store.cloud_executions(active_only=True)
        for host, settings in self.settings.items():
            active = [row for row in rows if row["host"] == host]
            state = self.host_state(host, at=at)
            spend = state["month_spend_usd"]
            result[host] = {
                **self.driver.summary_extra(settings),
                "enabled": settings.enabled,
                "status": state["status"],
                "month_start": month_start(at),
                "month_spend_usd": spend,
                "monthly_budget_usd": settings.monthly_budget_usd,
                "over_budget": settings.over_budget(spend),
                "on_budget_exceeded": settings.on_budget_exceeded,
                "active_executions": len(active),
                "executions": active,
                "launch_cooldown": settings.launch_cooldown,
                "cooling_down": state["cooling_down"],
                "cooldown_until": state["cooldown_until"],
                "cooldown_reason": state["cooldown_reason"],
            }
        return result

    # ---- 主循环
    def _closing(self) -> bool:
        """hub 正在关闭：这一轮不再发起新的云端调用，剩下的留给下次启动。"""
        return self.hub.stopping

    def tick(self) -> None:
        with self._lock:
            for host, settings in self.settings.items():
                if self._closing():
                    return
                try:
                    self._reconcile(host, settings)
                except Exception as exc:  # pragma: no cover - 兜底
                    self._log(f"reconcile {host}: {type(exc).__name__}: {exc}")
                if not settings.enabled:
                    continue
                try:
                    self._provision(host, settings)
                except Exception as exc:  # pragma: no cover - 兜底
                    self._log(f"provision {host}: {type(exc).__name__}: {exc}")

    def _provision(self, host: str, settings: EphemeralSettings) -> None:
        if self._cooling_down(host):
            return
        if not self._has_queued(host):
            return
        spend = self.month_spend(host)
        if settings.over_budget(spend):
            self._over_budget(host, settings, spend)
            return
        while True:
            # 关闭检查必须在 claim 之前：claim 之后不拉起，任务会带着 pending:
            # 占位一直等到 attach 超时。
            if self._closing():
                return
            # 让 hub 的 claim 认为这台主机「在线」；调度规则（slot、锁、drain）
            # 与常驻主机完全相同。
            self.store.touch_host(host)
            worker = f"{PENDING_WORKER_PREFIX}{uuid.uuid4().hex[:12]}"
            job = self.store.claim(host, worker)
            if job is None:
                return
            self._launch(host, settings, job)
            if self._cooling_down(host):
                return
            if settings.over_budget(self.month_spend(host)):
                return

    def _has_queued(self, host: str) -> bool:
        for job in self.store.jobs(status=QUEUED, limit=10000):
            if host in (job.get("targets") or [job.get("host")]):
                return True
        return False

    def _over_budget(self, host: str, settings: EphemeralSettings,
                     spend: float) -> None:
        month = month_start(now())
        message = (f"{self.provider_name} host {host}: estimated spend "
                   f"${spend:.2f} reached the monthly cap "
                   f"${settings.monthly_budget_usd:.2f}")
        if self._budget_warned.get(host) != month:
            self._budget_warned[host] = month
            self._log(f"{message}; not launching new executions")
        if settings.on_budget_exceeded != "fail":
            return
        for job in self.store.jobs(status=QUEUED, limit=10000):
            targets = job.get("targets") or [job.get("host")]
            if targets == [host]:
                self.store.finish_if_status(
                    job["id"], (QUEUED,), status="error", exit_code=None,
                    error=message,
                    cleanup_at=now() + self.hub.config.retention_failure)

    # ---- 拉起
    def _relay_for(self, job: dict) -> GitRelay | None:
        return self.driver.git_relay(self.settings.get(job["host"]),
                                     self.hub.hub_profile(job))

    def _launch(self, host: str, settings: EphemeralSettings, job: dict) -> None:
        driver, job_id = self.driver, job["id"]
        try:
            profile = self.hub.hub_profile(job)
            spec = driver.launch_spec(settings, job, profile)
        except Exception as exc:
            # 配置本身拼不出实例（例如没有模板）：云端什么都没发生，也就没有记录。
            note = f"{driver.label} launch failed: {exc}"[:1000]
            if self._requeue(job_id, host, note) == REQUEUED:
                self._start_cooldown(host, settings, note)
            else:
                self._fail(job_id, note)
            return
        self.store.cloud_record_launch(
            job_id, host, cloud_job=spec.cloud_job, vcpu=spec.vcpu,
            memory_gib=spec.memory_gib, disk_gib=spec.disk_gib)
        env = {"CALLTABLE_JOB_ID": job_id, "CALLTABLE_EXEC_HOST": host}
        if settings.hub_url:
            env["CALLTABLE_HUB_URL"] = settings.hub_url
        relay_env = self._push_git_refs(job)
        env.update(relay_env)
        created: list[str] = []

        def on_created(execution: str) -> None:
            created.append(execution)
            self.store.cloud_update(job_id, execution=execution, state="creating")

        try:
            # 没推成就不给 token：执行器走 hub bundle，用不着它。
            relay = self._relay_for(job) if relay_env else None
            env.update(driver.extra_launch_env(
                settings, job, profile, relay=relay,
                hub_token=self.hub.config.token_value))
            execution = driver.launch(
                settings, job, profile, env=env,
                task_timeout=settings.task_timeout(job.get("timeout")),
                on_created=on_created, is_closing=self._closing)
        except Exception as exc:
            self._launch_failed(host, settings, job_id, spec.cloud_job,
                                created[-1] if created else "", exc)
            return
        self.store.cloud_mark_launched(job_id, execution)
        # 不打印镜像：实际跑哪个镜像由云端的定义决定，hub 这边只能从 profile
        # 推一个名字，未必是真正在跑的那个 tag。
        self._log(f"{job_id} -> {spec.cloud_job} execution {execution}")

    def _launch_failed(self, host: str, settings: EphemeralSettings, job_id: str,
                       cloud_job: str, execution: str, exc: Exception) -> None:
        note = f"{self.driver.label} launch failed ({cloud_job}): {exc}"
        if self._attached(job_id):
            # 只是没等到启动确认，执行器其实已经连上来了：当作拉起成功。
            self._log(f"{job_id}: {note}; an executor attached anyway")
            if execution:
                self.store.cloud_mark_launched(job_id, execution)
            return
        # 先放回队列再删实例：放回之后执行器就 attach 不上了。
        outcome = self._requeue(job_id, host, note[:1000])
        if outcome == ALREADY_ATTACHED:
            if execution:
                self.store.cloud_mark_launched(job_id, execution)
            return
        unknown = not execution and self.driver.can_find \
            and getattr(exc, "maybe_created", False)
        if unknown or (execution and not self._delete(settings, execution)):
            self.store.cloud_update(job_id, state=STATE_CLEANUP, note=note[:500])
        else:
            self.store.cloud_update(job_id, state="failed", ended=now(),
                                    note=note[:500])
        if outcome == REQUEUED:
            self._start_cooldown(host, settings, note)
        else:
            self._fail(job_id, note[:1000])

    def _attached(self, job_id: str) -> bool:
        job = self.store.job(job_id)
        return bool(job and job.get("status") == RUNNING
                    and not (job.get("worker") or "").startswith(
                        PENDING_WORKER_PREFIX))

    # ---- 对账
    def _reconcile(self, host: str, settings: EphemeralSettings) -> None:
        try:
            self._reconcile_executions(host, settings)
        finally:
            # 放在最后：这一轮刚关掉的记录也能马上清理远端 ref。
            if not self._closing():
                try:
                    self._cleanup_git_refs(host)
                except Exception as exc:  # pragma: no cover - 兜底
                    self._log(f"git cleanup {host}: {type(exc).__name__}: {exc}")

    def _reconcile_executions(self, host: str, settings: EphemeralSettings) -> None:
        current = now()
        describe = (current - self._last_reconcile.get(host, 0.0)
                    >= settings.reconcile_interval)
        if describe:
            self._last_reconcile[host] = current
        rows = [row for row in self.store.cloud_executions(active_only=True)
                if row["host"] == host]
        for row in rows:
            if self._closing():
                return
            if row["state"] == STATE_CLEANUP:
                self._retry_cleanup(row, settings, current)
                continue
            self._reconcile_row(row, host, settings, current, describe)
        self._reap_unrecorded(host, settings, current,
                              {row["job_id"] for row in rows})

    def _reconcile_row(self, row: dict, host: str, settings: EphemeralSettings,
                       current: float, describe: bool) -> None:
        label = self.driver.execution_label
        job = self.store.job(row["job_id"])
        # 已经放回队列、归了别的主机（hub 在关掉记录之前退出）：不能再碰那个任务。
        moved = job is not None and job.get("host") != host
        job_done = job is None or moved or job.get("status") in TERMINAL
        looked_up = False
        if not row["execution"] and self.driver.can_find and (describe or job_done):
            try:
                row["execution"] = self.driver.find_execution(settings, row["job_id"])
                looked_up = True
            except Exception as exc:
                self._log(f"find {row['job_id']}: {exc}")
            if row["execution"]:
                self.store.cloud_update(row["job_id"], execution=row["execution"])
        execution = row["execution"]
        if not execution:
            self._reconcile_unnamed(row, host, settings, current, job_done,
                                    looked_up)
            return
        status = ExecutionStatus(False)
        if describe or job_done:
            try:
                status = self.driver.describe(settings, execution)
            except Exception as exc:
                self._log(f"describe {execution}: {exc}")
        if status.finished:
            if status.needs_cleanup and not self._delete(settings, execution):
                self.store.cloud_update(row["job_id"], state=STATE_CLEANUP,
                                        note=status.detail[:500])
            else:
                self.store.cloud_update(row["job_id"], state="ended",
                                        ended=status.ended_at or current,
                                        note=status.detail[:500])
            if not job_done and job.get("status") == RUNNING:
                message = (f"{label} {execution} ended before "
                           f"the job reported ({status.detail})")
                # 没 attach 就结束（容器起不来 / 连不上 hub）：组任务放回队列。
                # 已经 attach 的（用户代码跑过）照旧记 error。
                outcome = ""
                if not row["attached"]:
                    outcome = self._requeue(job["id"], host, message)
                    if outcome == REQUEUED:
                        self._start_cooldown(host, settings, message)
                if outcome != REQUEUED:
                    self._fail(job["id"], message)
            return
        if job_done:
            finished_at = (float(job.get("finished") or current)
                           if job and not moved else current)
            if moved or current - finished_at >= settings.cleanup_delay():
                self._cancel(row, settings, "job already finished")
            return
        timeout = self._timed_out(row, settings, current)
        if timeout == "attach":
            message = (f"{label} {execution} never attached "
                       f"within {settings.attach_timeout}s")
            # 先放回队列再取消：放回之后容器就 attach 不上了。期间已经有
            # 执行器 attach 的组任务不动（也不取消它的 execution）。
            outcome = self._requeue(job["id"], host, message)
            if outcome == ALREADY_ATTACHED:
                return
            if outcome == REQUEUED:
                self._start_cooldown(host, settings, message)
            self._cancel(row, settings, "no executor attached within "
                         f"{settings.attach_timeout}s")
            if outcome != REQUEUED:
                self._fail(job["id"], message)
        elif timeout == "heartbeat":
            seen = row["last_seen"] or row["attached"]
            self._cancel(row, settings, "executor heartbeat lost")
            self._fail(job["id"], f"{label} {execution}: executor "
                                  f"heartbeat lost for {int(current - seen)}s")

    def _reconcile_unnamed(self, row: dict, host: str,
                           settings: EphemeralSettings, current: float,
                           job_done: bool, looked_up: bool) -> None:
        """实例名没记下来（hub 在建实例期间或之前退出）。

        无从取消，但云端可能已经拉起，容器照样能 attach 并跑完；只按同样的
        attach / 心跳超时回收，并关掉这条记录止住花费。driver 能按任务 id 找实例
        时，没查清楚之前不关记录，转入 ``cleanup`` 继续查。
        """
        def close(state: str, note: str | None = None) -> None:
            fields = {} if note is None else {"note": note[:500]}
            if self.driver.can_find and not looked_up:
                self.store.cloud_update(row["job_id"], state=STATE_CLEANUP, **fields)
            else:
                self.store.cloud_update(row["job_id"], state=state, ended=current,
                                        **fields)

        if job_done:
            close("ended")
            return
        timeout = self._timed_out(row, settings, current)
        if not timeout:
            return
        if timeout == "attach":
            reason = f"no executor attached within {settings.attach_timeout}s"
        else:
            seen = row["last_seen"] or row["attached"]
            reason = f"executor heartbeat lost for {int(current - seen)}s"
        message = (f"{self.driver.execution_label} name was never recorded "
                   f"(hub restarted?): {reason}")
        outcome = ""
        if timeout == "attach":
            outcome = self._requeue(row["job_id"], host, message)
            if outcome == ALREADY_ATTACHED:
                return
            if outcome == REQUEUED:
                self._start_cooldown(host, settings, message)
        close("failed", reason)
        if outcome != REQUEUED:
            self._fail(row["job_id"], message)

    def _reap_unrecorded(self, host: str, settings: EphemeralSettings,
                         current: float, tracked: set[str]) -> None:
        """claim 之后、写 cloud_executions 之前 hub 退出：任务停在 running +
        pending: 占位，没有 execution 也不会有人 attach。按 attach_timeout
        （从任务开始 running 算）回收，否则它永远占着 slot。"""
        for job in self.store.jobs(status=RUNNING, limit=10000):
            if (job.get("host") != host or job["id"] in tracked
                    or not (job.get("worker") or "").startswith(PENDING_WORKER_PREFIX)):
                continue
            started = float(job.get("started") or current)
            if current - started >= settings.attach_timeout:
                message = (f"{self.driver.label} launch was never recorded (hub "
                           "restarted?): no executor attached within "
                           f"{settings.attach_timeout}s")
                outcome = self._requeue(job["id"], host, message)
                if outcome == ALREADY_ATTACHED:
                    continue
                if outcome == REQUEUED:
                    self._start_cooldown(host, settings, message)
                else:
                    self._fail(job["id"], message)

    @staticmethod
    def _timed_out(row: dict, settings: EphemeralSettings,
                   current: float) -> str:
        """``"attach"`` / ``"heartbeat"``：哪种超时；没超时返回空串。"""
        attached = row["attached"]
        if not attached and current - row["launched"] >= settings.attach_timeout:
            return "attach"
        seen = row["last_seen"] or attached
        if attached and seen and current - seen >= settings.heartbeat_timeout:
            return "heartbeat"
        return ""

    # ---- 删除云端实例
    def _delete(self, settings: EphemeralSettings, execution: str) -> bool:
        """删实例；返回能否关闭记录（不重试的 driver 失败也算）。"""
        try:
            self.driver.cancel(settings, execution)
        except Exception as exc:
            self._log(f"cancel {execution}: {exc}")
            return not self.driver.retry_cancel
        return True

    def _cancel(self, row: dict, settings: EphemeralSettings, reason: str) -> None:
        if self._delete(settings, row["execution"]):
            self.store.cloud_update(row["job_id"], state="cancelled", ended=now(),
                                    note=reason[:500])
        else:
            self.store.cloud_update(row["job_id"], state=STATE_CLEANUP,
                                    note=reason[:500])

    def _retry_cleanup(self, row: dict, settings: EphemeralSettings,
                       current: float) -> None:
        """``cleanup`` 记录：删掉（必要时先找到）实例后关闭。

        实例自带的云端到期时间不会晚于 ``max_task_timeout``，过了还删不掉就不再
        重试，把实例名留在 note 里。
        """
        job_id, execution = row["job_id"], row["execution"]
        try:
            if not execution:
                execution = self.driver.find_execution(settings, job_id)
                if execution:
                    self.store.cloud_update(job_id, execution=execution)
            deleted = not execution or self._delete(settings, execution)
        except Exception as exc:
            self._log(f"find {job_id}: {exc}")
            deleted = False
        if deleted:
            self.store.cloud_update(job_id, state="cancelled", ended=now())
            return
        limit = settings.max_task_timeout + settings.timeout_grace
        if current - float(row["launched"]) >= limit:
            note = (f"{execution or 'instance'} was never confirmed deleted; "
                    f"check it by hand; {row['note']}")
            self._log(f"{job_id}: {note}")
            self.store.cloud_update(job_id, state="failed", ended=current,
                                    note=note[:500])

    # ---- 溢出组：拉起失败放回队列 + 冷却
    def _requeue(self, job_id: str, host: str, message: str) -> str:
        """任务还有别的目标主机、且还没有执行器 attach：放回队列（去掉本主机）。

        返回 :meth:`Store.requeue_unattached` 的结果；``NOT_REQUEUED`` 时由调用方
        照旧 :meth:`_fail`，``ALREADY_ATTACHED`` 时任务不动。
        """
        outcome, job = self.store.requeue_unattached(
            job_id, host, note=f"{host}: {message}"[:1000])
        if outcome == REQUEUED and job is not None:
            self._log(f"{job_id}: {message}; back in the queue for "
                      f"{', '.join(job.get('targets') or [])}")
        return outcome

    def _cooling_down(self, host: str) -> bool:
        return self._cooldowns.get(host, (0.0, ""))[0] > now()

    def _start_cooldown(self, host: str, settings: EphemeralSettings,
                        reason: str) -> None:
        """组任务拉起失败 / 没人 attach 并已放回队列：``launch_cooldown`` 内
        不再给这台主机预留任务。

        claim 里冷却中的主机按不可用处理，组任务由其余成员照常领取。
        冷却期间再出错只延长截止时间，不重复打日志。
        """
        if settings.launch_cooldown <= 0:
            return
        current = now()
        active = self._cooling_down(host)
        until = current + settings.launch_cooldown
        self._cooldowns[host] = (until, reason[:500])
        self.store.set_host_cooldown(host, until)
        if not active:
            self._log(f"{host}: not reserving new jobs for "
                      f"{settings.launch_cooldown}s after: "
                      f"{' '.join(reason.split())[:300]}")

    def _fail(self, job_id: str, message: str) -> None:
        # 「还在 running 吗」与写 error 在 store 的同一把锁里完成：慢速云端
        # 调用期间执行器上报的终态不会被这里覆盖。
        failed = self.store.finish_if_status(
            job_id, (RUNNING,), status="error", exit_code=None, error=message,
            cleanup_at=now() + self.hub.config.retention_failure)
        if failed is not None:
            self._log(f"{job_id}: {message}")


# ------------------------------------------------------------------ 管理器
class ProviderManager:
    """加载配置里用到的 provider，并按主机名路由查询。"""

    def __init__(self, hub, apis: dict | None = None):
        self.hub = hub
        self._providers: dict[str, Provider] = {}
        self.threads: dict[str, threading.Thread] = {}
        used = {spec.provider for spec in hub.config.hosts.values()}
        for name, module in DRIVER_MODULES.items():
            if name in used:
                factory = importlib.import_module(module).create_provider
                self._providers[name] = factory(hub, (apis or {}).get(name))

    def __iter__(self):
        return iter(self._providers.values())

    def get(self, name: str) -> Provider | None:
        return self._providers.get(name)

    def provider_of(self, host: str) -> Provider | None:
        for provider in self:
            if host in provider.settings:
                return provider
        return None

    def host_state(self, host: str, at: float | None = None) -> dict | None:
        provider = self.provider_of(host)
        return provider.host_state(host, at) if provider else None

    def summary(self, provider: str | None = None) -> dict[str, dict]:
        """``GET /api/providers`` 的 ``hosts``。"""
        return {host: {"provider": item.provider_name,
                       "display_name": item.display_name, **info}
                for item in self if provider in (None, item.provider_name)
                for host, info in item.summary().items()}

    def start(self) -> None:
        """每个 provider 一条线程，不放在 janitor 里。

        云端调用可能很慢（gcloud 一次最长 120s）而且是串行的；慢的时候只拖住
        自己的线程，别的 provider、常驻主机的失联回收、排队超时和保留期清理照常跑。
        """
        for provider in self:
            name = provider.provider_name
            if name not in self.threads:
                thread = threading.Thread(target=self._loop, args=(provider,),
                                          daemon=True, name=f"hub-provider-{name}")
                self.threads[name] = thread
                thread.start()

    def _loop(self, provider: Provider) -> None:
        # 节奏与 janitor 相同；tick 自己有单飞锁，两轮不会重叠。
        while not self.hub.wait_stop(self.hub.config.janitor_interval):
            self.tick(provider)

    def tick(self, provider: Provider) -> None:
        try:
            provider.tick()
        except Exception as exc:  # pragma: no cover - 兜底
            print(f"[hub] {provider.provider_name}: {type(exc).__name__}: {exc}",
                  flush=True)

    def tick_all(self) -> None:
        for provider in self:
            self.tick(provider)
