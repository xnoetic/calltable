# 通用按需 Provider 抽象与 `provider: "kibotos"` 设计文档

- **日期**：2026-12-27
- **状态**：已确认（用于指导分批实现与 Issue 拆解）
- **关联 Issue**：`#39`（抽离按需主机 Provider 接口）

---

## 1. 背景与目标

### 1.1 现状
`calltable` 已通过 `calltable/cloudrun.py` 跑通了一套可靠的按需主机生命周期：`reserve (pending: 占位) → launch → attach (exec --once --job-id) → 对账/超时回收 → 失败放回队列与冷却 → 月度预算封顶`。但目前 `hub.py`、`cli.py`、`dashboard_assets/dashboard.js` 和 `cloudrun.py` 中仍有大量逻辑硬编码为 `"cloudrun"`（单一 `hub.cloudrun` 字段、`spec.provider == "cloudrun"` 分支、`host["cloudrun"]` 载荷与 `GET /api/cloudrun`）。

### 1.2 引入 Kibotos 的动机
Kibotos（`kibo.to`）提供按秒计费、毫秒–秒级启动的硬件隔离 Linux microVM 云电脑（Workspace），具备以下与 `calltable` 高度契合的能力：
- 云端从 `Containerfile` 或 OCI 镜像直接构建私有 Template（本机和云端均无需 Docker）；
- 模块化 **Pack** 机制，可将 `calltable` + `tailscale` 打成独立通用 Pack 叠加到任意平台或项目 Template 上，也支持挂 `kibotos-desktop-env`（Xfce + VNC + Chromium）跑 GUI / 浏览器端到端验证；
- 创建 Workspace 时按槽位动态指定 `vcpus` / `memory_mib` / `disk_mib`，无需像 Cloud Run 那样为每个 `(project, slot)` 预部署独立 Job 定义；
- 支持 userspace Tailscale 回连 Hub，也原生支持 SOCKS5 / Shadowsocks 2022 / WireGuard Egress 出口代理；
- 公开定价显著低于 Cloud Run（NRT-1 东京默认约 `$0.0010/vCPU·h` + `$0.0008/GiB·h`，按秒计费无 60 秒起步）。

### 1.3 设计原则与约束
1. **零 Python 第三方依赖**：继续只依赖 Python 3.12+ 标准库与 `git`，不引入任何云厂商 Python SDK。
2. **复用完整执行器契约**：Kibotos 内仍运行 `calltable exec --once --job-id <id>`，不绕开 `executor.py` 直接远程执行业务命令，从而完整保留 git bare mirror / `clone --shared`、`env_files`、`setup` / `setup_skip_for`、日志分块、资源采样、产物 glob+sha256、终态持久化重放与取消优先级语义。
3. **100% 向后兼容**：保留 `Hub(config, cloudrun_api=...)`、`hub.cloudrun`、`hub.cloudrun_once()`、`GET /api/cloudrun` 以及 `cloudrun` 主机上的 `host["cloudrun"]` 字段，确保 0.3 客户端和既有全部测试零破坏通过。
4. **为后续 Provider 留出自然扩展位**：对齐 `#39`，将 `Provider` 顶层接口与 `EphemeralProvisioner`（一任务一实例）解耦，使预算封顶可选（`monthly_budget_usd: null` 表示不设上限），后续接入物理机按需唤醒（`wol` / `wakeable`）或外部钩子（`command`）时无需重构 `Hub`。
5. **与最新主线特性兼容**：兼容 `--supersede-key`（#36）对 `running`（含 `pending:` 预留）任务的取消语义——被顶替后对账线程按终态规则及时销毁云端实例。

### 1.4 非目标
- 本次不实现 `#39` 中的物理机唤醒（`wol` / `wakeable`）与外部命令钩子（`command`）provider；
- 不在按需一次性模式下跨并发任务共享挂载 Kibotos Volume（Kibotos 限制同一 Volume 同一时间仅能绑定一个 Workspace）；
- 不支持 Windows / macOS（Kibotos 仅提供 Linux microVM）。

---

## 2. 通用 Provider 抽象设计

### 2.1 模块拆分与职责边界

```
calltable/
├── gitrelay.py        # 共享 git 中转（从 cloudrun.py 抽出，fail-closed 私有仓库校验）
├── provider.py        # Provider 协议、EphemeralDriver 契约、EphemeralProvisioner、ProviderManager
├── cloudrun.py        # CloudRunSettings + CloudRunAPI/GcloudCloudRunAPI + CloudRunDriver（兼容导出原符号）
├── cloudrun_cli.py    # ct cloudrun ...（保持不变）
├── kibotos.py         # KibotosSettings + KibotosAPI/HttpKibotosAPI + KibotosDriver
├── kibotos_cli.py     # ct kibotos status / pack / template
└── kibotos_assets/
    ├── entrypoint.sh                  # 100755，Pack 与 Template 通用入口
    ├── Pack.Containerfile.template    # 通用 calltable-exec Pack
    └── Template.Containerfile.template# 自包含项目 Template（非 root）
```

