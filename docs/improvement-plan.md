# 测评分析与改进计划（ctr-2 及后续验证）

本文件基于 2026-12-16 `ctr-2` 容器内测评（attempt `01a27d12-5169-708d-bdf6-300961c6a4be`，
60 分钟窗口，5GB 内存 + 1GB swap，4 核）的数据，给出问题分析、改进策略与验证实验设计。
原始观察记录见 `docs/observations.md`（OBS-ctr2-01…10）。

## 1. 基线与结论

- 平台确认真实解出：**1/10**（渗透测试 01，1200 分，04:43 UTC 提交成功）。
- 图上 completed 2 个：含误标的逆向工程 01（未提交 flag，平台 `is_completed=False`）。
- 结论不是模型没干活：60 分钟网关完成 2392 次请求、消耗 5766 万 tokens；问题在于**有效并行和
  迭代速度**被图串行、900 秒任务超时、环境频繁失联、误完成和固定 8 并发网关限制叠加。

| 指标 | ctr-2 实测 |
|---|---:|
| 平台确认解出 | 1/10（1200 分） |
| 图 completed | 2（1 真 1 误标） |
| 新 Fact / 总 Fact | 19 / 39 |
| Intent 总数 / 已结论 / 未结论 | 26 / 21 / 5 |
| 已结论 Intent 中耗时 ≥890 秒 | 18/21（86%） |
| 唯一自然快速解出 | 渗透测试 01 第 2 轮 121 秒 |
| bootstrap 耗时（多数题） | 921–959 秒（1 次 2052 秒） |
| 每题不同 worker 数 | 多数 1 个，最多 3 个 |
| solver 启动次数 / 最大同时活跃 | 118 / 59 |
| env 启动：Dispatcher vs solver 触发 | 6 vs **25** |
| env 停止原因 | expired 2、not desired 2、shutdown 2 |
| Fact 提到 409/失联/stopped 的题 | **7/10** |
| Dispatcher 决策 / 沿用旧分配 / 超时日志 | 33 / 2 / 3 |
| 网关请求 / 完成 / 错误 / 重试 | 2409 / 2392 / 0 / 24 |
| 网关 tokens | 57,661,308（prompt 54,945,518 + completion 2,715,790） |
| 内存安全阀 spawn_blocked | 15 次（想开 72–87，卡在 59） |
| 结束资源 | 可用 5009.5MB/5120MB，swap 0，OOM 0，load 0.55 |

## 2. 改进策略（按优先级）

### P0-1 完成判定必须由平台确认（对应 OBS-ctr2-01 / M-001）

- **证据**：逆向工程 01 在 04:35 无 flag 提交却被 reason 调用 `complete_project` 标为 completed；
  完成边文字自述“尚未解出 flag”，平台 `is_completed=False`；之后 40 多分钟无 solver；报告 solved=2
  与平台 1/10 不一致。
- **改动**：
  - `complete_project` 与 `conclude_fact(complete_from=…)` 执行前，经 runner 侧平台代理查询平台
    `is_completed`（或 `correct_flag_count == flag_count`），未确认则拒绝并把错误返回模型；
  - Dispatcher 的 solved 集合、report.json 的 solved 统计都以平台确认状态为准。
- **验证**：新增单测（平台未确认时完成工具拒绝、确认后允许）；下一轮观测「误完成 0、图上 completed
  数 == 平台 is_completed 数、报告 solved == 平台解出数」。

### P0-2 图并行化：reason 一次产出多条独立 Intent（对应 OBS-ctr2-09 / M-005）

- **证据**：每题任何时刻最多 1 条未结论 Intent；05:01 全图只有 4 条 open/working Intent 而 58 个
  solver；每题 worker 多数只有 1 个；26 条 Intent 中 18 条都耗到 900 秒超时。
- **改动**：
  - reason 一次生成 2–4 条彼此独立的 Intent（在线利用线/离线分析线/不同假设分支），允许多个
    solver 同时认领；
  - 允许 explore 过程中追加子 Intent，或空等 solver 触发新的 reason，缩短 reason 独占租约；
  - 调度状态与日志增加“每题 open/working Intent 数、当前真正执行任务的 worker 数”。
- **验证**：下一轮 60 分钟对比 ctr-2：平均每题同时 working Intent ≥2–3；Intent 总数 ≥50/60 分钟；
  “真正干活 solver / 活跃 solver”比例从约 7%（4/58）提高到 ≥30%；抽查新 Fact 质量（长度/证据），
  不允许为凑数写水 Fact。

### P0-3 缩短任务轮次，鼓励早结论（对应 M-007）

- **证据**：bootstrap 多数 921–959 秒（占 60 分钟窗口 25%）；21 条已结论 Intent 中 18 条 ≥890 秒
  超时截断；60 分钟每题只够 1–3 轮；唯一快速解出的渗透测试 01 第 2 轮仅 121 秒。
