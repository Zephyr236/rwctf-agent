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
- 修复：已修：SolverTools 完成前调用 `_require_platform_completed`（经 `/status` 代理查询平台 is_completed）；Dispatcher 只使用 solved_provider 返回的平台确认集合（不再回退图状态）；report 以平台确认状态统计（图误完成记为 unverified_completed）。
- 测试：tests/test_solver_tools.py::test_complete_requires_platform_confirmation、test_reason_complete_requires_platform_confirmation；tests/test_runner_e2e.py（完成前先 submit_flag）；tests/test_dispatcher.py::test_dispatcher_solved_provider_and_gateway_metrics。
- lint 规则：L015-complete-platform-check（完成工具必须调用 `_require_platform_completed()`；正反例见 tests/test_scripts.py::test_lint_source_more_regression_rules）。
- 状态：fixed

### M-002 solver 绕过 Dispatcher 启动环境

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-03/08）
- 症状 / 问题：`env_start_by_solver` 25 次（Dispatcher 仅 6 次）；04:48:08 启动了不在所选 3 环境内的渗透测试 02；solver bash 直接 curl `$ARENA_PLATFORM_PROXY_URL/start`，并触发 409 environment_limit。
- 根因：PlatformProxyServer 暴露 `/start` 且 submit 遇 not_started 自动补 start；SolverTools 也保留自动 start 重试。
- 证据：`docs/observations.md` OBS-ctr2-03/08；ctr-2 runlog；Fact f002（漏洞利用02）记录直接 POST proxy `/start`。
- 修复：已修：删除 PlatformProxyServer `/start` 与 submit 自动补 start；删除 SubmitProxyClient.start_env 与 SolverTools 自动 start 重试；只保留 `/submit` 与 `/status`（完成查询）。
- 测试：tests/test_solver_tools.py::test_submit_flag_not_started_does_not_start_env；tests/test_platform.py::test_platform_proxy_and_submit_client（/start 返回 404、不触发 start）。
- lint 规则：L010-solver-env-start（禁止 solver 面向的 proxy/tools 出现 start_env 或 /start；正反例见 tests/test_scripts.py::test_lint_source_new_regression_rules）。
- 状态：fixed

### M-003 环境频繁切换（30 分钟到期 + 无粘性）

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-08）
- 症状 / 问题：env_stop 中 expired 2 次、not desired 2 次；04:50:37 未解出且仍有 6 个 solver 的漏洞挖掘 01 被换下；漏洞挖掘 02 已写 JSP 并编译成功但环境 stopped、重启返回 409；综合渗透 01/02 靶机失联重来。
- 根因：`ARENA_ENV_DURATION_S=1800` 固定到期回收；Dispatcher 每轮重挑 3/8 在线环境且无粘性约束；撤环境未同步 solver。
- 证据：`docs/observations.md` OBS-ctr2-08；ctr-2 runlog 环境事件与 Fact 记录。
- 修复：部分已修：Dispatcher `_sticky_envs` 保留未解出且仍有 working Intent 的已有环境；剩余待办：核实时长/续期 Hint、撤环境同步处理 solver。
- 测试：tests/test_dispatcher.py::test_dispatcher_sticky_envs_protects_working_challenges、test_dispatcher_tick_emits_sticky_event。
- lint 规则：无法静态检测（由行为测试覆盖）。
- 状态：open

### M-004 内存安全阀重复计算已有 solver 占用

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-07）
- 症状 / 问题：04:50:37 可用 4174MB、预留 409.6MB、每 solver 64MB、active 59 时 `spawn_blocked`（要求 4249.6MB），而 `memory_view` 同时显示“可再加约 57 个”；全程 spawn_blocked 15 次。
- 根因：`_memory_allows` 用 `reserve + per_solver × (len(active)+1)` 与已经扣除现有占用的 `available_mb` 比较，重复计算 active；64MB 估算约是实测 30MB 的 2 倍。
- 证据：`docs/observations.md` OBS-ctr2-07；`arena/dispatcher/allocator.py` `_memory_allows` / `memory_view`。
- 修复：已修：`_memory_allows` 改为 `available >= reserve + per_solver`（现有 solver 占用已在 available 中扣除，不再乘 active）。
- 测试：tests/test_env_allocator.py::test_allocator_memory_gate（active=1 时仍可追加；avail<reserve+per 时拦截）；test_allocator_dynamic_memory_gate。
- lint 规则：L011-memory-gate-double-count（禁止 allocator 中出现 per_solver × len(self.active) 模式；正反例同 test_scripts）。
- 状态：fixed

