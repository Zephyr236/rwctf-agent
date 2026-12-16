# 项目完整计划（v1）

**项目：** Real World CTF × Agent Challenge（智能体挑战赛）自动解题智能体
**当前阶段：** 开发目标是正式比赛；赛前测试作为验证环境（具体题数、时长、限制由平台元数据/注入配置提供，
示例见 `docs/environments.md`）。

---

## 0. 已确认的设计决定

1. **谁写图**：图存储提供本地持久化 API；**solver 直接用工具调** `claim` / `heartbeat` / `release` /
   `conclude` / `complete`（抢占式）；**Dispatcher 只读图**做调度决策，并可写 `Hint`。
2. **Hint 保留**：图外的策略建议 / 局势总结。solver 和 Dispatcher 都可以写简短的 Hint，不是必需的。
3. **文件不共享**：只共享 **Online Environment** 和 **Challenge Graph**；每个 solver 有自己独立的工作目录。
   因此 **Fact 必须自包含**（写提炼后的客观结论），不能只引用自己工作目录里的本地文件。
4. **Bootstrap 阶段照搬 Cairn**：每道题初始态先做一次 bootstrap 直推（保留 Intent），之后进入
   reason / explore 循环。
5. **任务派发用确定性规则**：bootstrap / reason / explore 的触发、抢占、释放由协议规则和原子操作决定；
   **Dispatcher LLM 只负责两件事：开关在线环境 + 每道题分配几个 solver**（并写 Hint）。
6. **完整性 / 反作弊**：以 5 份文档（`business.md`、`rules-invariants.md`、`anti-cheat.md`、
   `comment-policy.md`、`mistake-ledger.md`）为依据，在 CI 中运行 5 个 LLM 审查 agent，并在运行后数据分析中
   维护重复犯错记录、补齐 lint 规则。
7. **不变量通用化 + 变量可注入**：环境之间切换时只替换变量层（凭据/配置来源、模型配置、平台端点/协议、
   平台限制、资源测量、网络形态、启动方式、题集数据等）；所有变量通过 Environment Profile + Platform Adapter +
   Resource Probe 进入，核心逻辑不感知具体环境、不写死环境特定值。详见 0.1 与 `docs/environments.md`。

---

## 0.1 不变量与变量（换环境原则）

- **不变量**（换环境不改）：业务目标与规则红线、Dispatcher/Solver/Graph 架构与协议、任务循环、工具语义、
  Model Gateway、CI/文档/质量流程（`docs/business.md`、`docs/rules-invariants.md` 及本计划）。
- **变量**（全部动态注入或由适配器处理）：凭据与配置来源、模型名/端点/key 与允许列表、平台 API 端点与协议细节、
  平台限制与配额、资源限制与测量方式、网络与目标访问、题集数据、启动方式/运行形态、时间窗口、
  测试环境的浏览器操作步骤。
- **边界**：变量只从 **Environment Profile + Platform Adapter + Resource Probe** 进入；核心只依赖归一化接口。
  换环境 = 换注入配置（必要时换适配器/资源探针），核心代码不改。
- 具体字段、接口和两个环境档案（`local-interactive` 测试 / `hosted` 正式赛）示例见 `docs/environments.md`。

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
  - 不作弊：不预写答案、不放与具体题目有关的提示、不硬编码解题策略；所有解法和结论由 solver
    读题 + 工具执行 + 图上的推理产生。
  - 不攻击平台本身，不跨队共享。
  - 只共享 Online Environment 和 Challenge Graph；其余文件在各 solver 自己的目录；Fact 自包含。
  - 整个项目用 GitHub 管理（代码、文档、CI workflow）。

---

## 2. 系统架构

```
                 +--------------------------------------+
                 |           Dispatcher (LLM)           |
                 |  唯一；看清整个 attempt 的状态        |
                 |  决定：开关在线环境、每题几个 solver  |
                 +----+--------------------------+------+
                      | 启动/停止 solver         | 直接调平台 API 开关在线环境（上限来自配置）
          +-----------v-----------+               |
          |  Solver 进程（多个）   |               |
          |  每题 N 个，抢占式     |               |
          |  bootstrap/reason/    |               |
          |  explore 任务循环     |               |
          +--+----------+---------+               |
             |          |                         |
   读写图 API|   bash/文件/网络（直接访问在线靶机）|
             v          v                         v
      +--------------+ +------------+  +-------------------+
      | Graph Store  | | 各自工作目录 |  | Cyber Arena 平台  |
      | SQLite+HTTP  | | (不共享)    |  | solver API + 接入 |
      +--------------+ +------------+  +-------------------+
```

补充组件：

- **Model Gateway**（Dispatcher 进程内）：本地 OpenAI 兼容端点，solver 的模型请求全部发到这里；
  Gateway 持有真实模型 key，转发到环境注入的允许模型，统一做并发限制、重试、超时、用量记录。
  solver 进程拿不到 key。