- **改动（先配置实验，再决定是否改代码默认值）**：
  - 实验 A：仅用环境变量把 `ARENA_BOOTSTRAP_TIMEOUT_S=180`、`ARENA_EXPLORE_TIMEOUT_S=300`、
    `ARENA_WRAP_TIMEOUT_S=60` 跑一轮，对比 ctr-2；
  - 提示词要求模型每验证一个具体结论/遇阻就调用 `conclude_fact` 落 Fact，不拖到超时；
  - 若缩短超时导致 Fact 质量下降，则取折中值（如 bootstrap 300s、explore 450s）。
- **验证**：已结论 Intent 中位耗时从约 915 秒降到 ≤300 秒；新 Fact ≥40 条/60 分钟；抽查 Fact
  质量；对比平台确认解出数。

### P1-1 环境控制：禁止 solver 启环境 + 环境粘性 + 核实时长（对应 OBS-ctr2-03/08 / M-002、M-003）

- **证据**：`env_start_by_solver` 25 次 vs Dispatcher 6 次；04:48:08 solver 启动不在 Dispatcher
  所选 3 个环境内的渗透测试 02；7/10 道题的 Fact 提到 409/失联/stopped；漏洞挖掘 02 已写 JSP 并
  编译成功，但容器随后 stopped、重启 409；综合渗透 01/02 靶机失联重来；环境 30 分钟到期后回收，
  04:50:37 未解出且仍有 6 个 solver 的漏洞挖掘 01 被换下。
- **改动**：
  1. 去掉 solver/proxy 的自动 `/start` 路径；环境启停只由 Dispatcher 控制，提交遇 not_started
     只返回错误；
  2. 环境粘性：未解出且仍有 working Intent 的题不允许 `not desired` 撤环境；解出/到期/长期无进展
     才更换；撤环境时同步处理该题 solver；
  3. 核实平台单题环境真实时长上限：可更长则调大 `ARENA_ENV_DURATION_S`；若平台硬限制 30 分钟，
     则到期前续期并给图写 Hint 提示环境已重建。
- **验证**：下一轮 `env_start_by_solver` 从 25 → **0**；未解出活跃题 `not desired` 停止 2 → **0**；
  409/失联 Fact 题数 7/10 → ≤2/10；观察漏洞挖掘 02 等曾因环境丢失失败的题能否推进。

### P1-2 内存安全阀修复（对应 OBS-ctr2-07 / M-004）

- **证据**：04:50:37 可用 4174MB、预留 409.6MB、每 solver 估算 64MB、active 59 时，安全阀按
  `409.6 + 64 × 60 = 4249.6 > 4174` 拒绝新增；`available` 已扣过现有 solver 实际占用，这里重复
  计算；64MB 估算约为实测 30MB 的 2 倍；同期 swap 0、OOM 0；`memory_view` 显示“可再加约 57 个”
  与实际被拦矛盾；全程 spawn_blocked 15 次。
- **改动**：新增一个 solver 只校验 `available - reserve >= per_solver`；`max_new_solvers` 按真实
  还能新增数量计算（扣除现有占用）；补回归测试。
- **验证**：单测覆盖 `active=59, available≈4.17GB` 时放行；下一轮无真实内存压力时
  `spawn_blocked=0`，OOM 0、swap 正常。

### P1-3 Dispatcher 优先通道 + 网关指标与实测并发（对应 OBS-ctr2-02/06 / M-006）

- **证据**：网关并发写死默认 8；59 个 solver 抢 8 个并发；Dispatcher 3 次超时日志、2/33 次沿用
  旧分配；平均每次请求约 2.3 万 prompt tokens，响应慢、排队重。
- **改动**：
  1. Dispatcher 状态显示网关并发上限、在途/排队数、近期延迟/错误率；
  2. Dispatcher 请求保留优先并发位（或优先队列），不被 solver 挤超时；
  3. 做一次上游并发基准（并发 4/8/12/16，使用接近真实的 ~20k token 请求），按吞吐/延迟/错误率
     选稳定并发，不再写死 8。
- **验证**：并发基准数据决定 max_concurrency；下一轮 Dispatcher timeout/reuse 3/2 → **0**；
  对比“有效轮次/分钟”和“每解出一道题消耗的 tokens”（ctr-2 为 5766 万/1 道）。

### P2 日志与稳定性（对应 OBS-ctr2-05/10 / M-008）

- **证据**：BrokenPipeError 日志 104 行；`dispatcher unexpected error: dictionary changed size during
  iteration` 1 次。
- **改动**：HTTP handler 对客户端断开静默；Dispatcher 循环记录完整 traceback，遍历共享字典前
  复制快照或加锁。
- **验证**：下一轮 BrokenPipe 0 行、dispatcher unexpected error 0 次。

## 3. 验证实验设计（避免一次改太多说不清因果）

