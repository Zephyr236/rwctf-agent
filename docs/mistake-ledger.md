# 重复犯错记录（Mistake Ledger）

本文件记录运行测评和 CI 中发现的**重复性错误/问题**，是 CI 审查 agent 5（「根据重复犯错的地方补齐 lint 规则」）
的唯一依据。

**产生方式**：由 `docs/plan.md` 第 7 节「看报告做运行数据分析（问题清单 → 修复 → 补测试 → 下一轮）」这一步维护。
每个测评周期、每次 CI 失败、每次 LLM 审查发现，都按下面流程更新本文件。

**Cairn 重构更新（2026-12-17）**：架构已切换为 Cairn 式确定性 Dispatcher + Worker CLI + JSON 任务契约 +
每项目隔离工作区 + 稳定环境槽位。所有 `fixed` 条目均指向当前实现中真实存在的 lint 规则（L010–L031）与测试文件/函数；
被 Cairn 架构取代的旧修复在条目中显式标注并给出新等价测试/规则。新增 M-024 记录本次重构。

## 记录流程（运行数据分析时执行）

1. 收集：平台结果、运行报告、CI 失败、LLM 审查 agent 的发现。
2. 归类去重：区分「一次性问题」和「重复犯错/容易再犯的模式」。重复犯错必须入库。
3. 修复根因；禁止用自我辩解的补丁注释（见 `docs/comment-policy.md`）。
4. 补测试：为问题补一个能复现的测试。
5. 若该问题模式可以用静态检查发现：补一条 lint 规则 + 规则的正反例测试（规则编号 `Lxxx-...`）。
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
- lint 规则：Lxxx-...（没有规则写「无法静态检测」并说明替代检查）
- 状态：open | fixed
```

## 当前条目

### M-001 完成判定未由平台确认，误标 completed

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-2，`docs/observations.md` OBS-ctr2-01）
- 症状 / 问题：逆向工程 01 在 04:35 未提交 flag 就被 reason 调用 `complete_project` 标为 completed；平台 `is_completed=False`，报告 solved=2 与平台 1/10 不一致，该题此后无 solver。
- 根因：旧实现 `complete_project` 只靠提示词约束；调度与报告直接信图上 completed。
- 证据：`docs/observations.md` OBS-ctr2-01；ctr-2 `graph.db` 中 i002→goal 描述自述“尚未解出 flag”；平台查询结果。
- 修复：Cairn 架构下 Dispatcher 成为唯一协议写入者，完成写回前统一经 `confirm_complete`
  （runner 注入 `proxy_server.challenge_completed`）向平台确认。未确认时：reason 的 complete 被拒绝
  （状态 `rejected`）并由 Dispatcher 写入通用反馈 Hint（`dispatcher.judge`）；bootstrap 已写入 Fact 但保持
  `active` 并同样写 Hint；runner 报告把图 completed 但平台未确认的题标记 `unverified_completed`。
  （旧 SolverTools 内校验路径已随旧架构移除。）
- 测试：`tests/test_dispatcher_scheduler.py::test_reason_complete_platform_confirmed_and_unconfirmed`；
  `tests/test_dispatcher_tasks.py::test_bootstrap_unconfirmed_platform_keeps_fact_and_writes_hint`；
  `tests/test_runner_e2e.py::test_runner_unconfirmed_platform_hits_deadline_with_hint`；
  `tests/test_tasks_branches.py::test_write_bootstrap_complete_result_branches`。
- lint 规则：L015-complete-platform-check；L029-unverified-completion
  （正反例见 `tests/test_scripts.py::test_lint_source_platform_confirmation_and_origin_rules`）。
- 状态：fixed

### M-002 solver 绕过 Dispatcher 启动环境

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-2，OBS-ctr2-03/08）
- 症状 / 问题：`env_start_by_solver` 25 次（Dispatcher 仅 6 次）；04:48:08 启动了不在所选 3 环境内的渗透测试 02；solver bash 直接 curl `$ARENA_PLATFORM_PROXY_URL/start`，并触发 409 environment_limit。
- 根因：旧 PlatformProxyServer 暴露 `/start` 且 submit 遇 not_started 自动补 start；旧 SolverTools 也保留自动 start 重试。
- 证据：`docs/observations.md` OBS-ctr2-03/08；ctr-2 runlog；Fact f002（漏洞利用02）记录直接 POST proxy `/start`。
- 修复：Cairn 架构下 Worker CLI 完全没有图工具/环境启停工具，也不持平台 token；PlatformProxyServer 只提供
  `/submit`、`/status`、`/target`，在线环境只由 Dispatcher 的 `OnlineEnvController` 调用平台 API 启动/关闭。
  唯一例外按 INV 收口：离线题（`meta.online=False`）遇到 `not_started` 时代理补一次平台 start 后重试
  （不占在线槽位；在线题不补）。
- 测试：`tests/test_platform.py::test_platform_proxy_and_submit_client`（离线补 start、在线不补、无 `/start`）；
  `tests/test_worker_tools.py::test_submit_and_target_tools`；
  `tests/test_worker_tools.py::test_schemas_and_dispatch_errors`。
- lint 规则：L010-solver-env-start
  （正反例见 `tests/test_scripts.py::test_lint_source_new_regression_rules`）。
- 状态：fixed

### M-003 环境频繁切换（30 分钟到期 + 无粘性）

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-2，OBS-ctr2-08）
- 症状 / 问题：env_stop 中 expired 2 次、not desired 2 次；04:50:37 未解出且仍有 6 个 solver 的漏洞挖掘 01 被换下；漏洞挖掘 02 已写 JSP 并编译成功但环境 stopped、重启返回 409；综合渗透 01/02 靶机失联重来。
- 根因：旧实现 `ARENA_ENV_DURATION_S=1800` 固定到期回收；Dispatcher 每轮 LLM 重挑 3/8 在线环境且无粘性约束；撤环境未同步 solver。
- 证据：`docs/observations.md` OBS-ctr2-08；ctr-2 runlog 环境事件与 Fact 记录。
- 修复：**旧粘性方案已被 Cairn 环境槽位策略取代**：`DispatcherLoop._env_holders` 按确定性顺序将最多
  `ARENA_MAX_ONLINE_ENVS` 个槽位分配给活跃在线题，题目完成/不再 active 前保持稳定（`_env_ready_codes`
  只放行 ready 环境）；`OnlineEnvController` 只在槽位不再需要或 `ARENA_ENV_DURATION_S > 0` 且到达时长时
  关闭/重建，并写通用环境 Hint（关闭/到期/重建），重建 Hint 由 runner 回调附加最新 `container_addr`；
  项目非 active 时其运行中任务会被 Dispatcher 取消。
- 测试：`tests/test_dispatcher_scheduler.py::test_env_reconcile_and_online_gating`；
  `tests/test_envcontrol.py::test_env_controller_writes_hints_on_expiry_and_restart`；
  `tests/test_envcontrol.py::test_env_controller_zero_duration_never_expires`；
  `tests/test_envcontrol.py::test_env_controller_swap_closes_before_starting`；
  `tests/test_runner_e2e.py::test_brief_goal_worker_env_and_env_hint`。
- lint 规则：L026-env-slot-stability
  （正反例见 `tests/test_scripts.py::test_lint_env_slot_stability_rule`）。
- 状态：fixed

### M-004 内存安全阀重复计算已有 solver 占用

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-2，OBS-ctr2-07）
- 症状 / 问题：04:50:37 可用 4174MB、预留 409.6MB、每 solver 64MB、active 59 时 `spawn_blocked`（要求 4249.6MB），而 `memory_view` 同时显示“可再加约 57 个”；全程 spawn_blocked 15 次。
- 根因：旧 `_memory_allows` 用 `reserve + per_solver × (len(active)+1)` 与已经扣除现有占用的 `available_mb` 比较，重复计算 active；64MB 估算约是实测 30MB 的 2 倍。
- 证据：`docs/observations.md` OBS-ctr2-07；旧 `arena/dispatcher/allocator.py` `_memory_allows` / `memory_view`。
- 修复：**旧内存安全阀/allocator 已被 Cairn 架构整体移除**，该类重复计数问题不再存在；任务并发改由注入上限控制：
  `ARENA_MAX_WORKERS`（默认模型归档并发上限）、`ARENA_MAX_RUNNING_PROJECTS`（`0`=全部）、
  `ARENA_MAX_PROJECT_WORKERS`、`ARENA_WORKER_MAX_RUNNING`。ResourceProbe 仅用于报告/preflight 资源观测。
- 测试：`tests/test_dispatcher_scheduler.py::test_dispatch_limits_max_workers_projects_and_project_workers`；
  `tests/test_config.py::test_cairn_dispatcher_settings_from_env`；
  `tests/test_resources.py::test_make_probe`。
- lint 规则：L011-no-llm-dispatcher（Dispatcher 不再包含 LLM 调度/allocator 内存闸门；并发全走配置）
  （正反例见 `tests/test_scripts.py::test_lint_no_llm_dispatcher_rule`）；并发注入另由 L016/L019 保障。
- 状态：fixed

### M-005 Challenge Graph 并行度低（reason 单 Intent）

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-2，OBS-ctr2-09 及最终图统计）
- 症状 / 问题：26 条 Intent / 10 题，每题同时最多 1 条未结论 Intent；05:01 全图仅 4 条 open/working 而 58 个 solver；每题 worker 多数只有 1 个，最多 3 个。
- 根因：旧 reason 每轮排他且只产出 1 条新 Intent，要等它 conclude 后才做下一轮。
- 证据：`docs/observations.md` OBS-ctr2-09；ctr-2 最终 `graph.db`。
- 修复：Cairn 架构下 reason 契约支持一次返回 `intents: [...]`（最多 `ARENA_REASON_MAX_INTENTS`，默认 3），
  由 Dispatcher 逐条创建 Intent；Dispatcher 按 `max_project_workers` 并行派发同一项目多条最新 unclaimed Intent
  的 explore；reason checkpoint 只在 facts/hints 增加或 open intents 归零时触发，避免无谓占用 reason 租约。
  （旧 `declare_intents` 图工具方案已被 Worker JSON 契约取代。）
- 测试：`tests/test_dispatcher_scheduler.py::test_reason_dispatch_intents_noop_complete_and_checkpoint`；
  `tests/test_dispatcher_tasks.py::test_explore_dispatch_success_and_reason_order`；
  `tests/test_dispatcher_scheduler.py::test_dispatch_limits_max_workers_projects_and_project_workers`；
  `tests/test_contracts_prompting.py::test_validate_reason_payload_paths`。
- lint 规则：L021-contract-validation
  （正反例见 `tests/test_scripts.py::test_lint_source_contract_rule`）。
- 状态：fixed

### M-006 单轮任务长期撞 900 秒超时，迭代过慢

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-2 最终图 Intent 耗时）
- 症状 / 问题：21 条已结论 Intent 中 18 条（86%）耗时 ≥890 秒；bootstrap 多数 921–959 秒（1 次 2052 秒）；60 分钟每题只跑 1–3 轮；唯一快速解出为渗透测试 01 第 2 轮 121 秒。
- 根因：旧 bootstrap/explore 超时 900 秒且模型倾向拖到 wrap-up 才落 Fact；每轮只落一次 Fact。
- 证据：ctr-2 最终 `graph.db` Intent 时间戳；`docs/improvement-plan.md` §1/§2。
- 修复：**旧 wrap-up 工具方案已由 Cairn 两阶段收尾取代**。bootstrap/explore 主阶段超时（或输出解析失败）时，
  Dispatcher 用同一 session `--resume` 发送 `bootstrap_conclude` / `explore_conclude` 提示词，要求立即停止并
  只输出已确认 Fact/description；收尾超时由 `ARENA_BOOTSTRAP_CONCLUDE_TIMEOUT_S` /
  `ARENA_EXPLORE_CONCLUDE_TIMEOUT_S`（回退 `ARENA_WRAP_TIMEOUT_S`，默认 180s）与环境注入控制；
  仍失败则释放 Intent。主阶段超时默认值仍可注入调整。
- 测试：`tests/test_dispatcher_tasks.py::test_bootstrap_timeout_and_parse_failure_use_conclude_fallback`；
  `tests/test_dispatcher_tasks.py::test_explore_timeout_and_parse_failure_use_conclude_fallback`；
  `tests/test_tasks_branches.py::test_bootstrap_conclude_fallback_branches`；
  `tests/test_tasks_branches.py::test_explore_conclude_branches`；
  `tests/test_config.py::test_cairn_dispatcher_settings_from_env`。
- lint 规则：L025-prompt-contract-placeholders（prompt 必须保留收尾覆盖与契约 JSON 结构）
  （正反例见 `tests/test_scripts.py::test_lint_source_prompt_contract_rules`）。
- 状态：fixed

### M-007 Dispatcher 请求被 solver 抢占 + 网关并发写死 8

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-2，OBS-ctr2-02/06）
- 症状 / 问题：网关 2409 请求 / 2392 完成 / 0 错误 / 24 重试 / 5766 万 tokens；并发固定 8；33 次调度决策中 2 次沿用旧分配，3 次超时日志；平均每次约 2.3 万 prompt tokens。
- 根因：旧 `ModelConfig.max_concurrency=8` 为代码默认且 LLM Dispatcher 与 solver 共用同一并发池，无优先通道。
- 证据：`docs/observations.md` OBS-ctr2-02/06；ctr-2 `/health`、runlog、容器日志。
- 修复：**旧 LLM Dispatcher/priority 客户端方案已被 Cairn 确定性调度取代**：调度循环不再调用模型，
  Dispatcher 请求超时/抢占问题消失。网关并发由 `ARENA_MODEL_MAX_CONCURRENCY`（硬上限）与
  `ARENA_MODEL_INITIAL_CONCURRENCY`（自适应 AIMD 初值）注入；`AdaptiveLimiter` 使用 AIMD 并对 429 做时间窗去抖；
  网关仍为 priority 控制请求预留 1 个槽位（`X-Arena-Priority`）。
- 测试：`tests/test_config.py::test_initial_concurrency_and_solver_uid_config`；
  `tests/test_config.py::test_cairn_dispatcher_settings_from_env`；
  `tests/test_gateway.py::test_gateway_priority_lane_and_health_metrics`；
  `tests/test_gateway.py::test_adaptive_limiter_aimd_and_priority_slots`；
  `tests/test_gateway.py::test_gateway_shrinks_effective_concurrency_on_429`。
- lint 规则：L016-model-concurrency-env、L019-model-initial-concurrency-env
  （正反例见 `tests/test_scripts.py::test_lint_source_model_env_rules`）；
  L024-priority-slot-reserved（正反例见 `tests/test_scripts.py::test_lint_source_gateway_priority_rule`）。
- 状态：fixed

### M-008 日志噪音与 Dispatcher 字典遍历错误

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-2，OBS-ctr2-05/10）
- 症状 / 问题：BrokenPipeError 日志 104 行；`dispatcher unexpected error: dictionary changed size during iteration` 1 次。
- 根因：HTTP handler 写回客户端已断开连接；Dispatcher 线程遍历共享字典时被并发修改，日志未带 traceback。
- 证据：`docs/observations.md` OBS-ctr2-05/10；`/tmp/ctr2.log`。
- 修复：graph/gateway/proxy HTTP handler 继续捕获 BrokenPipe/ConnectionReset；新 `DispatcherLoop` 遍历
  `self.futures`/环境状态时使用 `list()` 快照，未预期异常用 `LOG.exception("dispatcher unexpected error")`
  记录完整 traceback；`OnlineEnvController` 同样用 `list()` 快照遍历共享状态字典。
- 测试：`tests/test_dispatcher_scheduler.py::test_run_loop_completes_stops_and_catches_graph_error`；
  `tests/test_envcontrol.py::test_env_controller_unexpected_state_guard`；
  `tests/test_envcontrol.py::test_env_controller_swap_closes_before_starting`。
- lint 规则：L012-broken-pipe、L013-dispatcher-traceback、L017-dict-iteration-snapshot
  （正反例见 `tests/test_scripts.py::test_lint_source_new_regression_rules`）。
- 状态：fixed

### M-009 solver 共享 HOME/TMPDIR（隔离边界）

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：CI LLM 审查（agent2 INV-6）
- 症状 / 问题：旧 solver 进程继承 runner 的 HOME/TMPDIR，多个 solver 可经共享家目录/临时目录交换或读取文件，违反“只共享在线环境与图”。
- 根因：旧 BASE_ENV_KEYS 透传 HOME/TMPDIR，allocator 未按 solver 覆盖。
- 证据：旧 `arena/runner.py` BASE_ENV_KEYS；旧 `arena/dispatcher/allocator.py` `_spawn`。
- 修复：runner 的 `BASE_ENV_KEYS` 仍排除 HOME/TMPDIR；Cairn `ProjectWorkspace.build_exec_process` 对每个项目
  子进程强制设置 `HOME=<项目工作区>`、`TMPDIR=<项目工作区>/.arena/tmp`，并在注入 `ARENA_SOLVER_UID` 时分配
  项目专属 uid/gid（`solver_uid + 项目偏移`）。同一题的多个 Worker 共享该题项目工作区，不同题互不可见。
- 测试：`tests/test_runtime.py::test_workspace_dirs_env_and_file_writes`；
  `tests/test_runtime.py::test_workspace_uid_assignment_without_chown`；
  `tests/test_runner_e2e.py::test_brief_goal_worker_env_and_env_hint`。
- lint 规则：L014-worker-home-isolation
  （正反例见 `tests/test_scripts.py::test_lint_source_worker_isolation_and_secret_rules`）。
- 状态：fixed

### M-010 环境切换破坏正在解题的 solver（严重）

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-4，OBS-ctr4-07；用户强调严重）
- 症状 / 问题：ctr-4 中 30 分钟到期把正在解综合渗透02（已进 Langflow RCE）的靶机关闭并换了新 IP；漏洞挖掘01/渗透测试02 在 bootstrap 刚完、无 working Intent 时被换出且 solver 继续空跑；tick 时模型超时还会阻塞环境 reconcile。
- 根因：旧 env 固定时长到期回收；粘性只看 working Intent（bootstrap/reason 空窗期不保护）；换环境不写 Hint、不撤 solver；模型调用失败/超时阻塞 reconcile。
- 证据：`docs/observations.md` OBS-ctr4-07；ctr-4 runlog（12:47、12:55 环境切换事件）与 facts。
- 修复：**旧 `_sticky_envs` 方案已被 Cairn 确定性环境槽位取代**（Dispatcher 无模型调用，不存在模型阻塞
  reconcile）：槽位在题目完成/不再 active 前保持稳定；envcontrol 在关闭/到期/重建时写通用 Hint
  （不硬编码平台字段，提示重新查询目标地址；重建 Hint 附加当前 `container_addr`）；在线题仅当环境 ready
  才派发任务；项目非 active 时 Dispatcher 取消其运行中任务。Worker 按题工作区隔离并可经 `target_info`
  重新获取环境地址。
- 测试：`tests/test_dispatcher_scheduler.py::test_env_reconcile_and_online_gating`；
  `tests/test_envcontrol.py::test_env_controller_writes_hints_on_expiry_and_restart`；
  `tests/test_envcontrol.py::test_env_controller_hint_callback_failure_is_ignored`；
  `tests/test_envcontrol.py::test_env_controller_stale_start_still_closes_platform_env`；
  `tests/test_runner_e2e.py::test_brief_goal_worker_env_and_env_hint`。
- lint 规则：L026-env-slot-stability
  （正反例见 `tests/test_scripts.py::test_lint_env_slot_stability_rule`）。
- 状态：fixed

### M-011 solver 可通过 /proc/1/environ 读取平台 token

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-4，OBS-ctr4-01）
- 症状 / 问题：渗透测试02/综合渗透02 的 Fact 记录从 /proc/1/environ 读到 ARENA_SOLVER_API_BASE/TOKEN 并直连平台 /challenges/start，绕过 Dispatcher 环境控制。
- 根因：旧 runner 与 solver 同 uid=root，进程环境变量对所有进程可读；白名单只过滤 spawn 给 solver 的 env。
- 证据：`docs/observations.md` OBS-ctr4-01；容器内 `/proc/1/environ` 可读且含 token。
- 修复：runner 启动后 `_scrub_runtime_secrets()` 从自身 `os.environ` 清除 `ARENA_SOLVER_TOKEN`/`_FILE`、
  `ARENA_MODEL_API_KEY`/`_FILE`、`BENCHMARK_TOKEN`；`ARENA_SOLVER_UID` 仍为必填注入（Dockerfile 默认 1000），
  `ProjectWorkspace` 为每个项目分配独立非 root uid/gid，工作区 0700 且归属该项目 uid；Worker 子进程环境
  仅含最小变量、本地 Gateway/Proxy 地址与项目工作区 HOME/TMPDIR，不含任何 token/key。
- 测试：`tests/test_runtime.py::test_workspace_uid_assignment_without_chown`；
  `tests/test_runner_e2e.py::test_brief_goal_worker_env_and_env_hint`；
  `tests/test_config.py::test_hosted_run_mode_config`；
  `tests/test_config.py::test_initial_concurrency_and_solver_uid_config`。
- lint 规则：L018-runner-secret-scrub（runner 必须含 `_scrub_runtime_secrets`、`ARENA_SOLVER_UID` 必填；
  正反例见 `tests/test_scripts.py::test_lint_source_worker_isolation_and_secret_rules`）；
  L031-run-artifact-permissions（正反例见 `tests/test_scripts.py::test_lint_source_new_regression_rules`）。
- 状态：fixed

### M-012 固定并发上限与上游限流不匹配

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-4，OBS-ctr4-03；用户要求不写死并发）
- 症状 / 问题：上游 workspace 并发限制（当前 20）随环境动态变化；固定 `ARENA_MODEL_MAX_CONCURRENCY=16` 在 solver 加到 22 时触发大量 429/限流重试（1797 次重试、122 错误）。
- 根因：旧网关用固定信号量，Dispatcher 不知有效并发，无法自适应。
- 证据：ctr-4 lane 日志 rate_limit_error 与网关健康快照。
- 修复：Cairn 重构保留并沿用 `AdaptiveLimiter`（AIMD：连续成功达到当前 effective 后 +1，429 限流减半并在
  时间窗内去抖）；`/health` 暴露 `max_concurrency`/`effective_concurrency`/`rate_limits`/排队指标；
  `ARENA_MODEL_MAX_CONCURRENCY` 为注入硬上限、`ARENA_MODEL_INITIAL_CONCURRENCY` 为自适应初值（0 表示从上限起步）。
- 测试：`tests/test_gateway.py::test_adaptive_limiter_aimd_and_priority_slots`；
  `tests/test_gateway.py::test_gateway_shrinks_effective_concurrency_on_429`；
  `tests/test_gateway.py::test_gateway_priority_lane_and_health_metrics`；
  `tests/test_config.py::test_initial_concurrency_and_solver_uid_config`。
- lint 规则：L019-model-initial-concurrency-env
  （正反例见 `tests/test_scripts.py::test_lint_source_model_env_rules`）；
  L023-adaptive-limiter-debounce（正反例见 `tests/test_scripts.py::test_lint_source_limiter_debounce_rule`）。
- 状态：fixed

### M-013 bootstrap/explore 中途不能产出新 Intent

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-4，OBS-ctr4-04；用户要求不要求 bootstrap 变快而是边分析边产生 Intent）
- 症状 / 问题：旧 bootstrap 900 秒期间除自己外其他 solver 无活可干；旧实现 `declare_intent(s)` 只在 reason 收尾可用。
- 根因：旧 FINAL_TOOLS 限制与图工具实现把 declare 绑定为 reason 专属收尾。
- 证据：ctr-4 graph intents（bootstrap 阶段只有 1 条 Intent）。
- 修复：**旧 `MID_TASK_TOOLS`/图工具中途 declare 方案已被 Cairn 架构取代**：Worker CLI 不再拥有任何图工具，
  bootstrap/explore 只输出任务契约 JSON；并行探索方向由 reason 一次返回多条 `intents`（受
  `ARENA_REASON_MAX_INTENTS` 限制）并由 Dispatcher 创建；reason 由 checkpoint（facts/hints 增加、open intents
  归零）触发，无需等单个 bootstrap 结束才分流。
- 测试：`tests/test_worker_tools.py::test_schemas_and_dispatch_errors`（无图工具）；
  `tests/test_contracts_prompting.py::test_validate_reason_payload_paths`；
  `tests/test_contracts_prompting.py::test_validate_bootstrap_execute_payload_paths`；
  `tests/test_dispatcher_scheduler.py::test_reason_dispatch_intents_noop_complete_and_checkpoint`。
- lint 规则：L020-worker-no-graph-api
  （正反例见 `tests/test_scripts.py::test_lint_source_worker_no_graph_rule`）；
  L021-contract-validation（正反例见 `tests/test_scripts.py::test_lint_source_contract_rule`）。
- 状态：fixed

### M-014 reason 任务超时/被限流且输入过大

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-4，OBS-ctr4-02）
- 症状 / 问题：ctr-4 10 次 reason 9 次超时；整张图 YAML 输入大、无优先通道，易排队限流。
- 根因：旧 reason 使用全量图导出 + 普通并发队列 + 180 秒超时。
- 证据：ctr-4 lane 日志 action=None error=timeout；图 Fact 总长约 19KB。
- 修复：**旧“精简图摘要 + read_graph 专用工具 + priority 客户端”方案已被 Cairn 取代**：reason 由确定性
  Dispatcher 在 checkpoint 触发时派发；图 YAML 快照写入项目工作区文件存档，同时将 YAML 文本内联到
  reason/explore prompt（避免 Worker 为读快照额外调用工具、节省模型轮次，也不再有 read_graph 图工具）；
  Worker 遵循 reason 契约（complete/intents/noop）并受 `ARENA_REASON_TIMEOUT_S` 与
  `ARENA_REASON_MAX_INTENTS` 控制；超时/失败释放 reason 租约。网关仍保留 priority 槽位能力。
  lint 规则：L025-prompt-contract-placeholders 校验图快照内联/存档与 reason/explore 注入。
- 测试：`tests/test_contracts_prompting.py::test_validate_reason_payload_paths`；
  `tests/test_contracts_prompting.py::test_prompting_templates_and_formatting`；
  `tests/test_dispatcher_scheduler.py::test_reason_failure_paths_release_lease`；
  `tests/test_dispatcher_scheduler.py::test_reason_dispatch_intents_noop_complete_and_checkpoint`；
  `tests/test_gateway.py::test_adaptive_limiter_aimd_and_priority_slots`。
- lint 规则：L025-prompt-contract-placeholders
  （正反例见 `tests/test_scripts.py::test_lint_source_prompt_contract_rules`）；
  L024-priority-slot-reserved（正反例见 `tests/test_scripts.py::test_lint_source_gateway_priority_rule`）；
  L021-contract-validation（正反例见 `tests/test_scripts.py::test_lint_source_contract_rule`）。
- 状态：fixed

### M-015 镜像缺少常用 CTF 分析工具

- 日期：2026-12-16（2026-12-17 Cairn 重构核对）
- 来源：运行分析（ctr-4，OBS-ctr4-05）
- 症状 / 问题：运行中日志 Missing module: scapy/Crypto/Cython；缺 z3/sympy/numpy/scipy/bs4/lxml/jq/sqlite3/john/hashcat/fcrackzip/php-cli/mysql 客户端/clang 等，运行期 pip 安装慢且不稳定。
- 修复：Dockerfile 预装上述工具并创建 uid 1000 solver 用户；Cairn 重构后 Dockerfile 仍保留这些依赖并默认
  `ARENA_SOLVER_UID=1000` / `ARENA_SOLVER_GID=1000`（项目工作区会按项目偏移分配 uid）。
- 测试：lint 规则正反例 `tests/test_scripts.py::test_lint_dockerfile_toolchain_rule`；镜像重建后逐项验证
  `import z3, sympy, scapy, Crypto, numpy, scipy, bs4, lxml, PIL` 与 jq/sqlite3/fcrackzip/hashcat/john/php/mysql/clang 可用。
- lint 规则：L027-image-ctf-toolchain
  （正反例见 `tests/test_scripts.py::test_lint_dockerfile_toolchain_rule`）。
- 状态：fixed

### M-016 solver 无正规渠道获取在线靶机地址（严重）

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-5，OBS-ctr5-01）
- 症状 / 问题：隔离 token（M-011 修复）后，在线题 challenge.md 启动时无 container_addr；环境启动/重建后地址变化也没通知 solver，几乎所有在线题 Fact 都记录“入口地址缺失/无法访问靶机”。
- 根因：旧 PlatformPipeline 只在 runner 内部使用 platform.list_challenges/start；solver 侧只有 submit/status。
- 证据：ctr-5 facts 与 runlog；OBS-ctr5-01。
- 修复：Cairn Platform Proxy 保留 `/target`（返回 `container_status`/`container_addr`/`is_completed`）；
  Worker CLI 暴露 `target_info` 工具经代理查询当前目标地址；系统提示与任务 prompt 要求在线题先调用
  `target_info`、环境重启后重查；环境重建 Hint 由 runner 回调附加当前 `container_addr`。
- 测试：`tests/test_worker_tools.py::test_submit_and_target_tools`；
  `tests/test_platform.py::test_platform_proxy_target_info_endpoint`；
  `tests/test_runner_e2e.py::test_brief_goal_worker_env_and_env_hint`。
- lint 规则：L022-target-info-tool
  （正反例见 `tests/test_scripts.py::test_lint_source_target_info_rule`）。
- 状态：fixed

### M-017 reason 超时裸结束且工具过多

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-5，OBS-ctr5-02）
- 症状 / 问题：ctr-5 26/26 已结论 Intent 均 ≥890s；reason 几乎全部 action=None error=timeout，多数题停在只有 1 条 Intent，从未进入 explore。
- 根因：旧 reason 暴露 bash/文件等全部工具导致模型拖延；execute_task 对 reason 超时直接返回 None 不 wrap-up。
- 证据：ctr-5 runlog/Graph 统计；lane 日志 132 条 model gateway timeout。
- 修复：**旧“reason 只给 read_graph + 最终动作 / 超时 wrap-up 兜底”方案已被 Cairn 取代**：reason Worker 按统一
  Worker CLI 运行，但结果必须通过 reason 契约校验（complete/intents/noop）；超时/失败由 Dispatcher 记录
  `failed` 并在 `finally` 释放 reason 租约，不再裸挂；Dispatcher 只在 checkpoint 指示新态势时才触发 reason
  （避免无变化重复超时）；reason 提示词明确判断目标与提出并行 Intent 的边界。
- 测试：`tests/test_contracts_prompting.py::test_validate_reason_payload_paths`；
  `tests/test_dispatcher_scheduler.py::test_reason_failure_paths_release_lease`；
  `tests/test_dispatcher_scheduler.py::test_reason_dispatch_intents_noop_complete_and_checkpoint`；
  `tests/test_tasks_branches.py::test_reason_branches`。
- lint 规则：L021-contract-validation
  （正反例见 `tests/test_scripts.py::test_lint_source_contract_rule`）；
  L020-worker-no-graph-api（正反例见 `tests/test_scripts.py::test_lint_source_worker_no_graph_rule`）。
- 状态：fixed

### M-018 自适应并发 429 连续减半过猛

- 日期：2026-12-16（2026-12-17 Cairn 重构核对）
- 来源：运行分析（ctr-5，OBS-ctr5-03）
- 症状 / 问题：16 并发遇 429 连续从 16→8→4，排队积压导致请求超时。
- 根因：每个 429 立即减半，无时间去抖。
- 修复：`AdaptiveLimiter` 保留 `decrease_window_s`（默认 5s），同一窗口内只减半一次；
  `record_rate_limit` 在该窗口外才降低 effective。
- 测试：`tests/test_gateway.py::test_adaptive_limiter_aimd_and_priority_slots`；
  `tests/test_gateway.py::test_gateway_shrinks_effective_concurrency_on_429`。
- lint 规则：L023-adaptive-limiter-debounce
  （正反例见 `tests/test_scripts.py::test_lint_source_limiter_debounce_rule`）。
- 状态：fixed

### M-019 粘性环境对 0 solver 阻塞题死锁（严重）

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-6，OBS-ctr6-01）
- 症状 / 问题：漏洞挖掘01 已无 solver（调度撤走）但仍有 unclaimed Intent，粘性规则把其环境锁住，Dispatcher 连续 3 次想换出失败，环境槽被阻塞题占着。
- 根因：旧 `_sticky_envs` 只看 working/unclaimed Intent/reason/concluded，不看当前与拟分配是否有实际 solver。
- 证据：`docs/observations.md` OBS-ctr6-01；ctr-6 runlog 19:26–19:30 env_sticky_kept。
- 修复：**旧 `_sticky_envs`/`has_worker` 逻辑已被 Cairn 环境槽位策略取代**：槽位只分配给状态为 active 的
  在线题（`_env_holders` 在 active 集合内保留并补位到 `max_online`），题目 completed/非 active 后自动失去
  槽位并进入 envcontrol 关闭流程；不再依赖 solver 数或粘性启发式，因此不存在“0 solver 题锁槽”死锁。
- 测试：`tests/test_dispatcher_scheduler.py::test_env_reconcile_and_online_gating`；
  `tests/test_envcontrol.py::test_env_controller_swap_closes_before_starting`；
  `tests/test_envcontrol.py::test_env_controller_close_all_retries_close_failed`。
- lint 规则：L026-env-slot-stability
  （正反例见 `tests/test_scripts.py::test_lint_env_slot_stability_rule`）。
- 状态：fixed

### M-020 平台 token 被发往外部下载 URL + 平台状态不可用时误报 solved

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：CI LLM 审查（agent2 INV-8 / INV-10）
- 症状 / 问题：`download_file` 对 `entry.url` 的绝对外部 URL 也带 `Authorization`/`BENCHMARK_TOKEN`；`platform_completed` 为 None 时 `_collect_results` 直接沿用图状态，`solved` 可能把未确认的图状态算成已解出。
- 修复：Cairn 重构保留：`ArenaPlatformClient._request` 仅在目标与 base_url 同源时发送 token 头（同主机
  scheme 差异走 API 路径）；`runner._collect_results` 在平台状态不可用时把 completed 记为
  `unverified_completed`，report 增加 `platform_confirmed`；`ModelConfig.extra_headers` 设 `repr=False`；
  完成门禁改由 Dispatcher `confirm_complete` 查询平台确认。
- 测试：`tests/test_platform.py::test_download_file_external_url_does_not_send_platform_token`；
  `tests/test_platform.py::test_download_file_same_host_scheme_mismatch_uses_api_path`；
  `tests/test_runner_e2e.py::test_runner_hosted_profile_artifacts_permissions_and_platform_error`；
  `tests/test_runner_e2e.py::test_runner_unconfirmed_platform_hits_deadline_with_hint`。
- lint 规则：L028-platform-token-same-origin、L029-unverified-completion、L015-complete-platform-check
  （正反例见 `tests/test_scripts.py::test_lint_source_platform_confirmation_and_origin_rules`）。
- 状态：fixed

### M-021 离线题未 start 导致 submit 返回 409 challenge_not_started（严重）

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：运行分析（ctr-8，OBS-ctr8-01）
- 症状 / 问题：逆向工程01 离线解出 flag `rwctf{l1fe_1s_sh0rt_DO0_not_us3_rust}`，submit 两次 409 challenge_not_started（平台要求所有题 submit 前先 start）。
- 根因：旧环境控制器只对在线题调用 `start_env`；离线题从未 start；solver 自动 start 路径已按安全要求移除。
- 证据：`docs/observations.md` OBS-ctr8-01；ctr-8 逆向工程01 f004。
- 修复：Cairn 架构保持收口到代理：runner 不在 staging 启动任何题目（`_stage_challenges` 只下载附件/建工作区）；
  `PlatformProxyServer.submit` 仅对离线题（`meta.online` 为 False）在平台返回 `not_started` 时补一次平台
  `start_env` 后重试；在线题仍只由 Dispatcher/envcontrol 控制，不自动 start。
- 测试：`tests/test_platform.py::test_platform_proxy_and_submit_client`；
  `tests/test_runner_e2e.py::test_runner_end_to_end_completes_and_reports`（断言离线题未在 staging 启动）。
- lint 规则：L030-offline-challenge-start
  （正反例见 `tests/test_scripts.py::test_lint_source_platform_confirmation_and_origin_rules`）。
- 状态：fixed

### M-022 附件下载同主机 http/https 被判非同源导致 401（ctr-7）

- 日期：2026-12-16（2026-12-17 Cairn 重构核对）
- 来源：运行分析（ctr-7）
- 症状 / 问题：附件条目 url 为 `http://cyber-arena.chaitin.cn/...` 而 API base 为 `https://`，`same_origin` 判定失败不发 token → 所有附件 401。
- 修复：同主机不同 scheme 时改用 base_url 下的 `/challenges/files` API 路径（不降级明文），外部主机不带凭据；
  Cairn 重构后 staging 仍用 `PlatformClient.list_files`/`download_file` 下载到项目工作区 `files/`。