各模块单一职责：
- **`calltable/gitrelay.py`**：管理 `GitRelay` 数据结构、URL 校验与打码（`redact_url` / `url_kind` / `repo_identity`）、匿名可见性探测（`anonymous_ls_remote` / `repo_visibility`）、有界子进程执行（`run_bounded` / `run_git`）以及 `GitRelayManager`（向远端推临时 ref `refs/calltable/jobs/<id>/{head,base}`、任务结束后批量删 ref、失败按 `push_url` 退避、满 24h 放弃并在日志与 `note` 留痕）。`cloudrun.py` 原样 re-export 原有函数与常量；模块内部查找随代码搬到 `gitrelay`，因此测试里对这些函数的 mock 目标改为 `calltable.gitrelay`，断言不变。报错里的配置段名（`cloudrun.git` / `kibotos.git`）参数化；git 失败抛 `ProviderError`（`CloudRunError` 是它的子类）。
- **`calltable/provider.py`**：
  - **`Provider`（顶层协议）**：
    - `provider_name: str`、`display_name: str`、`hosts: list[str]`
    - `tick() -> None`
    - `host_state(host: str, at: float | None = None) -> dict`
    - `status(host: str, at: float | None = None) -> str`
    - `available(host: str) -> bool`
    - `summary() -> dict[str, dict]`
  - **`EphemeralSettings`（按需一次性主机公共配置基类）**：
    - `host: str`、`enabled: bool = True`、`hub_url: str = ""`
    - `resources: dict[str, dict]`（按 slot 配置规格）
    - `monthly_budget_usd: float | None = 120.0`（设为 `null` 关闭月度花费封顶）
    - `on_budget_exceeded: str = "queue"`（`"queue"` 或 `"fail"`）
    - `max_task_timeout: int`、`timeout_grace: int`、`attach_timeout: int`、`launch_cooldown: int`、`heartbeat_timeout: int`、`reconcile_interval: int`
    - `cleanup_grace: int | None = None`（`None` 沿用 `timeout_grace`）：任务进入终态后等待多久才向云端发取消/删除请求。Cloud Run 默认等于 `timeout_grace`（`5m`，等容器自行退出），Kibotos 默认 `10s`（立即删机止费，同时给执行器尾心跳留窗口）。
    - 方法：`cleanup_delay() -> int`、`over_budget(spend) -> bool`、`task_timeout(job_timeout) -> int`、`cost(seconds, vcpu, memory_gib, disk_gib=0.0) -> float`。
  - **`ExecutionStatus`**：`@dataclass(frozen=True)`，字段 `finished: bool`、`detail: str = ""`、`ended_at: float | None = None`、`needs_cleanup: bool = False`（执行器已经不在，但实例还占着计费资源，仍要删除）。
  - **`LaunchSpec`**：`cloud_job: str`、`vcpu: float`、`memory_gib: float`、`disk_gib: float = 0.0`。
  - **`EphemeralDriver`（云厂商最小驱动契约）**：
    - `provider_name: str`、`display_name: str`、`label` / `execution_label`（任务错误信息里的叫法）
    - `retry_cancel: bool = False`（删除失败时保留记录继续重试）、`can_find: bool = False` 与 `find_execution(settings, job_id) -> str`（按任务 id 找回没来得及落盘的实例；确认没有返回空串，查不清楚抛错）
    - `parse_settings(host: str, raw: dict, *, hub_url: str) -> EphemeralSettings`
    - `launch_spec(settings, job: dict, profile: Profile | None) -> LaunchSpec`
    - `launch(settings, job: dict, profile: Profile | None, *, env: dict[str, str], task_timeout: int, on_created: Callable[[str], None], is_closing: Callable[[], bool]) -> str`
    - `describe(settings, execution: str) -> ExecutionStatus`
    - `cancel(settings, execution: str) -> None`
    - `git_relay(settings, profile: Profile | None) -> GitRelay | None`
    - `extra_launch_env(settings, job: dict, profile: Profile | None, *, relay: GitRelay | None, hub_token: str) -> dict[str, str]`（供驱动补充凭据等环境变量，例如 Kibotos 传入 `CALLTABLE_TOKEN`（默认取 `hub_token`）、`TS_AUTHKEY`、`CALLTABLE_GIT_TOKEN`；Cloud Run 返回空字典，因为其凭据由 Secret Manager 挂载在 Job 定义里）
    - `summary_extra(settings) -> dict`（附加各厂商元信息，如 Cloud Run 的 `project`/`region`，Kibotos 的 `zone`/`api_url`/`template`；严禁包含任何密钥）
  - **`EphemeralProvisioner(Provider)`**：
    - 复用并泛化原 `cloudrun.Provisioner` 的完整状态机：`tick()` → `_reconcile()`（对账执行记录 + 清理孤儿 `pending:` 占位 + 清理待删 `git_refs`）→ `_provision()`（冷却检查 → 排队检查 → 预算检查 → `touch_host` → `claim(host, pending:<rand>)` → `_launch`）。
    - `_launch` 传入 `on_created` 回调：驱动一旦在云端建出实例（如拿到 `wks_...`），立即写入 `cloud_executions.execution` 并置 `state="creating"`；随后无论等待就绪失败、启动进程失败还是 Hub 意外崩溃重启，对账都能凭已落盘的 `execution` 完成回收。`launch` 失败时 driver 只抛错，由编排层统一处理：先放回队列（之后执行器就 attach 不上了），再删实例；此时执行器如果已经 attach，按拉起成功处理。
    - **`cleanup` 状态**：任务已了结、云端实例还没确认删掉（删除失败，或建实例的请求结果不明、driver 抛出 `ProviderError(maybe_created=True)`）。记录不写 `ended`，继续计入估算花费，每轮重试（没有实例名时先 `find_execution`）；超过 `max_task_timeout + timeout_grace` 仍失败则关闭记录，并把实例名留在 `note` 与日志里。Cloud Run 的 `retry_cancel` 为假，行为不变。
    - 任务已经放回队列并归了别的主机、而记录还没关（Hub 恰好在两步之间退出）时，只清理实例，不改动那个任务。
    - `job_done` 且云端实例仍在运行时，按 `current - finished_at >= settings.cleanup_grace` 触发 `driver.cancel(...)`；被用户取消或 `--supersede-key` 顶替的运行中任务走同一条回收路径。
    - 当 `settings.monthly_budget_usd is None` 时跳过预算判定（`over_budget` 恒为 `False`）。
  - **`ProviderManager`**：
    - 注册表 `DRIVER_MODULES`（provider 名 → 模块，模块提供 `create_provider(hub, api=None)`；测试保证与 `EPHEMERAL_PROVIDERS` 一致），按 `config.hosts` 中实际出现的 provider 按需加载（未配置时不导入对应模块，也不起后台线程）。
    - 为每个激活的 `Provider` 启一条独立守护线程（`hub-provider-<name>`），避免某一云平台慢调用阻塞 janitor 或其他 provider。
    - 暴露按主机查询接口：`host_state(host, at)`、`status(host, at)`、`available(host)`、`provider_of(host)`、`summary(provider=None)`、`tick_all()`、`get(provider_name)`。

