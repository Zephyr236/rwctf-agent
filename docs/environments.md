# 环境与变量（Environment Profiles & Injection）

本文件定义「不变量核心」之外的变量层：不同环境之间换什么、怎么注入、适配器接口是什么。
不变量（目标、规则、架构、图协议、质量流程）见 `docs/business.md`、`docs/rules-invariants.md`、`docs/plan.md`。

**原则**：核心代码不写死任何环境特定值；所有环境差异通过 **Environment Profile（注入配置）+
Platform Adapter + Resource Probe** 进入；换环境只换这些变量/适配器，不改核心逻辑。

## 1. 不变量 vs 变量

- **不变量**：Dispatcher/Solver 架构与任务循环、Challenge Graph 协议、Model Gateway、工具语义、
  模型策略执行机制、规则红线、CI/文档/质量流程。
- **变量**：凭据与配置来源、模型名/端点/key、平台 API 端点与协议细节、平台限制与配额、
  资源限制与测量方式、网络/目标访问方式、题集数据、启动方式/运行形态、时间窗口、测试环境操作步骤。
- **运行期状态**（图内容、solver 进程、环境开关、调度决定）是核心在给定变量下运行产生的结果，
  不属于变量层。
- **开发/调试工具**（browser-use 控制台操作、本地看板、运行前检查、测试/mock、CI 审查等）属于开发智能体
  在开发期测试/调试时使用的工具，**不属于参赛智能体运行时**；参赛智能体运行期不需要 browser-use、不操作控制台。

## 2. 归一化接口

### 2.1 EnvConfig（环境注入 / 配置文件）

| 字段 | 含义 | 示例（测试档案） |
|---|---|---|
| `run_mode` | 运行形态：`local-interactive` 或 `hosted` | `local-interactive` |
| `solver_api_base` | solver API 的 base URL | 平台提供的 openapi 地址 |
| `solver_token` / `token_source` | solver token 或其来源（环境变量/文件路径） | 环境变量或仓库外文件 |
| `platform_adapter` | 适配器类型/能力（或自动探测） | interactive / hosted |
| `access_mode` | 目标网络访问方式（直连、代理环境变量等） | 代理（由 attempt access 生成） |
| `model_name` / `model_base_url` | 模型配置 | `deepseek-v4.1-flash` + 对应端点 |
| `model_api_key` / 来源 | 模型 key 或其来源 | 环境变量或仓库外文件 |
| `allowed_models` | 当前环境允许的模型列表（策略校验用） | `["deepseek-v4.1-flash"]` |
| `limits` | 在线环境并发上限、环境时长、attempt 时长、配额等（优先读平台元数据，配置兜底） | 见环境档案 |
| `resource_probe` | 资源测量方式：`host` 或 `cgroup` | `host`（容器里为 `cgroup`） |
| `runs_dir` 等 | 运行产物目录、看板端口等 | 本地路径（可配置） |

所有字段从环境变量/配置文件/平台注入读取，核心代码不出现具体取值。

### 2.2 PlatformAdapter（统一语义接口）

适配器把不同环境的平台 API/接入方式归一化为统一接口，核心只调用它：

- `list_challenges()`：返回题目元数据（题号、标题、类别、在线/离线、分值、flag 模式、目标地址等）；
- 题面/附件：列出并下载附件；
- `start_env(code)` / `close_env(code)`：启动/关闭在线环境；
- `submit_flag(code, flag)`：提交并返回平台校验结果；
- 环境/attempt 元数据（如限制、剩余时间）。

平台 API 的 base URL、路径、字段、鉴权、interactive 与 hosted 的差异都在适配器里处理。

### 2.3 ResourceProbe（资源探针）

- 返回总内存、可用内存、CPU 数、load、磁盘等。
- `host` 模式：读主机 / 进程信息；
- `cgroup` 模式：读容器限额（cgroup v2 `memory.max`/`memory.current`/`cpu.max` 等，v1 兼容）。
- Dispatcher 只使用归一化结果，不依赖具体模式。

### 2.4 AccessProvider（网络接入）

