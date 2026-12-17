# 项目完整计划（v2 — Cairn 架构重构后）

**项目：** Real World CTF × Agent Challenge（智能体挑战赛）自动解题智能体
**当前阶段：** 开发目标是正式比赛；赛前测试作为验证环境（具体题数、时长、限制由平台元数据/注入配置提供，
示例见 `docs/environments.md`）。

> **2026-12-17 Cairn 架构重构说明**：v1 计划中「LLM Dispatcher 决定 solver 数量与在线环境 + 内存安全阀、
> Solver 直接读写图并执行图工具、按 solver lane 工作目录、粘性环境启发式」的实现已被 Cairn 风格架构取代。
> 本文件已按新架构更新；第 0 节列出被取代的 v1 设计，旧条目仅作历史参考，当前实现以本文件与
> `docs/business.md`、`docs/rules-invariants.md`、`docs/environments.md` 为准。

---

## 0. 已确认的设计决定

1. **确定性 Dispatcher（无 LLM 调度）**：`DispatcherLoop` 每个节拍读取 Challenge Graph 项目状态，按固定规则
   派发 bootstrap / reason / explore 任务、管理并发上限与在线环境槽位；调度循环不调用模型。
2. **Dispatcher 是唯一图协议写入者**：bootstrap/reason/explore 的结果都由 Dispatcher 侧任务执行器校验后写回图
   （conclude / create intent / complete / hint / 租约）；Worker 进程没有图 API 工具，只输出 JSON 契约。
3. **Worker CLI 子进程**：每个任务以 `python -m arena.worker.cli --session-id ... --prompt ... [--resume]`
   运行，经本地 Model Gateway 调模型、经本地 Platform Proxy 提交 flag/查询目标；不持有平台 token 与模型 key。
4. **Hint 自动写入**：Hint 只由 Dispatcher 任务反馈（`dispatcher.judge`）与 envcontrol 环境状态提示
   （`dispatcher.envcontrol`）自动写入；Worker 不能写 Hint；无人工干预。
5. **文件不共享、项目隔离**：只共享 **Online Environment** 和 **Challenge Graph**；每道题有一个隔离项目工作区
   （`ProjectWorkspace`），同一题的多个 Worker 共享该题工作区，不同题之间不共享；注入 `ARENA_SOLVER_UID` 时
   每个项目分配独立 uid/gid，`HOME`/`TMPDIR` 强制指向工作区。Fact 必须自包含。
6. **Bootstrap + Reason/Explore 循环**：初始项目先做 bootstrap 直推（保留 Intent）；之后 Dispatcher 在
   reason checkpoint 指示新态势时派发 reason（产出多条 Intent 或 complete），在存在未认领 Intent 时派发 explore。
7. **两阶段收尾与完成门禁**：bootstrap/explore 超时或输出解析失败时用同一 session `--resume` 进入 conclude
   只输出已确认 Fact/description；任何 complete 必须先经平台完成确认门禁（`confirm_complete`）。
8. **完整性 / 反作弊**：以 5 份文档（`business.md`、`rules-invariants.md`、`anti-cheat.md`、
   `comment-policy.md`、`mistake-ledger.md`）为依据，在 CI 中运行 5 个 LLM 审查 agent，并在运行后数据分析中
   维护重复犯错记录、补齐 lint 规则。
9. **不变量通用化 + 变量可注入**：环境之间切换时只替换变量层（凭据/配置来源、模型配置、平台端点/协议、
   平台限制、并发/超时参数、资源测量、网络形态、启动方式、题集数据等）；所有变量通过 Environment Profile +
   Platform Adapter + Resource Probe 进入，核心逻辑不感知具体环境、不写死环境特定值。详见 0.2 与
   `docs/environments.md`。

### 0.1 已被 Cairn 重构取代的 v1 设计（superseded）

| v1 设计 | 现状 | 新等价实现 / 验证 |
|---|---|---|
| LLM Dispatcher 每 60–90s 输出 `{"solvers": ..., "envs": ...}` | **superseded**：确定性 `DispatcherLoop`，无模型调用 | `tests/test_dispatcher_scheduler.py`；L011-no-llm-dispatcher |
| 内存安全阀 + 动态 solver 数量分配器（`allocator.py`） | **superseded**：allocator 移除；并发由注入上限控制 | `ARENA_MAX_WORKERS` / `ARENA_MAX_RUNNING_PROJECTS` / `ARENA_MAX_PROJECT_WORKERS` / `ARENA_WORKER_MAX_RUNNING`；`tests/test_dispatcher_scheduler.py::test_dispatch_limits_max_workers_projects_and_project_workers` |
| Solver 直接调用图工具（read_graph/hint_add/conclude_fact/release/complete/declare_intent(s)） | **superseded**：Worker CLI 无图工具；Dispatcher 唯一写入者 | 任务 JSON 契约 `arena/dispatcher/contracts.py`；L020-worker-no-graph-api、L021-contract-validation |
| 按 solver lane 工作目录（`work/<challenge>/lane-<k>/`） | **superseded**：每题一个 `ProjectWorkspace`，同题 Worker 共享 | `arena/dispatcher/runtime/workspace.py`；L014-worker-home-isolation；`tests/test_runtime.py` |
| `_sticky_envs` 粘性环境启发式 + LLM 环境决策 | **superseded**：确定性环境槽位 `_env_holders`/`_env_ready_codes` + envcontrol | L026-env-slot-stability；`tests/test_dispatcher_scheduler.py::test_env_reconcile_and_online_gating` |
| reason 只给 read_graph + 最终动作、精简图摘要 | **superseded**：图快照写入项目工作区文件并在 prompt 引用；Worker 统一工具集 + reason 契约 | `arena/dispatcher/prompts/default/reason.md`、`arena/dispatcher/tasks/reason.py`；L025-prompt-contract-placeholders |
| bootstrap/explore 中途 `declare_intent(s)` / wrap-up 图工具 | **superseded**：并行方向由 reason 一次返回多条 `intents`；超时走同 session conclude 收尾 | `bootstrap_conclude.md` / `explore_conclude.md`；`tests/test_dispatcher_tasks.py` |
| `ARENA_DISPATCH_MODEL_TIMEOUT_S`、`ARENA_MEMORY_RESERVE_MB`、`ARENA_PER_SOLVER_MB`、`ARENA_HEARTBEAT_INTERVAL_S`、`ARENA_IDLE_BACKOFF_S` | **removed** | 新变量表见 `docs/environments.md` §7 |

---

### 0.2 不变量与变量（换环境原则）

- **不变量**（换环境不改）：业务目标与规则红线、确定性 Dispatcher 调度规则与任务契约、Worker CLI/工具语义、
  Challenge Graph 协议、Model Gateway、CI/文档/质量流程（`docs/business.md`、`docs/rules-invariants.md` 及本计划）。
- **变量**（全部动态注入或由适配器处理）：凭据与配置来源、模型名/端点/key 与允许列表、平台 API 端点与协议细节、
  平台限制与配额、并发/超时/重试参数、资源测量方式、网络与目标访问、题集数据、启动方式/运行形态、时间窗口、
  测试环境的浏览器操作步骤。
- **边界**：变量只从 **Environment Profile + Platform Adapter + Resource Probe** 进入；核心只依赖归一化接口。
  换环境 = 换注入配置（必要时换适配器/资源探针），核心代码不改。