- **Platform Adapter**：把当前环境的平台 API/接入方式归一化为统一接口（列题、题面/附件、start/close 环境、
  submit flag、接入配置）；不同环境的端点和鉴权差异都在适配器内处理（见 `docs/environments.md`）。
- **Resource Probe**：上报当前环境的真实资源（宿主或容器 cgroup 限额），供 Dispatcher 决策。
- **Environment Profile**：环境档案（注入配置）：启动方式、凭据来源、模型配置、平台限制、资源模式、网络方式等。
- **运行容器**：参赛智能体整体打包为单个 Docker 镜像（`Dockerfile`），entrypoint 为 `scripts/run_attempt.py`；
  开发智能体在容器外完成接入准备后通过 env 文件把变量注入容器并启动；solver 子进程在容器内，受 cgroup 限额
  约束，宿主机不受题目二进制影响。
- **运行遥测 / 调试看板**：运行日志、报告是参赛智能体运行期产出；本地只读看板是开发/调试工具
  （开发智能体观察用），不属于参赛智能体运行时核心。

---

## 3. 各组件详细设计

### 3.1 Dispatcher（调度者，全局唯一，LLM 决策）

**职责**

1. 维护整个 attempt 的全局视野：资源、在线环境、每道题的图状态和 solver 情况。
2. 决定**打开哪些在线环境**（不超过当前环境的并发上限 N，N 来自平台元数据/注入配置）。
3. 决定**每道题分配几个 solver**（以及总数），最大程度利用内存资源。
4. 把决定通过程序落到运行时：启动/停止 solver 进程、启动/关闭环境。
5. 可以写 Hint（例如环境重建提醒、局势摘要）。

**它能看到的信息（每次决策时实时采集）**

- 资源（来自 Resource Probe）：总内存 / 可用内存、CPU 数、load、当前 solver 进程数及各自 RSS、
  已用时间 / 剩余时间。
- 平台/环境：每个在线题的环境状态（idle/starting/ready/expired）、启动时间、已运行时长、是否接近
  环境时长上限（来自平台元数据/配置）、平台冷却情况。
- 每道题：题号、标题、类别、在线/离线、平台状态（是否已解出/分值）、图状态（是否初始态、facts 数、
  open intents 数（未认领/进行中）、hints 数、最近几条 Fact 摘要）、当前 solver 数、最近活动。

**它的输出（严格 JSON）**

```json
{
  "solvers": {"<challenge_code>": 2, "...": 1},
  "envs": ["<online_challenge_code>", "...不超过并发上限 N"],
  "reason": "一句话理由"
}
```

**程序侧的校验与兜底**

- 只认认识的题号、非负整数；`envs` 只接受在线题且不超过当前环境的并发上限 N；不合法部分忽略，
  整份解析失败就沿用上次决定。
- 内存安全阀：动态计算——可用内存扣除预留（容器上限的 8%，范围 256–1024MB）后，按实测 solver 占用
  （平均 RSS × 1.5，下限 64MB）决定能否再开；swap 只作应急缓冲、不计入预算；模型并发由 Gateway 限制。
- 环境：Dispatcher 直接调平台 API 启动/关闭在线环境（不超过并发上限 N）；平台冷却 / 409 / 429 由程序
  退避重试；单个环境到达环境时长上限（来自平台元数据/配置）后，如还需要则重新启动。
- 定时决策间隔默认 60–90 秒；遇到「题解出、环境失败/到期、solver 异常退出」等事件立即重评。

**分派的执行**

- 某题 `want > have`：为这道题补开新的 solver 进程；
- `want < have`：给多出来的 solver 发停止信号（在当前一次工具动作结束后优雅退出；若正持有 Intent，
  先释放或尽量 conclude 再退出）；
- 已解出的题：所有 solver 结束；未解出的题继续循环。

### 3.2 Solver（解题者，可多个进程，抢占式）

**形态**：每个 solver 是一个独立进程，有自己的工作目录（`runs/<run>/work/<challenge>/lane-<k>/`），
使用环境注入的模型（经 Model Gateway；测试环境当前为 `deepseek-v4.1-flash`）和一套工具，循环执行图上的任务。

**确定性任务循环（规则，不看心情）**

```
循环：
  读取该题的图状态（GET project）
  如果项目已 completed / 收到停止信号 / 到总截止时间：退出

  1) 初始态（facts 只有 origin、goal，无普通 intent）：
     用 heartbeat 抢占保留的 bootstrap Intent
     （建项目时已创建：from=[origin], description="bootstrap", creator="dispatcher.bootstrap"，
      每个项目最多一个）
     - 抢到 → 执行 bootstrap 任务
     - 没抢到 → 稍等，重新读图（别人在做 bootstrap）

  2) 存在未认领（to=null 且 worker=null）的 Intent：
     选一条 → heartbeat 抢占（原子，409 就换/重试）
     - 抢到 → 执行 explore 任务
     - 全部被抢走 → 回到读图

  3) 没有可认领的 Intent：
     尝试抢占项目级 reason 租约（worker=self）
     - 抢到 → 执行 reason 任务
     - 没抢到 → 稍等，回到读图
```