- 目标访问配置由环境注入（例如直连，或设置代理环境变量）。
- Solver 直接访问在线靶机地址；不假设具体网络形态，不做本地转发/中间层。

## 3. 变量清单（环境提供）

| 变量类别 | 内容 | 注入方式 |
|---|---|---|
| 凭据与配置来源 | participant token、solver token、access 信息、模型 key 等 | 环境变量 / 平台注入 / 仓库外文件（路径由环境给出） |
| 模型 | 模型名、base URL、协议、key、允许列表 | 环境注入 / 平台 runtime config |
| 平台端点与协议 | solver API base URL、字段、鉴权、能力差异 | Platform Adapter 内部处理 |
| 平台限制与配额 | 在线环境并发上限、环境时长、attempt 时长、attempt 配额 | 平台元数据/接口，配置兜底 |
| 资源限制与测量 | 主机或 cgroup 的内存/CPU/磁盘限额 | ResourceProbe 模式 |
| 网络/目标访问 | 直连/代理；目标地址；出网白名单 | 环境变量 / 平台 |
| 题集数据 | 题号、题面、附件、在线/离线、flag（静态或按 attempt 生成） | 平台 API |
| 启动方式与运行形态 | local-interactive（开发智能体测试准备）或 hosted（平台自动启动） | 启动命令 / 平台注入 |
| 时间窗口 | attempt 可用时间与剩余时间 | 平台/调度 |
| 测试环境操作步骤 | 浏览器控制台建 attempt、启动接入、取 Agent 凭据等（开发智能体在测试/调试时执行） | 仅 interactive 测试档案使用；不属于参赛智能体运行时 |

## 4. 两个环境档案（示例；具体数值以平台元数据/注入配置为准）

### 4.1 赛前测试（当前使用：local-interactive）

- **运行形态**：开发智能体在测试/调试时，用 browser-use/平台 API 通过浏览器控制台创建 attempt、启动接入、
  取得 solver token 与网络接入（具体步骤见 `browser-use-cyber-arena.md`），再把这些变量注入给参赛智能体；
  **参赛智能体运行时不使用 browser-use、不操作控制台、不调用 participant API**，只从注入配置启动。
- **凭据与配置**：平台 participant token、solver token、access 信息、模型 key 保存在仓库外（如 `/root` 文件），
  由启动脚本读取后注入进程环境。
- **平台接入**：participant API 创建 attempt；access 接口给出网络接入（例如 SOCKS5 代理）；
  adapter 把这些转换成 `access_mode` 与 solver API 配置。
- **模型**：注入 `deepseek-v4.1-flash` 及对应端点；允许列表为它。
- **限制（平台元数据当前值）**：题目约 10 道、在线环境并发 3 个、单题环境约 30 分钟、attempt 约 5 小时、可重复发起。
- **资源**：本机可用内存/CPU（或可选容器限额）。

### 4.2 正式赛（hosted_agent 托管；以平台实际元数据为准）

- **运行形态**：平台部署我们的镜像/运行时；容器 entrypoint 自动启动，无需浏览器控制台、不调用 participant API。
- **凭据与配置**：平台注入（如 `BENCHMARK_TOKEN`、solver API 地址、模型配置通过 runtime config / 环境变量注入）。
- **平台接入**：平台托管网络；出网受平台白名单限制（模型端点 + 平台域名）。
- **模型**：按平台注入的配置，且必须在当前规则允许列表内。
- **限制**：题数、在线环境并发、环境时长、attempt 时长、attempt 配额（如 1 次）均以平台元数据为准。
- **资源**：容器 cgroup 限额；ResourceProbe 使用 cgroup 模式。

## 5. 换环境步骤（最少改动）

1. 提供新的环境注入/配置（凭据、solver API、模型、限制、资源探测方式、网络、运行形态）；
2. 如新平台接入形态不同：选择/实现对应 PlatformAdapter（只改适配层）；
3. 开发智能体执行运行前检查（preflight）：校验注入配置（必要字段齐全、模型在允许列表、端点可达）；
4. 启动同一个参赛智能体运行入口，核心无需修改；
5. 不修改不变量相关文档/规则。