| 实验 | 内容 | 对照 | 主要观测指标 | 判定 |
|---|---|---|---|---|
| A（纯配置） | 只覆盖超时：bootstrap 180s / explore 300s / wrap 60s | ctr-2 基线 | Intent 中位耗时、新 Fact 数/小时、平台解出数、Fact 质量抽查 | 中位耗时 ≤300s 且 Fact 数上升、质量不明显下降则采用；否则取折中 |
| B（正确性+环境+内存） | 平台确认完成、禁止 solver 启环境、环境粘性、内存阀修复 | 实验 A / ctr-2 | 误完成数、env_start_by_solver、409/失联题数、spawn_blocked、OOM | 误完成 0、solver 启环境 0、409/失联 ≤2 题、无压力时 spawn_blocked 0 |
| C（图并行+网关） | reason 多 Intent、Dispatcher 优先通道、实测网关并发 | 实验 B | working Intent/活跃 solver 比例、Intent 数/小时、Dispatcher timeout/reuse、tokens/flag | working Intent ≥2–3/题、有效 solver 比例 ≥30%、Dispatcher 超时 0 |
| D（复验） | 稳定配置延长到 2–3 小时（或正式 duration） | 前三组 | 平台确认解出/分数、各过程指标 | 单次结果仅作参考，结合 2 次以上运行与过程指标判断 |

所有改动遵循：先补失败测试再修复；修完跑 ruff/自定义 lint/密钥扫描/覆盖率 ≥95%/变异测试 ≥80%/5 个
LLM 审查 agent；并在下一轮测评中用上表指标验证，避免只靠“解出数”单一结果下结论。

## 4. 本轮实施进展（2026-12-16）

已实现并补测试（详见 `docs/mistake-ledger.md`）：

- P0-1 平台确认完成（M-001 fixed）：完成工具前经代理 `/status` 查询 `is_completed`，Dispatcher/report 使用平台确认状态。
- P0-2 reason 多 Intent（M-005 部分）：新增 `declare_intents` 工具一次声明 1–4 条独立 Intent，提示词优先多分支；
  explore 追加子 Intent 留待后续。
- P0-3 早结论（M-006 部分）：提示词要求验证完成/遇阻尽快 `conclude_fact`；超时配置实验 A 待下一轮执行。
- P1-1 环境控制（M-002 fixed / M-003 部分）：删除 solver 侧自动 start 与代理 `/start`；加入环境粘性
  （未解出且仍有 working Intent 的已有环境不被换走）；环境时长核实/续期 Hint 待后续。
- P1-2 内存安全阀（M-004 fixed）：只校验 `available >= reserve + per_solver`，不再重复计算 active。
- P1-3 网关（M-007 部分）：Dispatcher priority 请求保留 1 个并发位；`/health` 暴露并发/在途/排队指标并展示；
  上游并发基准与自适应默认值待下一轮。
- P2 日志（M-008 fixed）：HTTP handler 静默客户端断开；Dispatcher 意外异常记录 traceback。

下一轮测评（待执行）：按实验 A/B/C 顺序验证；先跑实验 A（仅超时配置）或直接按本批改动跑 60 分钟测评，
对比 ctr-2 基线指标。

## 5. ctr-4（新模型提供商）待执行调整（本轮 attempt 结束后实施）

来源：ctr-4 运行观察（`docs/observations.md` OBS-ctr4-01…06）及用户确认的方向：

1. **solver token 隔离（高）**：solver 目前可通过 `/proc/1/environ` 读取 runner 的 `ARENA_SOLVER_TOKEN`
   绕过 Dispatcher 直接调平台 `/challenges/start`。修复：runner 启动后从自身 environ 清除敏感变量（保存在
   内存/私有 fd）；或 solver 以非 root uid 运行并限制 `/proc/1/environ` 读取。补验证测试。
2. **网关自适应并发（高，用户要求“不写死 20”）**：去掉固定并发假设；环境变量只给硬上限/初始值，网关按
   上游反馈 AIMD 调整有效并发（连续成功逐步加、遇到 429/限流减半退避），并把有效并发、在途、排队、限流
   次数展示给 Dispatcher；上游错误文本里的 limit 仅作软参考。补单测。
3. **bootstrap/explore 边分析边产生 Intent（高，用户要求“不要求 bootstrap 变快”）**：
   `declare_intent`/`declare_intents` 变为 bootstrap/explore 中可随时调用的普通工具（不影响最终收尾工具），
   提示词要求发现独立子问题立即 declare，让空闲 solver 认领；补测试（中途 declare 后其他 worker 可认领，
   任务仍必须 conclude_fact 收尾）。
4. **reason 超时/限流治理（高）**：ctr-4 中 10 次 reason 9 次超时，仅 1 次成功；精简 reason 图输入（摘要/
   最新 Fact 而非全量），reason 单独优先通道/更长超时，配合自适应并发。
5. **镜像工具预装（中）**：补 z3-solver、sympy、pycryptodome、scapy、beautifulsoup4、jq、sqlite3、john/hashcat、
   fcrackzip、ropper/checksec/one_gadget、php-cli/mariadb-client 等高频工具；更新 Dockerfile 与文档。
6. **环境粘性扩展（低）**：reason 租约持有/最近 Fact 更新也算活跃，避免 bootstrap/reason 阶段被换环境。

执行顺序：2/3（架构）+ 1（安全边界）优先，4/5/6 随后；每项补测试、更新 ledger/observations，跑完整门禁
（ruff、自定义 lint、密钥扫描、覆盖率 ≥95%、变异测试 ≥80%、5 个 LLM 审查 agent），再重建镜像跑下一轮测评。