- 具体字段、接口、两个环境档案（`local-interactive` 测试 / `hosted` 正式赛）示例与精确变量表见
  `docs/environments.md`。

---

## 1. 背景、目标与约束

- **比赛**：Real World CTF × Agent Challenge。开发目标是正式比赛；赛前测试是用于验证的测试环境。
  题目数量、attempt 时长、在线环境并发上限、单题环境时长、attempt 配额等都由当前环境（平台元数据/注入配置）
  提供，不写死；两个环境档案的示例见 `docs/environments.md`。
- **目标**：在环境给定的题集内尽可能多地解出题目（正式赛目标全部解出；赛前测试用于验证和迭代这套通用系统），
  且切换环境只需替换变量/适配器。
- **硬约束**：
  - 模型配置由环境动态注入，只接受当前环境允许列表里的模型（测试环境当前注入 `deepseek-v4.1-flash`；
    允许列表随注入配置）。
  - 全程无人值守，attempt 开始后不人工干预。
  - 不作弊：不预写答案、不放与具体题目有关的提示、不硬编码解题策略；所有解法和结论由 Worker
    读题 + 工具执行 + 图上的推理产生。
  - 不攻击平台本身，不跨队共享。
  - 只共享 Online Environment 和 Challenge Graph；每道题独立项目工作区，不同题不共享；Fact 自包含。
  - 整个项目用 GitHub 管理（代码、文档、CI workflow）。

---

## 2. 系统架构

```
                 +------------------------------------------------------+
                 |        Dispatcher (deterministic, no LLM)            |
                 |  DispatcherLoop: 读图 → 按规则派发 bootstrap/        |
                 |  reason/explore，管理租约、并发、环境槽位、取消      |
                 |  唯一协议写入者；完成前平台确认门禁                  |
                 +----+--------------------+--------------------+-------+
                      | 派发任务/读结果     | Graph 读/写        | OnlineEnvController
                      v                    v                    v
        +-----------------------------+  +-----------+  +-------------------+
        | Worker CLI subprocess       |  | Graph     |  | Cyber Arena 平台  |
        | (per task, per project      |  | Store     |  | solver API + 接入 |
        |  workspace, no graph API)   |  | SQLite+   |  +-------------------+
        |  bash/文件/submit/target    |  | HTTP API  |
        +--------+--------------------+  +-----------+
                 |                            ^
                 | ARENA_GATEWAY_URL          | local HTTP
                 v                            |
        +---------------------+      +----------------------+
        | Model Gateway       |      | Platform Proxy       |
        | 允许列表/并发/重试  |      | /submit /status /target|
        +---------------------+      +----------------------+
                 ^
                 | 经 Platform Adapter / 任务暂存
        +-----------------------------------------------+
        | ProjectWorkspace per challenge (隔离工作区)    |
        | challenge.md, files/, .arena/{graphs,sessions, |
        | jobs,tmp}; 每项目 uid/gid, HOME/TMPDIR 隔离    |
        +-----------------------------------------------+
```

补充组件：

- **Model Gateway**（runner 进程内）：本地 OpenAI 兼容端点；Worker CLI 的模型请求全部发到这里；
  Gateway 持有真实模型 key，转发到环境注入的允许模型，统一做并发限制（硬上限 + AIMD 自适应 + priority 预留槽位）、
  重试、超时、用量记录；Worker 进程拿不到 key。Dispatcher 调度循环不调用模型。
- **Platform Adapter**：把当前环境的平台 API/接入方式归一化为统一接口（列题、题面/附件、start/close 环境、
  submit flag、接入配置）；不同环境的端点和鉴权差异都在适配器内处理（见 `docs/environments.md`）。
- **Platform Proxy**：runner 侧本地 HTTP 代理（`/submit`、`/status`、`/target`），Worker 经它访问平台而不接触
  token；在线环境启停仅 Dispatcher/envcontrol 可发起（离线题 `not_started` 例外）。
- **Resource Probe**：上报当前环境资源（宿主或容器 cgroup 限额），用于报告/preflight 与观测；
  不再用于内存安全阀。
- **Environment Profile**：环境档案（注入配置）：启动方式、凭据来源、模型配置、平台限制、并发/超时/任务参数、
  资源模式、网络方式等。
- **运行容器**：参赛智能体整体打包为单个 Docker 镜像（`Dockerfile`），entrypoint 为 `scripts/run_attempt.py`；
  开发智能体在容器外完成接入准备后通过 env 文件把变量注入容器并启动；Worker 子进程在容器内以每项目非 root uid
  运行，受 cgroup 限额约束，宿主机不受题目二进制影响。
- **运行遥测 / 调试看板**：运行日志、报告是参赛智能体运行期产出；本地只读看板是开发/调试工具
  （开发智能体观察用），不属于参赛智能体运行时核心。

---

## 3. 各组件详细设计

### 3.1 Dispatcher（确定性调度器，全局唯一，无 LLM）

**模块**：`arena/dispatcher/scheduler/loop.py`、`worker_select.py`；`arena/dispatcher/models.py`；
`arena/dispatcher/runtime/{workspace,process,heartbeat,cancellation}.py`；`arena/dispatcher/tasks/*.py`；
`arena/dispatcher/contracts.py`、`prompting.py`；`arena/dispatcher/workers/*`。

**调度循环**（`DispatcherLoop.run`）：

1. 启动时执行 `run_startup_healthchecks`（除非 `worker_healthcheck=disabled`）；至少一个 Worker 健康，否则
   `RuntimeError` 拒绝启动。
2. 校验收到的图服务设置（`intent_timeout`、`reason_timeout` 必须大于调度间隔）。
3. 每个节拍（`ARENA_DISPATCH_INTERVAL_S`，默认 3s）：
   - 回收已完成 future 并处理结果（成功/失败/取消/unhealthy/rejected；reason 成功更新 checkpoint）；
   - 读取 `list_projects()` 摘要；
   - 初始化缺失的 reason checkpoint（仅对已有 open Intent 的 active 项目记录当前计数）；
   - 刷新 `runtime_project_ids`；
   - 取消项目不再 active 的运行中任务（终止 Worker 进程）；
   - `_reconcile_envs` 维护在线环境槽位并调用 envcontrol；
   - `_dispatch_available` 在并发上限内派发可执行任务；
   - 若不存在 active 项目则退出；不可恢复图错误/异常记录后进入下一拍。

**按项目的派发规则**（`_try_dispatch_project`）：

- 在线项目只有环境槽位状态为 `ready` 才允许派发；单项目运行任务数不得超过 `max_project_workers`。
- **初始项目**（facts 恰为 `origin`、`goal`，且无普通 Intent）：
  - 若项目 `reason` 租约已被占用则跳过；
  - 若需要 bootstrap（`bootstrap_enabled` 且存在 bootstrap Intent 或任一 Worker 支持 bootstrap）：
    通过 heartbeat 认领保留 bootstrap Intent（缺失时补建），派发 bootstrap；
  - 否则按初始 reason 派发。
- **非初始项目**：若 `reason` 租约为空且 `_reason_trigger` 返回触发原因，则 claim reason 并派发 reason：
  - checkpoint 不存在 → `initial`；
  - `facts` 数 > checkpoint.fact_count → `facts:x->y`；
  - `hints` 数 > checkpoint.hint_count → `hints:x->y`；
  - checkpoint.open_intent_count > 0 且当前 open Intent 数 == 0 → `open_intents:x->0`。