### M-005 Challenge Graph 并行度低（reason 单 Intent）

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-09 及最终图统计）
- 症状 / 问题：26 条 Intent / 10 题，每题同时最多 1 条未结论 Intent；05:01 全图仅 4 条 open/working 而 58 个 solver；每题 worker 多数只有 1 个，最多 3 个。
- 根因：reason 每轮排他且只产出 1 条新 Intent，要等它 conclude 后才做下一轮。
- 证据：`docs/observations.md` OBS-ctr2-09；ctr-2 最终 `graph.db`。
- 修复：部分已修：reason 新增 `declare_intents` 一次声明 1–4 条独立 Intent 并更新提示词；状态已含 working/unclaimed Intent 数；剩余：explore 追加子 Intent、干活 worker 指标待下一轮观测。
- 测试：tests/test_solver_tools.py::test_declare_intents_multiple、test_schema_filtering。
- lint 规则：无法静态检测（由行为测试覆盖）。
- 状态：open

### M-006 单轮任务长期撞 900 秒超时，迭代过慢

- 日期：2026-12-16
- 来源：运行分析（ctr-2 最终图 Intent 耗时）
- 症状 / 问题：21 条已结论 Intent 中 18 条（86%）耗时 ≥890 秒；bootstrap 多数 921–959 秒（1 次 2052 秒）；60 分钟每题只跑 1–3 轮；唯一快速解出为渗透测试 01 第 2 轮 121 秒。
- 根因：bootstrap/explore 超时均为 900 秒且模型倾向拖到 wrap-up 才落 Fact；每轮只落一次 Fact。
- 证据：ctr-2 最终 `graph.db` Intent 时间戳；`docs/improvement-plan.md` §1/§2。
- 修复：部分已修：提示词已要求完成具体验证/遇阻即 conclude_fact，不拖到超时；超时缩短待下一轮配置实验 A 验证。
- 测试：现有 wrap-up/timeout 测试；实验指标对比待下一轮。
- lint 规则：无法静态检测（由行为测试与实验覆盖）。
- 状态：open

### M-007 Dispatcher 请求被 solver 抢占 + 网关并发写死 8

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-02/06）
- 症状 / 问题：网关 2409 请求 / 2392 完成 / 0 错误 / 24 重试 / 5766 万 tokens；并发固定 8；33 次调度决策中 2 次沿用旧分配，3 次超时日志；平均每次约 2.3 万 prompt tokens。
- 根因：`ModelConfig.max_concurrency=8` 为代码默认且 Dispatcher 看不到网关队列；Dispatcher 与 solver 共用同一并发池，无优先通道。
- 证据：`docs/observations.md` OBS-ctr2-02/06；ctr-2 `/health`、runlog、容器日志。
- 修复：部分已修：网关为 Dispatcher（priority 请求）保留 1 个并发位，新增 in_flight/waiting 指标并通过 ModelClient.health 展示给 Dispatcher；上游并发基准/自适应默认值待做。
- 测试：tests/test_gateway.py::test_gateway_priority_lane_and_health_metrics；tests/test_dispatcher.py::test_render_state_contains_sections（状态含网关指标）；tests/test_scripts.py::test_lint_source_more_regression_rules（L016 正反例）。
- lint 规则：L016-model-concurrency-env（模型并发入口必须保留 ARENA_MODEL_MAX_CONCURRENCY 注入；默认值调整仍待基准实验）。
- 状态：open

