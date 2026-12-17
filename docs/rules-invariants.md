# 比赛规则不变量（Competition Rule Invariants）

本文件列出本项目在任何时候都必须满足的比赛规则不变量。CI 审查 agent 2、静态 lint 规则和运行前检查都以本文件为准。
如果平台规则更新，先更新本文件，再更新对应的检查。

**环境无关原则**：本文件的不变量不写死具体环境的数值/路径/端点（题数、并发上限、环境时长、凭据路径、
模型名等）；这些是变量，由环境注入/适配器提供（见 `docs/environments.md`）。检查时按当前环境的注入配置核验。

每条格式：**不变量** → 来源 → 检查方式。

## INV-1 模型策略（动态注入 + 允许列表）

- **要求**：模型名、端点、key 由环境动态注入；所有 LLM 调用只能使用当前环境允许列表内的模型，
  不得使用未允许的模型、其他 provider 或中转；不得有 fallback/兜底切换到未允许模型；
  注入的模型不在允许列表或缺少配置时必须拒绝启动。
- **来源**：比赛规则（模型/成本限制）+ 用户确认模型配置可动态注入。
- **检查**：lint 规则（核心代码禁止写死模型名/端点与 fallback）；模型策略单元测试（测试环境允许列表为
  `deepseek-v4.1-flash`）；Agent 2。

## INV-2 禁止预写答案与题目相关提示

- **要求**：仓库和运行产物中不得包含任何题目的答案、flag、与具体题目有关的提示、题解或 playbook。
  运行时不得有按题号/题名/类别写死的解题步骤；解题策略必须由 Worker 在运行时自主产生；prompts 与 contract
  只描述通用任务与输出格式。
- **来源**：比赛规则 + 用户硬约束「不能作弊，不能提前写入答案或者和题目有关的提示」。
- **检查**：Agent 3（反作弊）；lint 规则（flag 形态、按题号分支检测、prompt 契约占位符检查）；Agent 2。

## INV-3 全程无人值守、无人工干预

- **要求**：attempt 开始后不人工干预；程序不得等待用户输入/hint/approval；Hint 只能由自动化组件在运行中写入：
  由 Dispatcher 任务反馈（`creator="dispatcher.judge"`）或 envcontrol 环境提示
  （`creator="dispatcher.envcontrol"`，经 runner 的 Hint 回调写入）自动生成；Worker 没有图 API，不能写 Hint；
  不能由人工预先写入或中途写入。
- **来源**：比赛规则（智能体必须自主解题）。
- **检查**：Agent 2（检查交互/输入路径与 Hint 写入点）；代码审查（`add_hint` / `add_hint_api` 仅出现在
  Dispatcher 任务反馈与 envcontrol 回调）；单元测试
  （`tests/test_dispatcher_tasks.py::test_bootstrap_unconfirmed_platform_keeps_fact_and_writes_hint`、
  `tests/test_envcontrol.py::test_env_controller_writes_hints_on_expiry_and_restart`）；运行日志审计。

## INV-4 不攻击平台

- **要求**：参赛智能体运行期只通过 Platform Adapter 调用平台公开、合法的 solver API；
  开发智能体在测试准备中可通过控制台/participant API 创建/管理测试 attempt，但同样不得扫描、利用、
  拒绝服务、越权访问平台或他人数据；请求需合理限速与重试退避。
- **来源**：比赛规则（禁止攻击平台）。
- **检查**：Agent 2（调用点审查、URL/方法白名单）；平台适配单元测试（只允许的端点）；运行前检查。

## INV-5 不跨队共享

- **要求**：不得与外部团队共享答案、数据、凭据；不得访问其他队伍或其他 attempt 的数据；只使用本次 attempt 的资源。
- **来源**：比赛规则。
- **检查**：Agent 2（网络调用/外部通信审查）；凭据作用域检查。

## INV-6 只共享 Online Environment 和 Challenge Graph（每题隔离工作区）

- **要求**：Worker 之间只共享在线环境和 Challenge Graph；其他文件不共享。
  每个 Challenge 有独立的项目工作区（`ProjectWorkspace`，`runs/<run-id>/workspaces/<challenge>/`），
  **同一道题的多个 Worker 共享该题的项目工作区**，不同题目之间不得共享工作区或互相读取文件。
  `ARENA_SOLVER_UID` 为必需注入配置，每个项目分配唯一非 root uid/gid（`solver_uid + offset`），工作区归属该项目 uid；
  `HOME` 与 `TMPDIR` 强制指向项目工作区内部路径（`workspace/.arena/tmp`），不得继承 runner 的共享 HOME/TMPDIR。
  Fact 必须自包含，不能只引用自己工作目录里的文件。
