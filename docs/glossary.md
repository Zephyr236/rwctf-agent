# 术语表（Glossary）

本文件约定项目里统一使用的中英文术语。后续设计、代码、日志、文档都用这里的叫法。

## 角色与运行单元

| 中文 | English | 含义 |
|---|---|---|
| 调度者 | Dispatcher | 全局唯一的**确定性调度器**（无 LLM 决策）：读取 Challenge Graph 与配置，按固定规则派发 bootstrap/reason/explore 任务、认领/续租/释放租约、维护在线环境槽位与项目工作区；是图协议的唯一写入者。 |
| 调度循环 | Dispatcher Loop | Dispatcher 的定时循环（`DispatcherLoop`）：每个 `ARENA_DISPATCH_INTERVAL_S` 派发可执行任务、回收 future、取消非 active 项目任务、调和环境槽位。 |
| 解题者 / Worker | Worker | 执行单个图上任务的解题智能体实例。由 Dispatcher 以 **Worker CLI** 子进程方式启动，不直接读写图，只输出 JSON 任务结果。 |
| Worker CLI | Worker CLI | 子进程入口：`python -m arena.worker.cli --session-id <id> --prompt <text> [--resume]`。内含模型调用循环与 workspace 工具集（bash/文件/平台代理），经本地 Model Gateway 调模型，不持有平台/模型凭据。 |
| 任务驱动器 | Worker Driver | Dispatcher 侧对 Worker CLI 的适配层（如 `agent_cli`、测试用 `mock`）：构造执行命令、生成/复用 session、读取响应并判断是否有能力进入 conclude 收尾。 |
| 解题会话 / 尝试 | Attempt | 平台上的一次完整挑战（题数、时长等由平台元数据/注入配置给出；测试环境当前为 10 题、5 小时）。 |
| 一轮 / 轮次 | Turn | Worker CLI 调用一次模型并执行相应工具动作的过程。 |
| 测评 | Run / Campaign | 本地启动一次 attempt 的完整运行记录（日志、图、工作区、报告）。 |

## 开发期与运行期

| 中文 | English | 含义 |
|---|---|---|
| 开发智能体 | Coding Agent | 维护、开发、优化调整整个项目的智能体：在仓库上改代码、测试、文档和 lint 规则，按 CI 审查与运行数据分析修复问题；不参与比赛运行时的解题。 |
| 参赛智能体 | Competition Agent（仓库名 `rwctf-agent`） | 本项目本身：比赛运行时的自主解题系统，由确定性 Dispatcher、Worker CLI、Challenge Graph、Model Gateway、Platform Adapter、Platform Proxy、Resource Probe 等组成；是开发智能体的产出物。 |
| 开发期 | Development Phase | 开发智能体维护和迭代项目的阶段（写代码/测试/文档，通过 CI 门禁）。 |
| 运行期 | Runtime Phase | 参赛智能体在赛前测试或正式比赛中运行的阶段（调度、图探索、解题）。 |
| 开发/调试工具 | Dev Tooling | 开发智能体在开发期测试/调试用的工具（browser-use 控制台操作、只读看板、运行前检查、测试/mock、CI 审查等）；不属于参赛智能体运行时。 |

> 注意：本表下方的「项目 / Project」是 Challenge Graph 里的图实例（一道题一张图），不是「本项目」。本项目统一叫「参赛智能体（Competition Agent / rwctf-agent）」。

## 题目图（参考 Cairn 的 Fact–Intent 图）

