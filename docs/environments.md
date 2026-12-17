# 环境与变量（Environment Profiles & Injection）

本文件定义「不变量核心」之外的变量层：不同环境之间换什么、怎么注入、适配器接口是什么。
不变量（目标、规则、架构、图协议、质量流程）见 `docs/business.md`、`docs/rules-invariants.md`、`docs/plan.md`。

**原则**：核心代码不写死任何环境特定值；所有环境差异通过 **Environment Profile（注入配置）+
Platform Adapter + Resource Probe** 进入；换环境只换这些变量/适配器，不改核心逻辑。

## 1. 不变量 vs 变量

- **不变量**：确定性 Dispatcher 调度规则与任务契约、Worker CLI 与工具语义、Challenge Graph 协议、
  Model Gateway、模型策略执行机制、规则红线、CI/文档/质量流程。
- **变量**：凭据与配置来源、模型名/端点/key、平台 API 端点与协议细节、平台限制与配额、
  并发/超时/重试参数、资源测量方式、网络/目标访问方式、题集数据、启动方式/运行形态、时间窗口、
  测试环境操作步骤。
- **运行期状态**（图内容、Worker 子进程、环境槽位、调度结果、日志/报告）是核心在给定变量下运行产生的结果，
  不属于变量层。
- **开发/调试工具**（browser-use 控制台操作、本地看板、运行前检查、测试/mock、CI 审查等）属于开发智能体
  在开发期测试/调试时使用的工具，**不属于参赛智能体运行时**；参赛智能体运行期不需要 browser-use、不操作控制台。

## 2. 归一化接口

### 2.1 EnvConfig（环境注入 / 配置文件）

`arena/config.py` 的 `EnvConfig` 聚合一次运行的全部注入配置；对应环境变量见第 7 节。

| 字段 | 含义 | 示例（测试档案） |
|---|---|---|
| `run_mode` | 运行形态：`local-interactive` 或 `hosted` | `local-interactive` |
| `solver_api_base` | solver API 的 base URL | 平台提供的 openapi 地址 |
| `solver_token` | solver token 或其来源（`ARENA_SOLVER_TOKEN` / `_FILE`） | 环境变量或仓库外文件 |
| `model`（`ModelConfig`） | 模型名、base URL、key、允许列表、超时/并发/重试、adaptive 初值、extra headers | `deepseek-v4.1-flash` + 对应端点 |
| `limits`（`Limits`） | 在线环境并发上限、单题环境时长、attempt 时长 | 见环境档案 |
| `runtime`（`RuntimeConfig`） | 调度节拍、全局/项目/Worker 并发、健康检查模式与超时、prompt 组 | 默认值见第 7 节 |
| `tasks`（`TasksConfig`） | bootstrap/reason/explore/两阶段收尾超时、reason 新 Intent 上限 | 默认值见第 7 节 |
| `worker`（`WorkerConfig`） | Worker 池名称、类型（`agent_cli`/`mock`）、能力任务、max_running、priority、附加 env | 默认 `arena-agent` / `agent_cli` |
| `worker_cli`（`WorkerCliConfig`） | Worker CLI 内部参数：最大轮数、bash 自动后台/最大超时、后台 job 上限 | 默认 200 / 45s / 120s / 4 |
| `env_retry_s` / `close_grace_s` | 环境失败/关闭失败冷却、进程终止/关闭宽限 | 10s / 15s |
| `solver_uid` / `solver_gid` | 每项目专属 uid/gid 起始值（UID 必填，GID 可选默认同 UID） | 1000 / 1000 |
| `resource_probe` | 资源测量方式：`host` 或 `cgroup` | `host`（容器里为 `cgroup`） |
| `runs_dir` | 运行产物目录 | 本地路径（可配置） |

所有字段从环境变量/配置文件/平台注入读取，核心代码不出现具体取值；`public_view()` 只输出脱敏信息
（不包含 token/key/extra headers）。

### 2.2 PlatformAdapter（统一语义接口）

适配器把不同环境的平台 API/接入方式归一化为统一接口，核心只调用它：