### 2.2 配置、数据库与 Profile 扩展
- **`calltable/config.py`**：
  - `EPHEMERAL_PROVIDERS` 与已注册的 ephemeral driver 保持同步：Issue 1 阶段为 `("cloudrun",)`，Issue 2 接入 `KibotosDriver` 时扩展为 `("cloudrun", "kibotos")`（避免未实现前误判为已注册）。
  - `HostSpec.provider` 支持 `"static"`、`"cloudrun"`、`"kibotos"`；未知 provider 仍按旧行为告警并降级为 static。
  - `HostSpec.provider_config` 沿用既有逻辑 `dict(spec.get(provider) or {})`。
- **`calltable/db.py`**：
  - `MIGRATIONS` 新增 `("cloud_executions", "disk_gib", "REAL NOT NULL DEFAULT 0")`。
  - `Store.cloud_record_launch(..., disk_gib: float = 0.0)` 写入 `disk_gib`；既有调用方不传时默认 `0.0`，向后兼容。
- **`calltable/profiles.py` & `calltable/repoconf.py`**：
  - `Profile` 新增 `kibotos: dict = field(default_factory=dict)`，从 JSON 的 `"kibotos"` 字段读取。
  - `repoconf.py` 的 `HUB_ONLY_FIELDS` 新增 `"kibotos"`，在 `.calltable.json` 中显式拒绝并说明原因。

### 2.3 Hub、HTTP API、CLI 与看板兼容性
- **Hub 内部（`calltable/hub.py`）**：
  - `Hub.__init__(self, config, store=None, *, cloudrun_api=None, provider_apis=None)`：若传 `cloudrun_api`，合并入 `provider_apis["cloudrun"]`。
  - 保留 `hub.cloudrun` 属性（返回 `self.providers.get("cloudrun")`）与 `hub.cloudrun_once()`，同时新增 `hub.providers` 与 `hub.providers_once()`。
  - `ephemeral_hosts()` 与 `_group_targets()` 改为检查 `spec.ephemeral`。组任务仍最多保留**一台**按需主机（按成员顺序第一个拥有 `<project>@<member>` 专属 profile 且非 `unsupported` 的成员），并在组内配置了多台按需主机时打启动告警。
  - `CAPABILITIES` 追加 `"providers"`、`"kibotos"`（保留既有 `"cloudrun"`、`"exec_attach"`、`"supersede"` 等全部项）。
- **HTTP API**：
  - **新增 `GET /api/providers`**：支持可选查询参数 `?provider=<name>`，返回：
    ```json
    {
      "hosts": {
        "kibotos": {
          "provider": "kibotos",
          "display_name": "Kibotos",
          "enabled": true,
          "status": "ready",
          "month_start": 1764547200.0,
          "month_spend_usd": 0.42,
          "monthly_budget_usd": 120.0,
          "over_budget": false,
          "on_budget_exceeded": "queue",
          "active_executions": 1,
          "executions": [...],
          "launch_cooldown": 300,
          "cooling_down": false,
          "cooldown_until": null,
          "cooldown_reason": "",
          "zone": "nrt-1",
          "api_url": "https://api.kibo.to",
          "template": "kibotos-coding"
        }
      }
    }
    ```
  - **保留 `GET /api/cloudrun`**：等价返回 `provider="cloudrun"` 的主机摘要，结构与字段与现网 100% 一致。
  - **`hosts_view()`（`/api/hosts`、`/api/groups`、`/api/state`）**：
    - 每台按需主机附加：
      - `"on_demand": true`
      - `"provider": "<provider_name>"`（如 `"cloudrun"` / `"kibotos"`）
      - `"provider_display": "<display_name>"`（如 `"Cloud Run"` / `"Kibotos"`）
      - `"status": "ready" | "over_budget" | "cooling_down" | "disabled"`
      - `"online": status == "ready"`
      - `"provider_state": { "month_spend_usd", "monthly_budget_usd", "on_budget_exceeded", "cooldown_until", "cooldown_reason" }`
    - 当 `provider == "cloudrun"` 时，继续保留 `"cloudrun": host["provider_state"]` 以兼容旧版 CLI 与脚本。
- **看板与 CLI**：
  - `calltable/dashboard_assets/dashboard.js`：`host.provider_state || host.cloudrun` 统一读取预算与冷却信息；模式标签读取 `host.provider_display`（缺失时按 `host.provider` 映射，回退 `"按需"`），展示如 `按需 Kibotos` / `按需 Cloud Run`。不改动任何颜色令牌、字体、布局或视觉系统（遵循 `DESIGN.md`）。
  - `calltable/cli.py`：`ct hosts` 读取 `host.get("provider_state") or host.get("cloudrun")`，展示所有按需主机的花费、预算、超限策略与冷却原因；新增 `ct kibotos` 子命令组。
  - `calltable/doctor.py`：复用既有 `on_demand` 分支，输出所有按需主机状态。

---

## 3. `provider: "kibotos"` 详细设计

### 3.1 主机配置 Schema（`hosts.<name>.kibotos`）

