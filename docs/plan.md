# 项目完整计划（v1）

**项目：** Real World CTF × Agent Challenge（智能体挑战赛）自动解题智能体
**当前阶段：** 赛前测试（平台提供的 10 题测试环境）验证与迭代；目标为正式赛做准备。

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

---

## 1. 背景、目标与约束

- **比赛**：Real World CTF × Agent Challenge。平台赛前测试提供 10 道题、一次 attempt 5 小时、
  同时最多 3 个在线环境、单题环境约 30 分钟上限、可重复发起。
- **目标**：在赛前测试环境里把 10 道题尽可能多地解出来（最终目标是 10/10），验证并优化这套智能体，
  为正式赛（1 次 attempt、5 小时）做好准备。
- **硬约束**：
  - 模型只用 `deepseek-v4.1-flash-eco`（OpenAI 兼容接口 `https://amr-link.open-design.ai/v1`）。
  - 全程无人值守，attempt 开始后不人工干预。
  - 不作弊：不预写答案、不放与具体题目有关的提示、不硬编码解题策略；所有解法和结论由 solver
    读题 + 工具执行 + 图上的推理产生。
  - 不攻击平台本身，不跨队共享。
  - 只共享 Online Environment 和 Challenge Graph；其余文件在各 solver 自己的目录。
  - 整个项目用 GitHub 管理（代码、文档、CI workflow）。

---

## 2. 系统架构

```
                     +-------------------------------------+
                     |          Dispatcher (LLM)           |
                     |  唯一；看清整个 attempt 的状态       |
                     |  决定：打开哪些在线环境、每题几个    |
                     |  solver（+ 可写 Hint）              |
                     +------+----------------------+-------+
                            | 启动/停止 solver     | 环境期望集合
               +------------v----------+   +-------v-------------+
               |  Solver 进程（多个）   |   |  EnvManager          |
               |  每题 N 个，抢占式     |   |  3 个槽位、按需启动  |
               |  bootstrap/reason/    |   |  30 分钟上限、冷却、 |
               |  explore 任务循环     |   |  本地转发（SOCKS5）  |
               +----+-------------+----+   +-------+-------------+
                    |             |            |
       读写图 API   |             | bash/文件  | 隧道访问靶机
                    v             v            v
             +--------------+  +--------------------+  +-------------------+
             | Graph Store  |  | 各自工作目录        |  | Cyber Arena 平台  |
             | SQLite+HTTP  |  | (不共享)            |  | solver API/SOCKS5 |
             +--------------+  +--------------------+  +-------------------+
```

补充组件：

- **Model Gateway**（Dispatcher 进程内）：本地 OpenAI 兼容端点，solver 的模型请求全部发到这里；
  Gateway 持有真实模型 key，转发到 `deepseek-v4.1-flash-eco`，统一做并发限制、重试、超时、用量记录。
  solver 进程拿不到 key。
- **Platform Adapter**：封装 Cyber Arena 的 solver API（列题、题面/附件、start 环境、submit flag）
  和 attempt access（SOCKS5）。尝试的创建/「启动接入」/取 Agent 凭据沿用 `browser-use` 文档的流程。
- **Dashboard / Telemetry / Audit**：本地看板、运行日志、报告、作弊审计。

---

## 3. 各组件详细设计

### 3.1 Dispatcher（调度者，全局唯一，LLM 决策）

**职责**

1. 维护整个 attempt 的全局视野：资源、在线环境、每道题的图状态和 solver 情况。
2. 决定**打开哪些在线环境**（最多 3 个）。
3. 决定**每道题分配几个 solver**（以及总数），最大程度利用内存资源。
4. 把决定通过程序落到运行时：启动/停止 solver 进程、启动/关闭环境。
5. 可以写 Hint（例如环境重建提醒、局势摘要）。

**它能看到的信息（每次决策时实时采集）**

- 资源：总内存 / 可用内存、CPU 数、load、当前 solver 进程数及各自 RSS、已用时间 / 剩余时间。
- 平台/环境：每个在线题的环境状态（idle/starting/ready/expired）、启动时间、已运行时长、是否接近
  30 分钟上限、换位冷却情况。
