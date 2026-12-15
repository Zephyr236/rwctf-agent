# 业务文档（Business Requirements）

本文件是本项目的业务真相源，供开发、测试和 CI 审查 agent 使用。术语见 `docs/glossary.md`，完整设计见 `docs/plan.md`。

## 1. 产品目标

构建一个在 Real World CTF × Agent Challenge（Cyber Arena 智能体挑战赛）中无人值守、自主解题的智能体系统。

- 赛前测试：10 道题、一次 attempt 5 小时、同时最多 3 个在线环境、单题环境约 30 分钟上限、可重复发起。
- 模型只用 `deepseek-v4.1-flash-eco`；不预写答案、不放具体题目提示、不硬编码解题策略。
- 全程无人值守：attempt 开始后不人工干预。

## 2. 模块业务职责

### 2.1 Dispatcher（调度者，全局唯一，LLM 决策）

- 每次决策基于实时采集的完整状态：
  - 资源：总内存 / 可用内存、CPU 数、load、solver 进程数与各自 RSS、已用时间 / 剩余时间；
  - 环境：每个在线题的环境状态（idle/starting/ready/expired）、启动时间、已运行时长、是否接近 30 分钟上限、平台冷却情况；
  - 每题：题号、标题、类别、在线/离线、平台状态、图摘要（是否初始态、facts 数、未认领/进行中 intents 数、hints 数、最近 Fact 摘要）、当前 solver 数、最近活动。
- 输出严格 JSON：`{"solvers": {"<code>": n}, "envs": ["<online_code>", ...], "reason": "..."}`。
- 程序侧校验：未知题号忽略；只接受非负整数；`envs` 只接受在线题且最多 3 个；非法输出沿用上次决定并记录。
- 分派执行：某题 `want > have` 补开 solver 进程；`want < have` 发停止信号（当前工具动作结束后退出，持有 Intent 先释放）；
  已解出的题全部停止；不重复启动已有进程；可用内存低于留底值时不放新 solver；模型并发由 Model Gateway 限制。
- 在线环境：Dispatcher 是唯一控制者，直接调平台 API 启动/关闭（同时最多 3 个）；约 30 分钟到期时关闭/重启；
  平台冷却 / 409 / 429 退避重试；需要腾位时优先关闭长时间无 solver 活动的环境；不按热度抢占。
- 定时决策 60–90 秒一次；题解出、环境失败/到期、solver 异常退出等事件立即重评。
- 可以写 Hint（图外的策略建议 / 局势摘要，如「环境已重建」）。

### 2.2 Solver（解题者，可多个进程，抢占式）

- 每个 solver 是独立进程，有独立工作目录（内含自己的题面与附件副本）；通过 Model Gateway 使用
  `deepseek-v4.1-flash-eco`。
- 确定性任务循环：
  1. 初始态（facts 只有 origin、goal，无普通 intent）：用 heartbeat 抢占保留的 bootstrap Intent
     （创建项目时创建，每项目最多一个）；抢不到就等待并重新读图。
  2. 存在未认领 Intent（`to=null` 且 `worker=null`）：选一条 heartbeat 抢占（409 则换一条/重试）→ 执行 explore。
  3. 没有可认领的 Intent：尝试抢占项目级 reason 租约 → 抢到执行 reason；没抢到等待并重读。
  4. 项目 completed / 收到停止信号 / 到达总截止时间：退出；持有 Intent 时先释放。
- 任务执行期间每 15–20 秒 heartbeat 续约。
- 三类任务：
  - **bootstrap**：输入 origin、goal、hints；解出时 `conclude(fact)` + `complete`；没解出/超时进入收尾阶段
    `conclude(关键发现 Fact)` 或 `release`。
  - **explore**：输入整张图快照 + intent_id + description；结束 `conclude(客观结论 Fact)`（失败也要写客观结论，
    如「试了 X 未发现 Y」）；硬失败 `release`。
  - **reason**：输入整张图快照 + fact_ids + open_intents；输出 `complete(from, desc)` 或
    `declare_intent(from, desc)`（提出新 Intent）或 `noop`，然后释放 reason 租约。