- 测试：`tests/test_platform.py::test_download_file_same_host_scheme_mismatch_uses_api_path`；
  `tests/test_platform.py::test_download_file_external_url_does_not_send_platform_token`。
- lint 规则：L028-platform-token-same-origin
  （正反例见 `tests/test_scripts.py::test_lint_source_platform_confirmation_and_origin_rules`）。
- 状态：fixed

### M-023 运行产物文件对所有 solver 可读（ctr-8 后 CI 审查）

- 日期：2026-12-16（2026-12-17 Cairn 重构更新）
- 来源：CI LLM 审查（agent2 INV-6）
- 症状 / 问题：旧 run_dir/runlog.jsonl（含事实与提示）、graph.db、dispatcher.json、report.json 默认 0644，独立 uid 的 solver 仍可读其他题/调度信息。
- 修复：Cairn runner 继续把 run_dir chmod 0711（可穿越不可列目录），`runlog.jsonl`、`graph.db`（含 WAL/SHM）、
  `report.json` 与 Dispatcher 写入的图快照 chmod 0600（仅 runner owner 可读写）；工作区根目录 0711、项目工作区
  0700（注入 uid 时归属项目 uid）；不再生成 `dispatcher.json`（调度改为确定性循环，日志进 runlog.jsonl）。