```json
"kibotos": {
  "slots": {"heavy": 2, "light": 4},
  "labels": ["linux", "kibotos"],
  "note": "On-demand Kibotos microVMs (one workspace per job)",
  "provider": "kibotos",
  "kibotos": {
    "api_url": "https://api.kibo.to",
    "api_key_env": "KIBOTOS_API_KEY",
    "zone": "nrt-1",
    "template": "kibotos-coding",
    "exec_pack": "pck_REPLACE_ME",
    "entrypoint": "calltable-kibotos-entrypoint",
    "hub_url": "http://100.64.0.10:8091",
    "tailscale_authkey_env": "TS_AUTHKEY",
    "monthly_budget_usd": 120,
    "on_budget_exceeded": "queue",
    "max_task_timeout": "3h",
    "resources": {
      "light": {"cpu": 2, "memory": "4Gi", "disk": "10Gi"},
      "heavy": {"cpu": 8, "memory": "16Gi", "disk": "20Gi"}
    }
  }
}
```

配置项完整参考：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `api_url` | `https://api.kibo.to` | Kibotos 控制面基址（仅接受 `https://`；`http://` 只允许回环地址，供测试使用；末尾斜杠自动去除） |
| `api_key` / `api_key_env` | `""` / `"KIBOTOS_API_KEY"` | 组织 API Key（`kb_...`）；优先读 `api_key`，否则在运行时从环境变量 `api_key_env` 读取（缺失时启动打告警、实际发 HTTP 请求时报 `KibotosError`，方便注入假 `KibotosAPI` 单测）。必须具备 `workspaces:read` 与 `workspaces:write` |
| `zone` | `""` | 目标可用区（如 `nrt-1`）；空串表示由 Kibotos 使用组织默认可用区 |
| `template` | `""` | 主机级默认 Template（字符串 ID 或 `{"id", "tag"|"revision"}`）；当任务无 profile 或 profile 未写 `kibotos.template` 时回退使用 |
| `exec_pack` | `""` | 可选通用执行器 Pack（字符串 ID 或 `{"id", "tag"|"revision"}`）；配置后自动附加到 Workspace 的 `packs` 列表 |
| `entrypoint` | `"calltable-kibotos-entrypoint"` | 在 Workspace 内启动执行器的可执行命令名或绝对路径 |
| `user` | `""` | 传给 `ProcessService/Start` 的 `user`（空串表示使用 Template 默认非 root 账号，可写 `"root"` 或命名账号） |
| `hub_url` | Hub 的 `public_url` | Workspace 内执行器回连 Hub 的 URL（必填：两者皆空时 `from_host` 直接抛 `ValueError`，Hub 启动告警并停用该主机） |
| `hub_token` | Hub 自身的 `token` | 执行器回连 Hub 用的 `CALLTABLE_TOKEN`；默认直接继承 Hub 配置的 `token`，一般无需单独填写 |
| `tailscale_authkey` / `tailscale_authkey_env` | `""` / `""` | 可选；非空时通过 `ProcessService/Start` 的 `environment` 传入 `TS_AUTHKEY` 启用 userspace Tailscale。为空时不启 Tailscale（直连 HTTPS Hub 或走 Egress） |
| `git_token` / `git_token_env` | `""` / `""` | 可选；`kibotos.git` 中转未单独配置令牌时默认使用的只读 git token，通过 `CALLTABLE_GIT_TOKEN` 传入 |
| `network` | `null` | 可选；传给 `POST /v1/workspaces` 的 `network` 出站策略对象（如引用已登记的 SOCKS5 / Shadowsocks / WireGuard Egress） |
| `resources` | `light`: 2 vCPU / 4Gi / 10Gi；`heavy`: 8 vCPU / 16Gi / 20Gi | 按槽位指定 `cpu`（整数 vCPU ≥ 1）、`memory`（转 `memory_mib`）、可选 `disk`（转 `disk_mib`） |
| `monthly_budget_usd` | `120.0` | UTC 自然月估算花费上限；设为 `null` 关闭封顶 |
| `on_budget_exceeded` | `"queue"` | `"queue"` 或 `"fail"` |
| `cpu_price` | `0.0010 / 3600` | 每 vCPU 秒美元单价（默认 NRT-1 官网价） |
| `memory_price` | `0.0008 / 3600` | 每 GiB 秒美元单价（默认 NRT-1 官网价） |
| `disk_price` | `0.04 / (720 * 3600)` | 超出 `free_disk_gib` 的根盘每 GiB 秒美元单价（默认 NRT-1 官网价） |
| `free_disk_gib` | `10.0` | 每个 Workspace 免费根盘额度（GiB） |
| `min_billed_seconds` | `1` | 计费最小秒数（Kibotos 按秒计费） |
| `max_task_timeout` / `timeout_grace` | `"3h"` / `"5m"` | Workspace 云端到期时间 `timeout.seconds = min(job_timeout + timeout_grace, max_task_timeout)`，且固定 `action: "delete"` |
| `ready_timeout` | `"3m"` | 等待新建 Workspace 进入 `available` 的最长时间 |
| `attach_timeout` / `heartbeat_timeout` | `"15m"` / `"15m"` | 未接管或失联超时阈值 |
| `cleanup_grace` | `"10s"` | 任务终结后多久调 `DELETE /v1/workspaces/{id}` 止费 |
| `launch_cooldown` | `"5m"` | 溢出组放回队列后的冷却时间；`0` 关闭 |
| `reconcile_interval` | `"30s"` | 控制面对账查询间隔 |
| `process_start_timeout` | `"30s"` | 等待 `ProcessService/Start` 返回首帧 `attached` 的超时 |
| `enabled` | `true` | 设为 `false` 停用该主机 |
| `curl` / `kibo` | 从 `PATH` 查找 | `curl` 用于数据面 HTTP/2 进程启动；`kibo` 仅用于 `ct kibotos pack/template` 运维命令 |