- 每道题：题号、标题、类别、在线/离线、平台状态（是否已解出/分值）、图状态（是否初始态、facts 数、
  open intents 数（未认领/进行中）、hints 数、最近几条 Fact 摘要）、当前 solver 数、最近活动。

**它的输出（严格 JSON）**

```json
{
  "solvers": {"<challenge_code>": 2, "...": 1},
  "envs": ["<online_challenge_code>", "...最多 3 个"],
  "reason": "一句话理由"
}
```

**程序侧的校验与兜底**

- 只认认识的题号、非负整数；`envs` 只接受在线题且最多 3 个；不合法部分忽略，整份解析失败就沿用上次决定。
- 内存安全阀：可用内存低于留底值时不放新 solver；模型并发由 Gateway 限制。
- 环境：平台冷却 / 409 / 429 交给 EnvManager 重试和排队。
- 定时决策间隔默认 60–90 秒；遇到「题解出、环境失败/到期、solver 异常退出」等事件立即重评。

**分派的执行**

- 某题 `want > have`：为这道题补开新的 solver 进程；
- `want < have`：给多出来的 solver 发停止信号（在当前一次工具动作结束后优雅退出；若正持有 Intent，
  先释放或尽量 conclude 再退出）；
- 已解出的题：所有 solver 结束；未解出的题继续循环。

### 3.2 Solver（解题者，可多个进程，抢占式）

**形态**：每个 solver 是一个独立进程，有自己的工作目录（`runs/<run>/work/<challenge>/lane-<k>/`），
使用 `deepseek-v4.1-flash-eco`（经 Model Gateway）和一套工具，循环执行图上的任务。

**确定性任务循环（规则，不看心情）**