- 测试：`tests/test_runner_e2e.py::test_runner_hosted_profile_artifacts_permissions_and_platform_error`；
  `tests/test_runtime.py::test_workspace_dirs_env_and_file_writes`；
  `tests/test_coverage_misc.py::test_workspace_chown_paths_without_privileges`。
- lint 规则：L031-run-artifact-permissions
  （正反例见 `tests/test_scripts.py::test_lint_source_new_regression_rules` 与
  `tests/test_scripts.py::test_lint_source_worker_isolation_and_secret_rules`）。
- 状态：fixed

### M-024 Cairn 架构重构（确定性 Dispatcher + Worker CLI + 任务契约 + 项目工作区/环境槽位）

- 日期：2026-12-17
- 来源：用户指令（尽可能对齐 Cairn 架构）+ 运行分析与 CI 经验（M-001…M-023）
- 症状 / 问题：旧架构由 LLM Dispatcher 决定 solver 数量与在线环境（易超时、被模型队列挤占、内存安全阀误判），
  Solver 直接读写图与执行 wrap-up 图工具（协议写入者多头、超时收尾不一致），solver 共享 HOME/工作目录边界弱，
  在线环境依赖粘性启发式易频繁切换或死锁，reason 并行度低且缺乏按新态势触发。
- 根因：调度决策依赖 LLM 与共享可变状态；Worker 承担图协议写回；缺少统一任务契约与会话级收尾；环境槽位与
  项目隔离边界不清晰。