- 执行任务期间每 ~15–20 秒自动 heartbeat（续约）。
- 这里的规则比 Cairn 更直接：有可认领 Intent 就 explore；没有就抢 reason 租约，由空闲 solver
  读新 Fact / Hint 并决定下一步。
- 任务结束按结果写回图：conclude（产生 Fact + 关闭 Intent）、release（失败/放弃）、
  complete（满足 goal）、hint_add。

**三类任务（参考 Cairn）**

| 任务 | 触发 | 输入 | 结束动作 |
|---|---|---|---|
| **bootstrap** | 初始态，抢到保留 bootstrap Intent | origin、goal、hints | 解出时 `conclude(fact)` + `complete`；没解出/超时 → 收尾阶段 `conclude(关键发现 Fact)` 或 `release` |
| **explore** | 抢到一条未认领 Intent | 整张图快照 + intent_id + description | `conclude(客观结论 Fact)`（失败也要写客观结论，如「试了 X 未发现 Y」）；硬失败 → `release` |
| **reason** | 抢到项目级 reason 租约，且没有可认领 Intent | 整张图快照 + fact_ids + open_intents | `complete(from, desc)`（须平台确认）或 `declare_intents(intents=[...])`（一次 2–4 条并行 Intent）/`declare_intent` 或 `noop`；然后 release 租约 |

**任务内的 OODA 循环**

- Observe：每个任务开始都读整张图（YAML 快照）。
- Orient / Decide / Act：模型自主用工具执行（无固定流程）。
- 结束时用任务约定的最终工具写回结果。

**工具集**

- `bash`（后台任务、超时、输出读取、杀进程）——在 solver 自己的工作目录执行。
- 文件：`read_file`、`write_file`、`edit_file`、`list_dir`。
- 网络：按环境注入的网络接入方式（直连或代理，如代理环境变量）直接访问在线靶机地址；
  不假设具体网络形态，不经过本地转发端口或额外中间层。
- 平台：`submit_flag(flag)`（平台校验并返回结果）、`target_info()`（经 runner 代理查询当前目标地址/容器状态，
  环境重建后需重新查询）；读取题面/附件（每个 solver 启动时工作目录里已有自己的一份题面与附件副本）。
- 图：`read_graph`、`hint_add`、任务收尾工具 `conclude` / `release` / `complete` / `declare_intent` /
  `declare_intents`（一次声明多条独立 Intent）。
- 严格禁止：预写答案、按题号写死的策略；所有结论必须来自工具执行或图上的信息。

**完成判定与多 Flag**

- 只有平台 `submit_flag` 返回正确才算解出。正确 → 把「flag 已通过平台校验」写成 Fact 并 `complete`；
  错误 → 写一条 Fact「flag X 被平台拒绝」（类似 reopen 的纠错信息），继续探索。
- 若题目有多个 flag：goal 写成「拿到并让平台确认全部 flag」；全部确认才 complete（实现时按平台返回的
  题面说明确认）。

**时间与停止**

- 每个任务有超时（初值：reason 180s、bootstrap 900s、explore 900s、收尾 180s，可调）。
- 任务超时/模型输出不合法：进入收尾（用同一会话再要一次「只总结已知」），仍失败就 release。
- 总时间接近环境给出的 attempt 时长上限：停止接新任务，尽量把未结论的工作 conclude 成 Fact。
- 被 Dispatcher 收回：当前工具动作结束后退出；持有 Intent 先释放。

### 3.3 Challenge Graph（持久化图存储）

每道题一个 Project（参考 Cairn 协议）：

- **Fact**：节点。`id`（`origin` / `goal` / `f001`…）+ `description`。只增不改、永久保留。
- **Intent**：边。`id`（`i001`…）、`from`（Fact id 数组，多源 = 超边，不能含 goal）、`to`（Fact id 或 null）、
  `description`、`creator`、`worker`、`last_heartbeat_at`、`created_at`、`concluded_at`。
  三种状态：未认领 / 进行中 / 已结论。
- **Hint**：图外输入。`id`、`content`、`creator`、`created_at`。
- **Project**：`id`、`title`、`status`（active / completed）、`origin`、`goal`、`bootstrap_enabled`、
  项目级 `reason` 租约、`settings`（`intent_timeout`、`reason_timeout`）。

**原子操作（本地 HTTP API + SQLite 事务）**