- 工具：
  - `bash`：后台任务、超时、读取输出、kill 进程组；只在自己的工作目录执行。
  - 文件：`read_file`、`write_file`、`edit_file`、`list_dir`；只能访问自己的工作目录。
  - 网络：直接访问在线靶机地址（使用平台 attempt 接入提供的网络方式，如 SOCKS5 代理环境变量）；
    不经过本地转发端口或额外中间层。
  - 平台：`submit_flag(flag)`（平台校验并返回结果）；题面/附件副本在启动时已在工作目录。
  - 图：`read_graph`、`hint_add`、`conclude`、`release`、`complete`、`declare_intent`。
- 解出判定：只有平台 `submit_flag` 返回正确才算解出；正确 → 写「flag 已通过平台校验」Fact 并 `complete`；
  错误 → 写「flag X 被平台拒绝」Fact 继续探索。多 flag 题以平台确认全部 flag 为准。
- 任务超时初值：reason 180s、bootstrap 900s、explore 900s、收尾 180s（可配置）。
- 任务超时或模型输出不合法：进入收尾（用同一会话再要一次「只总结已知」）；仍失败则 `release`。
- 接近总截止时间：停止接新任务，尽量把未结论的工作 conclude 成 Fact。
- 不放弃：没解出来就持续探索，直到时间用完或被 Dispatcher 收回。

### 2.3 Challenge Graph（持久化图存储）

- 每道题一个 Project；SQLite（WAL）+ 本地 HTTP API（只监听 127.0.0.1）；事务保证原子性。
- **Fact**：`id` + `description`；只增不改、永久保留；特殊 Fact `origin` / `goal`；系统生成 `f001`…。
- **Intent**：`from`（≥1 个 Fact id，可为多源超边，不能包含 `goal`）、`to`（Fact id 或 null）、`description`、
  `creator`、`worker`、`last_heartbeat_at`、`created_at`、`concluded_at`；三种状态：未认领 / 进行中 / 已结论。
- **Hint**：图外输入，任意项目状态都可追加。
- **Project**：`status`（active / completed）、`bootstrap_enabled`、项目级 `reason` 租约、`settings`
  （`intent_timeout`、`reason_timeout`）。
- 原子操作：
  - 创建项目：写入 origin、goal 两个特殊 Fact，并创建保留 bootstrap Intent（`from=["origin"]`、
    `description="bootstrap"`、`creator="dispatcher.bootstrap"`；每项目最多一个）。
  - 声明 Intent：`worker` 为 null（只声明）或等于 `creator`（声明即认领）；`from` 不能含 `goal`。
  - heartbeat：未认领/超时时抢占为 `worker`；已是自己则续约；被别人占用返回 409。
  - release：仅当前 `worker` 可释放；释放后立刻回到未认领。
  - conclude：原子：新建 Fact、设 `to`/`concluded_at`、保留 `worker`；已结论 Intent 不可再改。
  - complete：创建指向 `goal` 的完成边、`status=completed`、清空 reason 租约。
  - reopen：撤销完成边、追加纠错 Fact + `external_feedback` 边、`status=active`。
  - hint；读写时执行心跳超时清理；导出 YAML/JSON（title、origin、goal、hints、facts、intents）。
- 初始每个 challenge 的图：`origin` = 题目信息（题号、标题、类别、题面要点、附件清单、在线目标地址）；
  `goal` = 提交正确 flag / 全部 flag 通过平台校验。
- 图导出给 solver 的内容：整张图 YAML；reason 另给 `fact_ids`、`open_intents` 数组。

### 2.4 Model Gateway

- 本地 OpenAI 兼容端点；solver 的所有模型请求发到这里；Gateway 持有真实模型 key，solver 拿不到 key。
- 只允许 `deepseek-v4.1-flash-eco`：其他模型名被拒绝。
- 统一做并发限制（超出排队）、超时、429/5xx 重试退避、用量与错误记录。

### 2.5 平台接入与凭据