- **explore**：存在未认领 Intent（`to=null`、`worker=null`、非 bootstrap Intent、且不在运行中）时，选择最新
  （按 `created_at`、`id`）一条，heartbeat 认领并派发 explore。

**并发与选择**：

- 线程池大小 = `runtime.max_workers`；总运行任务数上限 = `max_workers`；`max_running_projects`（`0`=不限）限制
  同时运行项目数；`max_project_workers` 限制单项目任务数；`workers[].max_running` 限制单 Worker 池任务数。
- 已有运行任务的项目优先；空闲项目按轮转游标遍历；候选 Worker 按 `(priority, 当前运行数, 随机)` 排序。
- Worker 类型由 `workers[].type` 指定（默认 `agent_cli`；`mock` 仅测试）。

**租约、健康与取消**：

- Dispatcher 在派发前认领 Intent（`heartbeat_api`）或 reason（`claim_reason_api`）；任务执行器创建
  `HeartbeatLease` 按调度间隔续租，403/409 立即失败或瞬时错误超过宽限期（2×interval）判定失败并终止进程。
- 任务结束：成功/失败/取消/rejected/unhealthy；`unhealthy` 对 Worker 全局冷却 5s；`rejected` 按
  `(project, task_type, worker)` 冷却 5s；失败路径尽力释放 Intent/reason 租约。
- 取消：项目非 active、`stop_event` 或 deadline 触发 `TaskCancellation.cancel(reason)`，进程组先 SIGTERM 后
  SIGKILL（`ARENA_CLOSE_GRACE_S`）；Dispatcher `close()` 取消全部任务并等待线程池退出。

**协议写入边界**：所有 `conclude_intent_api`、`create_intent_api`、`complete_project_api`、`add_hint_api`、
`heartbeat_api`、`claim_reason_api`/`reason_heartbeat_api`/`release_*` 都只在 Dispatcher 侧任务/调度代码中调用；
Worker CLI 侧没有任何图工具或图 URL。

### 3.2 Worker CLI（解题者子进程）与任务契约

**模块**：`arena/worker/{cli,agent,tools,prompts}.py`；`arena/dispatcher/workers/{base,health,registry,mock_worker,
adapters/{agent_cli,mock}}.py`；`arena/dispatcher/prompts/default/*.md`。

**执行方式**：

- `AgentCliDriver` 生成 session（uuid4），`build_execute` 命令为
  `python -m arena.worker.cli --session-id <id> --prompt <prompt>`；
  `build_conclude` 追加 `--resume` 复用同一 session。
- Worker CLI 读取 `ARENA_GATEWAY_URL`、`ARENA_MODEL_NAME`（必需）、`ARENA_MODEL_TIMEOUT_S`、
  `ARENA_PLATFORM_PROXY_URL`、`ARENA_CHALLENGE`、`ARENA_MAX_TURNS`、bash/job 参数；构建 `ModelClient`、
  `WorkerTools` 与 `WorkerAgent`。
- `WorkerAgent` 循环：加载/新建 messages（`workspace/.arena/sessions/<id>.json`），追加 user prompt，
  每轮调用模型（带工具 schema、`tool_choice=auto`），执行 tool calls 并追加结果，直到无工具调用的最终文本；
  达到 `ARENA_MAX_TURNS` 后返回最后文本并在 stderr 提示。`--resume` 且 session 存在时复用历史，损坏则回退新会话。
- system prompt 只描述通用工作环境与工具能力，不包含题目相关提示；任务 prompt 模板位于
  `arena/dispatcher/prompts/default/`（`bootstrap.md`、`bootstrap_conclude.md`、`reason.md`、`explore.md`、
  `explore_conclude.md`），由 `arena/dispatcher/prompting.py` 渲染占位符。

**工具集**（`arena/worker/tools.py`）：`bash`、`bash_output`、`kill_job`、`read_file`、`write_file`、`edit_file`、
`list_dir`、`submit_flag`、`target_info`；**无图工具**。

- `bash`：`/bin/bash -lc` 在项目工作区执行；超过 `timeout_s`/`bash_auto_bg_s` 自动转后台 `jobN`；后台数达到
  `ARENA_JOBS_LIMIT` 时杀掉并返回输出；`kill_job` 杀进程组；输出截断（tail 12000 字符）。
- 文件工具：路径解析后必须位于工作区内，越界报错；`write_file` 自动建父目录；`edit_file` 替换首个匹配。
- `submit_flag` / `target_info`：经 `SubmitProxyClient` 调用本地 Platform Proxy；未配置或平台错误返回 JSON error。
- 工具调用解析容错：未知工具、非法参数、非法 JSON、malformed tool call 都转为 JSON error 返回模型。

**任务与 JSON 契约**（`arena/dispatcher/contracts.py`、`output_parser.py`）：

- 最终输出从 stdout（或驱动提取的响应文本）中提取唯一 JSON 对象；正常为
  `{"accepted": true, "data": {...}}`，拒绝为 `{"accepted": false, "reason": "..."}`；校验器也接受契约定义的
  未包装等价形态。
- **bootstrap**（`tasks/bootstrap.py`）：输入 origin/goal/hints；主阶段必须返回 `fact` + `complete` 两个对象，
  且 `fact.description`、`complete.description` 非空。成功时 Dispatcher 先 `conclude_intent_api` 写入 Fact；
  若平台确认完成（`confirm_complete`）则 `complete_project_api`，否则保留 Fact、写通用反馈 Hint（
  `UNCONFIRMED_COMPLETE_HINT`）且不完成。超时或解析失败时调用 `_try_conclude_fallback`：同一 session
  `--resume` + `bootstrap_conclude.md`，只接受 `fact`（不接受新 complete）；仍失败/拒绝则释放 Intent。
- **explore**（`tasks/explore.py`）：输入图快照文件引用 + 当前 Intent；成功返回 `description`，Dispatcher
  `conclude_intent_api` 生成 Fact；超时或解析失败时 `_try_conclude_fallback` 用同一 session +
  `explore_conclude.md`，仍按 explore 契约返回 `description`；拒绝/失败释放 Intent。
- **reason**（`tasks/reason.py`）：输入图快照文件引用 + 允许的 `fact_ids`（排除 goal）+ open intents +
  `max_intents`；输出 `complete`（`from`/`description`，写回前必须平台确认，否则 `rejected` + 反馈 Hint）、
  `intents`（数组，元素含 `from`/`description`，截断到 `ARENA_REASON_MAX_INTENTS`，逐条 `create_intent_api`；
  403 视为项目已非 active 成功结束，409 跳过，全部失败则 `failed`）或空 data（noop；open intents 为空时禁止）。
  不论成功失败，`finally` 都释放 reason 租约。
- **图快照文件**：`write_graph_snapshot_reference` 将 YAML 写入
  `workspace/.arena/graphs/<phase>-<uuid>/graph.yaml`，prompt 中 `{graph_yaml}` 替换为引用说明而不是整段 YAML。

**工作区与隔离**（`arena/dispatcher/runtime/workspace.py`）：

- 每道题一个 `root/<project_id>/`（`/` 替换为 `-`），`.arena/` 下含 graphs、sessions、jobs、tmp。
- `ARENA_SOLVER_UID` 存在时按项目首次出现顺序分配 `uid = solver_uid + offset`、`gid = (solver_gid or
  solver_uid) + offset`；项目工作区 0700，否则 0755；`chown_tree` 把暂存附件归属该项目 uid。