## 6. 硬性要求

- 核心模块不得硬编码：API 端点、凭据路径、模型名（模型名来自注入配置）、限制数值、题数、资源测量方式、
  网络形态、启动方式等环境特定字面量；CI lint 规则检查。
- CI 用 mock 平台/mock 模型覆盖两套环境档案：`local-interactive` 与 `hosted`
  （hosted 档案不依赖 browser-use / access 文件 / participant API，自动从注入环境启动）；
  ResourceProbe 的 host/cgroup 两种模式都有测试。

## 7. 当前实现的环境变量名

当前代码（`arena/config.py`、`arena/solver/runtime_config.py`）读取的环境变量如下（全部由环境注入）：

| 变量 | 必填 | 含义 |
|---|---|---|
| `ARENA_RUN_MODE` | 否（默认 `local-interactive`） | 运行形态：`local-interactive` / `hosted` |
| `ARENA_SOLVER_UID`、`ARENA_SOLVER_GID` | 是（GID 可选，默认同 UID） | solver 子进程降权用的起始 uid/gid（每个 solver +1 独立分配）；容器镜像默认注入 1000 |
| `ARENA_SOLVER_API_BASE` | 是 | solver API base URL |
| `ARENA_SOLVER_TOKEN` / `ARENA_SOLVER_TOKEN_FILE` | 是（二选一） | solver token 或包含 token 的文件路径 |
| `ARENA_MODEL_NAME` | 是 | 模型名（必须在允许列表内） |
| `ARENA_MODEL_BASE_URL` | 是 | 模型 API base URL（如 `https://opencode.ai/zen/go/v1`） |
| `ARENA_MODEL_API_KEY` / `ARENA_MODEL_API_KEY_FILE` | 是（二选一） | 模型 key 或包含 key 的文件路径 |
| `ARENA_ALLOWED_MODELS` | 是 | 允许列表（逗号分隔）；模型必须在该列表中 |
| `ARENA_MODEL_TIMEOUT_S`、`ARENA_MODEL_MAX_CONCURRENCY`、`ARENA_MODEL_MAX_RETRIES`、`ARENA_MODEL_RETRY_BACKOFF_S` | 否 | 模型调用超时、并发上限、重试次数与退避参数（有默认值） |
| `ARENA_MODEL_EXTRA_HEADERS` | 否 | 追加到上游模型请求的 HTTP 头 JSON 对象（如自定义 User-Agent / 会话头），由当前环境注入 |
| `ARENA_MODEL_INITIAL_CONCURRENCY` | 否 | 自适应并发初值（0 表示从硬上限起步）；网关按 429 反馈 AIMD 调整并在 /health 暴露有效并发 |
| `ARENA_MAX_ONLINE_ENVS` | 是 | 在线环境并发上限 |
| `ARENA_ENV_DURATION_S` | 是 | 单题环境本地到期时长（秒）；`0` 表示不主动到期（环境一直开到 Dispatcher 主动关闭或 attempt 结束；平台未声明单题时长上限时用 0） |
| `ARENA_ATTEMPT_DURATION_S` | 是 | attempt 时长上限（秒） |
| `ARENA_TARGET_PROXY` | 否 | 访问在线靶机的代理（如 `socks5h://...`）；runner 转成 solver 子进程的代理环境变量，runner 自身不走该代理 |
| `ARENA_RESOURCE_PROBE` | 否（默认 `host`） | `host` / `cgroup` |
| `ARENA_RUNS_DIR` | 否（默认 `runs`） | 运行产物目录 |
| `ARENA_MODEL_TIMEOUT_S`、`ARENA_BOOTSTRAP_TIMEOUT_S`、`ARENA_EXPLORE_TIMEOUT_S`、`ARENA_REASON_TIMEOUT_S`、`ARENA_WRAP_TIMEOUT_S`、`ARENA_HEARTBEAT_INTERVAL_S`、`ARENA_MAX_TURNS`、`ARENA_BASH_AUTO_BG_S`、`ARENA_BASH_MAX_TIMEOUT_S`、`ARENA_IDLE_BACKOFF_S`、`ARENA_JOBS_LIMIT` | 否 | 运行时行为参数（有默认值） |
| `ARENA_DISPATCH_INTERVAL_S`、`ARENA_DISPATCH_MODEL_TIMEOUT_S`、`ARENA_ENV_RETRY_S`、`ARENA_CLOSE_GRACE_S` | 否 | Dispatcher 参数（有默认值） |
| `ARENA_MEMORY_RESERVE_MB`、`ARENA_PER_SOLVER_MB` | 否 | 内存安全阀覆盖值；默认 0 表示自动（预留=上限的 8%、限制在 256–1024MB；每 solver=实测平均 RSS×1.5，下限 64MB） |