```
循环：
  读取该题的图状态（GET project）
  如果项目已 completed / 收到停止信号 / 到总截止时间：退出

  1) 初始态（facts 只有 origin、goal，无普通 intent）：
     确保保留的 bootstrap Intent 存在（from=[origin], description="bootstrap",
     creator="dispatcher.bootstrap"）
     用 heartbeat 抢占它（worker=self）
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
- 任务结束按结果写回图：conclude（产生 Fact + 关闭 Intent）、release（失败/放弃）、
  complete（满足 goal）、hint_add。

**三类任务（参考 Cairn）**

| 任务 | 触发 | 输入 | 结束动作 |
|---|---|---|---|
| **bootstrap** | 初始态，抢到保留 bootstrap Intent | origin、goal、hints | 解出时 `conclude(fact)` + `complete`；没解出/超时 → 收尾阶段 `conclude(关键发现 Fact)` 或 `release` |
| **explore** | 抢到一条未认领 Intent | 整张图快照 + intent_id + description | `conclude(客观结论 Fact)`（失败也要写客观结论，如「试了 X 未发现 Y」）；硬失败 → `release` |
| **reason** | 抢到项目级 reason 租约，且没有可认领 Intent | 整张图快照 + fact_ids + open_intents | `complete(from, desc)` 或 `declare_intent(from, desc)`（提出新 Intent）或 `noop`；然后 release 租约 |

**任务内的 OODA 循环**

- Observe：每个任务开始都读整张图（YAML 快照）。
- Orient / Decide / Act：模型自主用工具执行（无固定流程）。
- 结束时用任务约定的最终工具写回结果。

**工具集**

- `bash`（后台任务、超时、输出读取、杀进程）——在 solver 自己的工作目录执行。
- 文件：`read_file`、`write_file`、`edit_file`、`list_dir`。
- 网络：访问在线靶机通过 EnvManager 提供的本地转发端口 / SOCKS5；可先查询 `env_info`（环境状态、epoch）。
- 平台：`submit_flag(flag)`（平台校验并返回结果）；读取题面/附件（每个 solver 启动时工作目录里已有
  自己的一份题面与附件副本）。
- 图：`read_graph`、`hint_add`、任务收尾工具 `conclude` / `release` / `complete` / `declare_intent`。
- 严格禁止：预写答案、按题号写死的策略；所有结论必须来自工具执行或图上的信息。

**完成判定与多 Flag**

- 只有平台 `submit_flag` 返回正确才算解出。正确 → 把「flag 已通过平台校验」写成 Fact 并 `complete`；
  错误 → 写一条 Fact「flag X 被平台拒绝」（类似 reopen 的纠错信息），继续探索。
- 若题目有多个 flag：goal 写成「拿到并让平台确认全部 flag」；全部确认才 complete（实现时按平台返回的
  题面说明确认）。

**时间与停止**

- 每个任务有超时（初值：reason 180s、bootstrap 900s、explore 900s、收尾 180s，可调）。
- 任务超时/模型输出不合法：进入收尾（用同一会话再要一次「只总结已知」），仍失败就 release。
- 总时间接近 5 小时：停止接新任务，尽量把未结论的工作 conclude 成 Fact。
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
| 创建项目 | 写入 origin、goal 两个特殊 Fact |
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

### 3.4 EnvManager（在线环境管理，Dispatcher 的一部分）

- 自己管理 3 个在线环境槽位（平台限制），唯一负责调用平台 start/close 环境，避免并发抢位。
- 状态机：`idle → starting → ready → expired/closing → idle`；记录每个环境启动时间、地址、epoch（重建次数）、
  最近活动时间、等待队列。
- 按 Dispatcher 的 `envs` 期望集合调和：需要的启动，不需要的关闭；新请求遇到满员时排队等待。
- 30 分钟环境到期/连接失败：关闭、重新启动（新 epoch），并让 solver 知道环境已重建（`env_info` 返回
  epoch，工具输出提示「环境已重建，靶机状态可能已重置」）。
- 本地转发（LocalForwarder）：每个在线题一个本地端口（如 `127.0.0.1:20000+i`）；solver 连接时按需
  `ensure(code)` 再经 attempt 的 SOCKS5 转到平台靶机 `container_addr`；连接成功后记活动。
- 空闲回收：只在需要腾槽位且该环境空闲足够久（默认 600s）且无在途连接时才回收；不按热度抢占。
- 平台冷却 / 409 / 429：退避重试，不把瞬时失败当故障。

### 3.5 平台接入与 Attempt 生命周期

- **创建 attempt**（每个测评一次）：用 Participant API（Bearer `~/.cyber-arena-token`）创建/复用
  interactive 参赛者 → 创建 attempt（赛前测试配额约 99 次，同比赛同时只能有一个进行中的 attempt）。
- **启动接入**：用 `browser-use` 在控制台点「启动接入」，约 1 分钟后 `GET /v1/attempts/{id}/access`
  拿到 SOCKS5 端点/账号（保存到 0600 文件，不进仓库）。
- **solver token**：控制台「Agent 凭据」里的 `st_...`（0600 保存）。
- **solver API**：`https://cyber-arena.chaitin.cn/openapi/v1`，解析题单/题面/附件/环境/提交。
- 所有凭据只放 `/root` 或仓库外的 `secrets/`（`.gitignore`），绝不进 Git。

### 3.6 可观测性

- `runs/<run-id>/runlog.jsonl`：统一事件日志（时间、challenge、lane、事件类型、内容）。
- `runs/<run-id>/dispatcher.json`：最近一次调度决定（时间、solvers、envs、理由）。
- `runs/<run-id>/env-state.json`：环境状态快照。
- `runs/<run-id>/work/<challenge>/lane-<k>/`：各 solver 工作目录（题面/附件副本、自己的文件）。
- `runs/<run-id>/report.json`：运行结束报告（解出情况、平台校验结果、耗时、统计）。
- 本地看板（`scripts/dashboard.py`，只读）：调度决定与理由、每道题的图状态/环境/solver、资源与时间线。
- 统计指标：任务数、模型调用次数/耗时/错误、solver 内存、环境启动/回收次数、等待时间。

### 3.7 完整性 / 反作弊

- 仓库里没有具体题目的答案、提示或按题号写死的策略；prompts 只描述通用方法。
- 每次运行后跑 `scripts/audit.py`：
  - 静态扫描仓库（flag 形态、硬编码题号策略、密钥）；
  - 运行溯源：所有 Fact 是否来自 solver 工具动作 / 平台返回；没有预置答案；
  - 模型策略：只允许 `deepseek-v4.1-flash-eco`。
- 测评后的固定流程：**作弊审计 → 运行数据分析（找问题）→ 修复并补测试/规则 → 下一轮测评**。

---

## 4. 仓库结构与 GitHub 管理