- `list_challenges()`：返回题目元数据（题号、标题、类别、在线/离线、分值、flag 模式、目标地址等）；
- 题面/附件：列出并下载附件；
- `start_env(code)` / `close_env(code)`：启动/关闭在线环境；
- `submit_flag(code, flag)`：提交并返回平台校验结果；
- 环境/attempt 元数据（如限制、剩余时间）。

平台 API 的 base URL、路径、字段、鉴权、interactive 与 hosted 的差异都在适配器里处理。
Dispatcher 经 `OnlineEnvController` 调用 `start_env` / `close_env`；Worker 的 `submit_flag` / `target_info`
经本地 Platform Proxy 调用平台，不直接接触平台 token。

### 2.3 ResourceProbe（资源探针）

- 返回总内存、可用内存、CPU 数、load、swap、OOM 次数等资源快照；
- `host` 模式：读主机 / 进程信息；
- `cgroup` 模式：读容器限额（cgroup v2 `memory.max`/`memory.current`/`cpu.max` 等，v1 兼容）；
- 当前用于运行报告、preflight 与资源观测；Cairn 式确定性 Dispatcher 不使用内存安全阀或
  solver 数量分配器（并发由第 7 节的注入上限控制）。

### 2.4 AccessProvider（网络接入）

- 目标访问配置由环境注入（例如直连，或设置代理环境变量 `ARENA_TARGET_PROXY`）；
- runner 将代理环境写入 Worker 子进程（`ALL_PROXY`/`HTTP_PROXY`/`HTTPS_PROXY` 及小写形式），
  并把 `127.0.0.1,localhost` 合并进 `NO_PROXY`，保证本地 Graph/Proxy/Gateway 请求不被外部代理接管；
- Worker 直接访问在线靶机地址；不假设具体网络形态，不做本地转发/中间层。

## 3. 变量清单（环境提供）

| 变量类别 | 内容 | 注入方式 |
|---|---|---|
| 凭据与配置来源 | participant token、solver token、access 信息、模型 key 等 | 环境变量 / 平台注入 / 仓库外文件（路径由环境给出） |
| 模型 | 模型名、base URL、协议、key、允许列表、并发/超时/重试 | 环境注入 / 平台 runtime config |
| 平台端点与协议 | solver API base URL、字段、鉴权、能力差异 | Platform Adapter 内部处理 |
| 平台限制与配额 | 在线环境并发上限、环境时长、attempt 时长、attempt 配额 | 平台元数据/接口，配置注入 |
| 任务与调度参数 | 调度节拍、并发上限、任务超时、两阶段收尾超时、reason Intent 上限、Worker CLI 参数 | 环境变量（有默认值） |
| 资源限制与测量 | 主机或 cgroup 的内存/CPU/磁盘限额 | ResourceProbe 模式 |
| 网络/目标访问 | 直连/代理；目标地址；出网白名单 | 环境变量 / 平台 |
| 题集数据 | 题号、题面、附件、在线/离线、flag（静态或按 attempt 生成） | 平台 API |
| 启动方式与运行形态 | local-interactive（开发智能体测试准备）或 hosted（平台自动启动） | 启动命令 / 平台注入 |
| 时间窗口 | attempt 可用时间与剩余时间 | 平台/配置 |
| 测试环境操作步骤 | 浏览器控制台建 attempt、启动接入、取 Agent 凭据等（开发智能体在测试/调试时执行） | 仅 interactive 测试档案使用；不属于参赛智能体运行时 |

## 4. 两个环境档案（示例；具体数值以平台元数据/注入配置为准）

### 4.1 赛前测试（当前使用：local-interactive）

- **运行形态**：开发智能体在测试/调试时，用 browser-use/平台 API 通过浏览器控制台创建 attempt、启动接入、
  取得 solver token 与网络接入（具体步骤见 `browser-use-cyber-arena.md`），再把这些变量注入给参赛智能体；
  **参赛智能体运行时不使用 browser-use、不操作控制台、不调用 participant API**，只从注入配置启动。
- **凭据与配置**：平台 participant token、solver token、access 信息、模型 key 保存在仓库外（如 `/root` 文件），
  由启动脚本读取后注入进程环境；必须注入 `ARENA_SOLVER_UID`（容器档案默认 1000）。