### 3.2 项目 Profile Schema（`profiles/<project>@<host>.json`）

```json
{
  "name": "webapp@kibotos",
  "project": "webapp",
  "host": "kibotos",
  "slot": "light",
  "locks": [],
  "timeout": "45m",
  "artifacts": ["**/TestResults/*.trx"],
  "rules": [
    {"match": "IntegrationTests|gate\\.sh", "slot": "heavy", "timeout": "2h"}
  ],
  "kibotos": {
    "template": {"id": "kibotos-coding", "tag": "latest"},
    "packs": ["kibotos-desktop-env"],
    "use_exec_pack": true,
    "base_image": "mcr.microsoft.com/dotnet/sdk:10.0",
    "install": [
      "apt-get update && apt-get install -y --no-install-recommends python3 git && rm -rf /var/lib/apt/lists/*"
    ],
    "env": {"DOTNET_NOLOGO": "1"},
    "user": "",
    "network": null,
    "git": {
      "url": "https://github.com/OWNER/REPO.git",
      "push_url": "git@github.com:OWNER/REPO.git",
      "branch": "main",
      "token_env": "CALLTABLE_WEBAPP_GIT_TOKEN"
    }
  }
}
```

解析与校验规则：
1. **Template 解析**：优先 `profile.kibotos.template`，否则回退 `host.kibotos.template`；两者都空则在拉起时报错。支持字符串 `"id"`（转为 `{"id": "id"}`）或对象 `{"id": ..., "tag": ...}` / `{"id": ..., "revision": ...}`；同时传 `tag` 和 `revision` 直接拒绝。
2. **Pack 合并**：当 `use_exec_pack` 为真（默认 `true`）且主机配置了 `exec_pack` 时，把 `exec_pack` 放在首位，再追加 `profile.kibotos.packs`；按 Pack `id` 去重（若 profile 显式指定了同 `id` 的 Pack，以 profile 的 tag/revision 选择器为准）；合并后总数超过 **4** 直接报错（Kibotos 平台硬上限）。
3. **自包含 Template 模式**：当项目使用 `ct kibotos template --project P --apply` 构建了内置 `calltable` + `tailscale` + `entrypoint` 的私有 Template 时，可在 profile 中写 `"use_exec_pack": false`，省出一个 Pack 槽位且不依赖主机是否配置 `exec_pack`。
4. **Git 中转**：复用 `GitRelay`，额外支持 `token_env`（从 Hub 进程环境变量读只读 HTTPS token）或直接 `token`，未配置时回退主机 `git_token` / `git_token_env`；若 profile 显式写 `"token_env": ""` 或 `null` 且无 `"token"` 则不注入。

### 3.3 传输层设计（`KibotosAPI` 与 `HttpKibotosAPI`）

定义可替换接口 `KibotosAPI`（便于单测与端到端测试注入 Fake 实现）：
- `create_workspace(settings, payload: dict, *, idempotency_key: str) -> dict`
- `wait_workspace(settings, workspace_id: str, *, statuses: tuple[str, ...], timeout: float, is_closing: Callable[[], bool]) -> dict`
- `get_workspace(settings, workspace_id: str) -> dict | None`
- `delete_workspace(settings, workspace_id: str) -> None`
- `create_session(settings, workspace_id: str, *, idempotency_key: str) -> dict`
- `start_process(settings, endpoint: str, credential: str, *, argv: list[str], env: dict[str, str], user: str = "", workdir: str = "", timeout: float = 30.0) -> dict`

默认实现 `HttpKibotosAPI` 的关键工程细节：

1. **控制面（纯标准库 `urllib.request`，HTTP/1.1 JSON）**
   - 统一附带 `Authorization: Bearer <api_key>`、`Accept: application/json`、`User-Agent: calltable/<version>`；带请求体的接口附带 `Content-Type: application/json` 和 `Idempotency-Key`。
   - **错误解析**：解析 Kibotos 统一错误包 `{"error": {"code", "message", "status", "request_id", "retryable", "details"}}`；错误信息中始终保留 `code` 与 `request_id`，绝不打印 `api_key` 或 `credential`。
   - **标签清洗**：`POST /v1/workspaces` 写入 `managed-by=calltable`、`calltable.host`、`calltable.project`、`calltable.slot`、`calltable.job`；所有键值按 Kibotos 规则（1–63 字符，合法字符集，首尾为字母或数字）规范化，避免因主机/项目名含特殊字符导致 `400 invalid_request`。
   - **长轮询等待（`wait_workspace`）**：每次请求 `GET /v1/workspaces/{id}/wait?status=available&status=failed&timeout=<min(60, remaining)>`（socket 超时为 `chunk + 15s`）：
     - `200`：返回 Workspace 对象；
     - 网关 `408 wait_timeout`：在未超 `ready_timeout` 且 Hub 未关闭时继续下一轮；
     - `409 unexpected_status`：直接返回 `error.details.workspace`（由调用方读取 `failure.code/message` 判失败）；
     - 瞬时网络错误 / `5xx`：短暂退避重试直到 `ready_timeout` 或 Hub 关闭。
   - **幂等删除（`delete_workspace`）**：`202`（异步删除已受理）、`200` / `204`、`404 (workspace_not_found)` 视为成功；`401` / `403` / `409` / `5xx` 与网络错误抛错，由编排层留在 `cleanup` 状态重试。
   - **禁用重定向**：`urllib` 默认会带着 `Authorization` 跟随重定向，控制面使用拒绝一切 3xx 的 opener。
   - **创建结果不明**：网络错误、`5xx`（含 `503 outcome_unknown`）用同一个 `Idempotency-Key` 重试；仍无结论就抛 `maybe_created=True`。之后按标签 `calltable.job=<id>` 列表查回；响应里 `unavailable_zones` 非空视为没查清，继续重试。
   - 申请 session 的请求体固定为 `{}`，成功状态码为 `201`。