```
rwctf-agent/
  README.md
  docs/
    glossary.md          # 术语表（已建）
    plan.md              # 本文件
    architecture.md      # 架构细节（实现时细化）
    platform.md          # 平台 API / 凭据 / attempt 流程
  browser-use-cyber-arena.md
  arena/
    config.py            # 配置、模型策略（只允许 deepseek-v4.1-flash-eco）
    platform.py          # Cyber Arena solver API 客户端 + SOCKS5 访问
    model_gateway.py     # 本地模型网关（转发 + 并发 + 重试 + 统计）
    graph/
      models.py          # Project/Fact/Intent/Hint 数据模型
      store.py           # SQLite 持久化 + 原子协议操作
      server.py          # 本地 HTTP API
      client.py          # solver 用图客户端
      export.py          # YAML/JSON 导出
    dispatcher/
      state.py           # 采集全局状态（资源/环境/图/solver）
      llm.py             # 调度提示词、JSON 解析与校验
      allocator.py       # 执行分配：启动/停止 solver 进程、环境期望
      env_manager.py     # 3 槽位环境管理 + LocalForwarder
    solver/
      worker.py          # solver 进程主循环（抢占 + 任务选择）
      tasks.py           # bootstrap / reason / explore 任务执行与收尾
      prompts.py         # prompt 模板
      tools.py           # bash/文件/网络/平台/图 工具
  prompts/               # 可审阅的 markdown prompt（通用，不含题目提示）
  scripts/
    run_attempt.py       # 主入口：一次测评（启动服务、Dispatcher、solvers、dashboard）
    setup_attempt.py     # 创建 attempt / 启动接入 / 取 token（API + browser-use）
    dashboard.py         # 本地看板（只读）
    audit.py             # 作弊审计 / 溯源检查
    preflight.py         # 运行前检查（模型策略、凭据、端点、内存、时间窗口）
  tests/                 # 单元 + 集成（mock 平台/mock 模型，不联网）
  .github/workflows/
    ci.yml               # push/PR：ruff + pytest + 静态审计
    smoke.yml            # 简单 smoke（保留）
  Dockerfile             # 可选：隔离运行环境（solver 进程在容器内）
  pyproject.toml
  .gitignore             # secrets/, runs/, *.db, 日志, 本地配置
```

**GitHub 管理方式**

- 所有代码/文档/测试/CI 在 `Zephyr236/rwctf-agent`，`main` 分支始终 CI 通过；较大改动走分支/PR 也可以，
  直接提交到 main 时同样必须 CI 通过。
- Actions：
  - `ci.yml`：push / PR 触发，安装依赖 → `ruff` 静态检查 → `pytest`（全部离线 mock 测试）→
    静态完整性/密钥扫描（不允许出现真实凭据、硬编码 flag 等）。
  - `smoke.yml`：保留的基础 smoke（打印环境/检查仓库结构）。
  - 选做（后续）：`live-smoke.yml`（手动触发，用仓库 Secrets 里的模型/平台凭据 ping 模型端点、
    列平台题单，验证连通性；需要时再配）。
- 密钥不进仓库；本地凭据放 `/root`（`~/.cyber-arena-token`、`~/.arena-model-current`），attempt 临时凭据
  放 `secrets/` 且被 `.gitignore` 忽略。

---

## 5. 开发里程碑

- **M0 脚手架（进行中）**：仓库结构、术语表、计划、CI workflow、依赖配置。
- **M1 基础设施**：Graph Store（SQLite + HTTP + 协议语义 + 导出）+ 完整单测；Config/模型策略；
  Model Gateway；Platform Adapter（列题/题面/附件/环境/提交/SOCKS5）；EnvManager（槽位/转发/冷却）。
- **M2 Solver**：任务循环（bootstrap/reason/explore）、heartbeat 续约、收尾/release、工具集（bash/文件/
  网络/平台/图）、工作目录与题面附件副本；mock 模型下的端到端测试。
- **M3 Dispatcher + 运行入口**：状态采集、LLM 调度提示与校验、分配执行（起停 solver 进程）、
  环境期望调和、runlog/dashboard/report；run_attempt / preflight / audit。
- **M4 首次联调**：用真实平台做一次短程测评（例如跑 20–40 分钟后结束），验证接入、环境、
  图协议、调度、看板、报告全链路；修问题。
