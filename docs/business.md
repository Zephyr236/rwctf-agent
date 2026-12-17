# 业务文档（Business Requirements）

本文件是本项目的业务真相源，供开发智能体（Coding Agent）、测试和 CI 审查 agent 使用。术语见 `docs/glossary.md`，完整设计见 `docs/plan.md`。

## 1. 产品目标

构建一个在 Real World CTF × Agent Challenge（Cyber Arena 智能体挑战赛）中无人值守、自主解题的智能体系统。

- 目标环境是真实比赛（正式赛）；赛前测试只是验证环境。题目数量、attempt 时长、在线环境并发上限、
  单题环境时长、attempt 配额等都由当前环境（平台元数据/注入配置）提供，不写死；两个环境档案的示例见
  `docs/environments.md`。
- 模型配置由环境动态注入，核心只接受当前环境允许列表里的模型（测试环境当前为 `deepseek-v4.1-flash`）；
  不预写答案、不放具体题目提示、不硬编码解题策略。
- 全程无人值守：attempt 开始后不人工干预。
- 所有环境差异通过注入配置/适配器提供，核心逻辑不依赖具体环境（见 `docs/environments.md`）。

## 2. 模块业务职责

### 2.1 Dispatcher（确定性调度器，全局唯一，无 LLM 决策）

Dispatcher 是**确定性调度器**：调度循环（`DispatcherLoop`）不调用任何模型，只读取 Challenge Graph 状态并按固定规则派发任务；同时它是**唯一协议写入者**（bootstrap/reason/explore 的图写回都由 Dispatcher 侧任务执行器完成，Worker 进程从不调用图 API）。

- 每个调度节拍（`ARENA_DISPATCH_INTERVAL_S`，默认 3s）读取当前所有项目的摘要，然后按项目逐项判断：
  1. **初始项目**（facts 只有 `origin`、`goal` 且无普通 Intent）：派发 bootstrap 任务。Dispatcher 通过
     heartbeat 认领保留的 bootstrap Intent（`from=["origin"]`、`description="bootstrap"`、
     `creator="dispatcher.bootstrap"`；创建项目时生成，缺失时由 Dispatcher 补建）。若项目未启用 bootstrap，
     或初始项目没有可执行的 bootstrap worker，则按初始 reason 处理。
  2. **reason 触发（仅在新态势出现时）**：每个项目维护 reason checkpoint（上次成功 reason 时的
     `fact_count` / `hint_count` / `open_intent_count`）。触发条件：
     - 尚无 checkpoint：初始触发（`initial`）；
     - 项目 Fact 数超过 checkpoint；
     - 项目 Hint 数超过 checkpoint；
     - checkpoint 时存在 open Intent（`>0`）而现在 open Intent 数变成 `0`。
     满足其一且项目没有 reason 租约时，Dispatcher 抢占 reason 租约并派发 reason 任务；成功后更新 checkpoint。
  3. **explore**：存在未认领 Intent（`to=null` 且 `worker=null`）时，选择**最新**的一条（按 `created_at`、`id`），
     由 Dispatcher 认领并派发 explore 任务。
- **并发控制**（全部来自注入配置）：
  - 全局并发：`runtime.max_workers`（线程池大小，默认等于 `ARENA_MODEL_MAX_CONCURRENCY`）；
  - 同时运行项目数：`runtime.max_running_projects`（`0` 表示不限）；
  - 单项目并发：`runtime.max_project_workers`（默认 4）；
  - 单 Worker 并发：`workers[].max_running`（默认 `max_workers`）。
  - 已有运行任务的项目优先继续派发；空闲项目按轮转游标依次纳入；候选 Worker 按
    `(priority, 当前运行数, 随机)` 排序选择。在线项目只有在其环境槽位处于 `ready` 时才派发任务。