- 修复：按 Cairn 风格重构：
  1. **确定性 Dispatcher**（`arena/dispatcher/scheduler/loop.py`）：无 LLM 调度；读图按 bootstrap/reason/explore
     规则派发；reason checkpoint（facts 增加、hints 增加、open intents>0→0、无 checkpoint 初始触发）；
     并发由 `max_workers`/`max_running_projects`/`max_project_workers`/`workers[].max_running` 注入控制；
     Intent/reason 租约由 Dispatcher 认领/心跳；项目非 active 取消任务；健康检查 `startup_only`/
     `startup_and_task`/`disabled` 与 unhealthy/rejected 短冷却；Dispatcher 是唯一协议写入者。
  2. **Worker CLI**（`arena/worker/{cli,agent,tools,prompts}.py`）：`python -m arena.worker.cli` 子进程 + 工具
     bash/bash_output/kill_job/read_file/write_file/edit_file/list_dir/submit_flag/target_info；无图工具；
     session 持久化 `.arena/sessions/<id>.json` 支持 `--resume`；仅连本地 Model Gateway/Platform Proxy，
     不持 token/key。
  3. **任务契约与两阶段收尾**（`arena/dispatcher/contracts.py`、`prompts/default/*.md`、`tasks/*.py`）：
     accepted/data 包装；bootstrap 输出 fact+complete（仅解出且平台确认）；超时/解析失败同 session
     bootstrap_conclude 只返回 fact；explore 返回 description，超时/失败 explore_conclude；reason 返回
     complete/intents/noop（受 `reason_max_intents` 限制）；失败释放 Intent/reason 租约；图快照写入项目
     工作区文件并在 prompt 引用。
  4. **每项目工作区隔离**（`ProjectWorkspace`）：`workspaces/<challenge>/`，同题 Worker 共享、跨题不共享；
     注入 `ARENA_SOLVER_UID` 时每项目独立 uid/gid，HOME/TMPDIR 强制工作区。
  5. **在线环境槽位**（`_env_holders`/`_env_ready_codes` + `OnlineEnvController`）：最多
     `ARENA_MAX_ONLINE_ENVS` 个活跃在线题确定性获得槽位并保持稳定至完成；envcontrol 处理 start/close/
     rewind/冷却/到期/Hint；`ARENA_ENV_DURATION_S=0` 不本地到期。
  6. **平台完成门禁**：`confirm_complete=proxy_server.challenge_completed`；未确认 complete 拒绝并写通用反馈
     Hint；bootstrap 保留 Fact。
  7. **配置收口**：`arena/config.py` 新环境变量与默认值（见 `docs/environments.md` §7），移除旧
     `ARENA_DISPATCH_MODEL_TIMEOUT_S`、`ARENA_MEMORY_RESERVE_MB`、`ARENA_PER_SOLVER_MB`、
     `ARENA_HEARTBEAT_INTERVAL_S`、`ARENA_IDLE_BACKOFF_S`。