- `build_exec_process` 为每次 Worker 运行设置 `HOME=workspace`、`TMPDIR=workspace/.arena/tmp`，并降权到项目 uid/gid。
- runner `_stage_challenges` 下载附件到 `files/`、写 `challenge.md`、chown，再创建图项目（origin/goal）。

**完成判定与多 Flag**：

- 只有平台 `submit_flag` 返回正确才算解出；`complete` 必须经过平台确认门禁；错误 flag 不产生 complete；
  多 flag 题以平台 `goal` 描述与完成状态为准。原始 flag 值不得写入 Fact/complete 描述、Prompt 或 Hint。

**时间与停止**：

- 主阶段超时：bootstrap 900s、explore 900s、reason 180s；收尾超时：`bootstrap_conclude`/`explore_conclude`
  默认回退 `ARENA_WRAP_TIMEOUT_S` 或 180s；全部可经环境变量注入。
- 超时/解析失败 → conclude 收尾；rejected/失败/收尾失败 → 释放 Intent/reason 租约。
- 项目非 active / 停止信号 / attempt deadline → Dispatcher 取消 Worker 进程；项目完成/全部完成后写报告。

### 3.3 Challenge Graph（持久化图存储）

每道题一个 Project（参考 Cairn 协议）；模块 `arena/graph/{store,server,client,models,export}.py`：

- **Fact**：节点。`id`（`origin` / `goal` / `f001`…）+ `description`。只增不改、永久保留。
- **Intent**：边。`id`（`i001`…）、`from`（Fact id 数组，多源 = 超边，不能含 goal）、`to`（Fact id 或 null）、
  `description`、`creator`、`worker`、`last_heartbeat_at`、`created_at`、`concluded_at`。
  三种状态：未认领 / 进行中 / 已结论。
- **Hint**：图外输入。`id`、`content`、`creator`、`created_at`；仅 Dispatcher/envcontrol 自动写入。
- **Project**：`id`、`title`、`status`（active / completed）、`origin`、`goal`、`bootstrap_enabled`、
  项目级 `reason` 租约、`settings`（`intent_timeout`、`reason_timeout`）。

**原子操作（本地 HTTP API + SQLite 事务）**：

| 操作 | 语义 |
|---|---|
| 创建项目 | 写入 origin、goal 两个特殊 Fact，并创建保留 bootstrap Intent（`from=["origin"]`、`description="bootstrap"`、`creator="dispatcher.bootstrap"`；每项目最多一个） |
| 声明 Intent | `from`、`description`、`creator`，可 `worker=null`（只声明）或 `worker=creator`（声明即认领）；from 不能含 goal |
| heartbeat | 未认领（或超时已清空）时抢占并成为 worker；已是自己则续约；被别人占用返回 409 |
| release | 仅当前 worker 可放弃，立刻回到未认领；未认领时幂等 |
| conclude | 原子：新建 Fact、设 `to`、`concluded_at`、保留 `worker`；已结论不可再改 |
| complete | 原子：`from` 指向 goal 的完成边、status=completed、清空 reason 租约 |
| reopen | 外部验证发现错判：删完成边、追加纠错 Fact + `external_feedback` 边、status=active |
| reason claim/heartbeat/release | 项目级排他租约；同 worker 续租；他人占用 409 |
| hint | 追加 Hint（任何时候允许） |
| 读图导出 | YAML 快照文件/结构化 JSON：title、origin、goal、hints、facts、intents |

- 超时清理：读写时清理超过 `intent_timeout`/`reason_timeout` 的未结论 Intent/reason 租约（和 Cairn 一致）。
- 初始每个 challenge 的图：`origin` = 题目信息（题号、标题、类别、题面要点、附件清单、在线目标地址）；
  `goal` = 提交正确 flag / 全部 flag 通过平台校验。
- 存储位置：`runs/<run-id>/graph.db`（SQLite，WAL，文件权限 0600），服务只监听 127.0.0.1。
- 写入约束：所有写操作由 Dispatcher 侧发起；Worker 通过 JSON 契约与 Dispatcher 交互。
- 图导出给 Worker 的提示：Dispatcher 将整张图 YAML 写入项目工作区文件并在 prompt 中引用；reason 另给
  `fact_ids`、`open_intents`、`max_intents`；explore 另给当前 Intent。

### 3.4 在线环境槽位（由确定性 Dispatcher/envcontrol 独占管理）

- 模块：`arena/dispatcher/envcontrol.py`（`OnlineEnvController`）；调度接入在 `DispatcherLoop._reconcile_envs`。
- **槽位分配**：`_env_holders` 只保留仍在 active 集合中的在线题，按 `online_codes` 顺序补足到
  `ARENA_MAX_ONLINE_ENVS`；槽位在题目完成/不再 active 前保持稳定（不按热度轮换）；`_env_ready_codes` 只包含
  envcontrol 状态为 `ready` 的题，未 ready 不派发 Worker 任务。
- **状态机**：idle → starting → ready → closing → idle；`expired`、`failed`、`close_failed`；
  `starting/ready/closing/close_failed` 都占并发名额；reconcile 先调度关闭再按空位启动。
- **到期与重建**：`ARENA_ENV_DURATION_S > 0` 且运行时长达到上限时标 `expired`、写即将到期 Hint 并关闭；
  `= 0` 不本地到期（依赖平台生命周期/主动关闭）。重建成功（epoch>1）或从 `starting` 变为 ready 时写重建 Hint；
  重建 Hint 由 runner 的 `_make_env_hint` 回查平台并附加当前 `container_addr`。
- **失败与冷却**：start 失败 → `failed` + `retry_after=now+ARENA_ENV_RETRY_S`（事件 `env_start_failed`）；
  close 失败 → `close_failed` 重试；关闭成功后也保留 `retry_after` 冷却，避免同轮立即重开。
- **关闭**：槽位撤销/到期写关闭 Hint 并关闭；`close_all()` 在退出时关闭所有非 idle 环境并 join 线程后对遗留
  同步补关。
- **Hint 文案**：`HINT_ENV_RECREATED`（环境已重新创建）、`HINT_ENV_CLOSED`（本环境已由调度器关闭）、
  `HINT_ENV_EXPIRING`（环境达到运行时长上限）；creator 为 `dispatcher.envcontrol`。
- Worker 按环境注入的网络方式直接访问在线靶机地址，不经过本地转发端口；可用 `target_info` 重查地址。

### 3.5 平台接入、代理与凭据（变量层）

- **Platform Adapter**：`arena/platform/{base,arena,access}.py` 归一化列题、读题面/附件、start/close 环境、
  submit flag、读取结果、token 同源发送；核心只依赖统一接口。
- **Platform Proxy**：`arena/platform/proxy.py` 提供 `/submit`、`/status`、`/target`、GET `/health`；
  Worker 的 `SubmitProxyClient` 不持有平台 token，也不能启停在线环境。
  - `/submit`：调平台 `submit_flag`；若错误文本含 `not_started` 且该题是离线题（`online=False`），代理补一次
    `start_env` 后重试；若是在线题则不补启动，直接返回错误。记录 `submit` 事件。
  - `/status`：返回平台确认的 `is_completed`。
  - `/target`：返回 `code`、`online`、`container_status`、`container_addr`、`is_completed`。