- **租约与心跳**：Intent 与 reason 租约都由 Dispatcher 在派发前认领（heartbeat / reason claim）；任务执行期间
  `HeartbeatLease` 按调度间隔续租，收到 403/409 或瞬时错误超过宽限期时判定租约失败并终止 Worker 进程。
  任务失败、被拒绝、超时收尾失败等情况由 Dispatcher 尽力释放对应 Intent/reason 租约。
- **健康检查**：`ARENA_WORKER_HEALTHCHECK` 支持 `startup_only`（默认：仅启动时检查，至少一个 Worker 健康否则
  拒绝启动）、`startup_and_task`（每次任务前也检查）、`disabled`（不检查）。Worker 返回 `unhealthy` 或
  `rejected` 后进入短冷却窗口（5s），期间不再被派发相同任务（rejected 冷却按 项目/任务类型/Worker 区分）。
- **取消**：项目状态不再是 `active`（completed / deleted 等）、收到停止信号或到达 attempt deadline 时，
  Dispatcher 取消运行中任务并终止对应 Worker 子进程。
- **在线环境槽位**：Dispatcher 是唯一的在线环境控制者（经 `OnlineEnvController` 调平台 API）。最多
  `ARENA_MAX_ONLINE_ENVS` 个活跃在线题按确定性顺序占用环境槽位（`_env_holders`），槽位在题目完成/不再
  active 前保持稳定，不按热度频繁轮换；只有环境状态为 `ready`（`_env_ready_codes`）才允许向该题派发任务。
  envcontrol 负责启动/关闭、环境到期（`ARENA_ENV_DURATION_S > 0` 时本地到期，`0` 表示不本地到期）、
  失败/关闭失败冷却重试、以及自动写环境 Hint。
- **完成门禁**：任何 `complete` 写回前必须经 `confirm_complete` 向平台确认已完成
  （runner 注入 `proxy_server.challenge_completed`）。平台未确认时：reason 的 complete 被拒绝并追加一条
  通用反馈 Hint；bootstrap 保留已写入的 Fact 但不完成，同样追加反馈 Hint。
- Dispatcher 可自动写 Hint（任务反馈 `dispatcher.judge`）并由 envcontrol 写环境 Hint
  （`dispatcher.envcontrol`）；不等待任何人工输入。

### 2.2 Worker CLI（解题者子进程）

- 每个任务由一个独立的 Worker CLI 子进程执行：
  `python -m arena.worker.cli --session-id <id> --prompt <prompt> [--resume]`；
  在项目专属工作目录内以独立进程组运行，通过本地 Model Gateway（`ARENA_GATEWAY_URL`）调模型，
  不持有平台 token 或模型 key，也**不调用任何图 API**（无 read_graph/hint/conclude/complete 等图工具）。
- 工具集固定为：`bash`、`bash_output`、`kill_job`、`read_file`、`write_file`、`edit_file`、`list_dir`、
  `submit_flag`、`target_info`。bash 支持前景执行/超时自动转后台（`ARENA_BASH_AUTO_BG_S`、`ARENA_BASH_MAX_TIMEOUT_S`）
  与后台 job 上限（`ARENA_JOBS_LIMIT`）；文件工具被限制在项目工作目录内；`submit_flag` 与 `target_info`
  经本地 Platform Proxy 访问平台；网络按环境注入的代理/直连方式访问在线靶机。
  系统提示词限定访问范围：一般只需访问 `target_info` 返回的本题在线靶机地址；禁止扫描/访问平台网段其他
  主机、其他题靶机、宿主/局域网/loopback 其他服务、公网主机或无关内网（这些无助于解题且越界）；多层题仅在
  攻入靶机后探索该靶机环境内部可达的服务；bash 工具同时拦截明显越界片段。
- 会话历史持久化在 `workspace/.arena/sessions/<session-id>.json`，使同一 session 可在任务超时/输出非法时
  `--resume` 进入收尾阶段（conclude）；历史加载失败时回退为新会话。