2. **数据面进程启动（`curl --http2` + Connect Server Streaming RPC）**
   - 端点：`POST {endpoint}/kibotos.ctrl.v1.ProcessService/Start`（**不跟随 HTTP 重定向**，遵循 Kibotos 安全规范：绝不把 `credential` 转发到第三方地址）。
   - 请求帧：按 Connect 协议构造 5 字节帧头 `struct.pack(">BI", 0, len(payload))` + UTF-8 JSON：
     ```json
     {
       "argv": ["calltable-kibotos-entrypoint"],
       "environment": {
         "CALLTABLE_JOB_ID": "...",
         "CALLTABLE_EXEC_HOST": "...",
         "CALLTABLE_HUB_URL": "...",
         "CALLTABLE_TOKEN": "...",
         "TS_AUTHKEY": "...",
         "CALLTABLE_GIT_URL": "...",
         "CALLTABLE_GIT_REFS": "...",
         "CALLTABLE_GIT_TOKEN": "..."
       },
       "user": "",
       "pipe": {}
     }
     ```
     （可选字段为空时省略。）
   - **凭据不进 `argv` 与 HTTP 状态分辨**：创建权限 `0600` 的临时文件，写入 curl config（`header = "Authorization: Bearer <credential>"` 与 `header = "Content-Type: application/connect+json"`、`header = "Connect-Protocol-Version: 1"`），并配一份临时响应头文件 `-D <hdr_file>`，以 `curl -q --http2 --proto =https --no-buffer --silent --show-error --max-redirs 0 -D <hdr_file> -K <cfg> -X POST --data-binary @- <url>` 启动，进程结束后在 `finally` 中删除临时文件。请求体通过 `stdin` 管道发送，随后关闭 `stdin`。若响应头状态码非 `200`（如 `401`/`503`），直接按普通 JSON 错误体解析并抛 `KibotosError`，避免误按 Connect 5 字节帧解码。`-q` 必须是第一个参数（不读 `~/.curlrc`）；回环 `http://` 端点仅供测试，改用 `--http2-prior-knowledge --proto =http`。
   - **流式帧解析与断连**：在独立会话（POSIX `start_new_session=True`）中读取 stdout 的 5 字节帧头与对应长度 JSON 负载（受 `process_start_timeout` 约束）：
     - 收到含 `"attached"` 的数据帧（`flag == 0`）：立即终止 `curl` 进程组并返回 `attached`（含 `pid`、`execId`）。Kibotos 保证进程归属于 Workspace，断连后继续运行。
     - 收到含 `"exited"` 的数据帧或 `flag & 2` 的结束帧（含 `"error"`）：立即终止 `curl` 并抛出 `KibotosError`。
     - 单帧上限 16 MiB，超过即报错；HTTP 200 也可能在结束帧里带错误。
     - 超时或意外 EOF（未收到 `attached`）：杀掉 `curl` 进程组并抛出 `KibotosError`。

### 3.4 两步拉起与对账状态机

```
EphemeralProvisioner._launch()
  1. cloud_record_launch(job_id, host, cloud_job=template_desc, vcpu, mem, disk)
  2. git_relay.push_refs(job)  (可选，失败回退 hub bundle)
  3. ws = api.create_workspace(payload, idempotency_key=f"ct-ws-{job_id}")
  4. on_created(ws["id"])      --> 立刻把 execution=wks_... 持久化进 SQLite！
  5. ws = api.wait_workspace(ws["id"], statuses=("available", "failed"), timeout=ready_timeout)
     └─ status != "available" -> 抛 KibotosError（编排层：放回队列 -> 删除）
  6. sess = api.create_session(ws["id"], idempotency_key=f"ct-sess-{job_id}")
  7. api.start_process(sess["endpoint"], sess["credential"], argv=[entrypoint], env=...)
     └─ 失败 -> 抛 KibotosError（编排层：放回队列 -> 删除；执行器已 attach 则算成功）
  8. cloud_update(job_id, execution=ws["id"], state="launched")
```

对账与异常收口：
- **任意拉起步骤失败**：`EphemeralProvisioner` 删除已建出的实例，确认后标记该次 execution 为 `failed` 并记录 `ended`，删除失败则留在 `cleanup` 重试；若属溢出组且尚未 attach，调 `requeue_unattached` 放回队列并启动 `launch_cooldown`，否则直接记任务 `error`。
- **Hub 在步骤 4–8 间崩溃重启**：`cloud_executions` 已有 `execution = wks_...`，重启后对账检测到 `attach_timeout` 到期（或 Workspace 已 `failed`/`stopped`），会调 `DELETE /v1/workspaces/{id}` 并按未 attach 规则放回队列或记失败；即使 Hub 永久失联，Workspace 自身的 `timeout: {seconds: task_timeout, action: "delete"}` 也会在到期后自动删除止费。
- **运行中观测**：`describe` 把 `stopped` / `failed` / `deleting` / `404` 判为 `finished=True`，其中 `stopped` / `failed` 同时 `needs_cleanup=True`（停机后根盘仍计费，必须 `DELETE`）；`unknown` 不算结束；从 `last_stop`（如 `host_memory_exhausted`、`expired`、`guest_shutdown`）、`failure` 及 `guest_observation`（如 `memory_kill_count > 0`、`memory_condition == "saturated"`）和 Workspace 顶层的 `storage_observations`拼出人类可读的诊断 `detail`，写入 `cloud_executions.note` 及任务 `error`（若在报告终态前退出）。
- **任务正常/异常/取消/顶替结束**：一旦 `job.status in TERMINAL`，满 `cleanup_grace`（默认 10s）后立刻调 `delete_workspace(ws_id)` ，受理后写入 `ended = now()`，停止计费并停止累计估算花费。

