# 重复犯错记录（Mistake Ledger）

本文件记录运行测评和 CI 中发现的**重复性错误/问题**，是 CI 审查 agent 5（「根据重复犯错的地方补齐 lint 规则」）
的唯一依据。

**产生方式**：由 `docs/plan.md` 第 7 节「看报告做运行数据分析（问题清单 → 修复 → 补测试 → 下一轮）」这一步维护。
每个测评周期、每次 CI 失败、每次 LLM 审查发现，都按下面流程更新本文件。

## 记录流程（运行数据分析时执行）

1. 收集：平台结果、运行报告、CI 失败、LLM 审查 agent 的发现。
2. 归类去重：区分「一次性问题」和「重复犯错/容易再犯的模式」。重复犯错必须入库。
3. 修复根因；禁止用自我辩解的补丁注释（见 `docs/comment-policy.md`）。
4. 补测试：为问题补一个能复现的测试。
5. 若该问题模式可以用静态检查发现：补一条 lint 规则 + 规则的正反例测试（规则编号 `L-xxx`）。
6. 更新本文件：新增条目或更新状态（`open` → `fixed`），写明对应的测试和 lint 规则。
7. 下一轮测评/CI 验证修复有效；未修复的条目保留为 `open`。

CI 中的 Agent 5 会检查：本文件里每个 `fixed` 或可静态检测的条目，都必须有对应的 lint 规则和测试；
缺失时 CI 阻断，并给出建议补充的规则。

## 条目格式

```markdown
### M-001 标题

- 日期：YYYY-MM-DD
- 来源：运行分析（run id / 报告位置） / CI / LLM 审查 / 人工
- 症状 / 问题：发生了什么
- 根因：为什么会这样
- 证据：日志行、文件、行号
- 修复：改了哪些地方
- 测试：对应的测试文件/用例
- lint 规则：L-xxx（没有规则写「无法静态检测」并说明替代检查）
- 状态：open | fixed
```

## 当前条目

### M-001 完成判定未由平台确认，误标 completed

- 日期：2026-12-16
- 来源：运行分析（ctr-2，`docs/observations.md` OBS-ctr2-01）
- 症状 / 问题：逆向工程 01 在 04:35 未提交 flag 就被 reason 调用 `complete_project` 标为 completed；平台 `is_completed=False`，报告 solved=2 与平台 1/10 不一致，该题此后无 solver。
- 根因：`complete_project` / `conclude_fact(complete_from=…)` 只靠提示词约束；调度与报告直接信图上 completed。
- 证据：`docs/observations.md` OBS-ctr2-01；ctr-2 `graph.db` 中 i002→goal 描述自述“尚未解出 flag”；平台查询结果。
- 修复：待修（完成前经平台代理确认 is_completed；调度/报告以平台状态为准）。
- 测试：待补（未确认时拒绝完成、确认后允许；e2e 报告 solved 与平台一致）。
- lint 规则：无法静态检测（由行为测试覆盖）。
- 状态：open

### M-002 solver 绕过 Dispatcher 启动环境

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-03/08）
- 症状 / 问题：`env_start_by_solver` 25 次（Dispatcher 仅 6 次）；04:48:08 启动了不在所选 3 环境内的渗透测试 02；solver bash 直接 curl `$ARENA_PLATFORM_PROXY_URL/start`，并触发 409 environment_limit。
- 根因：PlatformProxyServer 暴露 `/start` 且 submit 遇 not_started 自动补 start；SolverTools 也保留自动 start 重试。
- 证据：`docs/observations.md` OBS-ctr2-03/08；ctr-2 runlog；Fact f002（漏洞利用02）记录直接 POST proxy `/start`。
- 修复：待修（删除 solver 侧自动 start；`/start` 不暴露给 solver；环境启停只由 Dispatcher 控制）。
- 测试：待补（solver 提交遇 not_started 只返回错误，不触发 start；代理无 solver 可用 start 路径）。
- lint 规则：无法静态检测（由行为测试覆盖）。
- 状态：open

### M-003 环境频繁切换（30 分钟到期 + 无粘性）

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-08）
- 症状 / 问题：env_stop 中 expired 2 次、not desired 2 次；04:50:37 未解出且仍有 6 个 solver 的漏洞挖掘 01 被换下；漏洞挖掘 02 已写 JSP 并编译成功但环境 stopped、重启返回 409；综合渗透 01/02 靶机失联重来。
- 根因：`ARENA_ENV_DURATION_S=1800` 固定到期回收；Dispatcher 每轮重挑 3/8 在线环境且无粘性约束；撤环境未同步 solver。
- 证据：`docs/observations.md` OBS-ctr2-08；ctr-2 runlog 环境事件与 Fact 记录。
- 修复：待修（环境粘性：未解出且有 working Intent 不撤；核实/调整环境时长；到期续期写 Hint；撤环境同步处理 solver）。
- 测试：待补（未解出活跃题不被撤环境；env 到期续期/重建逻辑）。
- lint 规则：无法静态检测（由行为测试覆盖）。
- 状态：open