- **任务与 JSON 契约**（`arena/dispatcher/contracts.py`；最终输出为单个 JSON 对象，正常为
  `{"accepted": true, "data": {...}}` 的 accepted/data 包装，拒绝为 `{"accepted": false, "reason": "..."}`；
  校验器同时接受契约定义的未包装等价形态）：
  - **bootstrap**：输入 origin、goal、hints；只有确认 Goal 已达成且平台已确认时才返回
    `data: {"fact": {"description": ...}, "complete": {"description": ...}}`（fact 与 complete 均必填）。
    超时或输出解析失败时，Dispatcher 用同一 session 以 `--resume` 发送 `bootstrap_conclude` 提示词，
    要求只返回 `data: {"fact": {"description": ...}}`（不输出 complete）。平台未确认 complete 时保留 Fact、
    追加反馈 Hint、不完成。其余失败/拒绝释放 Intent。
  - **explore**：输入图快照文件引用（见下）+ 当前 intent id/description；成功返回
    `data: {"description": ...}`，Dispatcher 据此 conclude 该 Intent 生成 Fact。超时或输出解析失败时，
    同一 session 以 `--resume` 发送 `explore_conclude` 提示词，仍按同一契约返回 description。
    拒绝/失败释放 Intent。
  - **reason**：输入图快照文件引用 + 可用 `fact_ids` + open intents + `max_intents`；输出三选一：
    `data: {"complete": {"from": [...], "description": ...}}`（须平台确认；未确认则拒绝并写反馈 Hint）、
    `data: {"intents": [{"from": [...], "description": ...}, ...]}`（最多 `ARENA_REASON_MAX_INTENTS` 条，
    由 Dispatcher 创建 Intent）、或空 `data: {}`（noop；仅当已有 open Intent 时允许；open Intent 为空时
    必须提出新 Intent）。失败/超时由 Dispatcher 释放 reason 租约。
- 任务输出与 prompt 约束：Fact/complete 的 description 写提炼后的客观结论，不写长数据块（长数据落文件并在
  描述中引用），不写原始 flag 值（候选 flag 只通过 `submit_flag` 提交）。
- 图快照不再直接嵌入大段文本：Dispatcher 将 YAML 快照写入当前项目工作区的
  `.arena/graphs/<phase>-<id>/graph.yaml`，prompt 中给出该文件路径并要求 Worker 读取后作为 Graph 快照使用。
- 工作区隔离：每道题一个项目工作区（`workspaces/<challenge>/`），同一题的多个 Worker 共享该题工作区，
  不同题之间不共享；`ARENA_SOLVER_UID` 为必需注入配置，每个项目分配唯一 uid/gid（`solver_uid + offset`），
  `HOME` 与 `TMPDIR` 强制指向该工作区。题面 `challenge.md` 与附件在暂存阶段写入 `files/` 并归属该项目 uid。
- 不放弃：没解出来就持续探索，直到任务超时/失败被回收、项目完成、attempt 截止或 Dispatcher 取消。

### 2.3 Challenge Graph（持久化图存储）

- 每道题一个 Project；SQLite（WAL）+ 本地 HTTP API（只监听 127.0.0.1）；事务保证原子性。
- **Fact**：`id` + `description`；只增不改、永久保留；特殊 Fact `origin` / `goal`；系统生成 `f001`…。
- **Intent**：`from`（≥1 个 Fact id，可为多源超边，不能包含 `goal`）、`to`（Fact id 或 null）、`description`、
  `creator`、`worker`、`last_heartbeat_at`、`created_at`、`concluded_at`；三种状态：未认领 / 进行中 / 已结论。
- **Hint**：图外输入，任意项目状态都可追加；只由 Dispatcher/envcontrol 自动写入。
- **Project**：`status`（active / completed）、`bootstrap_enabled`、项目级 `reason` 租约、`settings`
  （`intent_timeout`、`reason_timeout`）。