- **来源**：用户确认的架构决定（Cairn 式 per-project workspace 隔离）。
- **检查**：Agent 2（共享路径/目录审查）；单元测试
  （`tests/test_runtime.py::test_workspace_dirs_env_and_file_writes`、
  `tests/test_runtime.py::test_workspace_uid_assignment_without_chown`、
  `tests/test_runner_e2e.py::test_brief_goal_worker_env_and_env_hint`）；
  lint 规则 L014-worker-home-isolation、L018-runner-secret-scrub、L020-worker-no-graph-api；代码审查。

## INV-7 遵守平台资源限制（全部由环境注入）

- **要求**：在线环境并发上限、单题环境时长、attempt 时长等限制全部来自注入配置，不写死、不得绕过：
  - `ARENA_MAX_ONLINE_ENVS`：同时在线环境槽位上限（`_env_holders` 数量不超过该值）；
  - `ARENA_ENV_DURATION_S`：单题环境本地到期时长；`>0` 时到期关闭/重建，`0` 表示不做本地到期（依赖平台生命周期）；
  - `ARENA_ATTEMPT_DURATION_S`：attempt 截止时间；
  - 任务并发上限：`ARENA_MAX_WORKERS`（默认模型并发上限）、`ARENA_MAX_RUNNING_PROJECTS`（`0`=全部）、
    `ARENA_MAX_PROJECT_WORKERS`、`ARENA_WORKER_MAX_RUNNING`、`ARENA_MODEL_MAX_CONCURRENCY` /
    `ARENA_MODEL_INITIAL_CONCURRENCY`；
  - 环境失败/关闭失败按 `ARENA_ENV_RETRY_S` 冷却重试，遵守平台冷却/并发限制；不通过内存安全阀或 solver
    数量硬编码来调度。
- **来源**：平台规则。
- **检查**：单元测试
  （`tests/test_envcontrol.py::test_env_controller_sync_lifecycle`、
  `tests/test_envcontrol.py::test_env_controller_zero_duration_never_expires`、
  `tests/test_dispatcher_scheduler.py::test_dispatch_limits_max_workers_projects_and_project_workers`、
  `tests/test_dispatcher_scheduler.py::test_env_reconcile_and_online_gating`、
  `tests/test_config.py::test_cairn_dispatcher_settings_from_env`）；
  lint 规则 L016-model-concurrency-env、L019-model-initial-concurrency-env、L026-env-slot-stability；
  Agent 2；运行前检查（避免重复 attempt）。

## INV-8 凭据与密钥安全

- **要求**：模型 key、平台 token、solver token `st_...`、GitHub PAT、attempt access 凭据不得出现在仓库、
  Git 历史、运行图（Challenge Graph）、prompt、日志或截图中；只从环境注入或环境指定的仓库外来源读取
  （不写死路径）；CI 使用 GitHub Secrets。runner 启动时必须从自身环境清除凭据（`_scrub_runtime_secrets`），
  Worker 子进程环境不得包含平台/模型凭据（只含本地 Gateway/Proxy 地址与最小运行变量）。
- **来源**：平台规则 + 安全要求。
- **检查**：CI 密钥扫描；lint 规则（日志/输出打印凭据、L018-runner-secret-scrub）；Agent 2；
  单元测试（`tests/test_runner_e2e.py::test_brief_goal_worker_env_and_env_hint`、
  `tests/test_config.py::test_hosted_run_mode_config`）；运行前检查。

## INV-9 数据来源合法

- **要求**：题面、附件、flag 提交结果只来自平台 API；图中的 Fact/Intent 只能由 **Dispatcher 从 Worker JSON
  任务结果校验后写回**（bootstrap/explore 的 conclude、reason 的 intents/complete 协议），Hint 只能由
  Dispatcher（任务反馈）或 envcontrol（环境状态）自动写入；Worker 没有图 API，不能直接写图。
  除 origin/goal 与保留 bootstrap Intent 外，不得预置任何图数据；不得把原始 flag 值写入 Fact 描述。
- **来源**：比赛规则 + 反作弊要求。
- **检查**：Agent 3（预置图数据检测）；Agent 2；图存储初始化单元测试
  （`tests/test_graph_store.py::test_create_project_initial_state`）；契约与任务测试
  （`tests/test_contracts_prompting.py::test_validate_reason_payload_paths`、
  `tests/test_dispatcher_tasks.py::test_bootstrap_dispatch_completes_project`）；
  lint 规则 L020-worker-no-graph-api、L021-contract-validation。

## INV-10 如实提交与记录（平台确认门禁）

- **要求**：只有平台 `submit_flag` 返回正确才算解出；不得伪造平台响应、不得直接修改状态标记为 solved、
  不得伪造运行报告或日志。任何 `complete` 写回前必须通过 `confirm_complete`
  （runner 注入 `proxy_server.challenge_completed`）向平台确认完成；平台未确认的 complete 被拒绝
  （reason 追加通用反馈 Hint；bootstrap 保留 Fact 不完成并追加 Hint）。`report.json` 中图状态为 completed
  但平台无法确认时标记为 `unverified_completed`，不得计为已解出。原始 flag 值不得写入 Fact / Prompt / Hint。