### 3.5 执行器资产（`calltable/kibotos_assets/`）

1. **`entrypoint.sh`**（git index 模式 `100755`，登记到 `tests/test_repo_layout.py` 的 `EXECUTABLE_PATHS`）：
   - 兼容非 root 用户运行；使用 `mktemp -d` 创建 `0700` 临时状态目录，退出时 `trap` 清理后台 `tailscaled` 与状态目录。
   - **双模式自动探测 `PYTHONPATH`**：
     - 优先检查脚本所在目录的上级（`SCRIPT_DIR/..`，Pack 挂载布局 `/opt/kibotos/packs/<mount>/bin/calltable-kibotos-entrypoint` → `/opt/kibotos/packs/<mount>/calltable`）；
     - 其次回退 `${CALLTABLE_ROOT:-/opt/calltable}`（自包含 Template 布局）。
   - **可选 userspace Tailscale**：当 `TS_AUTHKEY` 非空时，启动 `tailscaled --tun=userspace-networking --state=mem:` 并 `tailscale up`，把 `hub_proxy` 设为 `http://127.0.0.1:1055`，随即 `unset TS_AUTHKEY`；`TS_AUTHKEY` 为空时直接跳过（走直连 HTTPS 或 Kibotos Egress）。
   - **非 root Git 兜底**：Pack 模式下不能修改只读系统配置。入口写一份私有的系统级 git 配置（先写缺省身份、`init.defaultBranch=main`、`advice.detachedHead=false`，最后 include 原来的系统配置，原配置优先），用 `GIT_CONFIG_SYSTEM` 指向它；用户级和仓库级配置仍然优先，任务里的 git 也不受 `GIT_AUTHOR_*` 之类的环境变量影响。
   - **工作目录**：默认 `$HOME/calltable-work`，可用 `CALLTABLE_WORK_DIR` 改根目录。不用 `/tmp`：Workspace 的 `/tmp` 是占内存的 tmpfs。
   - 写出临时 `config.json`（`"token": ""`，令牌保留在环境变量 `CALLTABLE_TOKEN` 中，不落盘；`"use_systemd": false`；`"max_jobs": 1`；`"min_free_gb": 0`；`"runs_max_gb": 0`；`"mirror_root"` 仅在 `/opt/calltable/mirrors` 可写时使用预置镜像，执行器要在里面 fetch；Template 构建时把它 chown 给运行用户）。
   - 最后执行 `python3 -m calltable exec --config "$STATE/config.json" --once --job-id "$CALLTABLE_JOB_ID"`（注意使用 `trap` 清理 `tailscaled` 时不要用 `exec` 吃掉清理钩子，而是透传退出码后由 `trap` 优雅退出）。

2. **`Pack.Containerfile.template`**：
   ```dockerfile
   FROM docker.io/tailscale/tailscale:stable AS tailscale

   FROM scratch
   COPY --from=tailscale /usr/local/bin/tailscaled /usr/local/bin/tailscale /bin/
   COPY calltable /calltable
   COPY entrypoint.sh /bin/calltable-kibotos-entrypoint
   LABEL app.kibotos.pack.schema="v1" \
         app.kibotos.pack.mount="@@MOUNT@@" \
         app.kibotos.pack.path="bin" \
         app.kibotos.pack.version="@@VERSION@@"
   ```
   （要求目标 Template 已含 Python 3.12+ 与 `git`，例如平台自带的 `kibotos-coding`。）

3. **`Template.Containerfile.template`**：
   - 基于 `ARG BASE_IMAGE=python:3.12-slim`，检查/安装 `git`、`python3 >= 3.12`、`ca-certificates`，复制静态 `tailscaled`/`tailscale`，执行 profile 的 `@@INSTALL@@`，写入 `calltable` 到 `/opt/calltable/calltable`、安装 `/usr/local/bin/calltable-kibotos-entrypoint`，设置 `@@ENV@@`。
   - 遵守 Kibotos 规则（**Template 不能以 `root` 运行**）：若 profile 指定了非 root `user` 则切换该用户，否则创建普通用户 `calltable`（带 home 与 `/bin/bash`）并 `USER calltable`。`user` 只接受普通账号名，`root` 和数字 uid 都拒绝。

Pack 的 `bin` 在 `PATH` 中排在 Template 自带工具之后，入口因此按自身所在目录找 `tailscale` / `tailscaled`，不依赖 `PATH`。

### 3.6 运维 CLI（`ct kibotos ...`）

延续 `ct cloudrun` 风格：构建命令默认 **dry-run**（写出构建上下文并打印 `kibo` 命令），加 `--apply` 才真正调用 `kibo`。

| 子命令 | 作用 |
|---|---|
| `ct kibotos status` | 调 `GET /api/providers?provider=kibotos`，输出每台 Kibotos 主机的 zone、本月估算花费/预算、冷却状态与活跃 Workspace 列表 |
| `ct kibotos pack [--host H] [--mount calltable-exec] [--display-name ...] [--pack-id pck_...] [--tag latest] [--context DIR] [--apply]` | 生成通用执行器 Pack 上下文并打印/执行 `kibo pack build <dir> --display-name ... --tag ... --no-input --json`（指定 `--pack-id` 时用 `kibo pack revision build <id> <dir> --tag ... --no-input --json`） |
| `ct kibotos template --project P [--host H] [--template-id tpl_...] [--display-name ...] [--tag latest] [--context DIR] [--apply]` | 按项目 profile 的 `kibotos` 段生成自包含 Template 上下文并打印/执行 `kibo template build`（指定 `--template-id` 时用 `kibo template revision build`）；新建时主机配了 `zone` 就加 `--zone` |

---

## 4. 安全边界与已知限制