- 原子操作：
  - 创建项目：写入 origin、goal 两个特殊 Fact，并创建保留 bootstrap Intent（`from=["origin"]`、
    `description="bootstrap"`、`creator="dispatcher.bootstrap"`；每项目最多一个）。
  - 声明 Intent：`worker` 为 null（只声明）或等于 `creator`（声明即认领）；`from` 不能含 `goal`。
  - heartbeat：未认领/超时时抢占为 `worker`；已是自己则续约；被别人占用返回 409。
  - release：仅当前 `worker` 可释放；释放后立刻回到未认领。
  - conclude（图协议）：原子：新建 Fact、设 `to`/`concluded_at`、保留 `worker`；已结论 Intent 不可再改。
    未认领的 Intent 可直接 conclude（`worker` 记为调用方），也允许已被认领且调用方就是当前 worker 的
    Intent。
  - complete：创建指向 `goal` 的完成边、`status=completed`、清空 reason 租约。
  - reopen：撤销完成边、追加纠错 Fact + `external_feedback` 边、`status=active`。
  - hint；读写时执行心跳超时清理；导出 YAML/JSON（title、origin、goal、hints、facts、intents）。
- **写入者约束**：所有协议写操作（Hint、Intent 认领/续租/释放、conclude、complete、reason 租约）只由
  Dispatcher 侧发起；Worker 进程没有图 API 工具，只输出 JSON 结果，由 Dispatcher 校验后写回。
- 初始每个 challenge 的图：`origin` = 题目信息（题号、标题、类别、题面要点、附件清单、在线目标地址）；
  `goal` = 提交正确 flag / 全部 flag 通过平台校验。
- 图导出给 Worker 的内容：整张图 YAML 快照写入项目工作区文件并在 prompt 中引用；reason 另给
  `fact_ids`、`open_intents` 数组与 `max_intents` 上限；explore 另给当前 Intent。

### 2.4 Model Gateway

- 本地 OpenAI 兼容端点；Worker CLI 的所有模型请求经 `ARENA_GATEWAY_URL` 发到这里；Gateway 持有真实模型 key，
  Worker 拿不到 key。
- 只转发到当前环境允许的模型（允许列表由注入配置给出，测试环境为 `deepseek-v4.1-flash`）；
  其他模型名被拒绝；不允许 fallback 到未允许的模型。
- 统一做并发限制（`ARENA_MODEL_MAX_CONCURRENCY` 硬上限 + 自适应并发初值 `ARENA_MODEL_INITIAL_CONCURRENCY`，
  按 429 反馈 AIMD 调整；为 priority 控制请求保留 1 个槽位）、超时、429/5xx 重试退避、用量与错误记录；
  `/health` 暴露有效并发、在途/排队与统计。
- Dispatcher 调度循环不使用模型；模型只被 Worker CLI 使用。

### 2.5 平台接入与凭据

- 平台接入由 **Platform Adapter** 归一化，核心只依赖统一语义接口：列题、读题面/附件、启动/关闭在线环境、
  提交 flag、读取结果。
- 不同环境的接入方式与凭据来源是变量（示例见 `docs/environments.md`）：
  - interactive 测试环境：由**开发智能体**在测试/调试时创建 attempt、启动接入，取得 solver token 与网络接入信息，
    再注入给参赛智能体；
  - hosted 环境：平台部署运行并注入 `BENCHMARK_TOKEN`、solver API 地址、模型配置等，进程自动启动。
- **参赛智能体运行时不需要 browser-use、不操作控制台、不调用 participant API**；这些操作只属于开发智能体在
  interactive 测试环境中的测试准备。
- 平台 token 只存在于 runner/Dispatcher 进程；Worker 通过本地 Platform Proxy（`/submit`、`/status`、`/target`）
  提交 flag、查询完成状态与当前目标地址；代理不提供环境启停接口，**在线环境**的开关统一由 Dispatcher/envcontrol
  控制。唯一例外：离线题（无在线容器、不占在线环境并发名额）平台同样要求 submit 前先 start，代理仅在收到
  `not_started` 且题目为离线题时补一次平台 start 后重试（在线题不做）。