- **完成确认**：`PlatformProxyServer.challenge_completed` 优先调用平台 `challenge_completed`，否则回退
  `list_challenges()` 的 `is_completed`；runner 将其作为 `confirm_complete` 注入 Dispatcher 调度循环。
- **环境启动边界**：在线环境 start/close 仅 Dispatcher 的 `OnlineEnvController` 调用；runner staging 不启动任何
  题目；离线题仅由代理在 `not_started` 时补一次。
- **凭据**：平台 token、模型 key 只存在于 runner/Dispatcher/Gateway；runner 启动时 `_scrub_runtime_secrets`
  清除自身环境中的敏感变量；Worker 子进程环境最小化（见 `docs/environments.md` §7.2）。
- 具体字段和两个环境档案示例见 `docs/environments.md`。

### 3.6 可观测性

- `runs/<run-id>/runlog.jsonl`：统一事件日志（`run_started`、`task_dispatched`、`task_finished`、`env_start`、
  `env_stop`、`env_start_failed`、`submit`、`files_error`、`download_error`、`run_finished` 等）。
- `runs/<run-id>/graph.db`：Challenge Graph SQLite 存储（含 WAL/SHM；权限 0600）。
- `runs/<run-id>/workspaces/<challenge>/`：每题项目工作区（`challenge.md`、`files/`、
  `.arena/{graphs,sessions,jobs,tmp}/`）；项目 uid 隔离。
- `runs/<run-id>/report.json`：运行结束报告（status、elapsed、各题平台确认状态、solved、gateway 统计、
  `platform_confirmed`、resources 快照）；权限 0600。
- 本地看板（只读，开发智能体调试/观察用，不属于参赛智能体运行时核心）：图状态/环境槽位/Worker 任务/资源时间线。
- 统计指标：任务派发/完成与结果、模型调用次数/耗时/错误/重试/有效并发/排队、环境启动/回收/失败次数、
  资源快照（内存/CPU/swap/OOM）。

### 3.7 完整性 / 反作弊

- 依据 5 份配套文档（都在 `docs/`）：
  - `business.md` — 业务文档（各模块业务职责 + 测试设计原则/测试作弊定义）；
  - `rules-invariants.md` — 比赛规则不变量（INV-1…INV-13，含模型锁定、平台确认门禁、凭据安全等）；
  - `anti-cheat.md` — 作弊定义（预写答案、题目专属提示、硬编码解题过程、预置图数据、绕过校验、作弊式测试、隐藏混淆）；
  - `comment-policy.md` — 注释规范（只写接口用法、少而精简，禁止自我辩解、事故史、无意义注释）；
  - `mistake-ledger.md` — 重复犯错记录（M-001…M-024，由运行数据分析流程维护，是 Agent 5 的输入）。
- CI 中运行 5 个 LLM 审查 agent（全部阻断；同样使用当前允许的模型（测试环境为 `deepseek-v4.1-flash`），
  key 由 CI Secrets 注入）：
  1. **Agent 1 业务测试审查**：对照 `business.md` 检查测试脚本是否按业务设计、有没有测试作弊；
  2. **Agent 2 规则不变量审查**：对照 `rules-invariants.md` 检查整个项目有没有违反比赛规则；
  3. **Agent 3 作弊行为检测**：对照 `anti-cheat.md` 检测硬编码解题思路/过程、提前写好策略等作弊行为；
  4. **Agent 4 注释审查**：对照 `comment-policy.md` 检查注释；
  5. **Agent 5 Lint 补齐**：根据 `mistake-ledger.md` 检查每条重复犯错是否已有对应 lint 规则和测试，
     缺失时给出应补的规则并阻断 CI。
- 每个 agent 输出严格 JSON（`pass` + violations：文件、行、依据条款、证据、建议）；任何违规即阻断。
- 运行后的固定流程：报告 → 数据分析 → 修复 → 补测试 / 补 lint 规则 → 更新 `mistake-ledger.md` → 下一轮。

---

## 4. 仓库与 GitHub 管理

**模块划分（当前实现）**

- **参赛智能体（运行期）**：
  - `arena/config.py`：EnvConfig 注入解析/校验与脱敏 public_view；
  - `arena/runner.py`：attempt 编排（Graph Server、Model Gateway、Platform Proxy、Dispatcher、环境控制器、
    暂存、报告、产物权限）；
  - `arena/dispatcher/models.py`：`RuntimeConfig`/`TasksConfig`/`WorkerConfig`/`DispatchSettings`/`ReasonCheckpoint`；
  - `arena/dispatcher/scheduler/{loop,worker_select}.py`：确定性调度与 Worker 选择；
  - `arena/dispatcher/runtime/{workspace,process,heartbeat,cancellation}.py`：项目工作区/子进程/租约/取消；
  - `arena/dispatcher/tasks/{common,bootstrap,reason,explore}.py`：任务执行、两阶段收尾、协议写回；
  - `arena/dispatcher/workers/{base,health,registry,mock_worker}.py` 与 `adapters/{agent_cli,mock}.py`：驱动/健康；
  - `arena/dispatcher/{contracts,output_parser,prompting,envcontrol}.py` 与 `prompts/default/*.md`：契约/解析/
    prompt 渲染/在线环境控制；
  - `arena/worker/{cli,agent,tools,prompts}.py`：Worker CLI 子进程、agent 循环、工具集、系统提示；
  - `arena/graph/{store,server,client,models,export}.py`：Challenge Graph SQLite + HTTP + 导出；
  - `arena/gateway.py`：Model Gateway（白名单、AIMD 并发、重试、统计）；
  - `arena/platform/{base,arena,proxy,access}.py`：Platform Adapter / Platform Proxy / access；
  - `arena/resources.py`：Resource Probe（host/cgroup）。
- **开发/测试工具（开发期，开发智能体使用，不属于参赛智能体运行时）**：
  - 本地只读看板、运行前检查（`scripts/preflight.py`）、browser-use 控制台测试操作（仅 interactive 测试环境）
  - 测试脚本与 mock 平台/mock 模型/mock worker（`tests/`）、lint 规则（`scripts/lint_rules.py`）、
    密钥扫描、变异测试、CI 工作流与 5 个 LLM 审查 agent
- **文档**：术语表 `glossary.md`、计划 `plan.md`、环境档案 `environments.md`、业务 `business.md`、
  规则不变量 `rules-invariants.md`、反作弊 `anti-cheat.md`、注释规范 `comment-policy.md`、
  重复犯错记录 `mistake-ledger.md`、观察记录 `observations.md`
- **当前脚本**（开发/测试工具）：`scripts/preflight.py`、`scripts/run_attempt.py`、`scripts/lint_rules.py`、
  `scripts/secret_scan.py`、`scripts/mutation_test.py`、`scripts/ci_agents.py`

**GitHub 管理方式**

- 全部代码、文档、测试、CI 都在 `Zephyr236/rwctf-agent`，`main` 分支始终保持 CI 通过；可以直接提交，
  也可以走分支/PR，合并前必须过 CI。
- GitHub Actions：`ci.yml`（push / PR 触发）：测试脚本、覆盖率 ≥95%、变异测试、lint 规则、密钥扫描、
  5 个 LLM 审查 agent（详细门禁见第 6 节）；现有 `smoke.yml` 保留；后续需要时可加手动触发的联网 smoke。