- **平台接入**：participant API 创建 attempt；access 接口给出网络接入（例如 SOCKS5 代理）；
  adapter 把这些转换成 `ARENA_TARGET_PROXY` 与 solver API 配置。
- **模型**：注入 `deepseek-v4.1-flash` 及对应端点；允许列表为它。
- **调度形态**：确定性 Dispatcher 按 `ARENA_DISPATCH_INTERVAL_S` 读取图并派发 bootstrap/reason/explore；
  在线题按 `ARENA_MAX_ONLINE_ENVS` 分配稳定环境槽位；Worker CLI 在每题独立工作区（每项目独立 uid）中运行。
- **限制（平台元数据当前值）**：题目约 10 道、在线环境并发 3 个、单题环境约 30 分钟（若平台不声明本地时长，
  可注入 `ARENA_ENV_DURATION_S=0` 表示不本地到期）、attempt 约 5 小时、可重复发起。
- **资源**：本机可用内存/CPU（或可选容器限额）；当前用于报告与观测。

### 4.2 正式赛（hosted_agent 托管；以平台实际元数据为准）

- **运行形态**：平台部署我们的镜像/运行时；容器 entrypoint 自动启动，无需浏览器控制台、不调用 participant API。
- **凭据与配置**：平台注入（如 `BENCHMARK_TOKEN`、solver API 地址、模型配置通过 runtime config / 环境变量注入）。
- **平台接入**：平台托管网络；出网受平台白名单限制（模型端点 + 平台域名）。
- **模型**：按平台注入的配置，且必须在当前规则允许列表内。
- **调度形态**：与测试档案同一确定性 Dispatcher / Worker CLI / 环境槽位实现；`ARENA_SOLVER_UID` 由平台或镜像
  默认值注入，每个项目分配独立 uid/gid 与工作区。
- **限制**：题数、在线环境并发、环境时长、attempt 时长、attempt 配额（如 1 次）、并发上限均以平台元数据/注入配置为准。
- **资源**：容器 cgroup 限额；ResourceProbe 使用 cgroup 模式。

## 5. 换环境步骤（最少改动）

1. 提供新的环境注入/配置（凭据、solver API、模型、限制、并发/超时、资源探测方式、网络、运行形态）；
2. 如新平台接入形态不同：选择/实现对应 PlatformAdapter（只改适配层）；
3. 开发智能体执行运行前检查（preflight）：校验注入配置（必要字段齐全、模型在允许列表、端点可达）；
4. 启动同一个参赛智能体运行入口，核心无需修改；
5. 不修改不变量相关文档/规则。

## 6. 硬性要求

- 核心模块不得硬编码：API 端点、凭据路径、模型名（模型名来自注入配置）、限制数值、题数、并发/超时默认策略、
  资源测量方式、网络形态、启动方式等环境特定字面量；CI lint 规则检查。
- CI 用 mock 平台/mock 模型/mock worker 覆盖两套环境档案：`local-interactive` 与 `hosted`
  （hosted 档案不依赖 browser-use / access 文件 / participant API，自动从注入环境启动）；
  ResourceProbe 的 host/cgroup 两种模式都有测试。

## 7. 当前实现的环境变量名

当前代码（`arena/config.py`、`arena/runner.py`、`arena/worker/cli.py`、`arena/dispatcher/runtime/workspace.py`）
读取/注入的环境变量如下（全部由环境注入；旧版 `ARENA_DISPATCH_MODEL_TIMEOUT_S`、`ARENA_MEMORY_RESERVE_MB`、
`ARENA_PER_SOLVER_MB`、`ARENA_HEARTBEAT_INTERVAL_S`、`ARENA_IDLE_BACKOFF_S` 已移除）。

### 7.1 EnvConfig（进程环境）