- **完成确认**：Dispatcher 在写 `complete` 前通过 `confirm_complete`（`proxy_server.challenge_completed`）
  向平台核对完成状态；平台未确认不写完成边。
- solver API 的 base URL、鉴权方式、字段细节由适配器处理，不写死在核心。
- 凭据只来自环境注入或环境指定的仓库外来源（不写死路径），不进 Git、不进图、不进 prompt、不进日志；
  runner 启动时从自身环境清除平台/模型凭据（`_scrub_runtime_secrets`），Worker 子进程环境只含最小变量与本地
  服务地址（`ARENA_GATEWAY_URL`、`ARENA_PLATFORM_PROXY_URL` 等），不含 `ARENA_SOLVER_TOKEN`、
  `ARENA_MODEL_API_KEY`、`BENCHMARK_TOKEN`。

### 2.6 运行遥测与调试看板

- 参赛智能体运行期产出：`runs/<run-id>/` 下的 `runlog.jsonl`（统一事件日志）、`graph.db`（Challenge Graph）、
  `workspaces/<challenge>/`（每题隔离工作区：`challenge.md`、`files/`、`.arena/{graphs,sessions,jobs,tmp}/`）、
  `report.json`（运行结束报告，含平台确认状态、各题状态、gateway 统计与资源快照）；
  事件包括 `run_started`、`task_dispatched`、`task_finished`、`env_start`、`env_stop`、`env_start_failed`、
  `submit`、`files_error`、`download_error`、`run_finished` 等。
- 运行产物权限：run 目录 0711（可穿越不可列目录）；`runlog.jsonl`、`graph.db`（含 WAL/SHM）、`report.json`
  及图快照文件为 0600；项目工作区 0700（注入 uid 时）并归属该项目 uid，防止跨题/越权读取。
- 统计指标：任务派发/完成与结果、模型调用次数/耗时/错误/重试/有效并发、环境启动/回收/失败次数、
  资源快照（内存/CPU/swap/OOM）。
- 只读看板属于**开发/调试工具**：供开发智能体在测试/调试时观察；不属于参赛智能体运行时核心。

### 2.7 运行流程（开发期测试 vs 运行期）

**开发智能体测试/调试流程（开发期，开发智能体执行）**

运行前检查与配置校验（模型策略、凭据、端点、时间窗口）→
准备环境变量（`local-interactive` 测试环境用 browser-use/平台 API 创建测试 attempt、启动接入、取凭据；
`hosted` 由平台注入）→ 启动参赛智能体 → 观察只读看板/日志 → 结束读取报告 →
运行数据分析（更新 `docs/mistake-ledger.md`、修复、补测试/lint 规则）→ 下一轮。

**参赛智能体运行时流程（运行期）**

读取环境注入配置（EnvConfig）→ 通过 Platform Adapter 拉取当前环境题目与题面/附件 → 为每题建立项目工作区
与 Project（origin/goal）→ 启动 Graph Server、Model Gateway、Platform Proxy 与确定性 Dispatcher →
Dispatcher 按 bootstrap/reason/explore 规则派发 Worker CLI 子进程并调和在线环境槽位 →
Worker 在项目工作区内经 Model Gateway 调模型、经 Platform Proxy 提交 flag →
到达时间上限或全部完成时取消任务、关闭环境、写报告。

**容器化运行**：参赛智能体整体打包为单个 Docker 镜像（entrypoint `scripts/run_attempt.py`）；开发智能体在
宿主机完成 attempt/接入准备后，用 env 文件把配置注入容器并启动（`--memory/--cpus` 限额、`--network host`、
挂载运行目录）；容器内只运行参赛智能体，Worker 子进程也在容器内并以各项目专属非 root uid 运行，宿主机不被
题目二进制影响。正式赛由平台以同一镜像/入口启动。

## 3. 业务行为到测试的对应要求

测试清单见 `docs/plan.md` 第 6.3 节，必须覆盖：