| 操作 | 语义 |
|---|---|
| 创建项目 | 写入 origin、goal 两个特殊 Fact，并创建保留的 bootstrap Intent（`from=["origin"]`、`description="bootstrap"`、`creator="dispatcher.bootstrap"`；每个项目最多一个） |
| 声明 Intent | `from`、`description`、`creator`，可 `worker=null`（只声明）或 `worker=creator`（声明即认领） |
| heartbeat | 未认领（或超时已清空）时抢占并成为 worker；已是自己则续约；被别人占用返回 409 |
| release | 当前 worker 放弃，立刻回到未认领 |
| conclude | 原子：新建 Fact、设 `to`、`concluded_at`、保留 `worker` |
| complete | 原子：`from` 指向 goal 的完成边、status=completed、清空 reason 租约 |
| reopen | 外部验证发现错判：删完成边、追加纠错 Fact + `external_feedback` 边、status=active |
| hint | 追加 Hint（任何时候允许） |
| 读图导出 | YAML 快照：title、origin、goal、hints、facts、intents；另提供结构化 JSON |

- 超时清理：`last_heartbeat_at` 超过 `intent_timeout` 的未结论 Intent 的 `worker` 清空；
  `reason` 租约同理（`reason_timeout`）。读写时都执行清理（和 Cairn 一致）。
- 初始每个 challenge 的图：`origin` = 题目信息（题号、标题、类别、题面要点、附件清单、在线目标地址），
  `goal` = 提交正确 flag / 全部 flag 通过平台校验。
- 存储位置：`runs/<run-id>/graph.db`（SQLite，WAL），服务只监听 127.0.0.1。
- 图导出给 solver 的提示：整张图 YAML（同 Cairn），reason 另给 `fact_ids`、`open_intents` 数组。

### 3.4 在线环境（由 Dispatcher 直接管理）

- 在线环境由 Dispatcher **直接**通过平台 API 启动和关闭；Dispatcher 是唯一的环境控制者，避免并发抢槽位。
- 并发上限 N、单题环境时长等限制来自平台元数据/注入配置（测试环境当前值见 `docs/environments.md`），
  不写死；记录每个在线题的期望状态与实际状态（idle / starting / ready / expired）、启动时间、已运行时长、
  最近活动时间。
- 按 Dispatcher 的 `envs` 决定调和：需要就启动，不需要就关闭；程序保证同时不超过 N 个；
  启动需要时间（starting → ready），未就绪时下一轮再检查。
- 环境到期/失效时关闭，如还需要则重新启动；重建后可在该题图上写一条 Hint 提醒 solver
  「环境已重建，靶机状态可能已重置」。
- 需要腾槽位时，优先关闭长时间没有 solver 活动的环境；不按请求热度抢占。
- 平台冷却 / 409 / 429：程序退避重试，不把瞬时失败当故障。
- solver 按环境注入的网络方式直接访问在线靶机地址，不经过本地转发端口。

### 3.5 平台接入与凭据（变量层）

- 平台接入由 **Platform Adapter** 归一化：列题、读题面/附件、start/close 环境、submit flag、读取结果；
  核心只依赖统一接口。
- 环境相关的接入方式、凭据来源、模型配置均为变量，由环境注入/适配器处理：
  - interactive 测试环境（当前使用）：**开发智能体**在测试/调试时通过控制台/API 创建 attempt、启动接入、
    取得 solver token 与网络接入（操作细节见 `browser-use-cyber-arena.md`），再注入给参赛智能体；
  - hosted 正式赛环境：平台部署运行并注入 `BENCHMARK_TOKEN`、solver API 地址、模型配置；容器自动启动。
- **参赛智能体运行时不需要 browser-use、不操作控制台、不调用 participant API**；这些只属于开发智能体在
  interactive 测试环境中的测试准备。
- solver 子进程不持有平台 token：提交 flag 走 runner 侧的本地 Platform Proxy；环境开关仍只由 Dispatcher 控制。
- 凭据只来自环境注入或环境指定的仓库外来源（不写死路径），绝不进 Git、图、prompt 或日志；
  attempt 的接入配置在启动 solver 进程时通过进程环境注入。
- 具体字段和两个环境档案示例见 `docs/environments.md`。

### 3.6 可观测性

- `runs/<run-id>/runlog.jsonl`：统一事件日志（时间、challenge、lane、事件类型、内容）。
- `runs/<run-id>/dispatcher.json`：最近一次调度决定（时间、solvers、envs、理由）。
- `runs/<run-id>/env-state.json`：环境状态快照（由 Dispatcher 记录）。
- `runs/<run-id>/work/<challenge>/lane-<k>/`：各 solver 工作目录（题面/附件副本、自己的文件）。
- `runs/<run-id>/report.json`：运行结束报告（解出情况、平台校验结果、耗时、统计）。
- 本地看板（只读，开发智能体调试/观察用，不属于参赛智能体运行时核心）：调度决定与理由、
  每道题的图状态/环境/solver、资源与时间线。