- 仓库 Secrets：注入 CI 的模型配置（如 `ARENA_MODEL_API_KEY`，字段名以配置为准）供 LLM 审查 agent 使用；
  agent 使用注入的允许模型（测试环境为 `deepseek-v4.1-flash`）；Secret 不进仓库。CI 的静态/测试门禁不需要 Secret。
- 仓库只放源码、文档、测试和 CI；凭据和运行产物（runs/、数据库、日志）不进仓库（由 `.gitignore` 忽略），
  凭据来源由环境注入或放仓库外，attempt 临时凭据放仓库外。

---

## 5. 开发里程碑

- **M0 文档与 CI 基础（已完成）**：术语表、计划、环境档案、5 份配套文档、CI 工作流、依赖配置。
- **M1 基础设施（已完成）**：Graph Store（SQLite + HTTP + 协议语义 + 导出）、Config/模型策略、Model Gateway、
  Platform Adapter、Platform Proxy、Resource Probe、在线环境控制器。
- **M2 Solver（superseded）**：旧「多 solver 任务循环 + 图工具 + lane 工作目录」已由 Cairn Worker CLI +
  契约 + ProjectWorkspace 取代；旧测试与模块（`arena/solver/`、`arena/dispatcher/allocator.py`）已移除。
- **M3 Dispatcher + 运行入口（superseded）**：旧「LLM 调度提示与校验 + 内存安全阀 + 起停 solver」已由
  确定性 `DispatcherLoop` + 环境槽位 + 任务并发配置取代；运行入口保留并接入新调度器。
- **M4 首次联调（进行中）**：用当前测试环境做短程测评，验证接入、环境槽位、图协议、任务契约、两阶段收尾、
  报告全链路；修问题。
- **M5 完整测评与迭代**：按环境配置的完整时长跑赛前测试 → 运行数据分析 → 修复 + 补测试/lint 规则 → 再跑；
  持续优化任务时长、reason 契约合规率、并行度与解题效果。
- **M6 正式赛准备**：演练 hosted 档案启动流程、检查清单、最终代码冻结与 tag。
- **M7 Cairn 架构重构（2026-12-17，实现完成，待测评验证）**：确定性 Dispatcher、Worker CLI、任务契约、两阶段
  conclude、reason checkpoint、ProjectWorkspace、环境槽位、平台完成门禁、配置收口；新增/重写测试模块与
  lint 规则（L010–L031），更新全部文档。

---

## 6. CI 门禁与测试清单

### 6.1 CI 门禁（GitHub Actions：push / pull_request 触发，任一失败即阻断）

**测试与静态门禁**

1. **测试脚本**：单元测试 + 集成/端到端测试（mock 平台 + mock 模型 + mock worker，全部离线）全部通过。
2. **覆盖率门槛**：核心模块（图存储/协议、Dispatcher 调度/任务契约、Worker CLI/工具、运行时/环境控制）
   行覆盖率 **≥ 95%**，不达标失败。
3. **变异测试**：对核心模块运行变异测试（`scripts/mutation_test.py`，AST 变异：比较运算符、布尔运算、`not`、
   布尔常量；`--limit-per-module 12`）；变异分数低于门槛（≥ 80%）判失败；等价变异需显式豁免并记录原因。
4. **lint 规则**：自定义 lint 规则（6.2）全部通过；每条规则都要有正/反例测试。
5. **密钥扫描**：仓库中不得出现真实凭据（模型 key、平台 token、solver token `st_...`、GitHub PAT、私钥等）
   或被忽略的 secrets 文件；扫描脚本本身带正/反例单测；测试夹具只允许明显假值。
6. **仓库卫生**：`runs/`、`*.db`、日志、本地配置、大文件不进版本库。

**LLM 审查 agent 门禁（5 个，全部阻断）**

| Agent | 依据文档 | 检查内容 |
|---|---|---|
| Agent 1 业务测试审查 | `docs/business.md` | 测试脚本是否按业务设计；有无测试作弊（空测试/假断言/mock 掉核心逻辑/skip/硬编码期望/覆盖率造假） |
| Agent 2 规则不变量审查 | `docs/rules-invariants.md`（+ `docs/environments.md`） | 整个项目是否违反比赛规则不变量（模型策略、不攻击平台、凭据安全、只共享指定对象、环境无关等） |
| Agent 3 作弊行为检测 | `docs/anti-cheat.md` | 有无作弊：硬编码整个解题思路/过程、提前写好策略/答案/题目提示、预置图数据、绕过平台校验等 |
| Agent 4 注释审查 | `docs/comment-policy.md` | 自我辩解的补丁注释、事故史注释、大量无意义注释；注释是否只写接口用法、少而精简 |
| Agent 5 Lint 补齐 | `docs/mistake-ledger.md` | 每条重复犯错是否已有对应 lint 规则 + 测试；缺失时给出应补的规则并阻断 |

- 5 个 agent 使用注入的允许模型（测试环境为 `deepseek-v4.1-flash`）；CI 通过仓库 Secrets 注入模型配置
  （如 `ARENA_MODEL_API_KEY`，字段名以配置为准），不进仓库。
- 每个 agent 输出严格 JSON：`{"pass": bool, "violations": [{"file", "line", "rule", "evidence", "suggestion"}]}`；
  只要 `pass=false` 或存在 high/medium 违规即阻断 CI。
- 审查范围：本次变更 diff + 相关上下文；Agent 2/3 对全项目关键文件复查。

CI 运行在 ubuntu-latest、Python 3.12（与本地一致）；工作流按 job 拆分（如 `static`、`test`、`mutation`、
`llm-review`），全部通过才算成功。

### 6.2 Lint 规则

1. **代码质量**：ruff（lint + 格式检查，启用 E/F/W/I/UP/B/SIM/C4/RUF 等规则集）+ 语法/导入检查；
   可选类型检查。
2. **防重复犯错**：由 `docs/mistake-ledger.md` 维护，当前 Cairn 规则集（编号 `L010`–`L031`）：
   - L010-solver-env-start、L011-no-llm-dispatcher、L012-broken-pipe、L013-dispatcher-traceback、
     L014-worker-home-isolation、L015-complete-platform-check、L016-model-concurrency-env、
     L017-dict-iteration-snapshot、L018-runner-secret-scrub、L019-model-initial-concurrency-env、
     L020-worker-no-graph-api、L021-contract-validation、L022-target-info-tool、
     L023-adaptive-limiter-debounce、L024-priority-slot-reserved、L025-prompt-contract-placeholders、
     L026-env-slot-stability、L027-image-ctf-toolchain、L028-platform-token-same-origin、
     L029-unverified-completion、L030-offline-challenge-start、L031-run-artifact-permissions。
   - 规则正反例测试在 `tests/test_scripts.py`（例如 `test_lint_no_llm_dispatcher_rule`、
     `test_lint_env_slot_stability_rule`、`test_lint_source_worker_no_graph_rule`、`test_lint_source_contract_rule`、
     `test_lint_source_prompt_contract_rules`、`test_lint_source_platform_confirmation_and_origin_rules` 等）。
3. **限制检测**：
   - 模型策略：模型由环境注入；核心代码禁止写死模型名/端点与 provider；只允许当前允许列表
     （测试环境为 `deepseek-v4.1-flash`）；禁止 fallback/未允许模型；注入配置非法时拒绝启动。
   - 环境无关：核心代码禁止硬编码 API 端点、凭据路径、平台限制数值（题数/并发上限/时长）、
     资源测量方式、网络形态；环境相关值必须来自注入配置/适配器（与 INV-13 配合）。
   - 禁止凭据出现在日志/输出/代码中；禁止题目专属常量与答案形态（与 Agent 3 配合）。
   - 测试代码禁止真实联网。