- **A. 图存储/协议**：创建项目、Fact 不可变、Intent 多源/creator-worker 规则、抢占 409、心跳超时、
  release、conclude 原子性、complete/reopen、hint、导出、并发、持久化。
- **B. 确定性 Dispatcher**：bootstrap/reason/explore 触发规则；reason checkpoint（facts/hints/open intents→0、
  无 checkpoint 初始触发）；并发上限（max_workers / max_running_projects / max_project_workers /
  worker max_running）；在线环境槽位稳定性与 ready 门控；租约心跳/失败/释放；健康检查三种模式与
  不健康/拒绝冷却；项目非 active 取消；平台确认门禁与未确认反馈 Hint。
- **C. 任务与契约**：bootstrap/explore 成功、超时/解析失败同 session conclude 收尾、失败释放 Intent；
  reason complete/intents/noop、max_intents、失败释放 reason 租约；accepted/data 包装与拒绝；
  图快照文件引用与 prompt 占位符。
- **D. Worker CLI 与工具**：子进程执行、工具 schema 与参数校验、bash 前景/后台/job 上限/kill、
  文件工具工作区边界、`submit_flag` / `target_info` 代理、模型工具调用解析、session 持久化与 `--resume`、
  无图工具/无平台 token/无模型 key。
- **E. 运行时与隔离**：项目工作区、`HOME`/`TMPDIR` 强制指向工作区、每项目 uid/gid 分配、
  子进程超时/取消/组信号、心跳租约与失败终止、run 产物权限。
- **F. 在线环境控制**：状态机（idle/starting/ready/closing/expired/failed/close_failed）、并发上限、
  先关后开、到期（含 `env_duration_s=0` 不到期）、冷却重试、关闭失败重试、过期/重建/关闭 Hint 与
  新地址附加、退出 close_all。
- **G. 模型网关**：模型允许列表校验（拒绝列表外模型）、并发排队与自适应 AIMD、429 去抖、priority 槽位、
  重试退避、用量记录、key 隔离。
- **H. 平台适配与代理**：列题/题面/附件下载/环境 start-close/submit 映射/错误分类；Proxy `/submit`
  `/status` `/target`；离线题 not_started 补 start、在线题不补；同源 token 发送与附件 URL 处理。
- **I. 集成/端到端与配置**：runner 端到端成功/未确认平台/deadline/stopped/platform 错误、工作区暂存与
  run 产物权限；两套环境档案配置、环境变量校验与公开视图脱敏；ResourceProbe host/cgroup。
- **J. 静态规则与测试卫生**：lint 规则 L010–L031 正反例、密钥扫描、覆盖率、变异测试。

## 4. 测试设计原则（CI 审查 agent 1 的判定依据）

**合法的测试必须：**

1. 针对业务行为写断言：状态变化、返回值、图内容、API 调用序列、进程/文件变化等可观察结果。
2. 失败时能指出被违反的业务条款；测试名或组织方式可追溯到业务条款。
3. 外部依赖（模型 HTTP、平台 HTTP、网络）用 mock/fake 替代；核心业务逻辑必须真实执行。
4. 每个业务条款至少有一个覆盖它的测试。
5. 环境相关行为通过注入配置/mock 适配器覆盖不同环境档案（`local-interactive`、`hosted`），不依赖或写死某一种环境。

**以下视为测试作弊（禁止）：**

1. 空测试、恒真断言（`assert True`）、只调用不检查。
2. 把被测的核心逻辑整个 mock/替换掉，使测试失去意义。
3. 用 skip/xfail/条件跳过掩盖失败；删除或注释掉失败测试。
4. 硬编码期望值让测试通过而不执行真实逻辑；把实现逻辑复制成测试 oracle。
5. 测试直接读真实答案/flag/预置数据，或访问真实外网/平台/真实模型端点。
6. 覆盖率造假（只增加被覆盖但不被验证的代码路径、为覆盖率保留 dead code）。
7. 为了让测试通过而修改业务规则或绕过校验。