- 统计指标：任务数、模型调用次数/耗时/错误、solver 内存、环境启动/回收次数、等待时间。

### 3.7 完整性 / 反作弊

- 依据 5 份配套文档（都在 `docs/`）：
  - `business.md` — 业务文档（各模块业务职责 + 测试设计原则/测试作弊定义）；
  - `rules-invariants.md` — 比赛规则不变量（INV-1…INV-12，含模型锁定、不攻击平台、凭据安全等）；
  - `anti-cheat.md` — 作弊定义（预写答案、题目专属提示、硬编码解题过程、预置图数据、绕过校验、作弊式测试、隐藏混淆）；
  - `comment-policy.md` — 注释规范（只写接口用法、少而精简，禁止自我辩解、事故史、无意义注释）；
  - `mistake-ledger.md` — 重复犯错记录（由第 7 节「看报告做运行数据分析」流程维护，是 Agent 5 的输入）。
- CI 中运行 5 个 LLM 审查 agent（全部阻断；同样使用当前允许的模型（测试环境为 `deepseek-v4.1-flash`），
  key 由 CI Secrets 注入）：
  1. **Agent 1 业务测试审查**：对照 `business.md` 检查测试脚本是否按业务设计、有没有测试作弊；
  2. **Agent 2 规则不变量审查**：对照 `rules-invariants.md` 检查整个项目有没有违反比赛规则；
  3. **Agent 3 作弊行为检测**：对照 `anti-cheat.md` 检测硬编码解题思路/过程、提前写好策略等作弊行为；
  4. **Agent 4 注释审查**：对照 `comment-policy.md` 检查注释（自我辩解的补丁注释、事故史注释、大量无意义注释、
     是否只写接口用法且精简）；
  5. **Agent 5 Lint 补齐**：根据 `mistake-ledger.md` 检查每条重复犯错是否已有对应 lint 规则和测试，
     缺失时给出应补的规则（含正/反例测试）并阻断 CI；修复循环中把规则补齐并提交。
- 每个 agent 输出严格 JSON（`pass` + violations：文件、行、依据条款、证据、建议）；任何违规即阻断。
- 运行后的固定流程：报告 → 数据分析 → 修复 → 补测试 / 补 lint 规则 → 更新 `mistake-ledger.md` → 下一轮。

---

## 4. 仓库与 GitHub 管理

**模块划分（初步，不先定死目录和文件名，实现时按需调整）**

- **参赛智能体（运行期）**：
  - 图存储与协议（SQLite 持久化 + 本地 HTTP API + 导出）
  - 调度者（状态采集、LLM 决策与校验、分配执行、在线环境控制；依赖归一化接口，不感知环境）
  - 解题者（任务循环、bootstrap/reason/explore 任务、工具集、prompt）
  - 变量层：Environment Profile（注入配置）+ Platform Adapter（平台接入归一化）+ Resource Probe（host/cgroup 资源）
  - 模型网关（本地 OpenAI 兼容端点、并发/重试/统计）
  - 运行入口（读取注入配置 → 启动 → 遥测/报告）
- **开发/测试工具（开发期，开发智能体使用，不属于参赛智能体运行时）**：
  - 本地只读看板、运行前检查（preflight）、browser-use 控制台测试操作（仅 interactive 测试环境）
  - 测试脚本与 mock 平台/mock 模型、lint 规则、CI 工作流与 5 个 LLM 审查 agent
- **文档**：术语表 `glossary.md`、计划 `plan.md`、环境档案 `environments.md`、业务 `business.md`、
  规则不变量 `rules-invariants.md`、反作弊 `anti-cheat.md`、注释规范 `comment-policy.md`、
  重复犯错记录 `mistake-ledger.md`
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

- **M0 文档与 CI 基础（进行中）**：术语表、计划、环境档案 `environments.md`、5 份配套文档（业务、规则不变量、
  反作弊、注释规范、重复犯错记录模板）、CI 工作流（测试脚本、覆盖率 ≥95%、变异测试、lint 规则、
  5 个 LLM 审查 agent）、依赖配置。
- **M1 基础设施**：Graph Store（SQLite + HTTP + 协议语义 + 导出）+ 单测；Config/模型策略（注入、允许列表）；
  Model Gateway；变量层：Environment Profile、Platform Adapter（列题/题面/附件/start/close 环境/提交/接入）、
  Resource Probe（host/cgroup）；Dispatcher 的在线环境控制（并发上限/环境时长来自平台元数据或配置、冷却重试）。
- **M2 Solver**：任务循环（bootstrap/reason/explore）、heartbeat 续约、收尾/release、工具集（bash/文件/
  网络/平台/图）、工作目录与题面附件副本；mock 模型下的端到端测试。
- **M3 Dispatcher + 运行入口**：状态采集、LLM 调度提示与校验、分配执行（起停 solver 进程）、
  在线环境调和、runlog/dashboard/report；运行入口和运行前检查（含配置注入校验）。