| 变量 | 必填 | 默认 / 含义 |
|---|---|---|
| `ARENA_MODEL_NAME` | 是 | 模型名（必须在 `ARENA_ALLOWED_MODELS` 内） |
| `ARENA_ALLOWED_MODELS` | 是 | 允许列表（逗号分隔）；模型必须在该列表中 |
| `ARENA_MODEL_BASE_URL` | 是 | 模型 API base URL（OpenAI 兼容） |
| `ARENA_MODEL_API_KEY` / `ARENA_MODEL_API_KEY_FILE` | 是（二选一） | 模型 key 或包含 key 的文件路径 |
| `ARENA_MAX_ONLINE_ENVS` | 是 | 在线环境并发上限（`>= 0`） |
| `ARENA_ENV_DURATION_S` | 是 | 单题环境本地到期时长（秒）；`0` 表示不本地到期（依赖平台生命周期） |
| `ARENA_ATTEMPT_DURATION_S` | 是 | attempt 时长上限（秒，`> 0`） |
| `ARENA_SOLVER_API_BASE` | 是 | solver API base URL |
| `ARENA_SOLVER_TOKEN` / `ARENA_SOLVER_TOKEN_FILE` | 是（二选一） | solver token 或包含 token 的文件路径 |
| `ARENA_SOLVER_UID` | 是 | 每项目专属非 root uid 起始值（`> 0`）；容器镜像默认注入 1000 |
| `ARENA_SOLVER_GID` | 否 | 每项目专属 gid 起始值；未设时按 UID 加项目偏移 |
| `ARENA_RUN_MODE` | 否 | 默认 `local-interactive`；可选 `hosted` |
| `ARENA_RESOURCE_PROBE` | 否 | 默认 `host`；可选 `cgroup` |
| `ARENA_RUNS_DIR` | 否 | 默认 `runs` |
| `ARENA_MODEL_TIMEOUT_S` | 否 | 默认 600.0（秒） |
| `ARENA_MODEL_MAX_CONCURRENCY` | 否 | 默认 8；网关硬并发上限 |
| `ARENA_MODEL_INITIAL_CONCURRENCY` | 否 | 默认 0（从硬上限起步）；自适应并发初值，取值 `0..max_concurrency` |
| `ARENA_MODEL_MAX_RETRIES` | 否 | 默认 3 |
| `ARENA_MODEL_RETRY_BACKOFF_S` | 否 | 默认 1.0（指数退避基数） |
| `ARENA_MODEL_EXTRA_HEADERS` | 否 | 追加到上游模型请求的 HTTP 头 JSON 对象（字符串键值） |
| `ARENA_DISPATCH_INTERVAL_S` | 否 | 默认 3.0；Dispatcher 调度节拍（秒） |
| `ARENA_MAX_WORKERS` | 否 | 默认等于 `ARENA_MODEL_MAX_CONCURRENCY`；Dispatcher 全局任务并发 |
| `ARENA_MAX_RUNNING_PROJECTS` | 否 | 默认 0（全部）；同时运行项目数上限，`0` 表示不限 |
| `ARENA_MAX_PROJECT_WORKERS` | 否 | 默认 4；单项目并行任务上限 |
| `ARENA_HEALTHCHECK_TIMEOUT_S` | 否 | 默认 20.0；Worker 健康检查超时（秒） |
| `ARENA_UNHEALTHY_RETRY_S` | 否 | 默认 5.0；Worker 健康检查失败后的全局冷却重试间隔（秒） |
| `ARENA_REJECTED_RETRY_S` | 否 | 默认 5.0；任务被拒绝后的 (project, task, worker) 冷却重试间隔（秒） |
| `ARENA_ENV_SLOT_MAX_S` | 否 | 默认 0（关闭）；在线环境槽位单题最长持有秒数，超过后按顺序轮换给等待中的在线题（并取消原题运行中任务，写关闭/重建 Hint） |
| `ARENA_PERSISTENT_SOLVER` | 否 | 默认 0（关闭）；开启后每题只运行一个持久 solver 会话（同一 session 跨任务 `--resume`），平台确认后由 Dispatcher 完成项目 |
| `ARENA_SOLVE_TIMEOUT_S` | 否 | 默认 1800.0；持久 solver 单次进程运行超时（秒），超时后 kill 进程，下次任务恢复同一 session |
| `ARENA_PLATFORM_CHECK_S` | 否 | 默认 10.0；持久模式下独立轮询平台完成状态的最小间隔（秒），确认后完成项目并取消运行中任务 |
| `ARENA_WORKER_HEALTHCHECK` | 否 | 默认 `startup_only`；可选 `startup_only` / `startup_and_task` / `disabled` |
| `ARENA_PROMPT_GROUP` | 否 | 默认 `default`；prompt 模板组名 |
| `ARENA_WORKER_NAME` | 否 | 默认 `arena-agent`；Worker 池名称（非空且唯一） |
| `ARENA_WORKER_TYPE` | 否 | 默认 `agent_cli`；可选 `agent_cli`（`mock` 仅测试用） |
| `ARENA_WORKER_MAX_RUNNING` | 否 | 默认 `ARENA_MAX_WORKERS`；单 Worker 池并发上限 |
| `ARENA_WORKER_PRIORITY` | 否 | 默认 0；越小优先级越高（`>= 0`） |
| `ARENA_BOOTSTRAP_TIMEOUT_S` | 否 | 默认 900.0；bootstrap 主阶段超时（秒） |
| `ARENA_BOOTSTRAP_CONCLUDE_TIMEOUT_S` | 否 | 默认取 `ARENA_WRAP_TIMEOUT_S`（未设则 180.0）；bootstrap 收尾超时 |
| `ARENA_REASON_TIMEOUT_S` | 否 | 默认 180.0；reason 任务超时（秒） |
| `ARENA_REASON_MAX_INTENTS` | 否 | 默认 3（`>= 1`）；reason 单次最多创建的 Intent 数 |
| `ARENA_EXPLORE_TIMEOUT_S` | 否 | 默认 900.0；explore 主阶段超时（秒） |
| `ARENA_EXPLORE_CONCLUDE_TIMEOUT_S` | 否 | 默认取 `ARENA_WRAP_TIMEOUT_S`（未设则 180.0）；explore 收尾超时 |
| `ARENA_WRAP_TIMEOUT_S` | 否 | 默认 180.0；仅作为 bootstrap/explore 收尾超时的回退值 |
| `ARENA_ENV_RETRY_S` | 否 | 默认 10.0；环境启动/关闭失败冷却（秒） |
| `ARENA_CLOSE_GRACE_S` | 否 | 默认 15.0；Worker 进程 SIGTERM 后强制 SIGKILL 的宽限（秒） |
| `ARENA_MAX_TURNS` | 否 | 默认 200；Worker CLI 单次任务最大模型轮数（`>= 1`） |
| `ARENA_BASH_AUTO_BG_S` | 否 | 默认 45.0；bash 前景等待超过该秒数自动转后台（`> 0`） |
| `ARENA_BASH_MAX_TIMEOUT_S` | 否 | 默认 120.0；bash 单次等待上限（`> 0`） |
| `ARENA_JOBS_LIMIT` | 否 | 默认 4；Worker CLI 后台 job 上限（`>= 1`） |
| `ARENA_TARGET_PROXY` | 否 | runner 继承的环境变量：访问在线靶机的代理（如 `socks5h://...`），转成 Worker 子进程的代理变量；runner 自身不走该代理 |