| 中文 | English | 含义 |
|---|---|---|
| 题目图 / 探索图 | Challenge Graph | 每道题一张的共享有向无环图；由 Fact（节点）和 Intent（边）组成。 |
| 项目 | Project | 一道题对应的图实例；包含 origin、goal、facts、intents、hints。 |
| 事实 / 事实节点 | Fact | 图中的节点：已确认的客观事实，只有描述文本，无状态标记，只增不改、永久保留。 |
| 起点 / 终点 | Origin / Goal | 项目创建时写入的两个特殊 Fact；Intent 的 `from` 不能包含 `goal`。 |
| 意图 / 探索意图 | Intent | 图中的边：从一个或多个 Fact（`from` 数组）出发的一次探索；`to` 为 null 表示尚无结论，非空表示已结论并指向新 Fact。 |
| 超边 | Hyperedge | `from` 包含多个 Fact 的 Intent，表示多个已知事实共同支撑一次探索。 |
| 提示 | Hint | 图外的补充输入（策略建议、环境状态提醒、平台校验反馈），不属于图；由 Dispatcher/envcontrol 自动写入。 |
| 未认领 | Unclaimed | Intent 尚无结论且 `worker` 为空，等待 Dispatcher 派发 explore。 |
| 进行中 | Working / Claimed | Intent 尚无结论且 `worker` 有值（Dispatcher 持有租约）。 |
| 已结论 | Concluded | Intent 的 `to` 不为空，已产出结论 Fact，不可再修改。 |
| 抢占 / 认领 | Claim | Dispatcher 在派发任务前通过 heartbeat 取得某个未认领（或租约已超时）Intent 的独占权；同一时刻只能有一个 worker。 |
| 心跳 / 续约 | Heartbeat | 任务执行期间 Dispatcher 侧 `HeartbeatLease` 按调度间隔续租；超过 `intent_timeout`/`reason_timeout` 无心跳则租约清空/可被重新认领；403/409 立即失败并终止 Worker 进程。 |
| 释放 | Release | Dispatcher 在任务失败/拒绝/取消/收尾失败时主动放弃 Intent 或 reason 租约，使其立即可被重新认领。 |
| 结论 | Conclude | 原子操作：产出一个新 Fact 并把 Intent 标为已结论。由 Dispatcher 根据 Worker 的 JSON 结果调用。 |
| 完成 | Complete | 判定若干 Fact 已满足 goal，创建指向 goal 的完成边，并把项目标为 completed；写回前必须通过平台完成确认门禁。 |
| 重开 | Reopen | 外部验证发现完成判断有误（如 flag 被平台拒绝）时，撤销完成态并追加纠错 Fact，项目回到 active。 |
| 持久化图存储 | Persistent Graph Store | 保存每道题 Challenge Graph 的持久化存储（SQLite WAL + 本地 HTTP API）；只共享图和在线环境，其他文件在各自项目工作区中。 |

## 图上的任务与契约（参考 Cairn）

| 中文 | English | 含义 |
|---|---|---|
| 起步直推 | Bootstrap / bootstrap task | 初始项目的一次直接解题尝试（保留 Intent：`from=["origin"]`、`description="bootstrap"`、`creator="dispatcher.bootstrap"`）。成功输出 `fact` + `complete`（仅确认 Goal 达成时）；超时/输出非法进入同 session 的 bootstrap_conclude 收尾。 |
| 推理 / 规划 | Reason / reason task | 读全图快照，判断是否已满足 goal、是否需要提出新 Intent；单项目同一时刻最多一个 reason 租约。输出 complete / intents / noop（受 `ARENA_REASON_MAX_INTENTS` 限制）。 |
| 探索 | Explore / explore task | Dispatcher 认领一条未认领 Intent 后派发；Worker 沿该 Intent 方向探索，成功返回 `description` 并由 Dispatcher conclude 成 Fact；超时/输出非法进入同 session 的 explore_conclude 收尾。 |
| 收尾阶段 | Conclude / Conclude phase | 两阶段任务的第二阶段：主阶段超时或输出解析失败时，Dispatcher 用 `--resume` 复用同一 session 发送 `bootstrap_conclude` 或 `explore_conclude` 提示词，要求立即只输出已确认事实（bootstrap 仅 fact；explore 仅 description），不再继续探索。 |
| 任务契约 | Contract | Worker 最终输出必须遵守的 JSON 格式：正常为 `{"accepted": true, "data": {...}}`，拒绝为 `{"accepted": false, "reason": "..."}`；由 `arena/dispatcher/contracts.py` 校验并驱动 Dispatcher 写图。 |
| 推理检查点 | Checkpoint / Reason Checkpoint | 项目上次成功 reason 时的态势快照（fact 数、hint 数、open intent 数）。仅当事实增加、Hint 增加或 open intent 从 `>0` 变 `0`（或无 checkpoint 的初始触发）时才再次派发 reason。 |
| 观察-判断-决策-行动 | OODA Loop | Worker 在任务内基于图快照与工具结果观察、判断、决策、行动；Dispatcher 的外层循环是确定性的（不调用模型）。 |
| 黑板架构 | Blackboard Architecture | 多个 Worker 共享同一块图（黑板），各自读图、产出 Fact，彼此不直接通信。 |
| 间接协作 / 信息素 | Stigmergy | Worker 之间只通过改变共享图（留下 Fact/Intent）间接协调。 |
| 项目级推理租约 | Reason Lease | 单项目同一时刻只允许一个 reason 判断的互斥租约（`project.reason`），由 Dispatcher 认领/心跳/释放。 |