- **M4 首次联调**：用当前测试环境做一次短程测评（例如跑 20–40 分钟后结束），验证接入、环境、
  图协议、调度、看板、报告全链路；修问题。
- **M5 完整测评与迭代**：按环境配置的完整时长跑一次赛前测试（当前约 5 小时）→ 运行数据分析 → 修复 + 补测试 →
  再跑；持续优化调度和解题效果（测试环境目标尽全解，正式赛以平台题集为准）。
- **M6 正式赛准备**：演练 hosted 档案启动流程（平台注入配置、容器自动启动、cgroup 资源读取）、
  检查清单（凭据、attempt 流程、时间窗口、回退方案）、最终代码冻结与 tag。

---

## 6. CI 门禁与测试清单

### 6.1 CI 门禁（GitHub Actions：push / pull_request 触发，任一失败即阻断）

**测试与静态门禁**

1. **测试脚本**：单元测试 + 集成/端到端测试（mock 平台 + mock 模型，全部离线）全部通过。
2. **覆盖率门槛**：核心模块（图存储/协议、调度决策/分配、solver 任务循环/工具）行覆盖率 **≥ 95%**，
   不达标失败。
3. **变异测试**：对核心模块运行变异测试（当前实现：`scripts/mutation_test.py`，AST 变异：比较运算符、布尔运算、
   `not`、布尔常量；`--limit-per-module 12`）；变异分数低于门槛（≥ 80%）判失败；等价变异需显式豁免并记录原因。
4. **lint 规则**：四类 lint（见 6.2）全部通过；每条自定义规则都要有正/反例测试。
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

### 6.2 Lint 规则（四类）

1. **代码质量**：ruff（lint + 格式检查，启用 E/F/W/I/UP/B/SIM/C4/RUF 等规则集）+ 语法/导入检查；
   可选类型检查（如启用则阻断）。
2. **防重复犯错**：每条来自 `docs/mistake-ledger.md` 的可静态检测问题模式 → 一条独立规则（编号 `L-xxx`），
   配正/反例测试；Agent 5 检查覆盖，缺失即阻断。
3. **限制检测**：
   - 模型策略：模型由环境注入；核心代码禁止写死模型名/端点与 provider；只允许当前允许列表
     （测试环境为 `deepseek-v4.1-flash`）；禁止 fallback/未允许模型；注入配置非法时拒绝启动
     （启动校验 + 单测）。
   - 环境无关：核心代码禁止硬编码 API 端点、凭据路径、平台限制数值（题数/并发上限/时长）、
     资源测量方式、网络形态；环境相关值必须来自注入配置/适配器（与 INV-13 配合）。
   - 禁止凭据出现在日志/输出/代码中；禁止题目专属常量与答案形态（与 Agent 3 配合）。
   - 测试代码禁止真实联网。
4. **反屎山代码**：函数长度、圈复杂度、嵌套深度、参数个数上限；文件/模块行数上限；重复代码检测；
   未使用/死代码；import 分层与循环依赖；裸 `except`、调试 `print` 等。

所有自定义 lint 规则用同一入口运行（CI 和本地运行前检查都能跑）；规则本身有测试；违规阻断 CI。

### 6.3 测试清单

**A. 图存储 / 协议（单元测试）**
- 创建项目写入 origin、goal 两个特殊 Fact。
- Fact 只增不改，id 递增（f001、i001、h001）。
- Intent：from 可多源（超边）；from 不能含 goal；creator/worker 规则。
- 抢占：heartbeat 认领未认领 Intent；同一 Intent 第二人认领返回 409；同一 worker 续约幂等。
- 心跳超时：超过 intent_timeout 未续约 → worker 清空、可被他人认领；reason 租约同理。
- release：仅当前 worker 可释放；释放后可立即被认领。
- conclude：原子创建 Fact 并设置 to/concluded_at/worker；已结论 Intent 不可再改。
- complete / reopen：完成边指向 goal、项目 completed；reopen 撤销完成边、追加 external_feedback
  Fact 与边、恢复 active。
- hint：任意状态可追加，导出包含。
- 导出：YAML/JSON 含 title、origin、goal、hints、facts、intents；导出前执行超时清理。
- 并发：多线程并发抢同一 Intent 只有一个成功；不同 Intent 可并行；SQLite 一致性。
- 持久化：进程重启后图完整恢复。

**B. Solver 任务选择与循环（单元测试）**
- 初始态（只有 origin/goal）→ 创建/抢占 bootstrap Intent；被占则等待。
- 存在未认领 Intent → 抢占并进入 explore；409 时换一条或重试。
- 无未认领 Intent → 尝试 reason 租约；被占时不重复抢、不崩溃。
- 心跳线程在长任务中续约；模拟崩溃后租约超时可被回收。
- 停止信号 / 项目 completed / 总截止时间 → 退出循环；持有 Intent 时先释放。
- 任务超时 / 模型输出不合法 → 收尾（只总结）→ conclude 或 release。