### M-008 日志噪音与 Dispatcher 字典遍历错误

- 日期：2026-12-16
- 来源：运行分析（ctr-2，OBS-ctr2-05/10）
- 症状 / 问题：BrokenPipeError 日志 104 行；`dispatcher unexpected error: dictionary changed size during iteration` 1 次。
- 根因：HTTP handler 写回客户端已断开连接；Dispatcher 线程遍历共享字典时被并发修改，日志未带 traceback。
- 证据：`docs/observations.md` OBS-ctr2-05/10；`/tmp/ctr2.log`。
- 修复：已修：graph/gateway/proxy 三个 HTTP handler 捕获 BrokenPipe/ConnectionReset；Dispatcher `_loop` 意外异常事件附带 traceback。
- 测试：tests/test_scripts.py::test_lint_source_new_regression_rules（L012/L013 正反例）与 test_lint_source_more_regression_rules（L017 正反例）；下一轮运行日志验证 0 BrokenPipe 行、0 dispatcher unexpected error。
- lint 规则：L012-broken-pipe（arena 中包含 self.wfile.write 的文件必须处理 BrokenPipeError）；L013-dispatcher-traceback（dispatcher unexpected error 分支必须记录 traceback）；L017-dict-iteration-snapshot（allocator/envcontrol 遍历共享状态字典必须用 list() 快照）。
- 状态：fixed

### M-009 solver 共享 HOME/TMPDIR（隔离边界）

- 日期：2026-12-16
- 来源：CI LLM 审查（agent2 INV-6）
- 症状 / 问题：solver 进程继承 runner 的 HOME/TMPDIR，多个 solver 可经共享家目录/临时目录交换或读取文件，违反“只共享在线环境与图”。
- 根因：BASE_ENV_KEYS 透传 HOME/TMPDIR，allocator 未按 solver 覆盖。
- 证据：`arena/runner.py` BASE_ENV_KEYS；`arena/dispatcher/allocator.py` `_spawn`。
- 修复：已修：runner 不再继承 HOME/TMPDIR；allocator 为每个 solver 设 `HOME=workdir`、`TMPDIR=workdir/.tmp`。
- 测试：tests/test_env_allocator.py::test_allocator_spawn_env_and_paths；tests/test_runner_e2e.py::test_solver_env_injects_target_proxy_and_excludes_secrets。
- lint 规则：L014-solver-home-isolation（runner 的 BASE_ENV_KEYS 禁止 HOME/TMPDIR，allocator 必须设置隔离 HOME/TMPDIR；正反例见 tests/test_scripts.py::test_lint_source_solver_home_isolation_rule）。
- 状态：fixed

### M-010 环境切换破坏正在解题的 solver（严重）

- 日期：2026-12-16
- 来源：运行分析（ctr-4，OBS-ctr4-07；用户强调严重）
- 症状 / 问题：ctr-4 中 30 分钟到期把正在解综合渗透02（已进 Langflow RCE）的靶机关闭并换了新 IP；漏洞挖掘01/渗透测试02 在 bootstrap 刚完、无 working Intent 时被换出且 solver 继续空跑；tick 时模型超时还会阻塞环境 reconcile。
- 根因：env 固定时长到期回收；粘性只看 working Intent（bootstrap/reason 空窗期不保护）；换环境不写 Hint、不撤 solver；模型调用失败/超时阻塞 reconcile。
- 证据：`docs/observations.md` OBS-ctr4-07；ctr-4 runlog（12:47、12:55 环境切换事件）与 facts。
- 修复：已修：粘性扩展为 working/unclaimed Intent、reason 租约、已有探索结论（recent_concluded）都算活跃且优先保留；envcontrol 在到期/关闭/重建时写通用 Hint（不硬编码平台字段，提示重新查询目标地址）；Dispatcher tick 在调模型前先用上次 desired 调和环境；reason 与 Dispatcher 使用 priority 模型客户端；reason 输入改为精简图摘要（business.md 同步更新）。
- 测试：tests/test_dispatcher.py::test_dispatcher_sticky_envs_protects_working_challenges、test_dispatcher_tick_emits_sticky_event；tests/test_env_allocator.py::test_env_controller_writes_hints_on_expiry_and_restart、test_env_controller_hint_callback_failure_is_ignored。
- lint 规则：L026-sticky-env-protection（Dispatcher 必须包含 `_sticky_envs`；正反例见 tests/test_scripts.py::test_lint_source_ctr5_new_rules）。
- 状态：fixed