### 7.2 runner 向 Worker CLI 子进程注入的变量

`arena/runner.py` 的 `_worker_env`、任务执行的 `task_env` 与 `ProjectWorkspace.build_exec_process` 额外注入：

`ARENA_GATEWAY_URL`、`ARENA_MODEL_NAME`、`ARENA_MODEL_TIMEOUT_S`、`ARENA_PLATFORM_PROXY_URL`、
`ARENA_ATTEMPT_DEADLINE`、`ARENA_BASH_AUTO_BG_S`、`ARENA_BASH_MAX_TIMEOUT_S`、`ARENA_JOBS_LIMIT`、
`ARENA_MAX_TURNS`、`ARENA_CHALLENGE`（题号）、`ARENA_TASK_PHASE`（bootstrap/bootstrap_conclude/reason/
explore_execute/explore_conclude）、`HOME`（项目工作区）、`TMPDIR`（`workspace/.arena/tmp`）、
`PYTHONPATH`、`PYTHONUNBUFFERED`，以及从 runner 继承的基础变量（`PATH`/`LANG`/`LC_ALL`/`USER`/`SHELL`/`TERM`）、
`NO_PROXY`/`no_proxy`（补入 `127.0.0.1,localhost`）与代理变量（当设置 `ARENA_TARGET_PROXY` 时）。