### M-004 内存安全阀重复计算已有 solver 占用

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-07）
- 症状 / 问题：04:50:37 可用 4174MB、预留 409.6MB、每 solver 64MB、active 59 时 `spawn_blocked`（要求 4249.6MB），而 `memory_view` 同时显示“可再加约 57 个”；全程 spawn_blocked 15 次。
- 根因：`_memory_allows` 用 `reserve + per_solver × (len(active)+1)` 与已经扣除现有占用的 `available_mb` 比较，重复计算 active；64MB 估算约是实测 30MB 的 2 倍。
- 证据：`docs/observations.md` OBS-ctr2-07；`arena/dispatcher/allocator.py` `_memory_allows` / `memory_view`。
- 修复：待修（新增仅校验 `available - reserve >= per_solver`；max_new 按真实可新增数计算）。
- 测试：待补（active=59、available≈4.17GB 放行；安全余量仍保留）。
- lint 规则：无法静态检测（由行为测试覆盖）。
- 状态：open

### M-005 Challenge Graph 并行度低（reason 单 Intent）

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-09 及最终图统计）
- 症状 / 问题：26 条 Intent / 10 题，每题同时最多 1 条未结论 Intent；05:01 全图仅 4 条 open/working 而 58 个 solver；每题 worker 多数只有 1 个，最多 3 个。
- 根因：reason 每轮排他且只产出 1 条新 Intent，要等它 conclude 后才做下一轮。
- 证据：`docs/observations.md` OBS-ctr2-09；ctr-2 最终 `graph.db`。
- 修复：待修（reason 一次产出 2–4 条独立 Intent；允许 explore 追加子 Intent；状态记录 working Intent 与干活 worker 数）。
- 测试：待补（多 Intent 声明与多 worker 认领；状态指标）。
- lint 规则：无法静态检测（由行为测试覆盖）。
- 状态：open

### M-006 单轮任务长期撞 900 秒超时，迭代过慢

- 日期：2026-12-16
- 来源：运行分析（ctr-2 最终图 Intent 耗时）
- 症状 / 问题：21 条已结论 Intent 中 18 条（86%）耗时 ≥890 秒；bootstrap 多数 921–959 秒（1 次 2052 秒）；60 分钟每题只跑 1–3 轮；唯一快速解出为渗透测试 01 第 2 轮 121 秒。
- 根因：bootstrap/explore 超时均为 900 秒且模型倾向拖到 wrap-up 才落 Fact；每轮只落一次 Fact。
- 证据：ctr-2 最终 `graph.db` Intent 时间戳；`docs/improvement-plan.md` §1/§2。
- 修复：待修（先用配置实验缩短 bootstrap/explore/wrap 超时；提示词要求早结论；根据实验取折中）。
- 测试：待补（超时配置与 wrap-up 行为测试；实验指标对比）。
- lint 规则：无法静态检测（由行为测试与实验覆盖）。
- 状态：open

### M-007 Dispatcher 请求被 solver 抢占 + 网关并发写死 8

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-02/06）
- 症状 / 问题：网关 2409 请求 / 2392 完成 / 0 错误 / 24 重试 / 5766 万 tokens；并发固定 8；33 次调度决策中 2 次沿用旧分配，3 次超时日志；平均每次约 2.3 万 prompt tokens。
- 根因：`ModelConfig.max_concurrency=8` 为代码默认且 Dispatcher 看不到网关队列；Dispatcher 与 solver 共用同一并发池，无优先通道。
- 证据：`docs/observations.md` OBS-ctr2-02/06；ctr-2 `/health`、runlog、容器日志。
- 修复：待修（状态暴露网关并发/排队/延迟；Dispatcher 优先并发位；上游并发基准后调默认值）。
- 测试：待补（网关指标与优先队列；并发配置测试）。
- lint 规则：无法静态检测（由行为测试与基准实验覆盖）。
- 状态：open

### M-008 日志噪音与 Dispatcher 字典遍历错误

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-05/10）
- 症状 / 问题：BrokenPipeError 日志 104 行；`dispatcher unexpected error: dictionary changed size during iteration` 1 次。
- 根因：HTTP handler 写回客户端已断开连接；Dispatcher 线程遍历共享字典时被并发修改，日志未带 traceback。
- 证据：`docs/observations.md` OBS-ctr2-05/10；`/tmp/ctr2.log`。
- 修复：待修（客户端断开静默；遍历前快照/加锁；记录 traceback）。
- 测试：待补（断连静默；并发修改下无遍历异常）。
- lint 规则：无法静态检测（由行为测试覆盖）。
- 状态：open