### M-011 solver 可通过 /proc/1/environ 读取平台 token

- 日期：2026-12-16
- 来源：运行分析（ctr-4，OBS-ctr4-01）
- 症状 / 问题：渗透测试02/综合渗透02 的 Fact 记录从 /proc/1/environ 读到 ARENA_SOLVER_API_BASE/TOKEN 并直连平台 /challenges/start，绕过 Dispatcher 环境控制。
- 根因：runner 与 solver 同 uid=root，进程环境变量对所有进程可读；白名单只过滤 spawn 给 solver 的 env。
- 证据：`docs/observations.md` OBS-ctr4-01；容器内 `/proc/1/environ` 可读且含 token。
- 修复：已修：runner 启动后立即从自身 os.environ 清除 ARENA_SOLVER_TOKEN/ARENA_MODEL_API_KEY/BENCHMARK_TOKEN 等；`ARENA_SOLVER_UID` 设为必需注入（Dockerfile 默认 1000），每个 solver 分配独立 uid/gid（base+offset），workdir 与日志私有（父目录 0711、workdir 0700、日志 0600）且仅该 solver 可访问，防止读到其他 solver 的目录/日志。
- 测试：tests/test_runner_e2e.py::test_scrub_runtime_secrets_removes_credentials；tests/test_env_allocator.py::test_allocator_drops_privileges_when_configured。
- lint 规则：L018-runner-secret-scrub（runner 涉及 ARENA_SOLVER_TOKEN 时必须存在 _scrub_runtime_secrets；正反例见 tests/test_scripts.py::test_lint_source_secret_scrub_and_initial_concurrency_rules）。
- 状态：fixed

### M-012 固定并发上限与上游限流不匹配

- 日期：2026-12-16
- 来源：运行分析（ctr-4，OBS-ctr4-03；用户要求不写死并发）
- 症状 / 问题：上游 workspace 并发限制（当前 20）随环境动态变化；固定 ARENA_MODEL_MAX_CONCURRENCY=16 在 solver 加到 22 时触发大量 429/限流重试（1797 次重试、122 错误）。
- 根因：网关用固定信号量，Dispatcher 不知有效并发，无法自适应。
- 证据：ctr-4 lane 日志 rate_limit_error 与网关健康快照。
- 修复：已修：gateway 新增 AdaptiveLimiter（AIMD：连续成功达到当前有效并发 +1，429 限流减半），/health 暴露 effective_concurrency/rate_limits；状态展示给 Dispatcher；env 增加可选 ARENA_MODEL_INITIAL_CONCURRENCY，硬上限仅作边界由环境注入。
- 测试：tests/test_gateway.py::test_adaptive_limiter_aimd_and_priority_slots、test_gateway_shrinks_effective_concurrency_on_429；tests/test_config.py::test_initial_concurrency_and_solver_uid_config。
- lint 规则：L019-model-initial-concurrency-env（config 必须保留 ARENA_MODEL_INITIAL_CONCURRENCY 注入；正反例同 test_scripts 上述测试）。
- 状态：fixed

### M-013 bootstrap/explore 中途不能产出新 Intent