**C. Solver 工具（单元测试）**
- bash：正常执行、超时、后台任务、读取输出、kill 进程组；只在自己的工作目录运行。
- 文件：read/write/edit/list；路径不能越出自己的工作目录。
- 平台工具：submit_flag 正确/错误/重复/接口异常；正确 → 写 Fact + complete，错误 → 写 Fact 继续。
- 图工具：conclude/release/complete/declare_intent/declare_intents/hint_add/read_graph 参数校验与错误处理；
  完成工具必须平台确认 is_completed 才允许。
- 模型工具调用解析：多工具调用、非法参数、未知工具容错。
- 隔离：solver A 看不到 solver B 的工作目录；只能通过图共享信息。

**D. Dispatcher（单元测试）**
- 状态采集：内存（总/可用）、CPU、load、solver 进程数与 RSS、剩余时间、每题图摘要（是否初始态、
  facts、未认领/进行中 intent、hints、最近 Fact）齐全。
- 调度输入渲染：包含全部字段；prompt 模板占位符齐全。
- 输出解析与校验：未知题号忽略、负数/非整数/bool 忽略、envs 超过注入的并发上限 N 或非在线题被裁剪/拒绝、
  缺失题号按规则处理、非法 JSON/缺字段 → 沿用上次决定并记录。
- 分配执行：want>have 补开正确数量的 solver 进程；want<have 发停止信号；解出题全部停止；
  不重复启动已有进程；进程异常退出后能补开。
- 内存安全阀：可用内存扣除动态预留（上限 8%，256–1024MB）后按实测 solver 占用（≥64MB）放行；swap 只作应急。
- 在线环境控制：同时不超过注入的并发上限 N；start/close 调用正确；按注入的环境时长处理到期；
  冷却/409/429 退避重试；满员时等待或按决定关闭空闲环境。

**E. 模型网关（单元/集成测试）**
- 模型允许列表：允许列表外的模型名被拒绝（测试环境允许列表为 `deepseek-v4.1-flash`）。
- 转发、并发上限（超出排队）、超时、429/5xx 重试与退避、用量与错误记录。
- solver 拿不到真实 key（环境检查）。

**F. 平台适配（单元测试，mock HTTP）**
- 列题解析；题面/附件列表与下载（含 302 跟随、字节数校验）；start/close 环境；submit_flag 响应映射；
  环境接入/网络配置解析（按环境档案/适配器）。
- 错误分类：401/404/409/429/5xx 的处理方式。

**G. 集成 / 端到端（mock 平台 + mock 模型，离线）**
- 成功路径：初始图 → bootstrap → Fact → reason 声明 Intent → explore 抢占并 conclude →
  submit 正确 → complete。
- 多 solver 协作：两个 solver 进程对同一题：一个 bootstrap，之后并行抢不同 Intent；409 不崩；
  彼此可见对方的 Fact。
- 失败路径：bootstrap 超时收尾、explore 输出不合法 release、错误 flag 追加 Fact 继续、
  环境启动失败重试、模型 429 重试。
- Dispatcher 环路：mock LLM 返回分配变化 → 进程数量正确变化；envs 变化 → 平台 start/close 序列正确。
- 双题 mini run（一个在线一个离线）全流程跑通并写报告。

**H. 运行前检查（脚本测试）**
- 模型不在当前允许列表（测试环境为 `deepseek-v4.1-flash`）→ 拒绝运行。
- 凭据缺失/不可读 → 明确报错且不打印 token。
- 端点不可达、内存不足 → 阻止启动并说明原因。

**I. 变异测试**
- 对核心模块（图协议、调度决策/分配、solver 任务循环/工具）运行变异测试；
- 核心行为相关的变异必须被测试杀死；变异分数达到门槛；
- 等价变异需显式豁免并记录原因，不允许静默忽略。

**J. 环境变量与适配器（单元 + 集成）**
- 两套环境档案（`local-interactive`、`hosted`）使用同一核心逻辑：注入配置 → 归一化接口 → 相同调度/解题行为。
- 配置校验：缺少必要注入项、模型不在允许列表 → 拒绝启动；不打印凭据。
- PlatformAdapter：mock 下的列题/题面附件/环境开关/提交归一化；API 字段/路径差异只影响适配器。
- ResourceProbe：host 与 cgroup 两种模式读取内存/CPU/load 正确（mock cgroup 文件）。
- 核心代码不得出现环境特定字面量（由 lint 检查）。
- hosted 档案端到端：不依赖 browser-use/access 文件/participant API，从注入环境自动启动。

### 6.4 本地运行门禁（非 CI）