- **M5 完整测评与迭代**：5 小时完整跑一次赛前测试 → 作弊审计 + 数据分析 → 修复 + 补测试 → 再跑；
  持续优化调度和解题效果（目标 10/10）。
- **M6 正式赛准备**：演练检查清单（凭据、attempt 流程、时间窗口、回退方案）、最终代码冻结与 tag。

---

## 6. 测试与质量门

- 单元测试（不联网）：
  - 图协议：声明/认领/冲突 409/心跳超时/释放/结论原子性/complete/reopen/hint/导出。
  - 任务选择规则：初始态 → bootstrap；未认领 Intent → explore；无 Intent → reason 租约竞争。
  - Dispatcher：状态渲染、JSON 解析/校验（未知题号、负数、envs 超限 → 忽略/回退）、分配调和
    （起停数量正确）。
  - EnvManager：3 槽位限制、按需启动、冷却重试、空闲回收、转发连接失败处理、epoch 递增。
  - Solver 工具：bash 超时/后台、文件读写、submit_flag 结果处理、超时收尾。
- 集成测试：假平台 + 假模型，跑通「初始图 → bootstrap → facts → reason → intent → explore →
  submit 正确 → complete」全流程；以及超时、409、环境重建等异常路径。
- 每次运行前 `preflight.py`：模型策略、凭据存在（不打印）、端点可达、内存/进程检查、无重复 attempt。
- 每次运行后 `audit.py` + 报告；CI 里也跑静态审计。

---

## 7. 一次测评的运行流程（操作手册梗概）

1. `preflight.py` 检查环境与凭据（模型仅 `deepseek-v4.1-flash-eco`）。
2. 创建/启动 attempt（`setup_attempt.py` + browser-use「启动接入」），拿 access 与 solver token
   保存到 0600 文件。
3. 启动 `run_attempt.py --window <分钟>`：
   - 起 Graph Store、Model Gateway、EnvManager；
   - 拉取 10 题题面/附件 → 为每题建 Project（origin/goal）；
   - Dispatcher 首次决策 → 启动 solvers、开环境；
   - 打开 dashboard 观察（只读，不干预）。
4. 到时间或全部完成：收尾、汇总平台结果、写 `report.json`。
5. 运行 `audit.py` → 分析报告（问题清单 → 修复 → 补测试 → 下一轮）。

---

## 8. 验收指标

- **结果指标**：赛前测试解出题数 / 10；平台确认的 flag 数；越接近 10/10 越好。
- **过程指标**：
  - 调度：Dispatcher 决定是否被正确执行；环境槽位利用率；无频繁换位/长时间空闲；
    内存利用率和 solver 数量是否随资源变化合理调整。
  - 解题：每道题图是否有 Fact/Intent 增长；是否有多 solver 协作（并发 explore）；
    是否出现长期饿死或反复重复探索。
  - 稳定性：无崩溃；模型/网络错误重试成功率；attempt 时间利用。
- **完整性指标**：audit 通过；无硬编码答案/题目提示；模型只用允许的模型。

---

## 9. 风险与应对

| 风险 | 应对 |
|---|---|
| 模型能力/速度不足（eco） | 多 solver 并行同一题 + 图协作；Hint 摘要；Dispatcher 动态加人；时间预算管理 |
| 在线环境 30 分钟到期 / 槽位争抢 | EnvManager 统一管理；到期重建 + epoch 通知；空闲才回收；Dispatcher 只给有 env 的在线题派人 |
| 内存不够 / 起太多 solver | Dispatcher 看实测内存决定；安全留底；Gateway 控并发；solver 可优雅停止 |
| 图/上下文越来越大 | Fact 只写提炼结论；Hint 写局势摘要；整图读取但保持轻量 |
| 模型接口不稳定/限流 | Gateway 重试、超时、退避；记录错误；Dispatcher 降低并发 |
| 题目附件含恶意二进制 | solver 在独立工作目录运行；可选 Docker 隔离运行；资源限制 |
| attempt 配额/冷却/网络问题 | setup 脚本处理冷却重试；preflight；避免反复重开 attempt |
| GitHub 连接慢/DNS 异常 | 本机 `/etc/hosts` 已指向可用 GitHub IP；推送失败可重试或改用 API |