1. **零命令行凭据泄露**：Hub 调用 `curl` 时用 `0600` 临时 `-K` 配置文件传 data-plane `credential`，用 stdin JSON 传 `CALLTABLE_TOKEN`/`TS_AUTHKEY`/`CALLTABLE_GIT_TOKEN`；控制面 `api_key` 仅存在于内存与 HTTPS 请求头，绝不写入日志、SQLite 或 `/api/providers` 响应。
2. **执行器环境隔离**：`CALLTABLE_TOKEN` 不写入 `config.json`；`executor.py` 的 `HUB_CREDENTIAL_ENV` 在拉起用户任务命令前剥离 `CALLTABLE_TOKEN`、`TS_AUTHKEY`、`CALLTABLE_GIT_TOKEN`。
3. **Git 中转安全**：严格复用 `gitrelay.py` 的 fail-closed 可见性探测；公开或无法确认可见性的仓库一律拒绝推送临时 ref 并回退 hub bundle。
4. **Kibotos 平台侧边界**：Kibotos 文档明确提示，同组织内任何拥有 `workspaces:read` 权限的 API Key 可读取 Workspace 内全部文件（包括 root 文件）。建议为 calltable 使用独立组织或严格管控 API Key 范围；使用 `kibotos.git` 时使用最小只读权限、短生命周期令牌。
5. **真机上线前待确认项**：当前 Kibotos 公开文档仅列 `nrt-1`（东京，官网另标注上海，其余地区 Planned），且「定价与计费」页为「即将推出」；正式接入生产 Hub 前需使用真实账号确认可用区、单机最大 vCPU/内存/磁盘、并发 Workspace 配额、是否支持嵌套容器以及实际账单口径。

---

## 5. 测试与验收策略

1. **零回归基线**：既有全量测试（重点含 `test_cloudrun.py`、`test_cloudrun_e2e.py`、`test_hub.py`、`test_dashboard.py`、`test_cli.py`、`test_repoconf.py`、`test_supersede.py`、`test_repo_layout.py`）不做降级修改，全部通过。
2. **新增测试套件**：
   - `tests/test_provider.py`：多 provider 同 Hub 共存与独立线程调度、`GET /api/providers`（含 `?provider=` 过滤）与 `/api/cloudrun` 兼容、`hosts_view()` `provider` / `provider_state` / `cloudrun` 字段、跨 provider 溢出组过滤、可选 `monthly_budget_usd: null`、`cleanup_grace` 差异化行为、`cloud_executions.disk_gib` 迁移。
   - `tests/test_kibotos.py`：`KibotosSettings` 校验与按秒/根盘超额计费、标签清洗、Pack 与 Template 解析及上限 4 校验、基于真实本地 HTTP Server 测试 `HttpKibotosAPI` 控制面（含 `/wait` 408 续等与 409 `unexpected_status`、幂等删除 404）、基于假 `curl` 脚本测试 Connect 5 字节帧（`attached` / `exited` / `EndStreamResponse` 错误 / 超时 / 校验 `argv` 无密钥）、两步拉起中途失败自动 `DELETE` 与 Hub 重启后孤儿清理、对账 `last_stop`/`failure`/`guest_observation` 诊断、溢出放回队列与冷却、`kibotos.git` 中转、`ct kibotos status/pack/template` CLI 与上下文生成。
   - `tests/test_kibotos_e2e.py`：真实 Hub + 真实 `calltable/kibotos_assets/entrypoint.sh`（同时覆盖 **Pack 目录布局** 与 **Template 目录布局**）+ 假 `KibotosAPI` 端到端跑通任务提交、attach、日志上传、产物收集、取消/顶替回收以及任务终结后自动触发 `DELETE`。
3. **合并前门禁**：遵循 `AGENTS.md`，合入 `main` 前必须在目标提交上跑通 `python bin/ci-local`（`devpc` Linux + `yiqipc` Windows 双端全绿）。

---

## 6. 实施拆解（Issue 路线图）

为保证每个 PR 职责聚焦、便于并行评审与独立验收，按以下 4 个有序 Issue 落地（均关联 `#39` 与本设计文档）：

1. **Issue 1：抽离通用按需 Provider 抽象并迁移 Cloud Run**
   - 交付：`calltable/gitrelay.py`、`calltable/provider.py`、`config.py`/`db.py`/`hub.py`/`cli.py`/`dashboard.js`/`doctor.py` 泛化、`cloudrun.py` 迁移至 `EphemeralDriver`、`tests/test_provider.py`。
   - 门禁：全部既有测试（含 `test_cloudrun*`、`test_dashboard`、`test_cli`）与新单测通过，零行为回归。
2. **Issue 2：实现 `provider: "kibotos"` 核心驱动与 Hub 接线**
   - 交付：`calltable/kibotos.py`（`KibotosSettings`、`KibotosAPI`/`HttpKibotosAPI` 控制面 `urllib` + 数据面 `curl --http2` Connect RPC、`KibotosDriver`）、`config.py`/`profiles.py`/`repoconf.py`/`provider.py` 注册、`tests/test_kibotos.py`。
   - 依赖：Issue 1。
3. **Issue 3：交付 Kibotos 执行器资产、`ct kibotos` CLI 与端到端测试**
   - 交付：`calltable/kibotos_assets/`（`entrypoint.sh`、`Pack.Containerfile.template`、`Template.Containerfile.template`）、`tests/test_repo_layout.py` 可执行位登记、`calltable/kibotos_cli.py` 与 `cli.py` 接线、`tests/test_kibotos_e2e.py`。
   - 依赖：Issue 2。
4. **Issue 4：补齐协议规范、样例配置、中英文文档与真机验收清单**
   - 交付：`spec/calltable-protocol.md`、`config.example.json`、`profiles/examples/webapp@kibotos.json`、`README.md`、`README.zh-CN.md`。
   - 依赖：Issue 2、Issue 3。