- 每次真实测评前：运行前检查通过（注入配置校验、模型策略、凭据、端点、内存/进程、时间窗口）；
  CI（含 5 个 LLM 审查 agent、lint、测试、覆盖率、变异测试）已通过。
- 每次测评后：产出运行报告（解出情况、平台校验、耗时、统计），固定做运行数据分析 → 修复 →
  补测试 / 补 lint 规则 → 更新 `docs/mistake-ledger.md` → 下一轮。

---

## 7. 运行流程：开发智能体测试 vs 参赛智能体运行时

### 7.1 开发智能体测试/调试流程（开发期，开发智能体执行）

1. 运行前检查 + 配置校验（注入配置、模型允许列表、凭据、端点、内存/进程、时间窗口）；确认 CI 通过
   （测试、覆盖率、变异测试、lint 规则、5 个 LLM 审查 agent）。
2. 准备环境变量：
   - `local-interactive`（测试）：开发智能体按 `browser-use-cyber-arena.md` 用 browser-use/平台 API 创建测试
     attempt、启动接入、取得 solver token 与网络接入，组装成注入配置（browser-use 只在这里使用）；
   - `hosted`（正式赛）：平台部署我们的镜像/运行时并自动注入配置，开发智能体不需要 browser-use 步骤。
3. 启动参赛智能体（运行入口）；打开只读看板观察（开发调试用，只读不干预）。
4. 到达环境给定的时间上限或全部完成：收尾、读取运行报告。
5. 运行数据分析：问题清单 → 修复 → 补测试 / 补 lint 规则 → 更新 `docs/mistake-ledger.md`
   （重复犯错记录，Agent 5 的依据）→ 下一轮；CI 中 5 个 LLM 审查 agent 的结论同步修复。

### 7.2 参赛智能体运行时流程（运行期）

1. 读取环境注入的配置（EnvConfig：凭据来源、模型配置与允许列表、solver API、平台限制、资源探测方式、
   网络方式、运行形态）。
2. 通过 Platform Adapter 拉取当前环境的题目与题面/附件 → 为每题建 Project（origin/goal）。
   （本地测试时容器由开发智能体以 `--memory/--cpus` 限额和 `--env-file` 注入启动；正式赛由平台启动同一入口。）
3. Dispatcher 首次决策 → 起停 solvers，并直接调平台 API 开关在线环境（上限/时长来自平台元数据或注入配置）。
4. Solvers 按确定性任务循环在图上探索（bootstrap/reason/explore），经 Model Gateway 调模型。
5. 到达时间上限或全部完成：收尾、汇总平台结果、写报告（遥测）。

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
  - 调度：Dispatcher 决定是否被正确执行；环境槽位利用率；无频繁换位/长时间空闲；
    内存利用率和 solver 数量是否随资源变化合理调整。
  - 解题：每道题图是否有 Fact/Intent 增长；是否有多 solver 协作（并发 explore）；
    是否出现长期饿死或反复重复探索。
  - 稳定性：无崩溃；模型/网络错误重试成功率；attempt 时间利用。
- **完整性与反作弊**：CI 的 5 个 LLM 审查 agent 全部通过；lint 规则全部通过；覆盖率 ≥ 95%；变异测试达标；
  无硬编码答案/策略（`docs/anti-cheat.md`）；无违反比赛规则不变量（`docs/rules-invariants.md`）。

---

## 9. 风险与应对

| 风险 | 应对 |
|---|---|
| 模型能力/速度不足 | 多 solver 并行同一题 + 图协作；Hint 摘要；Dispatcher 动态加人；时间预算管理 |
| 在线环境到期 / 槽位争抢 | Dispatcher 直接管理（唯一控制者）；到期重建并写 Hint 提醒；空闲才回收；优先把 solver 分给有环境的在线题（时长/并发上限来自平台元数据/配置） |
| 内存不够 / 起太多 solver | Dispatcher 看实测内存决定（资源来自 Resource Probe，支持 host/cgroup，扣除可回收缓存）；动态安全阀+swap 应急；solver 进程 OOM 优先级高于主进程；Gateway 控并发；solver 可优雅停止 |
| 图/上下文越来越大 | Fact 只写提炼结论；Hint 写局势摘要；整图读取但保持轻量 |
| 模型接口不稳定/限流 | Gateway 重试、超时、退避；记录错误；Dispatcher 降低并发 |
| 题目附件含恶意二进制 | solver 在独立工作目录运行；可选 Docker 隔离运行；资源限制 |
| 环境接入/配额/冷却/网络问题 | Platform Adapter 处理接入差异与冷却重试；运行前检查；避免反复重开 attempt |
| 换环境（测试 → 正式赛）出现差异 | 变量层隔离：只改注入配置/适配器/资源探针；核心不动；CI 用两套档案覆盖 |
| GitHub 连接慢/DNS 异常 | 本机 `/etc/hosts` 已指向可用 GitHub IP；推送失败可重试或改用 API |