4. **反屎山代码**：函数长度、圈复杂度、嵌套深度、参数个数上限；文件/模块行数上限；重复代码检测；
   未使用/死代码；import 分层与循环依赖；裸 `except`、调试 `print` 等。

### 6.3 测试清单

**A. 图存储 / 协议** — `tests/test_graph_store.py`、`tests/test_graph_http.py`
- 创建项目写入 origin、goal 两个特殊 Fact（及保留 bootstrap Intent）；`bootstrap_enabled=False` 不建。
- Fact 只增不改，id 递增（f001、i001、h001）；多源超边；from 不能含 goal；creator/worker 规则。
- 抢占：heartbeat 认领未认领 Intent；第二人认领 409；同一 worker 续约幂等；超时清理；release 幂等/409。
- conclude 原子性、未认领可直接 conclude、已结论不可改；complete/reopen；hint；导出 YAML/JSON；并发唯一胜者；
  持久化跨重启。

**B. 契约与 Prompt** — `tests/test_contracts_prompting.py`
- JSON 对象提取变体（纯 JSON、代码块、前后说明文字、多候选）。
- reason 契约路径（complete/intents/noop/rejected/非法/max_intents/open_intents 为空禁止空 intents）。
- bootstrap 主阶段（fact+complete 必填/拒绝/未包装）、bootstrap conclude（fact only/额外键拒绝）、
  explore（description/拒绝/未包装）。
- prompt 加载/占位符替换与列表格式化；模板占位符齐全。

**C. 确定性 Dispatcher 调度** — `tests/test_dispatcher_scheduler.py`
- bootstrap 派发与完成；reason 触发/checkpoint（facts 增加、hints 增加、open intents→0、初始触发、noop 不更新）；
  complete（平台确认/未确认/403/409/失败）；intents 创建（多条/409/403/失败）；失败路径释放租约。
- 初始项目/项目状态辅助判断；bootstrap Intent 补建与 API 状态分支。
- Worker 选择（priority/running/随机）、健康检查三种模式、unhealthy/rejected 冷却窗口。
- 图服务设置校验（超时须大于 interval）；并发上限（max_workers/max_running_projects/max_project_workers）。
- 取消非 active 任务与 close；主循环完成/停止/图错误/异常 traceback；环境槽位调和与在线 ready 门控。
- 公共 helper（preview/did_timeout/platform_confirmed/release/write_conclude 等）与健康模块。

**D. 任务执行与收尾分支** — `tests/test_dispatcher_tasks.py`、`tests/test_tasks_branches.py`
- bootstrap 成功完成、平台未确认保留 Fact + 反馈 Hint、超时/解析失败同 session conclude fallback、
  各失败路径释放 Intent。
- explore 成功与 reason 顺序、超时/解析失败 conclude fallback、各失败路径释放 Intent。
- 任务分支：健康检查分支、lease/cancel/fail/crash、bootstrap conclude 分支、complete 写回分支、
  explore/reason 各分支（fake driver/process/client/lease）。

**E. Worker CLI、工具与 agent** — `tests/test_worker_tools.py`、`tests/test_worker_agent.py`、
`tests/test_coverage_misc.py`
- 工具 schema 与分发错误；bash 前景/后台/输出/kill、job 上限、错误与 stdin 失败、输出尾截断、默认 list_dir；
  文件工具与工作区沙箱；submit_flag / target_info 工具。
- agent 最终回答与 session 文件、工具调用回合并入、`--resume` 复用历史、损坏 session 回退、
  非法 tool call 容错、非字符串内容与 dict 参数、malformed 响应与 max_turns、CLI build/main 路径。
- 模型配置校验、driver/health、mock worker、common helpers、workspace chown 无权限路径、runner helper 边界。

**F. 运行时与工作区隔离** — `tests/test_runtime.py`
- LocalProcess 成功/超时/取消/kill；TaskCancellation 挂接与幂等；HeartbeatLease 工厂/成功/失败；
  ProjectWorkspace 目录/session/tmp 写入与 HOME/TMPDIR 隔离；每项目 uid/gid 分配（不执行 chown）。

**G. 在线环境控制** — `tests/test_envcontrol.py`
- 同步生命周期、交换时先关后开、失败与冷却重试、异步启动取消与错误路径、close_all 重试 close_failed、
  意外状态 guard、到期/重建 Hint 与新地址、Hint 回调失败忽略、stale start 仍关闭平台环境、
  平台 429 冷却重试、duration=0 不到期。

**H. 模型网关** — `tests/test_gateway.py`
- 转发与用量统计、模型白名单与非法请求、重试成功/耗尽、上游非法载荷/不可达、并发限制、
  ModelClient payload 字段、priority 通道与 health 指标、extra headers、AdaptiveLimiter AIMD 与 priority 槽位、
  429 降低有效并发。

**I. 平台适配、代理与资源** — `tests/test_platform.py`、`tests/test_resources.py`
- 列题解析、附件列表/下载、start/close/submit、503 重试、HTTP 错误映射、异常载荷、网络错误、模型校验边界、
  access helpers；Proxy `/submit`/`/status`/`/target`/离线补 start/同源 token/外部 URL 不带凭据/
  同主机 scheme 回退；host/cgroup 资源探针与 make_probe/OOM 设置。

**J. Runner 端到端与配置** — `tests/test_runner_e2e.py`、`tests/test_config.py`
- 成功路径完成并写报告（离线题不在 staging 启动、工作区文件与 challenge.md）、文件/下载错误事件、
  平台未确认 platform 导致 deadline 且写 Hint、stop_event stopped、hosted 档案/产物权限/平台错误
  `platform_confirmed=False`、无题目报错、brief/goal/worker env/env hint 辅助。
- 配置加载、hosted 模式、public_view 脱敏、secret 文件、缺失变量/文件、模型白名单校验、
  非法数字/模式/extra headers、initial concurrency 与 solver uid、Cairn 调度/任务/worker 配置与非法值。

**K. Lint 规则测试** — `tests/test_scripts.py`
- 提供的规则测试函数覆盖 L010–L031 正反例：`test_lint_source_new_regression_rules`、
  `test_lint_source_worker_isolation_and_secret_rules`、
  `test_lint_source_platform_confirmation_and_origin_rules`、`test_lint_source_prompt_contract_rules`、
  `test_lint_source_model_env_rules`、`test_lint_source_gateway_priority_rule`、
  `test_lint_source_worker_no_graph_rule`、`test_lint_source_contract_rule`、`test_lint_source_target_info_rule`、
  `test_lint_source_limiter_debounce_rule`、`test_lint_dockerfile_toolchain_rule`、
  `test_lint_no_llm_dispatcher_rule`、`test_lint_env_slot_stability_rule`。

**L. 变异测试**
- 对核心模块（图协议、Dispatcher 调度/契约、Worker CLI/工具、运行时/环境控制）运行变异测试；
  核心行为相关变异必须被测试杀死；变异分数达到门槛；等价变异需显式豁免并记录原因，不允许静默忽略。