## 环境、工作区与资源

| 中文 | English | 含义 |
|---|---|---|
| 项目工作区 | Project Workspace / Workspace | `ProjectWorkspace` 为每道题创建的隔离目录（`runs/<run-id>/workspaces/<challenge>/`），同一题的多个 Worker 共享，不同题不共享；包含题面 `challenge.md`、附件 `files/` 与 `.arena/{graphs,sessions,jobs,tmp}/`；注入 `ARENA_SOLVER_UID` 时分配项目专属 uid/gid，`HOME`/`TMPDIR` 强制指向工作区。 |
| 在线环境 / 靶场 | Online Environment | 平台为在线题提供的可访问靶机环境。 |
| 环境槽位 | Env Slot | 在线环境并发名额；上限由 `ARENA_MAX_ONLINE_ENVS` 注入。Dispatcher 按确定性顺序把槽位分配给最多 N 个活跃在线题（`_env_holders`），稳定到题目完成/不再 active，仅 ready（`_env_ready_codes`）才派发任务。 |
| 环境控制器 | OnlineEnvController / envcontrol | Dispatcher 独占的在线环境状态机：idle→starting→ready→closing→idle，含 expired/failed/close_failed；处理并发上限、到期、冷却重试、先关后开与自动环境 Hint。 |
| 环境状态 | Env State | 在线环境的生命周期状态（idle / starting / ready / closing / expired / failed / close_failed）。 |
| 平台完成确认门禁 | Platform Completion Gate | Dispatcher 写 complete 前调用 `confirm_complete`（`proxy_server.challenge_completed`）向平台确认完成（`is_completed`）；未确认时 reason complete 被拒绝、bootstrap 只保留 Fact，并写反馈 Hint。 |
| 平台代理 | Platform Proxy | runner 侧本地 HTTP 代理（`/submit`、`/status`、`/target`）；Worker 经它提交 flag/查询完成状态/目标地址，不接触平台 token；不暴露在线环境启停接口（离线题 `not_started` 例外）。 |
| 资源探针 | Resource Probe | 上报当前环境资源（主机或 cgroup 限额）的探针；当前用于报告、preflight 与观测，不参与调度并发决策。 |

## 环境与注入（不变量与变量）

| 中文 | English | 含义 |
|---|---|---|
| 不变量 | Invariant | 换环境不变的核心：目标与规则红线、架构与协议、任务循环、工具语义、Model Gateway、质量流程。 |
| 变量 | Variable | 由环境提供/注入的参数：凭据与配置来源、模型、平台端点与限制、并发/超时、网络、题集、启动方式等。 |
| 环境档案 | Environment Profile | 一套环境的变量取值（如 `local-interactive` 测试档案、`hosted` 正式赛档案）。 |
| 环境注入 | Environment Injection | 通过环境变量/配置文件/平台 runtime config 提供变量。 |
| 平台适配器 | Platform Adapter | 把不同环境的平台 API/接入方式归一化为统一接口的适配层。 |
| 归一化接口 | Normalized Interface | 核心使用的统一接口，屏蔽不同环境差异。 |

## 题目与平台

| 中文 | English | 含义 |
|---|---|---|
| 赛前测试 | Pre-test | 正式比赛前平台提供的测试赛事（题数、时长等由平台元数据给出；当前约 10 题、5 小时、可重复发起）。 |
| 题面 / 附件 | Challenge Brief / Handout | 题目描述与平台提供的附件文件。 |
| Flag | Flag | 题目答案；通过 `submit_flag` 提交给平台校验；原始 flag 不得写入 Fact/Prompt/Hint。 |