- 日期：2026-12-16
- 来源：运行分析（ctr-4，OBS-ctr4-04；用户要求不要求 bootstrap 变快而是边分析边产生 Intent）
- 症状 / 问题：bootstrap 900 秒期间除自己外其他 solver 无活可干；旧实现 declare_intent(s) 只在 reason 收尾可用。
- 根因：FINAL_TOOLS 限制与工具实现把 declare 绑定为 reason 专属收尾。
- 证据：ctr-4 graph intents（bootstrap 阶段只有 1 条 Intent）。
- 修复：已修：declare_intent/declare_intents 成为 bootstrap/explore 中途可用的普通工具（不设置 final_action），提示词要求发现独立子问题立即声明；reason 仍作为收尾动作。
- 测试：tests/test_solver_tools.py::test_bootstrap_mid_task_declare_intent_does_not_finish、test_schema_filtering。
- lint 规则：L021-mid-task-declare（tools 必须定义 MID_TASK_TOOLS 并允许 bootstrap/explore 中途 declare；正反例同 test_lint_source_ctr5_new_rules）。
- 状态：fixed

### M-014 reason 任务超时/被限流且输入过大

- 日期：2026-12-16
- 来源：运行分析（ctr-4，OBS-ctr4-02）
- 症状 / 问题：ctr-4 10 次 reason 9 次超时；整张图 YAML 输入大、无优先通道，易排队限流。
- 根因：reason 使用全量图导出 + 普通并发队列 + 180 秒超时。
- 证据：ctr-4 lane 日志 action=None error=timeout；图 Fact 总长约 19KB。
- 修复：已修：reason 改用精简图摘要（Fact 描述截断 400 字、Intent 截断 160 字、Hint 截断 200 字）；reason 使用 priority 模型客户端占用网关保留槽位。
- 测试：tests/test_solver_worker.py::test_reason_graph_summary_truncates_long_facts；tests/test_gateway.py priority 测试。
- lint 规则：L024-priority-model-client（runner/worker 必须 priority=True）；L025-reason-summary-truncation（worker 必须含 `_reason_graph_summary` 与 400 字截断；正反例同 test_lint_source_ctr5_new_rules）。
- 状态：fixed

### M-015 镜像缺少常用 CTF 分析工具

- 日期：2026-12-16
- 来源：运行分析（ctr-4，OBS-ctr4-05）
- 症状 / 问题：运行中日志 Missing module: scapy/Crypto/Cython；缺 z3/sympy/numpy/scipy/bs4/lxml/jq/sqlite3/john/hashcat/fcrackzip/php-cli/mysql 客户端/clang 等，运行期 pip 安装慢且不稳定。
- 修复：已修：Dockerfile 预装上述工具并创建 uid 1000 solver 用户。
- 测试：容器重建后 `import z3, sympy, scapy, Crypto, numpy, scipy, bs4, lxml, PIL` 全部通过（用 Crypto 别名链接）；jq/sqlite3/fcrackzip/hashcat/john/php/mysql/clang 与 uid 1000 solver 用户已装。
- lint 规则：L027-image-ctf-toolchain（Dockerfile 必须包含 z3/sympy/pycryptodome/scapy/jq/sqlite3/hashcat/john/useradd 与 ARENA_SOLVER_UID=1000；正反例见 tests/test_scripts.py::test_lint_dockerfile_toolchain_rule）。
- 状态：fixed

### M-016 solver 无正规渠道获取在线靶机地址（严重）

- 日期：2026-12-16
- 来源：运行分析（ctr-5，OBS-ctr5-01）
- 症状 / 问题：隔离 token（M-011 修复）后，在线题 challenge.md 启动时无 container_addr；环境启动/重建后地址变化也没通知 solver，几乎所有在线题 Fact 都记录“入口地址缺失/无法访问靶机”。
- 根因：PlatformPipeline 只在 runner 内部使用 platform.list_challenges/start；solver 侧只有 submit/status。
- 证据：ctr-5 facts 与 runlog；OBS-ctr5-01。
- 修复：已修：PlatformProxy 新增 `/target`（返回 container_status/container_addr/is_completed），SubmitProxyClient.target_info + SolverTools `target_info` 工具；提示词要求在线题先调用 target_info；环境重建 Hint 附加当前 container_addr。
- 测试：tests/test_platform.py::test_platform_proxy_target_info_endpoint；tests/test_solver_tools.py::test_target_info_tool；tests/test_env_allocator.py::test_runner_env_hint_appends_target_address。
- lint 规则：L022-target-info-tool（proxy 必须有 /target 与 target_info，solver tools 必须有 target_info 与 `_tool_target_info`；正反例同 test_lint_source_ctr5_new_rules）。
- 状态：fixed