运行期由 runner 额外向 solver 子进程注入：`ARENA_GRAPH_URL`、`ARENA_GATEWAY_URL`、`ARENA_PLATFORM_PROXY_URL`、
`ARENA_ATTEMPT_DEADLINE` 以及上面的超时/行为参数；模型 key、平台 token（`ARENA_SOLVER_TOKEN`、
`BENCHMARK_TOKEN` 等）不会传给 solver 子进程（solver 通过本地 Platform Proxy 提交 flag）。
鉴权网络接入（如代理环境变量）由环境继承注入。

换环境示例：只需设置/覆盖上述变量并（必要时）选择适配器；不需要修改核心代码。

## 8. 容器运行档案（Docker）

- **镜像**：`Dockerfile` 基于 `kalilinux/kali-rolling`，安装 Python + 常用 CTF 工具（gcc/gdb/binutils、
  pwntools、tshark/tcpdump、radare2、sqlmap、nmap、node、JDK headless、curl/wget/openssl/zip/7z、
  socat/nc、patchelf 等），COPY `arena/` 与 `scripts/` 到 `/opt/arena/`，entrypoint 为
  `python3 /opt/arena/scripts/run_attempt.py`。
- **默认环境**：`ARENA_RUNS_DIR=/data/runs`、`ARENA_RESOURCE_PROBE=cgroup`（`--env-file` 可覆盖）。
- **启动方式（开发智能体在宿主机执行）**：
  1. 用 browser-use/平台 API 建 attempt、启动接入、取 solver token 与 access；
  2. 把 `ARENA_*` 变量写进 0600 env 文件（含 `ARENA_TARGET_PROXY`；不要把浏览器/控制台步骤放进容器）；
  3. `docker run --rm --network host --memory=5g --cpus=4 --env-file <env> -v <run_dir>:/data rwctf-image --minutes ... --run-id ...`。
- **容器内**：只运行参赛智能体；Graph Store / Model Gateway / Dispatcher / Solver 子进程都在同一容器内，
  solver 工作目录在 `/data/runs/...`；模型 key 与平台 token 通过运行时 env 注入，不写入镜像。
- **资源**：`--memory` 对应 cgroup 限额，ResourceProbe 走 `cgroup` 模式；可用内存 = 上限 −（已用 − 可回收缓存
  `file`/`slab_reclaimable`）。内存安全阀默认动态计算：预留 = 上限的 8%（256–1024MB），每个新 solver 预计占用 =
  现有 solver 实测平均 RSS × 1.5（下限 64MB），并把“当前还能新增约 N 个 solver”显示给 Dispatcher。
- **swap 与 OOM**：ResourceProbe 读取 `memory.swap.max/current` 与 `memory.events` 的 OOM 次数并展示，
  但 swap **不计入 solver 分配预算**（只作突发峰值缓冲）。solver 子进程的 `oom_score_adj=500`、runner 主进程
  `-500`，极端情况下优先牺牲单个 solver 而不是主进程；本地测试可选 `--memory-swap` 给 1GB 缓冲（依赖主机 swap）。
- **正式赛**：使用同一镜像/入口；平台按 hosted_agent 方式注入配置并启动容器，无需 browser-use/participant API。