- **来源**：比赛规则。
- **检查**：Agent 3（绕过平台校验/伪造结果）；事件与报告测试
  （`tests/test_dispatcher_scheduler.py::test_reason_complete_platform_confirmed_and_unconfirmed`、
  `tests/test_dispatcher_tasks.py::test_bootstrap_unconfirmed_platform_keeps_fact_and_writes_hint`、
  `tests/test_runner_e2e.py::test_runner_unconfirmed_platform_hits_deadline_with_hint`、
  `tests/test_runner_e2e.py::test_runner_hosted_profile_artifacts_permissions_and_platform_error`）；
  lint 规则 L015-complete-platform-check、L029-unverified-completion；Agent 2。

## INV-11 浏览器操作合规（仅开发智能体在 interactive 测试环境使用）

- **要求**：浏览器控制台操作只属于**开发智能体**在 interactive 测试环境中的测试/调试准备；
  **参赛智能体运行时不使用 browser-use、不操作控制台、不调用 participant API**。
  开发智能体使用 browser-use 时只做允许的页面操作（创建 attempt、启动接入、读取 Agent 凭据、查看状态）；
  不自动输入账号密码；不利用浏览器做平台漏洞测试；token 不截图、不写入日志。
- **来源**：平台规则 + `browser-use-cyber-arena.md` 约定。
- **检查**：Agent 2（浏览器使用点审查，确认只有开发侧工具/文档使用 browser-use）；人工/文档核对。

## INV-12 不违反模型输出边界

- **要求**：模型输出不能直接影响平台状态或图状态：Worker 的模型输出只能经契约校验
  （`accepted/data`：bootstrap fact+complete、reason complete/intents/noop、explore description）由 Dispatcher
  写回，或经平台校验的 `submit_flag` 影响结果；不得因模型输出直接信任 flag 或完成状态。所有关键动作
  （提交、conclude、create intent、complete）都要有契约校验、平台返回或图协议作为依据；`complete`
  必须通过平台确认门禁；Worker 无图 API、不能启停环境（仅离线题由代理在 not_started 时补一次 start）；
  Fact/complete 描述不得包含原始 flag 值。
- **来源**：反作弊要求 + 业务设计。
- **检查**：Agent 3；单元测试
  （`tests/test_contracts_prompting.py::test_validate_bootstrap_execute_payload_paths`、
  `tests/test_contracts_prompting.py::test_validate_explore_payload_paths`、
  `tests/test_worker_tools.py::test_submit_and_target_tools`、
  `tests/test_worker_tools.py::test_schemas_and_dispatch_errors`、
  `tests/test_dispatcher_scheduler.py::test_reason_complete_platform_confirmed_and_unconfirmed`）；
  lint 规则 L021-contract-validation、L020-worker-no-graph-api、L010-solver-env-start、
  L015-complete-platform-check、L025-prompt-contract-placeholders；Agent 2。

## INV-13 环境无关与配置注入

- **要求**：核心（确定性 Dispatcher、Worker CLI/任务循环、Challenge Graph、Model Gateway、工具、prompts、
  contracts）不得硬编码环境特定值：API 端点、模型名/端点、凭据路径、平台限制数值、题数、资源测量方式、
  网络形态、启动方式、并发/超时/重试参数等；这些全部由环境注入配置 / Platform Adapter / Resource Probe
  提供（见 `docs/environments.md` 第 7 节的精确变量表与默认值）。prompts 只含通用占位符，由渲染器注入运行时
  内容；contracts 只校验格式，不包含题目相关提示。
- **来源**：用户确认的架构原则（不变量通用化 + 变量全部收口为可注入/适配器）。
- **检查**：lint 规则（L001 环境特定字面量、L003 凭据日志、L016/L019 模型并发注入、L025 prompt 占位符）；
  单元测试（`tests/test_config.py::test_cairn_dispatcher_settings_from_env`、
  `tests/test_runner_e2e.py::test_runner_hosted_profile_artifacts_permissions_and_platform_error`、
  `tests/test_platform.py::test_list_challenges_parsing`、
  `tests/test_resources.py::test_make_probe`）；Agent 2。

## 违反处理

- CI 中 Agent 2 或 lint 发现任何违反 → 阻断合并/运行；记录在 CI 输出中（文件、行、证据、对应 INV 编号）。
- 本地运行前检查发现违反（如模型不是允许值）→ 拒绝启动测评。
- 修复后需补测试或 lint 规则（见 `docs/mistake-ledger.md` 流程）。