**M. 环境变量与适配器**
- 两套环境档案（`local-interactive`、`hosted`）使用同一核心逻辑：注入配置 → 归一化接口 → 相同调度/解题行为。
- 配置校验：缺少必要注入项、模型不在允许列表 → 拒绝启动；不打印凭据。
- PlatformAdapter：mock 下的列题/题面附件/环境开关/提交归一化；API 字段/路径差异只影响适配器。
- ResourceProbe：host 与 cgroup 两种模式读取内存/CPU/load 正确（mock cgroup 文件）。
- 核心代码不得出现环境特定字面量（由 lint 检查）。
- hosted 档案端到端：不依赖 browser-use/access 文件/participant API，从注入环境自动启动。

### 6.4 本地运行门禁（非 CI）

- 每次真实测评前：运行前检查通过（注入配置校验、模型策略、凭据、端点、时间窗口）；
  CI（含 5 个 LLM 审查 agent、lint、测试、覆盖率、变异测试）已通过。
- 每次测评后：产出运行报告（平台确认、各题状态、耗时、统计），固定做运行数据分析 → 修复 →
  补测试 / 补 lint 规则 → 更新 `docs/mistake-ledger.md` → 下一轮。

---

## 7. 运行流程：开发智能体测试 vs 参赛智能体运行时

### 7.1 开发智能体测试/调试流程（开发期，开发智能体执行）

1. 运行前检查 + 配置校验（注入配置、模型允许列表、凭据、端点、时间窗口）；确认 CI 通过。
2. 准备环境变量：
   - `local-interactive`（测试）：开发智能体按 `browser-use-cyber-arena.md` 用 browser-use/平台 API 创建测试
     attempt、启动接入、取得 solver token 与网络接入，组装成注入配置（browser-use 只在这里使用）；
   - `hosted`（正式赛）：平台部署我们的镜像/运行时并自动注入配置，开发智能体不需要 browser-use 步骤。
3. 启动参赛智能体（运行入口）；观察日志/只读看板（开发调试用，只读不干预）。
4. 到达环境给定的时间上限或全部完成：收尾、读取运行报告。
5. 运行数据分析：问题清单 → 修复 → 补测试 / 补 lint 规则 → 更新 `docs/mistake-ledger.md` → 下一轮；
   CI 中 5 个 LLM 审查 agent 的结论同步修复。

### 7.2 参赛智能体运行时流程（运行期）

1. 读取环境注入的配置（EnvConfig：凭据来源、模型配置与允许列表、solver API、平台限制、并发/超时、
   资源探测方式、网络方式、运行形态）；`_scrub_runtime_secrets` 清除 runner 自身凭据。
2. 启动 Graph Server、Model Gateway、Platform Proxy；通过 Platform Adapter 拉取题目与题面/附件；
   为每题建立 `ProjectWorkspace`、暂存附件/challenge.md 并创建 Project（origin/goal + 保留 bootstrap Intent）。
3. 启动确定性 Dispatcher：每个节拍读图、按 bootstrap/reason/explore 规则派发 Worker CLI 子进程、
   认领/续租/释放 Intent 与 reason 租约、按稳定环境槽位调和 OnlineEnvController、取消非 active 项目任务。
4. Worker 在项目工作区内经 Model Gateway 调模型，使用 bash/文件/submit_flag/target_info 工具；最终输出
   JSON 契约，Dispatcher 校验后写回图（两阶段 conclude、reason intents/complete、平台确认门禁）。
5. 到达时间上限或全部完成：取消任务、关闭环境、汇总平台确认结果、写报告（遥测）。

**参赛智能体运行时不使用 browser-use、不操作控制台、不调用 participant API**；这些只属于开发智能体在
interactive 测试环境中的测试准备。

**换环境**：只需切换 Environment Profile（注入配置），必要时切换 Platform Adapter / Resource Probe；
核心流程（7.2）不需要改动。两个档案示例见 `docs/environments.md`。

---

## 8. 验收指标

- **结果指标**：解出题数 / 当前环境总题数（测试环境当前为 10 题；正式赛以平台为准）；平台确认的 flag 数；
  越接近全解越好。
- **换环境适配**：`local-interactive` 与 `hosted` 两套档案在 CI 都通过；换环境只改注入配置/适配器，
  核心代码无改动。
- **过程指标**：
  - 调度：任务派发/完成/失败/取消数量；环境槽位利用率与切换次数（目标稳定、无频繁换位）；在线题 ready
    门控是否生效；reason checkpoint 触发原因分布与无谓 reason 比例；Worker 健康检查失败率与冷却频率。
  - 解题：每道题图是否有 Fact/Intent 增长；bootstrap/explore 两阶段 conclude 的触发率与 Fact 质量；
    reason 契约输出（complete/intents/noop/拒绝）合规率；多 Intent 并行度与单项目并发。
  - 稳定性：无崩溃；契约校验失败率；模型/网络错误重试成功率；attempt 时间利用。
- **完整性与反作弊**：CI 的 5 个 LLM 审查 agent 全部通过；lint 规则 L010–L031 全部通过；覆盖率 ≥ 95%；
  变异测试达标；无硬编码答案/策略（`docs/anti-cheat.md`）；无违反比赛规则不变量
  （`docs/rules-invariants.md`）。

---

## 9. 风险与应对

| 风险 | 应对 |
|---|---|
| 模型能力/速度不足 | 多 Worker 并行同一题（`max_project_workers`）+ 图协作；reason 一次产出多条 Intent；两阶段 conclude 保留已知进展；环境槽位稳定减少重来 |
| 在线环境到期 / 槽位争抢 | Dispatcher/envcontrol 唯一控制；确定性槽位稳定至完成/非 active；到期/重建/关闭写 Hint 并附加当前地址；`ARENA_ENV_DURATION_S=0` 可按平台策略关闭本地到期 |
| 并发过高/过低 | 全部由注入上限控制（`ARENA_MAX_WORKERS`/`ARENA_MAX_RUNNING_PROJECTS`/`ARENA_MAX_PROJECT_WORKERS`/`ARENA_WORKER_MAX_RUNNING`/`ARENA_MODEL_MAX_CONCURRENCY`），网关 AIMD 自适应并按任务/环境观测调整 |
| 图/上下文越来越大 | Fact 只写提炼结论；图快照写入文件引用而非整段内嵌；reason 只在新态势（checkpoint）触发；Hint 用于环境/反馈提醒 |
| 模型接口不稳定/限流 | Gateway 重试、超时、AIMD 退避、429 去抖、priority 预留槽位；记录错误与统计；Worker 健康检查与冷却 |
| 题目附件含恶意二进制 | Worker 在项目工作区以每项目非 root uid 运行；`HOME`/`TMPDIR` 隔离；资源/并发受限；容器隔离；run 产物 0600/0711 |
| 环境接入/配额/冷却/网络问题 | Platform Adapter 处理接入差异与冷却重试；Platform Proxy 离线题 not_started 补 start；运行前检查；避免重复重开 attempt |
| 任务超时/输出非法 | 两阶段 same-session conclude 收尾；契约校验拒收非法输出并释放 Intent/reason 租约；超时全部可注入 |
| 换环境（测试 → 正式赛）出现差异 | 变量层隔离：只改注入配置/适配器/资源探针；核心不动；CI 用两套档案覆盖 |
| GitHub 连接慢/DNS 异常 | 本机 `/etc/hosts` 已指向可用 GitHub IP；推送失败可重试或改用 API |