- 测试：`tests/test_contracts_prompting.py::test_validate_reason_payload_paths`；
  `tests/test_worker_tools.py::test_schemas_and_dispatch_errors`；
  `tests/test_worker_agent.py::test_agent_resume_appends_prompt_and_reuses_history`；
  `tests/test_runtime.py::test_workspace_dirs_env_and_file_writes`；
  `tests/test_envcontrol.py::test_env_controller_sync_lifecycle`；
  `tests/test_dispatcher_tasks.py::test_bootstrap_dispatch_completes_project`；
  `tests/test_dispatcher_tasks.py::test_bootstrap_timeout_and_parse_failure_use_conclude_fallback`；
  `tests/test_dispatcher_scheduler.py::test_reason_dispatch_intents_noop_complete_and_checkpoint`；
  `tests/test_dispatcher_scheduler.py::test_reason_complete_platform_confirmed_and_unconfirmed`；
  `tests/test_dispatcher_scheduler.py::test_env_reconcile_and_online_gating`；
  `tests/test_tasks_branches.py::test_bootstrap_conclude_fallback_branches`；
  `tests/test_coverage_misc.py::test_models_validation_errors`；
  `tests/test_runner_e2e.py::test_runner_end_to_end_completes_and_reports`；
  `tests/test_config.py::test_cairn_dispatcher_settings_from_env`；
  `tests/test_config.py::test_initial_concurrency_and_solver_uid_config`。
- lint 规则：L010–L031 规则集在 Cairn 重构后更新/保留；重点新增或改写：
  L011-no-llm-dispatcher（`tests/test_scripts.py::test_lint_no_llm_dispatcher_rule`）、
  L020-worker-no-graph-api（`test_lint_source_worker_no_graph_rule`）、
  L021-contract-validation（`test_lint_source_contract_rule`）、
  L024-priority-slot-reserved（`test_lint_source_gateway_priority_rule`）、
  L025-prompt-contract-placeholders（`test_lint_source_prompt_contract_rules`）、
  L026-env-slot-stability（`test_lint_env_slot_stability_rule`）、
  L014-worker-home-isolation / L018-runner-secret-scrub
  （`test_lint_source_worker_isolation_and_secret_rules`）、
  L015/L028/L029/L030（`test_lint_source_platform_confirmation_and_origin_rules`）、
  L016/L019（`test_lint_source_model_env_rules`）、
  L027（`test_lint_dockerfile_toolchain_rule`）、
  L012/L013/L017/L031 等（`test_lint_source_new_regression_rules`）。
- 状态：fixed