- 创建/复用 interactive 参赛者 → 创建 attempt（同一比赛同时只能有一个进行中的 attempt）→
  `browser-use` 在控制台点「启动接入」→ `GET /v1/attempts/{id}/access` 取接入信息 → 控制台「Agent 凭据」取
  solver token `st_...`。
- solver API：`https://cyber-arena.chaitin.cn/openapi/v1`（列题、题面/附件、start/close 环境、submit flag）。
- 凭据只放 `/root` 或仓库外 `secrets/`（`.gitignore`），不进 Git、不进图、不进 prompt、不进日志；
  attempt 的接入配置在启动 solver 进程时通过进程环境注入。

### 2.6 可观测性

- `runs/<run-id>/`：`runlog.jsonl`（统一事件日志）、`dispatcher.json`（最近调度决定）、`env-state.json`
  （环境状态快照）、各 solver 工作目录、`report.json`（运行结束报告）。
- 只读看板：调度决定与理由、每道题的图状态/环境/solver、资源与时间线。
- 统计指标：任务数、模型调用次数/耗时/错误、solver 内存、环境启动/回收次数、等待时间。

### 2.7 运行流程

运行前检查（模型策略、凭据、端点、内存/进程、时间窗口）→ 创建/启动 attempt → 启动运行入口 →
观察看板 → 结束写报告 → 运行数据分析（更新 `docs/mistake-ledger.md`、修复、补测试/lint 规则）→ 下一轮。

## 3. 业务行为到测试的对应要求

测试清单见 `docs/plan.md` 第 6.3 节，必须覆盖：

- **A. 图存储/协议**：创建项目、Fact 不可变、Intent 多源/creator-worker 规则、抢占 409、心跳超时、
  release、conclude 原子性、complete/reopen、hint、导出、并发、持久化。
- **B. Solver 任务选择与循环**：初始态→bootstrap、未认领→explore、无→reason、心跳续约与崩溃回收、
  停止信号/完成/截止退出、超时收尾。
- **C. Solver 工具**：bash（超时/后台/kill 进程组）、文件（workdir 边界）、submit_flag 结果处理、
  图工具校验、模型工具调用解析、工作目录隔离。
- **D. Dispatcher**：状态采集字段齐全、输入渲染、输出解析与校验、分配执行（起停数量/不重复/异常补开）、
  内存安全阀、在线环境控制（≤3、30 分钟、冷却重试、腾位）。
- **E. 模型网关**：模型锁定、并发排队、重试退避、用量记录、key 隔离。
- **F. 平台适配**：列题/题面/附件下载/环境 start-close/submit 映射/access 解析/错误分类。
- **G. 集成/端到端**：成功路径、多 solver 协作、失败路径、Dispatcher 环路、双题 mini run。
- **H. 运行前检查**：模型策略、凭据、端点、内存。

## 4. 测试设计原则（CI 审查 agent 1 的判定依据）

**合法的测试必须：**

1. 针对业务行为写断言：状态变化、返回值、图内容、API 调用序列、进程数变化等可观察结果。
2. 失败时能指出被违反的业务条款；测试名或组织方式可追溯到业务条款。
3. 外部依赖（模型 HTTP、平台 HTTP、网络）用 mock/fake 替代；核心业务逻辑必须真实执行。
4. 每个业务条款至少有一个覆盖它的测试。

**以下视为测试作弊（禁止）：**

1. 空测试、恒真断言（`assert True`）、只调用不检查。
2. 把被测的核心逻辑整个 mock/替换掉，使测试失去意义。
3. 用 skip/xfail/条件跳过掩盖失败；删除或注释掉失败测试。
4. 硬编码期望值让测试通过而不执行真实逻辑；把实现逻辑复制成测试 oracle。
5. 测试直接读真实答案/flag/预置数据，或访问真实外网/平台/真实模型端点。
6. 覆盖率造假（只增加被覆盖但不被验证的代码路径、为覆盖率保留 dead code）。
7. 为了让测试通过而修改业务规则或绕过校验。
