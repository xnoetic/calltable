<p align="center">
  <img src="docs/images/hero.zh-CN.svg" width="100%"
       alt="calltable：一张纸质号票，旁边是叫号屏。取号、排队、叫号。">
</p>

<h1 align="center">calltable</h1>

<p align="center">
  <b>给 AI 编程 agent 用的验证任务队列。</b><br>
  取号、排队、叫号。
</p>

<p align="center">
  <a href="README.md">English</a> · <b>简体中文</b>
</p>

<p align="center">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white">
  <img alt="依赖：仅标准库" src="https://img.shields.io/badge/dependencies-stdlib%20only-2ea44f">
  <img alt="平台：Linux、macOS、Windows" src="https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-5b8def">
  <img alt="Google Cloud Run：按需拉起的执行器" src="https://img.shields.io/badge/Cloud%20Run-on--demand%20executors-4285F4?logo=googlecloud&logoColor=white">
  <img alt="许可证：Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue">
</p>

笔记本上的 agent 要跑全量测试、门禁脚本或者很慢的端到端测试，但这些活该放到更强的机器上。`calltable` 让所有机器共用一个队列：agent 提交一条命令，拿到任务 id 和排队位置；叫到号跑完后，拿回真实的退出码，以及日志、资源采样和产物。

* **hub**：唯一的权威调度器。一个 SQLite 数据库，命名锁、按主机划分的槽位、日志和产物存储，外加一页控制室看板（暗/亮双主题、主机详情弹窗、行内展开任务详情和实时动态栏）。
* **执行器**：每台机器一个。认领任务，检出确切的那个提交，在隔离的进程树里跑命令，实时回传日志和采样。
* **Cloud Run 主机**：可选，按需拉起的执行器。主机可以由 Google Cloud Run job 承载，队列空着时什么都不跑，也不计费。
* **Kibotos 主机**：同样按需，每个任务一台 [Kibotos](https://docs.kibo.to) microVM。
* **CLI**：`ct run / ls / show / logs / cancel / wait / hosts / drain / seed / doctor / setup / self-update / cloudrun / kibotos`。

只需要 Python 3.12+ 标准库、SQLite 和 `git` 命令行。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png">
    <img src="docs/images/dashboard-light.png" width="100%"
         alt="calltable 单页看板：分段槽位格阵主机舱、排队与任务表（行内折叠展开详情与日志）以及右侧实时动态栏。">
  </picture>
</p>
<p align="center"><sub>内置单页看板（暗/亮双主题跟随系统并可切换，演示数据）</sub></p>

<p align="center">
  <img src="docs/images/host-modal-dark.png" width="100%"
       alt="从主机舱打开的主机详情弹窗：全部槽位分组、该主机上运行中的任务，以及 OS、版本、心跳、磁盘、内存、load、标签等系统遥测。">
</p>
<p align="center"><sub>点击主机舱弹出完整槽位、运行中任务和系统遥测；点击任务行在原地展开任务详情。</sub></p>

## 目录

* [为什么用队列而不是直接 SSH](#为什么用队列而不是直接-ssh)
* [工作原理](#工作原理)
* [快速开始](#快速开始)
* [Cloud Run 主机](#cloud-run-主机)
* [Kibotos 主机](#kibotos-主机)
* [CLI](#cli)
* [给 AI agent 用](#给-ai-agent-用)
* [配置](#配置)
* [Profile](#profile)
* [仓库声明（`.calltable.json`）](#仓库声明calltablejson)
* [安全](#安全)
* [测试](#测试)
* [文档](#文档)
* [许可证](#许可证)

## 为什么用队列而不是直接 SSH

几个 agent 共用少数几台构建机时，“直接 SSH 上去跑”很快就不行了：两轮全量测试争抢 `obj/bin` 目录、端口和内存；失控的进程在 shell 退出后还活着；一次绿灯到底验证的是哪个基线，谁也说不清。calltable 把这些变成确定的事实：

* **跑的是哪个基线。** 工作区（包括未跟踪、未被忽略的文件）做成一个临时提交作为快照，以增量 git bundle 传过去。工作区干净时直接用真实的 `HEAD`，不额外造快照提交。
* **现在在跑什么。** 只有主机、槽位上限和所有命名锁都空闲时才派发任务，整个判断在一个 `BEGIN IMMEDIATE` 事务里完成。
* **发生了什么。** 实时日志、每 10 秒一次的 CPU/内存采样、退出码，以及按 glob 收集并记下 sha256 的产物。
* **崩了怎么办。** 执行器在心跳里上报实例 id 和手上的任务；执行器重启了、从心跳里消失了，或者主机 15 分钟没动静，hub 都会回收这些任务。终态在上报之前先原子写进本地待发文件，执行器崩了也不会丢；没送达的结果在每次心跳前重放，重启后的执行器会先等上一个实例的结果送出去（最多 5 分钟）再发第一次心跳——否则那次心跳会把这些任务按 `worker changed` 回收。执行器发现 hub 已经不认某条任务是它在跑（已经结算、放回了队列，或者记在别人名下），就在本地把这条任务停掉，不再为它上报。
* **取消。** 整个进程树一起杀掉（Linux 上用 systemd scope / 进程组，Windows 上用 Job Object + `taskkill /T /F`）。任务结束时也一样：它留下的进程会被终止，包括自己脱离了任务进程组的那些（没有 systemd 的 Linux 上，按进程环境里每次启动各不相同的 token 找到它们）。执行器认不出来的残留进程不会让任务一直停在 `running`：执行器等 15 秒就不再读任务的输出，照常记下结果，并在 `error` 里说明。

## 工作原理

<p align="center">
  <img src="docs/images/lifecycle.zh-CN.svg" width="100%"
       alt="一个号的四个阶段：用 ct run 取号，拿到取号回执；以 queued 状态排队；叫到号后在隔离的检出目录里运行；拿回退出码、日志和产物。终态有 succeeded、failed、timeout、error 和 cancelled。">
</p>

1. **取号。** `ct run` 给工作区做快照，作为 git bundle 上传，然后返回取号回执：任务 id、前面还有几个任务、预计等待和预计耗时。
2. **排队。** 任务处于 `queued`，直到它的主机有空闲槽位、也没有锁冲突。`ct wait` 靠长轮询阻塞等待，也可以让 webhook 来叫你。不用写轮询循环。
3. **叫号。** 任务变成 `running`。执行器把那个确切的提交检出到自己的目录，在独立的进程树里跑命令，实时回传日志和资源采样。
4. **结果。** 一个终态（`succeeded`、`failed`、`timeout`、`error` 或 `cancelled`），真实的退出码、完整日志和收集到的产物。

<p align="center">
  <img src="docs/images/architecture.zh-CN.svg" width="100%"
       alt="架构：AI agent 用 ct run 向 hub 提交任务，hub 包含 HTTP API、SQLite 数据库、git mirror、调度器和 janitor。Linux 和 Windows 执行器从 hub 认领任务；Cloud Run 主机按需启动容器，容器接管为它预留的任务。">
</p>

<details>
<summary>同一张图的文字版</summary>

```
              ┌──────────────────────────── hub ─────────────────────────────┐
  ct run ───► │ HTTP JSON API (Bearer token)                                 │
  (agent)     │   SQLite: jobs / hosts / bundles / logs / samples / artifacts│
              │   bare mirrors: data/mirrors/<project>.git                   │
              │   scheduling: host + slot limit + named locks, atomically    │
              │   reconciliation: worker id + heartbeat + 15 min silence     │
              └───────▲────────────────────────┬─────────────────────────────┘
                      │ claim/heartbeat/finish │ bundle / artifacts / logs
        ┌─────────────┴──────────────┐  ┌──────┴─────────────────────────────┐
        │ exec @runner-a (Linux)     │  │ exec @runner-b (Windows)           │
        │ systemd-run --user --scope │  │ Job Object                         │
        │ systemctl show sampling    │  │ CREATE_SUSPENDED → assign → resume │
        └────────────────────────────┘  └────────────────────────────────────┘

        ┌─ host "cloudrun" (provider: no resident executor) ────────────────┐
        │ hub: gcloud run jobs execute ──► container: calltable exec --once │
        │      ──► POST /api/exec/jobs/<id>/attach ──► same executor path   │
        └───────────────────────────────────────────────────────────────────┘
```

</details>

* **hub 是唯一的权威。** 执行器只管认领；槽位和锁的检查，与把任务标成 `running` 在同一个事务里完成。
* **锁有两种作用域。** `fullgate` 是全局锁（跨主机互斥）；`fullgate@{host}` 按主机生效，认领时展开成实际的主机名。
* **主机组。** `--host linux` 展开成一个有序的成员列表；一个任务只会被其中一个成员认领：第一个在线、有空闲槽位且没有锁冲突的成员。（配置里的 `groups`。）成员不会拿另一台主机的 profile 跑任务：项目在首选成员上有 profile 时，没有自己 profile（`<project>@<成员>`、`<project>@*`、`*@<成员>`）的成员不接这个任务，profile 是 `unsupported` 的成员也不接；项目在首选成员上没有 profile 时照旧发给所有成员。认领时会再按同一条规则检查一遍，所以 profile 改动后 hub 重启，已经在排队的任务也按新 profile 走。
* **槽位按主机配置**（`heavy: 2, light: 1`，…）。主机没配置的槽位，上限是 0；不配上限不等于“并发不限”。槽位按类别限制，执行器的 `max_jobs` 限制总数。执行器在心跳里报告它，主机在跑的任务到了这个数，hub 就不再给它派任务，组任务会交给下一个成员，而不是一直等它。
* **每个任务独立检出**：`git clone --shared --no-checkout` 加一次 detached 检出。刻意不用 `git worktree`，因为并发的 worktree 共享 `refs/remotes/origin/main`，会互相覆盖。
* **代码以 bundle 传输。** 客户端上传增量 bundle，hub 把它导入 bare mirror，执行器再下载。链路慢时，可以用 `ct seed` 从本地检出预先填好 mirror。
* **两类主机。** 静态主机上有常驻执行器，自己认领任务。provider 主机（`"provider": "cloudrun"` 或 `"kibotos"`）没有执行器：hub 替它预留任务，再为这个任务启动一个容器或 microVM。见 [Cloud Run 主机](#cloud-run-主机)和 [Kibotos 主机](#kibotos-主机)。
* **Tailscale 可选。** 代码里没有哪里依赖 Tailscale：hub 用任意地址都行，走 HTTP/HTTPS 加 bearer token。Tailscale 只是给同一套部署提供一个方便的私有网络（见 `ct doctor`）。

## 快速开始

环境要求：**Python 3.12+** 和 `git`。不需要任何第三方 Python 包。

```bash
# 1. 安装客户端（macOS / Linux）：克隆到 ~/.calltable/src，并链接 `ct`
curl -fsSL https://raw.githubusercontent.com/xnoetic/calltable/main/bin/install.sh | bash
#    或者在检出目录里：  bash bin/install.sh
#    Windows（不需要管理员权限）：
#      powershell -ExecutionPolicy Bypass -File .\bin\install.ps1

# 2. 指向 hub 并把 token 存进 ~/.calltable/config.json（Unix 上权限为 chmod 0600）
ct setup --hub http://hub.example.internal:8091 --token "$(cat my.token)"
ct doctor          # 输出一行 MODE=...，退出码 0 表示就绪
ct doctor --json   # 同样的检查，输出一个 JSON 对象，给脚本用
ct config show     # 实际用的是哪个配置文件；从不输出 token

# 3. 在 git 仓库里提交任务，并等待结果
ct run --project myproj --host runner-a --wait -- pytest -q
echo "exit=$?"
```

在负责队列的那台机器上运行 hub：

```bash
mkdir -p ~/.config/calltable
cp config.example.json ~/.config/calltable/config.json   # 编辑 hosts/token
python -m calltable hub --config ~/.config/calltable/config.json
# 看板：http://127.0.0.1:8091/?token=<token>
```

在每台干活的机器上运行执行器（Linux 上有 `systemd-run --user --scope` 就用它，没有就用普通进程组；这时 `memory_max` 是软上限：执行器采样整棵进程树的内存，进程之间共享的页只算一份（PSS），连续两次采样超过上限就停止任务）：

```bash
cp config.example.json config.exec.json   # 设置 exec_host、hub_url、token、runs_root
python -m calltable exec --config config.exec.json
```

没有闲置的机器？跳过执行器，让 hub 按需启动容器或 microVM：见 [Cloud Run 主机](#cloud-run-主机)和 [Kibotos 主机](#kibotos-主机)。

部署辅助文件在 `deploy/` 里（`systemd` unit 和 slice、先 drain 再重启的脚本、跑交互式桌面测试用的 Windows 登录任务、一个 WSL 任务）。

## Cloud Run 主机

Cloud Run 主机就是按需拉起的执行器：主机背后可以不是一台常开的机器，而是 Google Cloud Run **job**。队列空着时什么都不跑（也不计费）；每个任务拿到一个全新的容器，跑完就退出。

<p align="center">
  <img src="docs/images/cloudrun.zh-CN.svg" width="100%"
       alt="Cloud Run 流程：任务在 cloudrun 主机上排队；hub 预留这个任务，运行 gcloud run jobs execute；新容器用 userspace Tailscale 加入 tailnet，接管预留的任务，运行并回传日志；之后容器退出，停止计费。达到月度预算后不再拉起新容器。">
</p>

| | 常驻执行器 | Cloud Run 主机 |
|---|---|---|
| 空闲时的成本 | 机器一直开着 | 什么都不跑 |
| 启动 | 一有空闲槽位就开始 | 先等容器冷启动 |
| 工具链 | 机器上装了什么就用什么 | 每个项目一个镜像，按它的 profile 构建 |
| 代码传输 | 增量 bundle，导入常驻的 mirror | 容器每次都是新的，所以每个任务都传整包 |
| 平台 | Linux、Windows、macOS | Linux 容器 |
| 容量 | 整台机器 | 按槽位，默认 2 vCPU / 8 GiB（`light`）和 8 vCPU / 32 GiB（`heavy`） |

agent 用起来和其他主机没有区别：

```bash
ct run --project webapp --host cloudrun --wait -- dotnet test
```

### 配置步骤

以下命令都在 hub 机器上运行，那台机器上要装好 `gcloud` 并已登录。

**1. 把主机加进 hub 配置。**

```json
"hosts": {
  "cloudrun": {
    "slots": {"heavy": 2, "light": 4},
    "provider": "cloudrun",
    "cloudrun": {
      "project": "my-gcp-project",
      "region": "us-central1",
      "service_account": "calltable-exec@my-gcp-project.iam.gserviceaccount.com",
      "hub_url": "http://100.64.0.10:8091",
      "monthly_budget_usd": 120,
      "on_budget_exceeded": "queue",
      "max_task_timeout": "3h",
      "resources": {
        "light": {"cpu": 2, "memory": "8Gi"},
        "heavy": {"cpu": 8, "memory": "32Gi", "disk": "10Gi"}
      }
    }
  }
}
```

**2. 一次性准备好 GCP 项目。** `bootstrap` 会打印一组命令：启用 Cloud Run、Artifact Registry、Secret Manager 和 Cloud Build 这几个 API，创建镜像仓库和两个 secret，并授予所需角色。之后在你自己的 shell 里写入 secret 的值。

```bash
ct cloudrun bootstrap --hub-account calltable-hub@PROJECT.iam.gserviceaccount.com
printf %s "$CALLTABLE_TOKEN" | gcloud secrets versions add calltable-hub-token --data-file=-
printf %s "$TS_AUTHKEY"      | gcloud secrets versions add calltable-tailscale-authkey --data-file=-
```

**3. 在这台主机的 profile 里写明项目的工具链**（见 `profiles/examples/webapp@cloudrun.json`），然后构建镜像。

```json
"cloudrun": {
  "base_image": "mcr.microsoft.com/dotnet/sdk:10.0",
  "install": ["apt-get update && apt-get install -y --no-install-recommends python3 git"],
  "env": {"DOTNET_NOLOGO": "1"},
  "image": "optional: a prebuilt image instead of <registry>/<project>:latest"
}
```

```bash
ct cloudrun image --project webapp            # 构建上下文 + `gcloud builds submit`（只打印，不执行）
ct cloudrun image --project webapp --apply
ct cloudrun image --project webapp --builder docker --apply   # 或者本地 docker build + push
```

**4. 创建 job 定义**，每个槽位一个（`ct-webapp-light`、`ct-webapp-heavy`）。

```bash
ct cloudrun jobs --project webapp             # `gcloud run jobs deploy`（只打印，不执行）
ct cloudrun jobs --project webapp --apply
```

**5. 重启 hub**，让它加载新主机。然后提交一个任务，留意花费。

```bash
ct run --project webapp --host cloudrun --wait -- dotnet test
ct cloudrun status     # 本月至今的估算花费、预算、活跃的 execution
```

`bootstrap` / `image` / `jobs` 命令不加 `--apply` 时，都只打印将要执行的命令。执行器镜像由 calltable 负责：`base_image` + git + Python 3.12+（没有就装）+ profile 里的 `install` 步骤 + calltable + Tailscale。

### 内部机制

* **同一套调度器。** 槽位、锁和 drain 的规则与其他主机完全一样；`slots` 限制同时运行的 Cloud Run execution 数量。用 `--host cloudrun` 指定它，或者把它放在主机组的最后，只接溢出的任务（见[溢出组](#溢出组cloud-run-兜底)）。
* **预留、执行、接管。** hub 里有一个专用线程（和 janitor 分开，`gcloud` 再慢也不会拖住其他主机的日常清理）替这台主机预留一个排队中的任务（任务变成 `running`，worker 是 `pending:` 占位），然后带上 `CALLTABLE_JOB_ID` 运行 `gcloud run jobs execute ct-<project>-<slot> --async`。容器里运行 `calltable exec --once --job-id <id>`，通过 `POST /api/exec/jobs/<id>/attach` 接管任务，之后和普通执行器一样（bundle、日志、采样、产物、终态）。provider 主机上，普通的 `claim` 会被拒绝。
* **对账。** execution 在任务上报结果前就结束了，任务记为 `error`；任务已经结束而 execution 还在跑，就取消 execution；execution 在 `attach_timeout`（15 分钟）内没人接管，或者执行器停止心跳超过 `heartbeat_timeout`（15 分钟），就取消它，任务记为失败（还没接管过的组任务改为放回队列，见下文）。如果某次预留的拉起 hub 没来得及记下（比如拉起到一半 hub 重启了），这条预留同样受接管超时和心跳超时约束，只是不发取消调用，这样它不会一直占着槽位，也不会无休止地累计估算花费。job 定义用 `--max-retries=0`，calltable 已经结束的任务，Cloud Run 不会再跑一遍。
* **超时。** 每次 execution 的 `task timeout = job timeout + timeout_grace`（5 分钟），上限是 `max_task_timeout`（默认 3 小时）。
* **月度花费封顶。** hub 估算本月（UTC）的花费：每个 execution 的存活时间 ×（vCPU 单价 × vCPU + 内存单价 × GiB），按 Cloud Run 最少计 1 分钟，价格用 us-central1 的公开价（`cpu_price` 0.000018 USD/vCPU-s，`memory_price` 0.000002 USD/GiB-s，其他区域自行覆盖）。估算不扣免费额度和赠金，所以会偏高。估算达到 `monthly_budget_usd` 后不再拉起新的 execution：任务继续排队（`on_budget_exceeded: "queue"`）或直接失败（`"fail"`）。已经在跑的 execution 不受影响。`ct cloudrun status`（或 `GET /api/cloudrun`）显示本月至今的估算。GCP 里的真实预算提醒也要设：这个封顶只是估算，不是账单。看板、`ct hosts` 和 `ct doctor` 会把 Cloud Run 主机单独显示成在线、预算已用完（`over_budget`）、冷却中（`cooling_down`）或已停用，而不是笼统的离线。
* **身份。** hub 调用 Cloud Run 时，用的是 hub 机器上 `gcloud` 当前登录的身份（ADC/用户登录，或者 `calltable-hub@…` 这样的服务账号，需要 `roles/run.developer`，以及在执行器服务账号上的 `iam.serviceAccountUser`）。容器以 `service_account` 运行，只读取两个 Secret Manager secret：hub token 和 Tailscale auth key（另有一个可选的 git 只读 token，见下面的 `cloudrun.git`）。执行器交给任务命令的环境里，这些变量（`CALLTABLE_TOKEN`、`TS_AUTHKEY`、`CALLTABLE_GIT_TOKEN`）都会去掉。

### 溢出组：Cloud Run 兜底

把 Cloud Run 主机放在组的**最后**，排在专用主机之后：

```json
"groups": {"linux": ["host-a", "host-b", "cloudrun"]}
```

发给 `--host linux` 的任务，`host-a` 或 `host-b` 有空位就在那里跑，两台都满了或离线才去 Cloud Run。

* **哪些任务会溢出。** 只有为 Cloud Run 主机单独写了 `<project>@cloudrun` profile（且不是 `unsupported`）的项目，任务的目标里才保留这台主机；`<project>@*` 或 `*@cloudrun` 这样的通配 profile 不算。其他项目的组任务只会等专用主机。直接用 `--host cloudrun` 提交的任务不需要 profile，和以前一样。一个任务最多保留一台 Cloud Run 主机：组里列了多台时，只用项目有 profile 的第一台（hub 启动时会对这样的组打警告）。
* **开跑前失败。** 拉起失败、execution 在执行器接管前就结束、或者 `attach_timeout` 内没人接管，hub 会取消 execution（如果有），把任务放回队列并去掉 Cloud Run 主机：排队位置不变，锁恢复成提交时的样子，并发出 `job.requeued` 事件（SSE；已经收到 `job.started` 的 webhook 也会收到）。`ct show` 的 `requeued` 一行写着原因。目标只有 Cloud Run 主机的任务仍然记为 `error`，执行器接管之后的失败也一样。
* **冷却。** 组任务这样放回队列之后，hub 在 `launch_cooldown`（5 分钟，`0` 表示关闭）内不再给这台主机预留任务。直接发给 Cloud Run 主机的任务失败照旧记为 `error`，不触发冷却。冷却期间调度器把这台主机当作不可用：组任务交给下一台有空位的专用主机，直接发给它的任务继续等。`ct cloudrun status` 会显示冷却状态和原因。
* **已知限制。** 某条投递重试时，webhook 接收端看到的顺序可能是乱的；`ct wait --until started` 在任务被预留给 Cloud Run 时就返回，那时容器还没有接管。
* **资源档位。** hub 级的 `resource_defaults` 是按多个任务共用一台专用主机来定的。Cloud Run 上的任务独占容器，所以给 Cloud Run 主机单独配 `hosts.cloudrun.resource_defaults`，每个槽位的 `memory_max` 比容器内存略小（比如 32 GiB 的 `heavy` 容器配 `28G`）。

### 代码经 GitHub 中转（`cloudrun.git`）

每次 execution 都从空容器开始，默认要从 hub 以 git bundle 的形式下载项目的完整历史。hub 的链路很慢时，可以改走一个从 Google Cloud 访问很快的 git 托管。按项目在 profile 里开启：

```json
"cloudrun": {
  "base_image": "...",
  "git": {
    "url": "https://github.com/OWNER/REPO.git",
    "push_url": "git@github.com:OWNER/REPO.git",
    "branch": "main",
    "token_secret": "calltable-git-myproject"
  }
}
```

* `url`：写了就开启；容器和镜像构建都从它取代码。必须是 `http://` 或 `https://` URL（本地路径或 `file://` URL 也可以，用于测试和本机环境）；ssh 和 `git@host:path` 形式会被拒绝。
* `push_url`（默认同 `url`）：hub 往这里推，用的是 hub 进程自己的 git 凭据（ssh key 或 credential helper）；git 以非交互方式运行并带超时。可以用 ssh 或 `git@host:path`，但必须和 `url` 指向同一个仓库（主机和路径相同；不看协议、端口、用户名、主机大小写和 `.git` 后缀）。
* 两个 URL 里都不能带凭据：http(s) URL 不能带用户名或 token，ssh URL 不能带口令（只写 `git@` 这样的用户名可以）。
* `branch`（默认 `main`）：打进镜像的分支。
* `token_secret`：Secret Manager 里的 secret 名称，内容是一个有读权限的 HTTPS token。没写这个键时用主机级默认值 `hosts.<name>.cloudrun.git_token_secret`（多个项目共用一个 token 时方便）；显式写 `""` 或 `null` 表示不注入 token。要把 `roles/secretmanager.secretAccessor` 授给执行器服务账号（运行时用；`ct cloudrun jobs` 会把 `CALLTABLE_GIT_TOKEN` 加进 `--set-secrets`）和 Cloud Build 的服务账号（构建镜像时用）。

流程：

1. `ct cloudrun image`（仅 Cloud Build 构建器）生成 `cloudbuild.yaml`，第一步把 `branch` clone 成裸的单分支镜像，打进镜像的 `/opt/calltable/mirrors/<project>.git`；token 以 HTTP header 的形式经环境配置传入，不会留在镜像里。`docker` 构建器不预置，并会明确提示。隔一段时间重建一次镜像，预置的历史才不会太旧。
2. 拉起 execution 之前，hub 把任务的提交（有基线时连同基线）从自己的镜像推到隐藏 ref `refs/calltable/jobs/<job id>/head` 和 `.../base`，并把 `CALLTABLE_GIT_URL`、`CALLTABLE_GIT_REFS` 传给 execution。所以快照（**包括未提交的改动**）会以临时 ref（不是分支）的形式进入那个仓库；execution 记录关闭后删除，删除失败会在之后的对账里重试；超过 24 小时仍删不掉就放弃，把可能残留的 ref 打进日志并写进该 execution 记录的 note，留待人工清理。
3. 容器把这些 ref 取进预置的镜像（只传最近的增量），提交到手就不再向 hub 要 bundle。

任何一步失败（推送、取代码、缺提交）都会回退到 hub bundle，不会让任务失败。

> **只对私有仓库开启。** 任务快照里有未提交、未跟踪的改动。推到公开仓库的话，任务运行期间任何人都能取到；ref 删除后的一段时间里，提交仍可能凭 id 被取到。
> 作为保护，每次推送前 hub 会在关闭所有凭据来源的情况下，对 `http(s)` 的 `url` 匿名执行 `git ls-remote`（结果缓存 10 分钟）：成功说明仓库公开，不推送；无法确认可见性（超时、网络错误、无法识别的报错、HTTP 403）时同样不推送（fail closed）。两种情况任务都改用 hub bundle。因为只有 http(s) 能检查，`url` 必须是 http(s)；本地路径不检查（它不可能是公网仓库）。

### 通过 userspace Tailscale 访问 hub

hub 不对公网开放。设置了 `TS_AUTHKEY` 时（job 定义里的 secret `calltable-tailscale-authkey`），容器入口会启动 `tailscaled --tun=userspace-networking --state=mem:`（不需要 TUN 设备；节点是临时的，随容器一起消失），并且**只**让执行器的 hub 客户端走它的本地 HTTP 代理（`hub_proxy`）。任务自己的网络流量不经过 tailnet。auth key 用可复用、临时（ephemeral）、预批准、带 tag 的那种，`hub_url` 填 hub 的 tailnet IP。不用 Tailscale 的话，就把 hub 放到 TLS 反向代理后面，改用那个 URL。

Cloud Run 的文件系统在内存里：检出的代码会占用内存配额。构建很大时，给 heavy 任务配一块 `disk`（挂载在 `/work` 的临时磁盘，默认每个实例 10 GiB）。

### 容器里的孤儿进程

镜像里没有 init：容器入口最后 `exec` 执行器，所以执行器一启动就是 PID 1，任务留下的孤儿进程（父进程先退出的后台进程）都会过继给它。执行器发现自己是 PID 1 时会 fork 一次：父进程留下当最小的 init，只负责转发信号、回收所有退出的子进程，并在执行器退出后用同样的退出码退出；子进程继续当执行器。这样孤儿一退出就被回收，不会以僵尸的形态一直攒到这次 execution 结束。常驻主机上执行器不是 PID 1，行为不变。镜像不需要 `tini` 或 `--init`；如果你自己加了，执行器就不再是 PID 1，回收交给它来做。

### 配置项参考

所有配置项都在 `hosts.<name>.cloudrun` 下。只有 `project` 必填。

| 配置项 | 默认值 | 含义 |
|---|---|---|
| `project` | （必填） | GCP 项目 id |
| `region` | `us-central1` | Cloud Run 和 Artifact Registry 所在区域 |
| `service_account` | 无 | 容器运行时的身份 |
| `hub_url` | hub 的 `public_url` | 容器访问 hub 用的 URL |
| `resources` | `light` 2 vCPU / 8Gi，`heavy` 8 vCPU / 32Gi | 每个槽位的 `cpu`、`memory` 和可选的 `disk` |
| `monthly_budget_usd` | `120` | UTC 自然月的估算花费上限 |
| `on_budget_exceeded` | `queue` | `queue` 让任务继续等，`fail` 让任务直接失败 |
| `cpu_price`、`memory_price` | `0.000018`、`0.000002` | 每 vCPU 秒、每 GiB 秒的美元单价 |
| `max_task_timeout`、`timeout_grace` | `3h`、`5m` | execution 超时上限，以及在任务超时之上追加的宽限 |
| `attach_timeout`、`heartbeat_timeout` | `15m`、`15m` | 没人接管或没有心跳的 execution 多久后取消 |
| `launch_cooldown` | `5m` | 拉起失败或接管超时后暂停预留新任务多久；`0` 关闭 |
| `reconcile_interval` | `60s` | 多久对账一次 |
| `job_prefix` | `ct` | job 定义命名为 `<prefix>-<project>-<slot>` |
| `repository`、`registry` | `calltable`、`<region>-docker.pkg.dev/<project>/<repository>` | 项目镜像推送到哪里 |
| `hub_token_secret`、`tailscale_authkey_secret` | `calltable-hub-token`、`calltable-tailscale-authkey` | Secret Manager 里的 secret 名称 |
| `git_token_secret` | 无 | profile 没写 `token_secret` 键时，`cloudrun.git` 默认使用的 Secret Manager secret |
| `enabled` | `true` | 设为 `false` 后不再拉起新的 execution |
| `gcloud` | 从 `PATH` 中查找 | hub 机器上 `gcloud` 可执行文件的路径 |

## Kibotos 主机

`"provider": "kibotos"` 的主机给每个任务单独一台 [Kibotos](https://docs.kibo.to) Workspace（microVM）。hub 建好 Workspace，在里面启动执行器，任务结束后删除。调度、槽位、预算、冷却和[溢出组](#溢出组cloud-run-兜底)与 Cloud Run 主机相同，那一节里的“Cloud Run 主机”换成“Kibotos 主机”、profile 换成 `<project>@kibotos` 即可。一个任务最多保留一台按需主机，不论属于哪个 provider。

这个 provider 目前只用假服务测试过（见[测试](#测试)），还没有用真实的 Kibotos 账号跑过。先用一个小任务和较低的预算试。

### 配置 Kibotos 主机

hub 机器上需要支持 HTTP/2 的 `curl`。Kibotos 命令行（`kibo`）只有下面两条构建命令用到，用它自己的登录状态。

**1. 添加主机**（见 `config.example.json`），并在 hub 进程的环境里设置它引用的变量：

```json
"kibotos": {
  "slots": {"heavy": 2, "light": 4},
  "provider": "kibotos",
  "kibotos": {
    "api_key_env": "KIBOTOS_API_KEY",
    "zone": "nrt-1",
    "template": "kibotos-coding",
    "exec_pack": "pck_REPLACE_ME",
    "hub_url": "http://100.64.0.10:8091",
    "tailscale_authkey_env": "CALLTABLE_KIBOTOS_TS_AUTHKEY"
  }
}
```

API key 需要 `workspaces:read` 和 `workspaces:write`。

**2. 把执行器放进 Workspace。** 有两种方式：

* **Pack 模式**，上手最快。所有项目共用一个装着执行器和 Tailscale 的 Pack，只读挂载，可以配任何带 `git` 和 Python 3.12+ 的 Template。构建一次，把返回的 id 填进 `exec_pack`：

  ```bash
  ct kibotos pack            # 写出构建上下文并打印命令（只打印，不执行）
  ct kibotos pack --apply
  ct kibotos pack --pack-id pck_... --apply   # 以后升级时：新增一个 Revision
  ```

* **自包含 Template**，适合有自己工具链的项目。按项目 profile 里 `kibotos` 段的 `base_image`、`install`、`env`、`user` 构建（见 `profiles/examples/webapp@kibotos.json`）：

  ```bash
  ct kibotos template --project webapp            # 只打印，不执行
  ct kibotos template --project webapp --apply
  ct kibotos template --project webapp --template-id tpl_... --apply   # 新 Revision
  ```

  然后把 profile 的 `kibotos.template` 设为返回的 `tpl_...`，并写 `"use_exec_pack": false`。Kibotos 不允许 Template 以 root 运行，执行器用 `user` 指定的账号，默认 `calltable`。

构建在 Kibotos 上进行，会产生费用，所以要显式加 `--apply`。升级 calltable 后要重新构建 Pack 或 Template。

**3. 跑一个任务：**

```bash
ct run --project webapp --host kibotos --wait -- npm test
ct kibotos status     # 本月至今的估算花费、预算、活跃的 Workspace
```

### 从 Workspace 访问 hub

* **userspace Tailscale**：设置 `tailscale_authkey_env`，`hub_url` 填 hub 的 tailnet 地址。只有执行器访问 hub 的流量走 tailnet。auth key 用可复用、临时（ephemeral）、预批准、带 tag 的那种。
* **不用 Tailscale**：`hub_url` 填 Workspace 能访问到的地址，例如 HTTPS 反向代理；或者让流量走 Kibotos Egress。主机或 profile 里的 `network` 会原样作为 Workspace 的网络策略传给 Kibotos。

### 费用与清理

Workspace 从创建起计费，停机后磁盘仍然计费，所以每条路径最后 hub 都会删除它：任务完成、取消、被顶替、拉起失败、hub 重启。删除失败会重试，期间仍计入预算。另有一道兜底：每台 Workspace 创建时都带到期时间，到点由 Kibotos 自己删除。超过 `max_task_timeout` + `timeout_grace` 仍删不掉，hub 就不再重试，并在日志里写出 Workspace id，需要人工检查。

估算用的是 [`nrt-1` 的公开价](https://kibo.to/pricing)：每 vCPU 小时 0.0010 美元，内存每 GiB 小时 0.0008 美元，磁盘超出 10 GiB 的部分每 GiB 每月 0.04 美元。默认资源的 `light` 任务约每小时 0.005 美元。估算不等于账单，实际用量也要看。

Workspace 的 `/tmp` 是占用内存的文件系统，所以代码检出在执行器账号的主目录下；想换目录，在 Template 里设置 `CALLTABLE_WORK_DIR`。

### 安全提示

* 同一个 Kibotos 组织里，任何带 `workspaces:read` 的 API key 都能读 Workspace 里的全部文件，包括 root 的：检出的代码、构建产物、任务写下的任何内容。给 calltable 单独开一个组织，或者严格控制这类 key。
* hub 把自己的 token（或 `hub_token`）、Tailscale key 和 git token 作为执行器的环境变量传给 Workspace。它们不会写进 hub 的日志、数据库和命令行，也会从任务的环境里去掉。但任务与执行器用同一个账号运行，要当作在那里跑的代码有能力拿到它们。
* `kibotos.git` 和 [`cloudrun.git`](#代码经-github-中转cloudrungit) 一样经 git 远端中转代码，只是用 `token_env`（hub 进程的环境变量）代替 `token_secret`。公开仓库、无法确认可见性的仓库不会用来中转，代码改从 hub 取。

### Kibotos 配置项参考

所有配置项都在 `hosts.<name>.kibotos` 下。hub 没有 `public_url` 时 `hub_url` 必填。

| 配置项 | 默认值 | 含义 |
|---|---|---|
| `api_url` | `https://api.kibo.to` | Kibotos API 地址，只接受 `https://` |
| `api_key`、`api_key_env` | 无、`KIBOTOS_API_KEY` | API key，或存放它的环境变量名 |
| `zone` | 组织默认 | 新 Workspace 所在可用区 |
| `template` | 无 | profile 没写时用的 Template：id，或 `{"id", "tag"}` / `{"id", "revision"}` |
| `exec_pack` | 无 | 执行器 Pack，写法同上；一台 Workspace 总共最多 4 个 Pack |
| `entrypoint` | `calltable-kibotos-entrypoint` | 启动执行器的命令 |
| `user` | Template 的账号 | 执行器用哪个账号运行 |
| `hub_url` | hub 的 `public_url` | Workspace 访问 hub 用的 URL |
| `hub_token` | hub 的 `token` | 执行器用的 token |
| `tailscale_authkey`、`tailscale_authkey_env` | 无 | Tailscale auth key；没有就不启动 Tailscale |
| `git_token`、`git_token_env` | 无 | profile 没写 token 时 `kibotos.git` 用的只读 token |
| `network` | 无 | Workspace 的网络策略对象 |
| `resources` | `light` 2 vCPU / 4Gi / 10Gi，`heavy` 8 vCPU / 16Gi / 20Gi | 每个槽位的 `cpu`（整数 vCPU）、`memory`、`disk` |
| `monthly_budget_usd` | `120` | UTC 自然月的估算花费上限；`null` 表示不封顶 |
| `on_budget_exceeded` | `queue` | `queue` 让任务继续等，`fail` 让任务直接失败 |
| `cpu_price`、`memory_price`、`disk_price` | `nrt-1` 公开价 | 每 vCPU 秒、每 GiB 秒内存、每 GiB 秒磁盘的美元单价 |
| `free_disk_gib`、`min_billed_seconds` | `10`、`1` | 不计费的磁盘额度、最短计费时间 |
| `max_task_timeout`、`timeout_grace` | `3h`、`5m` | Workspace 到期时间上限，以及在任务超时之上追加的宽限 |
| `ready_timeout`、`process_start_timeout` | `3m`、`30s` | 等 Workspace 可用、等执行器进程启动的最长时间 |
| `attach_timeout`、`heartbeat_timeout` | `15m`、`15m` | 没人接管或没有心跳的 Workspace 多久后删除 |
| `cleanup_grace` | `10s` | 任务结束后多久删除 |
| `launch_cooldown` | `5m` | 组任务放回队列后暂停预留新任务多久；`0` 关闭 |
| `reconcile_interval` | `30s` | 多久对账一次 |
| `enabled` | `true` | 设为 `false` 后不再新建 Workspace |
| `curl`、`kibo` | 从 `PATH` 中查找 | 两个程序的路径 |

profile 的 `kibotos` 段里，`template`、`packs`（列表，排在 `exec_pack` 之后）、`use_exec_pack`、`user`、`network`、`git` 用于跑任务；`base_image`、`install`、`env`、`user` 用于 `ct kibotos template`。

## CLI

```
ct run    给工作区做快照并提交任务
          ct run [选项] -- <命令...> | ct run [选项] <任务名>
          --project P --host H|--platform linux|windows|macos
            （仓库里有 .calltable.json 时两者都可省略）
          --slot S --lock L（可重复） --no-lock
          --issue URL --pr URL --description TEXT --note TEXT
            （必须带 --issue 和/或 --pr，都没有时必须用 --description 自然语言描述，
             替代旧的 --label；--note 为可选备注）
          --timeout 3h --agent NAME
          --base-ref origin/main | --no-base-ref
            （提交必须包含基线，否则拒绝验收）
          --notify URL（可重复，0.3：带签名的 job.started/finished）
          --idempotency-key KEY（0.3：重试复用同一个号）
          --supersede-key KEY [--supersede queued|all]
            （取消同 key、同项目、同 --host 的旧任务）
          --capture-diff[=always]（把改动的文件回传给 ct apply）
          --hold-while-alive [--hold-timeout 180s]（0.3：排队期间客户端
            停止心跳就取消）
          --dry-run（打印每个生效的值和它的来源，不提交）
          --wait（实时输出日志，以任务的退出码退出）| --detach（默认）
ct ls [--running|--queued] [--json]
ct show <id> | ct logs <id> -f | ct cancel <id>
ct wait <id> [--until started|done] [--timeout 2h]
ct apply <id> [--stat|--dry-run] [--branch NAME]
ct hosts [--json] | ct drain <host> | ct undrain <host>
ct seed --project P --from <checkout> [--mirror-root DIR]
ct doctor [--json] | ct setup | ct self-update | ct dashboard
ct config show [--json]   （实际用的配置文件、hub、有没有 token、machines）
ct cloudrun status | bootstrap | image --project P | jobs --project P   (--apply)
ct kibotos status | pack | template --project P   (--apply)
```

### 取号回执、排队位置与预计时间 (0.3)

取号回执、`ct show`/`ct ls`/`ct wait` 和看板报的是同一组数字：前面还有几个竞争的任务（`ahead`），这个号排在哪个主机/主机组，以及历史数据足够时的预计等待和预计耗时。估算值取**同一 profile（project@host）、同一槽位最近 20 个成功任务耗时的中位数**，至少要 3 个采样。预计等待是所有阻塞任务的预计耗时之和（排在你前面的排队任务，加上共用这个槽位/锁的运行中任务的剩余预计时间）。采样不足 3 个时，回执显示 `unknown`；hub 从不凭空编数字。算法见 `spec/calltable-protocol.md` §3。

### 等待不用轮询 (0.3)

`ct wait` 和 `ct run --wait` 用的是 hub 的长轮询（`GET /api/jobs/<id>?wait=<sec>&until=started|done`，服务端上限 60 秒），不是固定间隔的 `sleep` 循环。退出码：任务结束时返回任务自己的退出码；`--until started` 返回 `0`；`130` 表示已取消，`124` 表示任务超时，`75` 表示本地 `--timeout` 到期（任务可能还在跑），`1` 表示 hub 出错，`2` 表示用法错误或任务不存在。0.2 的 hub 会忽略 `wait`；客户端能检测到，并退回文档里约定的 2 秒轮询。

没给 `--timeout` 时，`ct wait` 等到任务自己的 timeout 再加 5 分钟。hub 短暂故障不再结束等待：连接被断、socket 超时、`5xx` 或 hub 重启都按退避重试（0.5 秒起翻倍，封顶 15 秒）直到等待截止，期间照常发排队心跳（约每 `hold_seconds / 3`）。因此 `1` 表示：hub 给出了不可重试的回答（如 `401`）、截止时 hub 仍在出错，或者 5 分钟内一次都没答上来（URL 写错、DNS/TLS 不通）。客户端在读到过任务之前不发长轮询，所以 hub 重启期间开始的等待也能按时心跳。每次长轮询的 socket 超时是轮询时长加 15 秒，不会比 hub 抢跑。

### 叫号到手机：webhook (0.3)

`--notify`（可重复）和 hub 级的 `webhook_urls` 会把 `job.started` 和 `job.finished` 投递到 HTTP 端点，按 [Standard Webhooks](https://www.standardwebhooks.com/) 签名（`webhook-id`、`webhook-timestamp`、`webhook-signature: v1,<base64 HMAC-SHA256>`）。密钥是 hub 的 `webhook_secret`（`whsec_...` 或原始文本）。投递在后台线程里进行，持久化在 SQLite 中，hub 重启也不会丢，失败按指数退避重试（默认 6 次，基数 2 秒，上限 300 秒）。`ct show <id>` 列出每个 URL 的 `pending`/`delivered`/`failed` 状态。示例：`integrations/verify_webhook.py`（最小的验签程序）和 `integrations/forward_to_im.py`（转发到 Slack/飞书）。

### 幂等取号 (0.3)

`ct run --idempotency-key <key>`（或 HTTP 头 `Idempotency-Key`）让重试的提交在 hub 的时间窗口内（默认 24 小时）复用同一个任务。key 相同、参数相同（project、host、cmd、base ref、slot、locks、timeout、issue_url、pr_url、description、note）**并且代码内容相同**时，返回原来的任务，不会重新排队。代码身份在工作区干净时是提交 sha，有改动时是快照的 tree hash。所以网络故障后的重试（内容不变）会复用原来的号，内容变了则返回 `409` 并说明冲突。详见 spec §8。

### 顶替过时的号

`ct run --supersede-key <key>` 会取消 key 相同、项目相同、`--host`（主机或主机组）也相同的未结束旧任务，取消和新任务入队在同一个事务里完成。一条工作线用一个 key，例如 `<分支>-<用途>`，新的修复就会顶掉它取代的旧快照。默认只取消 `queued` 的任务；`--supersede all` 连 `running` 的也停掉，包括 Cloud Run 容器还在启动的任务。回执会列出被顶替的任务 id。被顶替的任务记为 `cancelled`（`ct wait` 退出码 `130`），`error` 里写着 `superseded by <新任务 id>`，`superseded_by` 字段是新任务的 id。它和 `--idempotency-key`（内容相同，复用同一个号）方向相反，可以一起用：幂等重放不会取消任何任务。详见 spec §8.1。

### 排队心跳 (0.3)

`ct run --hold-while-alive` 要求号在排队期间持续收到心跳。`ct wait` 会自动发；agent 会话被丢下不管，心跳就停了，hub 会取消这个排队中的号（退出码 `-2`，原因写在 `error` 里），而不是让它像幽灵一样一直占着队。hub 短暂不可用时客户端仍在重试，也就仍在发心跳；hub 重启后，排队中的号从重启那一刻重新计时，停机不会丢掉这个号。默认关闭；运行中的任务不会因为这个机制被回收。

### 把改动拿回来：`ct apply`

默认情况下任务只返回结果、日志和产物。加上 `ct run --capture-diff`，命令成功后执行器还会把检出和提交的代码做对比，差异存成产物 `.calltable/changes.patch`：包含修改、删除和新增的文件（`.gitignore` 排除的不算），也包含二进制文件、权限位和任务自己做的提交。适合必须在 Linux 上渲染的快照、代码生成，或者把编码 agent 当任务跑。`--capture-diff=always` 在失败、超时、取消后也捕获。取值要用 `=` 写；不带值时放在别的选项或 `--` 前面，不要紧挨着任务名。

```bash
ct run --host linuxbox --capture-diff --wait --description "更新快照" -- npm run test:update
ct apply <job-id> --stat      # 列出任务改了什么
ct apply <job-id> --dry-run   # 做完所有检查，不改任何东西
ct apply <job-id>             # 写进工作区，不暂存
ct apply <job-id> --branch linux-snapshots   # 改为提交到一个新分支
```

只有工作区内容和任务跑的那份完全一致时，`ct apply` 才写工作区；它也不会覆盖被忽略的文件。如果这期间你又改了代码，它会拒绝，什么都不动；这时用 `--branch` 把结果放到新分支上（基于提交的那份代码，不切换过去），再用 git 合并。应用前会先重放一遍补丁，得到的 tree 必须和任务产生的一致。上限：补丁 64 MiB，捕获 2 分钟；捕获失败只在任务的 `error` 里加一句说明，不改变任务结果。执行器也要升级到支持这个功能的版本。详见 spec §4.7。

## 给 AI agent 用

推荐的用法：用 `--detach` 提交，记下任务 id 和取号回执，然后**在后台**跑一个阻塞的 `ct wait <id>`（后台命令退出时，Claude Code / Codex 会唤醒 agent）。不要写 `while true; do ct show; sleep; done` 这种循环。可以直接粘贴的纪律模板在 `integrations/AGENTS.snippet.md`；协议（状态机、API、事件载荷、签名、重试、幂等、预计时间算法）在 `spec/calltable-protocol.md`。

<p align="center">
  <img src="docs/images/job-detail-dark.png" width="100%"
       alt="看板里行内展开的任务详情：实时日志、参数与命令、CPU 和内存采样，以及收集到的产物和通知。">
</p>
<p align="center"><sub>每个任务都会带回这些：确切的提交、各阶段时间、资源采样、日志和产物。</sub></p>

说明：

* 提交者默认是 `<host>/<user>/<repo>@<branch>`；`--agent`（或 `CALLTABLE_AGENT`）单独存一份，方便区分不同会话。
* 所有排队的任务必须带上正在处理的 `--issue <url>` 和/或 `--pr <url>`；如果都没有，必须用 `--description "<说明>"` 以自然语言描述这是什么任务（替代旧的 `--label`）。另外可用 `--note "<备注>"` 填写可选备注。Web 看板的排队表与任务表分别以独立列展示 Issue 与 PR 编号并带超链接。
* `ct run` 只读你的工作区：它用临时的 `GIT_INDEX_FILE` 生成快照，`.git/index`、`HEAD` 和工作树都保持原样。
* 提交的提交必须已经包含基线（默认 `origin/main`）。`ct run` 会只读地问一次远端 `main` 现在在哪（`git ls-remote`），hub 再用自己的镜像和 `upstreams` 拉到的上游 main 复核；分支没包含它就直接拒绝验收、不取号，退出码 `2`，提示里建议先 `git fetch origin && git merge origin/main` 再重新提交。接下来怎么做由会话自己决定；确实要验证一个不含 `main` 的提交时，用 `--no-base-ref` 跳过这项检查。
* 任务会拿到 `CALLTABLE_JOB_ID`、`CALLTABLE_PROJECT`、`CALLTABLE_HOST`、`CALLTABLE_SHA`、`CALLTABLE_BASE_SHA`、`CALLTABLE_DIRTY`、`CALLTABLE_BASE_REF_SHA`、`CALLTABLE_SUBMITTER`，外加隔离的 `TMPDIR`/`TMP`/`TEMP` 和构建默认值（`MSBUILDDISABLENODEREUSE=1`，…）。
* 项目只有一个 profile 时（或者只有一个 profile 的主机名包含 `--platform` 关键字时），可以省略 `--host`。通配 profile（`project@*`、`*@host`、`*@*`）指不出具体是哪台主机，不算在内：只有它们时要写 `--host`。
* 仓库里有 [`.calltable.json`](#仓库声明calltablejson) 时，`--project` 和 `--host` 都可以省略，`ct run verify` 直接跑声明里的命名任务。

## 配置

hub 和执行器共用一个 JSON 文件（`config.example.json` 是完整的起点）。配置项包括：

| 配置项 | 含义 |
|---|---|
| `token` | 共享的 bearer token；也可以用 `CALLTABLE_TOKEN` |
| `hub_url`、`hub_bind`、`hub_port` | 客户端连接的地址 / hub 绑定的地址（默认 `127.0.0.1`） |
| `hub_extra_binds` | 同一端口上额外监听的地址列表，例如给[懒猫微服看板 app](deploy/lazycat/README.md) 反代用的网卡；鉴权不变 |
| `hosts` | `{name: {slots: {heavy: n, light: m}, labels: [...], note}}` |
| `hosts.<name>.provider`、`hosts.<name>.cloudrun` | 设为 `"cloudrun"` 时主机按需拉起；见[配置项参考](#配置项参考) |
| `hosts.<name>.kibotos` | `"provider": "kibotos"` 主机的配置；见 [Kibotos 配置项参考](#kibotos-配置项参考) |
| `groups` | `{group: [host, ...]}`，顺序即优先级 |
| `exec_host`、`runs_root`、`mirror_root` | 执行器的身份和存储位置 |
| `profiles_dir` | 从哪里加载 `*.json` profile |
| `resource_defaults` | 每个槽位的 `memory_max` / `cpu_weight` / systemd `slice` |
| `hosts.<name>.resource_defaults` | 结构相同，只对在这台主机上运行的任务生效；按槽位、按键覆盖 hub 级档位（规则和 profile 本槽位的 `memory_max` 仍然优先） |
| `max_jobs` | 执行器：同时最多跑几个任务（默认 2），会报告给 hub |
| `min_free_gb`、`runs_max_gb` | 认领新任务前检查的磁盘水位 |
| `retention_*`、`log_cap_bytes`、`keep_ref_days` | 保留期限和硬上限；hub 自己结算的任务（被回收、hold 过期、排队中取消）按 `retention_failure_seconds` |
| `upstreams`、`upstream_interval` | 可选：由 hub 只读拉取上游 |
| `owner_tailnet` | 可选：只用来启用 `ct doctor` 的 tailnet 分支 |
| `machines` | 客户端，可选：本机登记的验证机，`{name: {ssh, platform, purpose}}`；排队不用它，由 `ct config show --json` 输出 |
| `webhook_secret`、`webhook_urls` | 0.3：Standard Webhooks 签名密钥，以及 hub 级的通知 URL |
| `webhook_timeout`、`webhook_max_attempts`、`webhook_retry_base_seconds`、`webhook_max_delay_seconds` | 0.3：投递重试策略（默认 10 秒 / 6 次 / 2 秒 / 300 秒） |
| `estimate_window`、`estimate_min_samples` | 0.3：预计时间的采样窗口（20）和最少采样数（3） |
| `max_wait_seconds`、`max_waiters`、`max_event_streams`、`event_heartbeat_seconds`、`event_retention` | 0.3：长轮询/SSE 的限制 |
| `io_stall_seconds` | hub：请求体或响应体连续多久没有进度就断开连接（默认 120，`0` 关闭）。按停顿算，不是总时长：慢但一直在传的上传不受影响。停顿的上传回 `408`，并让出上传名额 |
| `idempotency_window_seconds` | 0.3：幂等 key 保留多久（默认 24 小时） |
| `public_url` | 0.3：写进 webhook 载荷的看板基础 URL（不含 token） |

配置文件的查找顺序：`--config` → `CALLTABLE_CONFIG` → `~/.calltable/config.json` → `~/.config/calltable/config.json`（Windows 上是 `%USERPROFILE%` 下的同名路径）。`ct setup` 在新机器上写 `~/.calltable/config.json`；已有 `~/.config/calltable/config.json` 的机器就地更新旧文件，老安装照常可用。已有的配置读不了或不是合法的 JSON 对象时，`ct setup` 报错退出，原文件不动。Unix 上文件一创建就是 0600；`ct setup` 新建的目录是 0700，已有的 `~/.calltable` 不改权限。两个用户级文件都在时用 `~/.calltable/config.json`，`ct config show` 和 `ct doctor` 会标出实际用的文件和被忽略的那个。

配置文件里的相对路径（`data_dir`、`runs_root`、`mirror_root`、`profiles_dir`）相对配置文件所在的目录解析，不看进程的工作目录；开头的 `~` 会展开。更早的版本里 `runs_root`、`mirror_root`、`profiles_dir` 是跟着工作目录走的：如果 hub 或执行器是从别的目录启动、这几项又写的是相对路径，升级前先改成绝对路径，否则运行目录和镜像目录会换位置。

其他工具不要直接读配置文件（里面有 token），也不要解析 `MODE=...` 那一行：`ct config show --json` 输出实际使用的配置文件、hub 地址、有没有 token 和登记的 `machines`；`ct doctor --json` 输出模式、是否就绪、不就绪的原因和各主机在线情况，退出码不变。两条命令都不会输出 token。输出带版本号（`schema_version`），契约见 [spec/client-config.md](spec/client-config.md)。

```json
{
  "hub_url": "http://hub.example.internal:8091",
  "token": "…",
  "machines": {
    "runner-a": {"ssh": "runner-a", "platform": "linux", "purpose": "Linux 构建"}
  }
}
```

`machines.<name>` 只接受 `ssh`（ssh 配置里的别名或 `user@别名`：字母、数字、`.`、`_`、`-`，不能以 `-` 开头）、`platform`（`linux`、`windows` 或 `macos`）和 `purpose`；地址和密钥路径留在 `~/.ssh/config` 里。

profile 放在配置文件旁边，或者检出目录的 `profiles/` 目录里。只加载 profile 目录**顶层**的 `*.json` 文件，子目录不加载。

## Profile

profile 的文件名是 `<project>@<host>.json`。`project@*` 对这个项目在任意主机上生效，`*@host` 对这台主机上的任意项目生效，`*@*` 对所有任务生效；只取最具体的一个（`project@host` > `project@*` > `*@host` > `*@*`），不做合并。Windows 的文件名不能含 `*`：profile 以 JSON 里的 `name` 字段为准，通配 profile 可以放在 `any@runner-a.json` 这样的文件里，写 `"name": "*@runner-a"`。profile 设定那些不该让 agent 每次重复填写的默认值：

```json
{
  "name": "dotnet@runner-a",
  "slot": "light",
  "locks": [],
  "env_files": ["/etc/calltable/env/dotnet.sh"],
  "env": {"DOTNET_NOLOGO": "1"},
  "setup": ["pnpm install --frozen-lockfile"],
  "setup_skip_for": {"pnpm install --frozen-lockfile": [["lake", "build"]]},
  "artifacts": ["**/TestResults/*.trx"],
  "timeout": "1h",
  "memory_max": "4G",
  "cpu_weight": "200",
  "rules": [
    {"match": "IntegrationTests", "slot": "heavy", "timeout": "2h",
     "memory_max": "12G"}
  ]
}
```

`rules` 按顺序匹配；第一个命中的 `match`（对 `shlex.join` 拼出的命令做正则匹配）生效。规则里没写 `locks` 键就继承 profile 的锁，`"locks": []` 表示“这条规则不加锁”。CLI 上显式传的参数总是优先。`profiles/examples/` 里有 .NET、pnpm、pytest、Cloud Run 主机和 Kibotos 主机的示例，可以直接复制；它们**不会自动加载**。把需要的文件复制到 profile 目录顶层（或 hub 配置文件旁边），再改好 project/host 路径：

```bash
cp profiles/examples/dotnet@runner-a.json profiles/dotnet@runner-a.json
```

`setup_skip_for` 让不需要某些 `setup` 步骤的命令跳过它们：键是 `setup` 里已有的步骤，值是一组 argv 前缀；任务命令以其中某个前缀开头时，这一步就不跑（`["lake", "build"]` 命中 `lake build Foo`，不命中 `bash -c "lake build"`）。步骤名不在 `setup` 里或前缀为空时，profile 无效。

`env_files` 在 Linux 上用 `. <file>` 加载；文件不存在时任务失败，退出码 97。`artifacts` 是相对工作区的 glob（支持 `**`）：`./out/*.xml` 等同于 `out/*.xml`；不含通配符、指到一个目录的模式（`TestResults`、`coverage/`）收这个目录下的所有文件。扫描有时限，并且跳过通常很大的目录（`node_modules`、`.git`、`.venv`、`dist`、`target`、`coverage` 等），除非模式把目录名按字面写了出来：`dist/*.whl`、`**/coverage/lcov.info` 会收，`**/*.whl` 不会进 `dist`。一个文件都没匹配到时，任务日志末尾会多一行 `[calltable] artifacts: no files matched …`，任务的状态和退出码不受影响。Cloud Run 主机的 profile 还要加一个 `cloudrun` 块，描述项目的镜像；见[配置步骤](#配置步骤)。

## 仓库声明（`.calltable.json`）

项目可以在自己仓库的 git 根目录里声明 calltable 默认值，agent 不用再记项目名和主机名：

```json
{
  "project": "demo",
  "host": "linux",
  "timeout": "30m",
  "artifacts": ["reports/**/*.xml"],
  "rules": [{"match": "integration", "slot": "heavy", "timeout": "2h"}],
  "tasks": {"verify": ["./build/verify.sh"]}
}
```

```bash
ct run verify                  # 任务：没有 --、只有一个词、且是声明里的任务名
ct run -- ./build/verify.sh    # 命令：项目和主机取自声明
ct run --host h2 verify        # 命令行参数仍然优先
ct run --dry-run verify        # 打印每个生效的值和它的来源
```

* 字段：`project`、`host`（主机或主机组）或 `platform`，以及可选的 `slot`、`locks`、`timeout`、`artifacts`、`rules`（含义和 profile 相同）和 `tasks`（任务名 → 参数数组）。
* 优先级：命令行 > `.calltable.json` > hub 侧 profile。声明里没写的字段仍按 hub profile 解析。
* `ct run <词>` 只有在没有 `--`、且这个词是声明过的任务名时才算任务；`ct run -- <命令>` 永远按命令原样提交。
* 选项要写在任务名前面：`ct run --slot heavy verify`。没有 `--` 时，第一个词是任务名、后面又有以 `-` 开头的词（`ct run verify --slot heavy`），`ct run` 在快照之前以退出码 2 报错，提示把选项挪到任务名前面，或者用 `--` 按命令原样提交。任务名后面跟的是普通词（`ct run verify extra`）时按命令原样提交，并在 stderr 提示没有当作任务。
* `artifacts` 最多 100 条，每条最长 256 个字符、最多 4 段通配（连续的 `*` 算一段）。
* 和主机有关的字段（`env_files`、`env`、`setup`、`memory_max`、`cpu_weight`、`slice`、`cloudrun`、`kibotos`、`unsupported`）只能写在 hub 侧 profile 里，写进声明会被拒绝并说明原因。未知字段和格式错误在提交之前报错，并指出是哪个字段。
* 没有这个文件时，行为和以前完全一样。

完整格式见 [`spec/repo-declaration.md`](spec/repo-declaration.md)。本仓库自带一个，只声明了 `"project": "calltable"`（与 `bin/ci-local` 用的名字一致）；主机仍在命令行上给，因为 Linux 和 Windows 执行器要用不同的 Python 命令。

## 安全

hub 只有**一个共享的 bearer token，没有用户账号，也没有 TLS**。把它绑定在回环地址、私有网络或 tailnet 上，不要直接暴露到公网。产物下载之所以接受 `?token=`，只是因为 `<a download>` 发不了请求头；其他接口都要求 `Authorization` 头。见 `SECURITY.md`。

## 测试

```bash
python -m unittest discover -s tests -t . -v     # 本机
python bin/ci-local                              # 真实的执行器
```

测试覆盖调度和锁、心跳对账、git 快照和增量 bundle、规则、磁盘水位、日志上限、进程树终止和采样、hub HTTP API、执行器、CLI/doctor/setup、端到端运行和崩溃恢复。0.3 新增的覆盖：排队位置和预计时间、长轮询、SSE 事件日志及其续传路径、webhook 签名、重试和持久化、幂等、排队心跳回收、从 0.2 数据库做 schema 迁移，以及兼容 0.2 的退路。Cloud Run provider 用假的 Cloud Run API 和假的 `gcloud` 测试，其中包括一次走真实容器入口的端到端运行；不会动任何云资源。Kibotos provider 用同样的办法测试：本地假 API 加假 `curl`，在 Pack 和 Template 两种目录布局下走真实入口脚本。

本仓库不用 GitHub Actions。全量测试通过 calltable 自己验证：`python bin/ci-local` 给工作区做快照，把 CI 会跑的同一组检查（`python --version`、`unittest discover -s tests -t .` 和 `python -m calltable --version`）并行提交到维护者的两台执行器：`devpc`（Linux，Python 3.12）和 `yiqipc`（Windows，Python 3.13）。每个任务的日志写到 `.ci-local/` 下，汇总里打印主机、任务 id、测试数、结果、耗时和日志路径；只要有一台主机没通过，命令就以非零状态退出。`--hosts devpc=python3,yiqipc=python` 覆盖目标主机和各自用的 python 命令（可以用它指向你自己的主机），`--slot` / `--timeout` 修改 hub 槽位和任务的时间预算，`--dry-run` 只打印命令，什么都不提交。测试夹具会创建真实的 git 仓库，所以执行器需要配置 git 身份和 `init.defaultBranch=main`。

## 文档

* [`spec/calltable-protocol.md`](spec/calltable-protocol.md)：协议。状态机、HTTP API、事件载荷、webhook 签名、重试、幂等、预计时间算法和 provider 主机。
* [`spec/repo-declaration.md`](spec/repo-declaration.md)：仓库声明 `.calltable.json`、任务语法和优先级。
* [`integrations/AGENTS.snippet.md`](integrations/AGENTS.snippet.md)：可以直接粘贴进 agent 指令文件的纪律模板。
* [`integrations/`](integrations/)：最小的 webhook 验签程序，以及 Slack/飞书转发。
* [`config.example.json`](config.example.json) 和 [`profiles/examples/`](profiles/examples/)：完整的起点。
* [`deploy/`](deploy/)：systemd unit 和 slice、Windows 和 WSL 任务。
* [`CONTRIBUTING.md`](CONTRIBUTING.md) 和 [`SECURITY.md`](SECURITY.md)。

## 许可证

Apache-2.0。见 `LICENSE` 和 `NOTICE`。