### M-017 reason 超时裸结束且工具过多

- 日期：2026-12-16
- 来源：运行分析（ctr-5，OBS-ctr5-02）
- 症状 / 问题：ctr-5 26/26 已结论 Intent 均 ≥890s；reason 几乎全部 action=None error=timeout，多数题停在只有 1 条 Intent，从未进入 explore。
- 根因：reason 暴露 bash/文件等全部工具导致模型拖延；execute_task 对 reason 超时直接返回 None 不 wrap-up。
- 证据：ctr-5 runlog/Graph 统计；lane 日志 132 条 model gateway timeout。
- 修复：已修：reason 工具限制为 read_graph + 最终动作；reason 超时进入 wrap-up（仅 complete_project/declare_intent(s)/noop），无结论时 noop 兜底。
- 测试：tests/test_solver_tools.py::test_schema_filtering（reason 不含 bash/submit_flag）；tests/test_solver_worker.py::test_reason_timeout_releases_lease（wrap_fallback/noop）。
- lint 规则：L020-reason-tool-restriction（reason allowed_tools 必须只返回 read_graph + 最终动作；正反例同 test_lint_source_ctr5_new_rules）。
- 状态：fixed

### M-018 自适应并发 429 连续减半过猛

- 日期：2026-12-16
- 来源：运行分析（ctr-5，OBS-ctr5-03）
- 症状 / 问题：16 并发遇 429 连续从 16→8→4，排队积压导致请求超时。
- 根因：每个 429 立即减半，无时间去抖。
- 修复：已修：AdaptiveLimiter 增加 decrease_window_s（默认 5s），同窗口内只减半一次。
- 测试：tests/test_gateway.py::test_adaptive_limiter_aimd_and_priority_slots（窗口内不减、窗口后再减）。
- lint 规则：L023-adaptive-limiter-debounce（gateway 必须含 `_decrease_window_s` 与窗口判断；正反例同 test_lint_source_ctr5_new_rules）。
- 状态：fixed

### M-019 粘性环境对 0 solver 阻塞题死锁（严重）

- 日期：2026-12-16
- 来源：运行分析（ctr-6，OBS-ctr6-01）
- 症状 / 问题：漏洞挖掘01 已无 solver（调度撤走）但仍有 unclaimed Intent，粘性规则把其环境锁住，Dispatcher 连续 3 次想换出失败，环境槽被阻塞题占着。
- 根因：`_sticky_envs` 只看 working/unclaimed Intent/reason/concluded，不看当前与拟分配是否有实际 solver。
- 证据：`docs/observations.md` OBS-ctr6-01；ctr-6 runlog 19:26–19:30 env_sticky_kept。
- 修复：已修：`_sticky_envs` 增加 `has_worker` 条件（solver_count>0 或拟分配 solvers[code]>0），0 solver 题环境可释放。
- 测试：tests/test_dispatcher.py::test_dispatcher_sticky_envs_protects_working_challenges（无 solver 时释放）。
- lint 规则：L026-sticky-env-protection（保留 _sticky_envs 存在性检查；has_worker 语义由行为测试覆盖）。
- 状态：fixed

### M-020 平台 token 被发往外部下载 URL + 平台状态不可用时误报 solved