**不会**传给 Worker：`ARENA_SOLVER_TOKEN`、`ARENA_SOLVER_TOKEN_FILE`、`ARENA_MODEL_API_KEY`、
`ARENA_MODEL_API_KEY_FILE`、`BENCHMARK_TOKEN`（runner 启动时还会执行 `_scrub_runtime_secrets` 从自身环境清除）。
Worker 也没有图服务地址/图工具，只通过 `ARENA_GATEWAY_URL` 和 `ARENA_PLATFORM_PROXY_URL` 访问本地服务。

换环境示例：只需设置/覆盖上述变量并（必要时）选择适配器；不需要修改核心代码。

## 8. 容器运行档案（Docker）

- **镜像**：`Dockerfile` 基于 `kalilinux/kali-rolling`，安装 Python + 常用 CTF 工具（Python 的 z3/sympy/numpy/
  scipy/PIL/pycryptodome/scapy/bs4/lxml、gcc/g++/gdb/binutils/make/clang、pwntools、
  tshark/tcpdump、radare2、sqlmap、nmap、node、JDK headless、php-cli/mysql client、curl/wget/git/openssl/zip/7z、
  socat/nc、patchelf、jq/sqlite3/fcrackzip/hashcat/john 等），并创建 uid 1000 的 `solver` 用户；
  COPY `arena/` 与 `scripts/` 到 `/opt/arena/`，entrypoint 为 `python3 /opt/arena/scripts/run_attempt.py`。
- **默认环境**：`ARENA_RUNS_DIR=/data/runs`、`ARENA_RESOURCE_PROBE=cgroup`、`ARENA_SOLVER_UID=1000`、
  `ARENA_SOLVER_GID=1000`（`--env-file` 可覆盖）。
- **启动方式（开发智能体在宿主机执行）**：
  1. 用 browser-use/平台 API 建 attempt、启动接入、取 solver token 与 access；
  2. 把 `ARENA_*` 变量写进 0600 env 文件（含 `ARENA_TARGET_PROXY`；不要把浏览器/控制台步骤放进容器）；
  3. `docker run --rm --network host --memory=5g --cpus=4 --env-file <env> -v <run_dir>:/data rwctf-image --minutes ... --run-id ...`。
- **容器内**：只运行参赛智能体；Graph Store / Model Gateway / Platform Proxy / 确定性 Dispatcher 与 Worker CLI
  子进程都在同一容器内；每题工作区在 `/data/runs/<run-id>/workspaces/<challenge>/`，Worker 以项目专属非 root
  uid/gid 运行，`HOME`/`TMPDIR` 指向该工作区；模型 key 与平台 token 通过运行时 env 注入，不写入镜像。
- **资源与并发**：`--memory`/`--cpus` 对应 cgroup 限额，ResourceProbe 走 `cgroup` 模式；任务并发与环境槽位分别
  由 `ARENA_MAX_WORKERS` / `ARENA_MAX_RUNNING_PROJECTS` / `ARENA_MAX_PROJECT_WORKERS` /
  `ARENA_WORKER_MAX_RUNNING` 与 `ARENA_MAX_ONLINE_ENVS` 等注入配置控制，不再有内存安全阀/自动 solver 数量分配器。
  ResourceProbe 的 swap/OOM 信息与资源快照写入运行报告；runner 主进程设置 `oom_score_adj=-500` 降低被 OOM 优先
  杀死的概率。
- **运行产物权限**：run 目录 0711；`runlog.jsonl`、`graph.db`（含 WAL/SHM）、`report.json`、图快照 0600；
  项目工作区 0700（注入 uid 时）并归属该项目 uid，防止 Worker 读取 runner 产物或其他题目工作区。
- **正式赛**：使用同一镜像/入口；平台按 hosted_agent 方式注入配置并启动容器，无需 browser-use/participant API。