- 日期：2026-12-16
- 来源：CI LLM 审查（agent2 INV-8 / INV-10）
- 症状 / 问题：`download_file` 对 `entry.url` 的绝对外部 URL 也带 `Authorization`/`BENCHMARK_TOKEN`；`platform_completed` 为 None 时 `_collect_results` 直接沿用图状态，`solved` 可能把未确认的图状态算成已解出。
- 修复：已修：`ArenaPlatformClient._request` 仅在目标与 base_url 同源时发送 token 头；`_collect_results` 在平台状态不可用时把 completed 记为 `unverified_completed`，report 新增 `platform_confirmed`；`ModelConfig.extra_headers` 设 repr=False。
- 测试：tests/test_platform.py::test_download_file_external_url_does_not_send_platform_token；tests/test_runner_e2e.py hosted profile 断言 completed 且不依赖 access/browser。
- lint 规则：L028-platform-token-same-origin（arena.py 必须含 same_origin、include_auth=same_origin 与 same_host）；L029-unverified-completion（runner 必须含 unverified_completed 与 platform_confirmed；正反例见 tests/test_scripts.py::test_lint_platform_token_and_unverified_completion_rules）；L015 也检查 Dispatcher 使用 solved_provider/platform_solved 平台确认集合。
- 状态：fixed

### M-021 离线题未 start 导致 submit 返回 409 challenge_not_started（严重）

- 日期：2026-12-16
- 来源：运行分析（ctr-8，OBS-ctr8-01）
- 症状 / 问题：逆向工程01 离线解出 flag `rwctf{l1fe_1s_sh0rt_DO0_not_us3_rust}`，submit 两次 409 challenge_not_started（平台要求所有题 submit 前先 start）。
- 根因：只有在线题由 OnlineEnvController 调 start_env；离线题从未 start；solver 自动 start 路径已按安全要求移除。
- 证据：`docs/observations.md` OBS-ctr8-01；ctr-8 逆向工程01 f004。
- 修复：已修（根据 CI 审查改为收口到代理）：runner 不在 staging 启动任何题目；PlatformProxyServer.submit 仅对离线题（meta.online 为 False）在平台返回 not_started 时补一次平台 start 后重试；在线题仍只由 Dispatcher 控制（不自动 start）。
- 测试：tests/test_platform.py::test_platform_proxy_and_submit_client（离线 c2 补 start、在线 c1 不补）。
- lint 规则：L030-offline-challenge-start（runner 禁止 `not challenge.online` 启动环境；proxy 必须含 not_started + online 判断；正反例见 tests/test_scripts.py::test_lint_offline_challenge_start_rules）。
- 状态：fixed

### M-022 附件下载同主机 http/https 被判非同源导致 401（ctr-7）

- 日期：2026-12-16
- 来源：运行分析（ctr-7）
- 症状 / 问题：附件条目 url 为 `http://cyber-arena.chaitin.cn/...` 而 API base 为 `https://`，`same_origin` 判定失败不发 token → 所有附件 401。
- 修复：已修：同主机不同 scheme 时改用 base_url 下的 `/challenges/files` API 路径（不降级明文），外部主机不带凭据。
- 测试：tests/test_platform.py::test_download_file_same_host_scheme_mismatch_uses_api_path；test_download_file_external_url_does_not_send_platform_token。
- lint 规则：L028-platform-token-same-origin（arena.py 必须含 same_origin、include_auth=same_origin 与 same_host 回退）。
- 状态：fixed

### M-023 运行产物文件对所有 solver 可读（ctr-8 后 CI 审查）

- 日期：2026-12-16
- 来源：CI LLM 审查（agent2 INV-6）
- 症状 / 问题：run_dir/runlog.jsonl（含事实与提示）、graph.db、dispatcher.json、report.json 默认 0644，独立 uid 的 solver 仍可读其他题/调度信息。
- 修复：已修：run_dir chmod 0711（可穿越不可列目录），runlog/graph.db(+wal/shm)/report.json/dispatcher.json chmod 0600（仅 runner owner 可读写）；补权限测试。
- 测试：tests/test_runner_e2e.py::test_run_artifacts_are_owner_only。
- lint 规则：L031-run-artifact-permissions（runner 必须含 `_secure_file` 与 `0o711`；loop 必须含 `0o600`；正反例见 tests/test_scripts.py::test_lint_run_artifact_permission_rule）。
- 状态：fixed
