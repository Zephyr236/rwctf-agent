# 运行观察与待办（Observations）

改进策略与验证实验设计见 `docs/improvement-plan.md`。本文件保留每次运行的现象、证据与待修复项。

本文件记录每次测评运行中观察到的现象、证据与待修复项；本轮运行结束后统一分析、修复、补测试并更新
`docs/mistake-ledger.md`。

## 2026-12-16 ctr-2 容器内测评（attempt `01a27d12-5169-708d-bdf6-300961c6a4be`，窗口 60 分钟）

容器：`--memory=5g --memory-swap=6g --cpus=4 --network host`，镜像 `rwctf-agent:dev`（提交 `fb49e77`），
运行入口 `scripts/run_attempt.py --minutes 60 --run-id ctr-2`。

### OBS-ctr2-01（高）完成判定未校验平台确认，误把未解出的题标为 completed

- **现象**：04:35 UTC，`逆向工程 01` 的 reason 任务调用 `complete_project`，图上项目变成 `completed`
  （facts 23→29 阶段；该题 facts=3，完成边 `i002` worker `solver-01a21652-…-0`）。
- **证据**：
  - 完成边文字本身写着「尚未解出 flag；已确认协议为 RSA 密钥交换 + SHA256 派生 + RC4 + Mux + SOCKS5……从而恢复
    rwctf{...}」；
  - 平台 `GET /openapi/v1/challenges` 返回该题 `is_completed=False, correct_flag_count=0, flag_count=1`。
- **根因**：任务提示词要求“只有平台 submit 正确才 complete”，但 `complete_project` /
  `conclude_fact(complete_from=…)` 没有程序层校验；调度者只看图上 `completed` 就认为已解出并停止该题 solver，
  会浪费一道题。
- **修复方向**：
  - 完成工具执行前通过 runner 侧平台代理查询该题的平台状态（`is_completed` / `correct_flag_count`），平台未确认时
    拒绝 `complete` 并返回错误给模型；
  - 调度者/运行结束统计判定“已解出”以平台状态（或平台确认记录）为准，不只信图上 completed
    （ctr-2 最终 report.json 的 solved=2/10 也继承了图上 completed 含误标题，平台真实确认为 1/10）；
  - 补测试：未通过平台确认时 `complete_project` 被拒绝；平台确认后才允许完成。

### OBS-ctr2-02（中）Dispatcher 模型请求被 solver 请求挤占，多次超时沿用旧分配

- **现象**：04:23:51、04:28:06 两次 `reuse previous allocation (invalid or failed model output)`；容器日志
  `dispatcher model error: model gateway unreachable: timed out`（Dispatcher 调用超时 180s）。
- **证据**：网关 `max_concurrency=8`，10 个 solver 持续占满 8 个并发；同时探针看到网关累计 151+ 请求、138+ 完成、
  0 错误；Dispatcher 的请求在网关信号量后排队超过 180s。04:30 后恢复。
- **修复方向**：给 Dispatcher 保留优先通道（例如独立配额/优先队列），或为调度请求预留一个并发位；
  状态里向 Dispatcher 显示网关并发与排队情况。

### OBS-ctr2-03（中）出现 `env_start_by_solver` 事件 ×4

- **现象**：04:30:49、04:31:14、04:31:28 等时间出现 `env_start_by_solver`（solver 通过 submit 代理触发了
  `/start`）；累计十余次，且 04:48:08 启动了不在 Dispatcher 所选 3 个环境内的 `渗透测试 02`（01a1f429）。
- **说明**：只应由 Dispatcher 控制环境；solver 的提交代理在遇到 `challenge_not_started` 时会自动补 start。
  需要核查为什么已启动的题提交时仍返回 not_started，以及是否要允许 solver 触发 start，避免绕过环境控制。
- **修复方向**：排查平台 challenge started 状态与 Dispatcher start 的关系；限制或明确记录自动 start 行为。

### OBS-ctr2-04（中）资源利用率：内存/CPU 大量空闲，瓶颈在模型并发与 bootstrap 阶段

- **实测（04:33 UTC，运行约 14 分钟）**：
  - 在线环境 3/3 已用；solver 10 个（每题 1 个），RSS 合计约 307MB（每约 31MB）；
  - 容器内存 781MB / 5120MB（15%），可用 4.86GB，swap 0，OOM 0；
  - CPU 约 0.87 核 / 4 核（docker 87.25% 单核百分比），load 0.33；
  - 网关 387 请求 / 379 完成 / 0 错误 / 10 重试，8 并发常满。
- **原因**：bootstrap 阶段每题只有 1 个可认领 Intent，多开 solver 无并行收益；模型并发上限 8 成为实际瓶颈；
  5 道无环境槽位的在线题 solver 只能读题面/附件。
- **修复方向**：实测上游可承受后调高网关并发；等 reason/explore 产生多 Intent 后再加 solver；考虑 bootstrap 时段
  为无环境在线题少派人或尽快轮换环境；把“内存安全阀可新增数量”和“网关排队数”展示给 Dispatcher。

### OBS-ctr2-05（低）HTTP 服务客户端断开时打印 BrokenPipeError 回溯

- 容器日志里偶发 `BrokenPipeError: [Errno 32] Broken pipe` 回溯（本地 Graph/网关/代理服务写回响应时对方已断开）；
  不影响结果，属于日志噪音；可在服务器处理器里静默处理。

### OBS-ctr2-06（高）模型网关并发上限 8 是写死的默认值，参赛智能体并不知情

- **现象**：04:44–04:45 UTC 期间，Dispatcher 看到内存充足（可用约 4.5GB）且 CPU 空闲，把 solver 连续加到
  33 → 37 个；模型网关的并发上限实际是固定值 8，多出来的 solver 只是在网关排队。
- **证据**：
  - `arena/config.py` 中 `ModelConfig.max_concurrency = 8`，`load_env_config` 的默认值也是 8；
    可用环境变量 `ARENA_MODEL_MAX_CONCURRENCY` 覆盖，但本轮启动配置未设置，故固定为 8；
  - 网关 `/health`：920 请求 / 905 完成 / 0 错误 / 11 重试，累计 2449 万 tokens；
  - 同期 `docker stats`：内存 2.37GB / 5GB（扣除可回收缓存后可用约 4.51GB）、swap 0、OOM 0；
    CPU 约 0.4 核 / 4 核、load 0.49；
  - Dispatcher 的状态输入里只有资源/环境/图/solver 信息，**没有网关并发与排队数**，无法知道模型通道才是瓶颈。
- **根因**：并发上限是程序写死的默认配置，不是参赛智能体按实测资源/上游能力算出来的；Dispatcher LLM
  也不知道这个数字。
- **修复方向**：
  1. 把模型网关的并发上限、当前在途请求数、排队请求数、近期延迟/错误率提供给 Dispatcher 状态；
  2. 并发上限不写死：保持可注入（`ARENA_MODEL_MAX_CONCURRENCY`），并按上游实测表现做自适应
     （逐步试探 8→16→24…，遇到延迟升高/429/5xx/超时则回落），记录测量结果；
  3. 给 Dispatcher 的模型请求留出优先通道（独立配额/优先队列），避免被 solver 请求挤到超时；
  4. 补对应测试（状态包含网关指标；并发调整逻辑；优先级）。

### OBS-ctr2-07（高）内存安全阀重复计算已有 solver 占用，59 个 solver 时误拦新增

- **现象**：04:50:37 UTC 调度把 solver 目标提高到 72（总和），但 `spawn_blocked`：
  `avail=4174.0 reserve=409.6 per=64.0 max_new=58`，实际 active 到 59 后不再允许新增。
- **证据**：`arena/dispatcher/allocator.py` 的 `_memory_allows()` 用
  `required = reserve + per_solver * (len(self.active) + 1)` 与 `snapshot.available_mb` 比较；
  但 `available_mb` 是**已扣除当前 solver 实际占用后的可用内存**，再乘 `len(active)` 等于把已有 solver
  重复计算一遍（而且按估算 64MB/个 > 实测平均约 30MB/个，提前触发拦截）。
  `memory_view()` 的 `max_new_solvers = (available - reserve) // per_solver` 同样没有考虑 active 占用，
  显示「还可新增约 58 个」与真实「已无法新增」不一致。
- **修复方向**：新增一个 solver 只应校验 `available_mb - reserve >= per_solver_mb`（已有占用已经在
  available 里扣除）；`max_new_solvers` 应换算为真实还能新增数并考虑当前 active/预留；补测试
  （active=59、available≈4.17GB 时按实测仍应放行，而不是因重复计数被拦）。

### OBS-ctr2-08（高）在线环境频繁切换：30 分钟到期回收 + Dispatcher 无粘性 + solver 越权启动

- **现象**：用户观察到在线靶机不断变化，而原题尚未解出。
- **证据（runlog）**：
  - 启动配置 `ARENA_ENV_DURATION_S=1800`（30 分钟，可配变量）；`漏洞挖掘 01`、`渗透测试 01`、`综合渗透 02`
    于 04:19:57–04:20:06 启动，至 04:50:37 满 30 分钟：`综合渗透 02` 标 `expired` 被停，04:52:33 重新启动；
  - 04:44:13 `渗透测试 01` 解出后释放环境给 `漏洞挖掘 02`（合理）；
  - 04:50:37 Dispatcher 把未解出、仍有 6 个 solver 且有进展的 `漏洞挖掘 01` 换下给 `漏洞利用 02`
    （reason 称优先“到期/缺环境却大量进行中工作”的题），没有“未解出且有人在干就不换环境”的约束；
  - 04:48:08 `env_start_by_solver` 启动了当时不在 Dispatcher 3 环境内的 `渗透测试 02`（01a1f429）；
  - 04:51:47 `漏洞挖掘 01` 写入的 Fact 提到“靶机随后被其他 solver 关闭/抢占导致失联”。
- **根因**：环境到期按固定 30 分钟回收；Dispatcher LLM 每轮重挑 3/8 个在线环境且无粘性约束；solver 的
  submit 失败路径会自动调用 `/start`，绕过环境槽位管理。
- **修复方向**：
  1. 环境粘性：题目未解出且有 solver 在执行/推进时不允许换环境，只有解出、到期或长期无进展才更换；
     撤环境时同步撤回该题 solver，避免“无环境仍留多人”；
  2. 核实平台单题环境真实时长上限；可更长则调大 `ARENA_ENV_DURATION_S`；若确为 30 分钟，到期前续期并在
     图上写 Hint 提示环境已重建；
  3. 禁止 solver 触发环境启动（去掉 solver/proxy 的自动 `/start` 路径，环境启停只由 Dispatcher 决定），
     提交遇 not_started 只向 solver 返回错误；
  4. 补测试（环境撤换与 solver 同步、粘性校验、无自动 start）。

### OBS-ctr2-09（高）Challenge Graph 并行度低：58 个 solver 只有 4 条可认领 Intent

- **实测（05:01 UTC，运行约 42 分钟）**：
  - 10 个项目，facts 36（20 条 origin/goal + 16 条新 Fact），intents 22，
    当前只有 4 条 open/working Intent（漏洞挖掘01 i003、漏洞利用02 i003、综合渗透01 i003、密码分析01 i002）；
  - 每题任何时刻最多 1 条未结论 Intent，多数题只有 1 个 worker 连续认领；7 道题正在 `reason` 租约中
    （触发原因 `no_unclaimed_intents`）；
  - 同一时刻容器内有 58 个 solver 进程，绝大多数在排队等新 Intent 或等模型；
  - 4 条 Hint 已被 solver 实际使用（环境约束、JSP 落点、Langflow 要点）；
  - 3 条超边被使用（i003 等来自 2 条 Fact），超边机制正常；
  - 图 completed 2：渗透测试 01 真完成（i003→goal），逆向工程 01 误标（OBS-ctr2-01）。
- **做得好的**：Fact 质量高（1–5KB、带实测证据，部分纠正前一条 Fact 的错误）；bootstrap→reason→intent→
  conclude 链路正常；Hint/超边有人用。
- **问题**：题内 reason 租约排他且每轮只产出 1 条新 Intent，要等它 conclude 后才做下一轮 reason，
  所以每题有效并行只有 1；Dispatcher 却按内存把 solver 加到 50–58 个，图提供的可认领工作远少于 solver 数。
- **修复方向**：
  1. reason 一次产出多条彼此独立的 Intent（2–4 条并行分支），允许多个 solver 同时认领；
  2. 允许 explore 过程中追加新 Intent，或让空等 solver 触发新的 reason，缩短 reason 排他租约占用；
  3. Dispatcher 分配 solver 时参考每题 open/working Intent 数与图进展，而不是只看内存；
  4. `complete_project` 以平台确认作为前置条件（OBS-ctr2-01）。

### OBS-ctr2-10（中）Dispatcher 线程偶发字典遍历错误

- **现象**：ctr-2 容器日志末尾出现 `dispatcher unexpected error: dictionary changed size during iteration`。
- **推测**：Dispatcher 线程遍历共享字典（solver/环境状态或上次分配）时被其他线程修改；需输出 traceback 定位到具体位置。
- **修复方向**：遍历前复制快照（list/copy）或加锁；`_loop` 捕获异常时记录完整 traceback 便于定位。

### ctr-2 最终结果（2026-12-16 05:18 UTC 结束）

- 状态 `deadline`，elapsed ≈ 3622s（60 分钟窗口）；容器自动退出；attempt `01a27d12-…` 已关闭。
- 报告 `solved=2/10` 取自图上 completed（渗透测试 01 真实 + 逆向工程 01 误标）；平台真实确认 **1/10**
  （渗透测试 01，1200 分），平台 `is_completed` 其余均 False。
- 网关统计：2409 请求 / 2392 完成 / 0 错误 / 24 重试 / 57,661,308 tokens。
- 结束资源：total 5120MB，available 5009.5MB，swap 0，oom_kills 0，cpu 4，load 0.55。
- 核心问题汇总：OBS-ctr2-01（误完成）、02（Dispatcher 被模型队列挤超时）、03（solver 触发环境启动）、
  06（网关并发写死 8 且 Dispatcher 不知情）、07（内存安全阀重复计数卡在 58）、08（环境频繁切换）、
  09（图并行度低：58 solver 仅 4 条可认领 Intent）、10（偶发字典遍历错误）。

## 2026-12-16 ctr-3 容器内测评（attempt `01a27e42-a29c-7951-9eda-37f9a9a30738`，60 分钟）

- 配置与 ctr-2 相同（5GB 内存+1GB swap、4 核、`ARENA_ENV_DURATION_S=1800`、默认超时 900/900），镜像含
  提交 `36e72a4` 的全部修复。
- 结果：`status=deadline`，elapsed≈3618s，**platform/图 completed 0/10**；facts 27（新增 7）；
  intents 18（11 未结论、2 进行中、7 已结论，已结论全部 937–1271s 超时）；网关 250 请求 / 229 完成 /
  0 错误 / 42 重试 / 194 万 tokens；容器结束资源正常（可用 5045MB、swap 0、OOM 0）。
- **已验证修复有效**：
  - `env_start_by_solver=0`（ctr-2 为 25）；
  - `spawn_blocked=0`（ctr-2 为 15）；solver 最大活跃 11（ctr-2 为 59）；
  - Dispatcher 状态读到网关指标并在调度理由中引用“在途 7/8、排队 13，不扩量”；
  - reason 一次声明多条 Intent 生效：密码分析01、逆向工程01 各 5 条 Intent（4 条新分支）；
  - `BrokenPipeError=0`（ctr-2 为 104）、`dispatcher unexpected error=0`（ctr-2 为 1）；
  - 无 409/失联 Fact。
- **本轮失败主因：上游模型服务严重拥堵/超时**（非调度失控）：
  - Dispatcher 22 次决策中 9 次模型超时沿用旧分配（日志 9 条 timeout）；
  - 宿主机用同一 key 直接测一条最简单请求也 71.8s 读超时；
  - 60 分钟仅 229 次模型完成（ctr-2 为 2392 次），导致大量任务卡在 900s 超时收尾。
- **新发现**：
  - Dispatcher 模型超时会阻塞环境 reconcile：10:21:28 决定换环境，下一次 reconcile 等到 10:25:44 才执行，
    新环境晚启动约 4 分钟（应把环境维持与 LLM 调用解耦）；
  - 环境粘性只保护 working Intent：10:21 旧环境题无进行中 Intent（处于 bootstrap/reason），被允许轮换到
    3 道新在线题；
  - 任务超时仍集中在 900s（7 条全部超时）。


### ctr-4 最终结果（2026-12-16 13:19 UTC 到期）

- `status=deadline`，elapsed≈3624s；**平台确认解出 1/10**（渗透测试 01，1200 分，12:29:32 提交正确）。
- 图 facts 47（新增 27）；intents 51（23 未结论，3 working，28 已结论里 26 条耗时 ≥890s，中位 1031s）。
- 网关：2305 请求 / 2162 完成 / 122 错误 / **1797 重试** / 71,210,764 tokens；
  高并发下大量 429 限流（`current limit: 20`、`Rate limit exceeded`）。
- 事件：solver_start 35、env_start 7、env_stop 8（shutdown 4、not desired 3、expired 1）、submit 1；
  无 BrokenPipe / 无 dispatcher unexpected error / 无 solver 触发 env_start。
- 环境切换严重问题（用户强调）：
  - 12:30:55 关渗透测试01（已解出，合理）→ 12:33 开渗透测试02；
  - 12:47:45 关漏洞挖掘01（bootstrap 刚完、无 working Intent，被粘性规则允许换出）→ 12:50 开漏洞利用01；
    其 solver 到 12:57:41 才停，10 分钟无环境空跑；
  - 12:55:38 关渗透测试02（not desired，仅 bootstrap 完）与综合渗透02（**expired**，30 分钟到期）；
    12:57:57 启漏洞挖掘02、12:58:11 重启综合渗透02；重启后平台给新地址 `10.201.0.173:80`（旧为
    `10.201.1.157:80`），图里 facts 仍是旧地址，先前在 Langflow 靶机内建立的 RCE 状态/内网侦察全部作废，
    solver 需要重新侦察；关闭到重启间约 2.5 分钟无靶机；
  - 换环境时 solver 未同步撤回/提示；到 expiry 自动重启后没有在图上写新地址 Hint。
- **OBS-ctr4-07（严重）环境切换破坏正在解题的 solver**：
  - 原因：30 分钟到期回收 + Dispatcher 只看 working Intent 的粘性（bootstrap/reason 空窗期不保护）+
    换环境不写 Hint/新地址 + solver 未同步撤回 + LLM 超时会拖延 reconcile；
  - 影响：综合渗透02 已进入 Langflow RCE、摸清内网拓扑，被到期强关换 IP 后进度归零；漏洞挖掘01/渗透测试02
    被提前换出且 solver 继续空跑。
  - 修复方向（本轮结束后实施）：
    1. 粘连性扩展：reason 租约持有、未认领 Intent、最近有 Fact 更新都算活跃，不再被换出；
    2. 环境关闭/重启写 Hint（含新 container_addr 与旧地址失效提示）；换环境同步处理该题 solver；
    3. 环境 reconcile 与 LLM 决策解耦（每轮先用上次 desired 维持环境）；
    4. 核实平台环境时长上限；若确为 30 分钟，到期前续期/提示，而不是解题中途强关换 IP。


### 2026-12-16 ctr-4 后调整实施记录（对应 OBS-ctr4-01…07）

- OBS-ctr4-01 已修：runner 启动后清除自身敏感 env；容器创建 uid 1000 用户并以非 root 运行 solver（ARENA_SOLVER_UID/GID 可注入）。
- OBS-ctr4-02 已修：reason 改用精简图摘要 + priority 模型客户端保留槽位。
- OBS-ctr4-03 已修：网关自适应并发（AIMD），/health 暴露 effective_concurrency/rate_limits，状态展示给 Dispatcher；不在代码里写死外部并发上限。
- OBS-ctr4-04 已修：declare_intent/declare_intents 变为 bootstrap/explore 中途普通工具；提示词要求发现独立子问题立即声明，不必等 bootstrap 结束。
- OBS-ctr4-05 已修：Dockerfile 预装 z3/sympy/numpy/scipy/PIL/pycryptodome/scapy/bs4/lxml/clang/php-cli/mysql-client/jq/sqlite3/fcrackzip/hashcat/john，并创建 solver 用户。
- OBS-ctr4-06/07 已修：粘性扩展到 unclaimed Intent、reason 租约、已有探索结论；env 到期/关闭/重建写 Hint；tick 先调和上次 desired 环境（与 LLM 决策解耦）；切换时优先保留活跃环境。
- 状态：本地门禁通过（ruff、自定义 lint、密钥扫描、覆盖率 96.0%、变异 88.4%）；镜像待重建验证；最终验证需下一轮测评。


## 2026-12-16 ctr-5 容器内测评（attempt `01a27fbc-d651-70d4-9981-14da3f44df50`，手动停止于约 81 分钟）

- 结果：`status=stopped`，solved 0/10；facts 54、intents 38（26 条已结论全部 ≥890 秒超时）；事件 solver_start 40、
  dispatcher_decision 37、env_start 11、env_stop 8、env_sticky_kept 15、submit 1（correct=False）、
  env_start_failed 1（429 environment_cooldown 后重试成功）；网关 2776 请求/2753 完成/4 错误/42 限流，
  自适应并发 16→4→16；容器内 solver 以 1000+offset 独立 uid 运行（隔离生效）；环境重建 Hint 正常写入；
  粘性保护多次保留活跃环境（reason 租约算活跃）。
- **OBS-ctr5-01（严重）隔离 token 后 solver 无法获得在线靶机地址**：
  - ctr-4 之前 solver 通过 `/proc/1/environ` 读 token 自己调平台 get container_addr；ctr-5 隔离（正确）后
    没有正规渠道获取地址——challenge.md 在启动时生成，当时 container_addr 为空；环境启动/重建后没有把新
    container_addr 告诉 solver。Facts 大量记录“目标入口地址缺失/无法访问在线靶机”（综合渗透02、漏洞利用01、
    渗透测试01 等），在线题几乎全部卡死。
  - 修复（已完成）：PlatformProxy 新增 `/target`（查询该题 container_status/container_addr/is_completed），
    SubmitProxyClient.target_info + SolverTools `target_info` 工具（bootstrap/explore/reason 可用）；提示词
    要求在线题先调用 target_info，环境重建后重查；环境重建/启动 Hint 自动附加当前 container_addr；
    补测试与文档。
- **OBS-ctr5-02（高）reason 超时后没有收尾，且 reason 工具集允许 bash 等导致拖延**：
  - ctr-5 中 26/26 已结论 Intent 均 ≥890 秒（reason 几乎全部 `action=None error=timeout`）；日志 132 条
    `model gateway unreachable: timed out`；多数非 bootstrap 题因此停在只有 1 条 Intent，甚至从未进入 explore。
  - 修复（已完成）：reason 工具只保留 read_graph + 最终动作工具（不给 bash/文件/网络）；execute_task 对
    reason 超时也进入 wrap-up（只允许 complete_project/declare_intents/declare_intent/noop），仍无结论则
    noop 兜底而不是裸 timeout。
- **OBS-ctr5-03（中）自适应并发 429 连续减半过猛**：
  - ctr-5 中 16 并发遇 429 连续减到 4，排队积压导致请求超时；修复：AdaptiveLimiter 在 5 秒窗口内最多减半
    一次（decrease_window_s），窗口过后再减；补测试。



## 2026-12-16 ctr-6 容器内测评（attempt `01a2802e-18be-7c88-b62f-6972432e5c5b`，因粘性死锁手动打断于约 44 分钟）

- 关键正向验证：
  - **target_info 修复生效**：综合渗透02 的 bootstrap Fact 以“目标入口 10.201.0.249:80 是 Langflow 1.2.0…”开头，
    并已获得 CVE-2025-3248 RCE、内网 Redis/Jenkins 侦察结果；在线题不再缺目标地址；
  - **渗透测试01 解出**（19:19:20 平台 correct=True，约 30 分钟），完成边落入图中（completed 1/10）；
  - 环境到期 Hint 正确写入（3 题各一条“达到运行时长上限即将关闭并重建”）；
  - 多 Intent 并行良好（facts 38、intents 46、17 working）；环境到期后自动续期启动成功（19:20:56/19:21:22/19:21:26）；
  - 自适应并发与 Dispatcher 偶发超时仍存在（2 次 timeout）。
- **OBS-ctr6-01（高）粘性环境 deadlock：无 solver 的阻塞题仍锁住环境槽**：
  - 19:26–19:30 Dispatcher 连续 3 次想换出漏洞挖掘01 的环境（该题曾有 3 条 unclaimed Intent，但所有 solver 已被
    调度撤走=0，且 f002 记录 target_info 显示环境曾经 stopped/代理失败），但 `_sticky_envs` 只看
    working/unclaimed Intent/reason，不看是否有实际 solver，于是每次都强行保留 → 环境槽被阻塞题占着，
    有 3 个 solver 的漏洞利用01 无法获得环境。平台后来显示该题环境已 available，但 0 solver 也没人能推进。
  - 修复（已完成）：`_sticky_envs` 增加 `has_worker` 条件（当前 solver_count>0 或拟分配 solvers[code]>0 才粘性保留）；
    0 solver 的题环境可以释放给其他题；补测试。
- 另外观察到：调度撤销某题所有 solver 后，该题环境仍被粘性锁住是死锁组合；修复后两者一致。



### OBS-ci-01（CI 基础设施）llm-review 快照截断导致误报

- 2026-12-16：Agent 5 误报 L026 规则缺失，原因是 `scripts/ci_agents.py` 的单文件快照上限 12000 字符
  （总 80000）小于 `scripts/lint_rules.py`（约 17KB）和 `tests/test_scripts.py`（约 26KB），Agent 5
  看不到完整的 L020–L027 规则与正反例测试。
- 修复：MAX_FILE_CHARS 调为 40000，MAX_TOTAL_CHARS 调为 200000。



## 2026-12-16 ctr-7 容器内测评（attempt `01a280d6-…`，启动约 30 秒即打断）

- 现象：所有附件下载 `platform HTTP 401 {"code":"invalid_token","message":"missing or invalid solver token"}`。
- 根因：上一轮为防外部 URL 泄露 token 增加了 `same_origin` 校验，而平台附件条目 url 是
  `http://cyber-arena.chaitin.cn/...` 与 API base `https://...` scheme 不同 → 被判非同源不带 token。
- 修复：download_file 区分同源 / 同主机不同 scheme（改走 base_url 的 `/challenges/files` API，不降级明文）/
  外部主机（不带凭据）；补回归测试。已作废本轮并开新 attempt。

## 2026-12-16 ctr-8 容器内测评（attempt `01a28105-…`，因离线题提交被拒手动打断于约 48 分钟）

- 正向结果：
  - **渗透测试01 解出**（22:48:27 平台确认，solver 启动约 4 分钟，ctr-8 最快记录）；
  - 解出后环境槽立即换给漏洞挖掘02；环境到期（23:15）后冷却重试成功重启（23:16:45/23:17:02），
    Hint 带新地址（`current container_addr=10.201.0.97:80`），粘性保护活跃环境；
  - 多 Intent 并行好（facts 45、intents 52、16 working）；网关 940+ 请求 0 错误、无 429、有效并发 16 满。
- **OBS-ctr8-01（严重）离线题无法提交 flag**：
  - 现象：逆向工程01 离线解出 flag `rwctf{l1fe_1s_sh0rt_DO0_not_us3_rust}`（f004），但 `submit_flag`
    两次返回 HTTP 409 `challenge_not_started`（平台要求 submit 前必须 start，包括离线题）。
  - 根因：环境控制器只对在线题调用 `start_env`；离线题从未被 start；同时之前为防 solver 越权启动环境
    移除了 submit 自动补 start。
  - 修复：runner 在 `_stage_challenges` 统一对离线题（`not challenge.online`）预先调用 `platform_client.start_env`，
    失败记 `offline_start_error` 事件但不阻断；补测试与 L030 lint 规则。
- 其他：环境槽切换（漏洞挖掘01 stopped 无响应 → 换给漏洞利用01）合理；漏洞挖掘01 有 3 条 unclaimed 但
  环境已停止时粘性规则阻止了换出? 实际 23:28 平台显示 stopped 后被换出。


## 此前 live-1 汇总（已完成修复的部分）

- 环境 API 客户端超时（wait=30 vs 30s）导致 start/close 误判：已把默认超时改为 90s，结果以平台状态核对。
- solver 原来能直接拿到平台 token 调 `/challenges/start|close`：已改为 runner 侧 Platform Proxy 代提交，
  solver 环境白名单过滤。
- 固定内存预留 2GB + 256MB/solver 过保守：已改动态预留（上限 8%，256–1024MB）+ 实测 RSS 估算；
  cgroup 可用内存扣除可回收缓存；新增 swap/OOM 展示与 OOM 优先级（solver `oom_score_adj=500`，主进程 `-500`）。
- `spawn_blocked` 重复触发：已把安全阀可新增数量显示给 Dispatcher（本轮观察）。

## 2026-12-16 ctr-4 容器内测评（新模型提供商 opencode.ai/zen/go + deepseek-v4.1-flash，60 分钟，已结束）

配置：与 ctr-2/3 相同容器资源（5GB+1GB swap、4 核），模型换为 `deepseek-v4.1-flash`，`ARENA_MODEL_MAX_CONCURRENCY=16`，
注入 `ARENA_MODEL_EXTRA_HEADERS`（User-Agent + x-opencode-session）。运行中（12:47 UTC 时约 30 分钟）。

### 已观察到的正向结果

- 新上游明显更快更稳：网关 597 请求 / 564 完成 / 21 错误 / 286 重试 / 1938 万 tokens（同期核心指标）；
  但并发 16 以上会触发上游 workspace 并发限制（错误文本 `current limit: 20`，见下）。
- **渗透测试 01 解出**（12:29:32 平台 correct=true，solver 启动后约 5.5 分钟），并即时释放环境换题。
- `env_start_by_solver=0`、`spawn_blocked=0`、无 BrokenPipe/unexpected error；Dispatcher 按网关指标分配
  solver（先降到 9 对齐 9 条 Intent，再随空闲资源逐步加到 20+）；reason 多 Intent 生效（综合渗透02、密码分析01、
  逆向工程01、漏洞利用01 各 4–5 条 Intent）；Dispatcher 依据粘性保留有进展的 3 个环境。
- 图进展：多个题在 bootstrap Fact 里给出真实可利用结论（综合渗透02 已通过 Langflow CVE-2025-3248 在靶机内执行
  命令并摸清内网；渗透测试02 拿到合法签名并定位 SQL 字段注入面；漏洞挖掘02 逆出 ExportServlet 写文件链；
  漏洞利用02 逆向 SVME VM 并定位边界检查缺失；密码分析01 从已知明文恢复部分 lightsocks 替换表）。

### OBS-ctr4-01（高）solver 通过 /proc/1/environ 读取 runner 的 ARENA_SOLVER_TOKEN 与平台地址

- 证据：`渗透测试 02` f001、`综合渗透 02` f001 明确写“从 /proc/1/environ 读取 ARENA_SOLVER_API_BASE/TOKEN，
  绕过默认坏掉的 socks5 代理直连 platform 调用 POST /challenges/start”。容器内验证 sudo/id=root，`/proc/1/environ`
  可读且含 `ARENA_SOLVER_TOKEN`。
- 根因：runner 与 solver 同 uid=root，进程环境变量对同容器内所有进程可读（`/proc/<pid>/environ` 权限 loosened 到
  root）；之前的环境白名单只限制了 spawn 给 solver 的 env，没保护 runner 自身环境。
- 修复方向：runner 启动后把平台 token/敏感环境变量从自身 environ 移除（保存到内存/私有 fd），或 solver 以非 root
  uid 运行并限制 `/proc/1/environ` 读取；验证 solver 无法读到 token。
- 测试：容器内验证 `tr '\0' '\n' < /proc/1/environ` 不含 token；单测验证 runner 清理 env。

### OBS-ctr4-02（高）reason 任务几乎全部超时/被限流

- 证据：ctr-4 lane 日志 10 次 reason 任务中 9 次 `action=None error=timeout`，仅 1 次 `action=declare` 成功；
  bootstrap 13 次全部成功 conclude。模型错误统计：21 次 `model gateway unreachable: timed out`、16 次
  `rate_limit_error ... current limit: 20`、11 次 `Rate limit exceeded`。
- 根因：reason 需读整张图并推理，180s 超时 + 20 并发下排队/限流，且图快照全量输入（10 题 Fact 共约 19KB 字符）。
- 修复方向：精简 reason 的图输入（摘要/最新 Fact 而非全量）；reason 单独优先通道/更长超时；自适应并发；
  bootstrap/explore 途中即可 declare_intents 让其他 solver 有活干（见 OBS-ctr4-04）。

### OBS-ctr4-03（中）上游并发限制是动态属性，不应写死

- 证据：上游 429 响应文本 `Your workspace has reached the concurrency limit for this model (current limit: 20)`；
  当前配置固定 `ARENA_MODEL_MAX_CONCURRENCY=16`，而调度已把 solver 加到 22，会触发 429 重试。
- 用户要求：不能写死“并发=20”，要由参赛智能体自己得出。
- 修复方向：模型网关实现自适应并发（AIMD：连续成功逐步加、遇 429/限流减半退避），环境变量只给硬上限/初始值；
  把当前有效并发、在途、排队、限流次数作为指标展示给 Dispatcher；解析上游错误文本中的 limit 只作为软参考，
  不硬编码；补自适应并发单测。

### OBS-ctr4-04（中）bootstrap/explore 应能边分析边产生新 Intent

- 用户要求：不要求 bootstrap 变快；而是允许它在分析过程中就产出新的 Intent，不必等到结束（conclude_fact）。
- 修复方向：将 `declare_intent` / `declare_intents` 变为 bootstrap/explore 任务中可随时调用的普通工具（不影响
  最终收尾工具 conclude_fact/release_intent）；提示词要求发现独立子问题时立即 declare_intents，让空闲 solver
  立即认领；补测试（bootstrap 中途 declare 后其他 worker 可认领；仍必须 conclude_fact 收尾）。

### OBS-ctr4-05（中）镜像工具缺口（实测）

- 缺失：z3、sympy、numpy/scipy、pycryptodome（日志 `No module named 'Crypto'`）、scapy（`No module named
  'scapy'`）、bs4/lxml、jq、sqlite3 CLI、john/hashcat、fcrackzip、ropper/checksec/one_gadget、php/mysql 客户端、
  go/rustc/cargo、clang、docker/podman。已有：gdb/radare2/objdump/readelf/nm/strings/python3/java/javac/jar/
  tshark/tcpdump/nmap/sqlmap/node、pwntools/capstone/unicorn/cryptography/requests/elftools/yaml。
- 修复方向：镜像预装常用 CTF 分析依赖（至少 z3-solver、sympy、pycryptodome、scapy、beautifulsoup4、jq、
  sqlite3、hashcat/john、fcrackzip、ropper/checksec、php-cli/mariadb-client），避免运行期联网安装失败/耗时。

### OBS-ctr4-06（低）环境粘性仍只覆盖 working Intent

- 证据：ctr-3 10:21 旧环境题处于 bootstrap/reason（无 working Intent）被轮换。ctr-4 期间 3 个环境保持稳定。
- 修复方向：将 reason 租约持有/最近 Fact 更新也视为活跃，避免解题中途被换走。

## 2026-12-17 Cairn 架构重构

### 决策

按用户指示，参赛智能体运行时架构尽可能对齐 Cairn 风格：调度不再依赖 LLM 决策，而是由确定性 Dispatcher 读取
Challenge Graph 并按固定规则派发任务；Worker 以 CLI 子进程运行并通过 JSON 任务契约与 Dispatcher 交互；
Dispatcher 成为唯一图协议写入者。旧版 LLM Dispatcher（solver 数量分配、内存安全阀、在线环境决策）、
Solver 直接读写图与 wrap-up 图工具、按 solver 的 lane 工作目录与 `_sticky_envs` 粘性环境启发式等方案全部被取代。

### 变更内容

- **确定性 Dispatcher**（`arena/dispatcher/scheduler/loop.py`）：无 LLM 调度循环；每轮读取所有项目摘要，按
  bootstrap / reason / explore 规则派发任务；reason checkpoint 仅在 facts 增加、hints 增加、open intents `>0 -> 0`
  或尚无 checkpoint（初始触发）时触发；并发由 `ARENA_MAX_WORKERS`、`ARENA_MAX_RUNNING_PROJECTS`（0=全部）、
  `ARENA_MAX_PROJECT_WORKERS`、`ARENA_WORKER_MAX_RUNNING` 控制；Intent/reason 租约由 Dispatcher 认领、心跳与释放；
  健康检查支持 `startup_only` / `startup_and_task` / `disabled`，unhealthy/rejected 使用短冷却窗口；
  项目非 active、停止信号或 deadline 时取消运行中任务并终止 Worker 进程。
- **唯一协议写入者**：bootstrap/reason/explore 的写图（conclude、create intent、complete、hint、租约）只在
  Dispatcher 侧任务执行器中发生；Worker 进程没有任何图 API 工具。
- **Worker CLI**（`arena/worker/cli.py` 等）：`python -m arena.worker.cli --session-id ... --prompt ... [--resume]`
  子进程；工具为 bash/bash_output/kill_job/read_file/write_file/edit_file/list_dir/submit_flag/target_info；
  session 历史保存在 `workspace/.arena/sessions/<id>.json` 支持同会话 `--resume` 收尾；模型请求经本地
  `ARENA_GATEWAY_URL`，不持有平台/模型 token。
- **任务契约与两阶段收尾**（`arena/dispatcher/contracts.py`、`prompts/default/*.md`）：bootstrap 主阶段返回
  `fact + complete`（仅平台确认解出时），超时/输出解析失败同 session 进入 `bootstrap_conclude` 只返回 `fact`；
  explore 返回 `description`，超时/解析失败进入 `explore_conclude`；reason 返回 `complete` / `intents`
  （最多 `ARENA_REASON_MAX_INTENTS`）/ noop；失败路径释放 Intent/reason 租约；图 YAML 快照写入项目工作区文件并在
  prompt 中引用。
- **每项目隔离工作区**（`arena/dispatcher/runtime/workspace.py`）：每题一个 `workspaces/<challenge>/` 工作区
  （同题 Worker 共享、跨题不共享）；注入 `ARENA_SOLVER_UID` 时每项目分配独立 uid/gid，`HOME`/`TMPDIR` 强制指向
  工作区。
- **在线环境槽位与 envcontrol**（`arena/dispatcher/envcontrol.py`）：最多 `ARENA_MAX_ONLINE_ENVS` 个活跃在线题
  确定性获得环境槽位（`_env_holders`），在完成/不再 active 前保持稳定；`_env_ready_codes` 门控派发；
  envcontrol 处理 start/close、失败冷却重试、到期（`ARENA_ENV_DURATION_S > 0`；0 表示不本地到期）与自动 Hint。
- **平台代理与完成门禁**：代理提供 `/submit`、`/status`、`/target`；仅离线题在 `not_started` 时由代理补一次
  start，在线环境仍只由 Dispatcher 控制；complete 前必须经 `confirm_complete`
  （`proxy_server.challenge_completed`）平台确认，未确认时 reason 拒绝并写反馈 Hint、bootstrap 保留 Fact。
- **配置收口**：`arena/config.py` 新增/调整运行时、任务、Worker、Worker CLI 配置项；旧
  `ARENA_DISPATCH_MODEL_TIMEOUT_S`、`ARENA_MEMORY_RESERVE_MB`、`ARENA_PER_SOLVER_MB`、
  `ARENA_HEARTBEAT_INTERVAL_S`、`ARENA_IDLE_BACKOFF_S` 移除（完整表见 `docs/environments.md`）。

### 预期改进

- 去掉调度层的模型调用后，消除 Dispatcher 因模型排队/超时导致的调度停滞与旧分配沿用；调度行为可确定性测试与复现。
- Dispatcher 独占协议写入，避免 Worker 并发直写图时的协议竞态、错误 complete 与 wrap-up 工具不一致；契约校验
  统一拦截非法输出。
- 两阶段同 session conclude 在超时/解析失败时仍能落盘已确认结论，减少 900 秒任务“无产出”的浪费。
- reason checkpoint 降低无新事实时的无谓 reason 调用，同时允许一次提出多条并行 Intent，提升图并行度。
- 每项目独立工作区与 uid/gid、最小 Worker 环境、0600 运行产物减少跨题读取与凭据泄露风险。
- 确定性环境槽位减少在线环境频繁切换/失联，重建/关闭 Hint 与环境地址重查让 Worker 能恢复目标连接。

### 待验证

- 需在下一轮测试环境测评中验证：实际解题率与任务时长分布、两阶段 conclude 的触发率与 Fact 质量、reason
  契约输出合规率、多 Intent 并行度、环境槽位稳定性、Worker 健康检查开销与失败率。
- 已同步更新 `docs/business.md`、`docs/plan.md`、`docs/rules-invariants.md`、`docs/environments.md`、
  `docs/glossary.md`、`docs/mistake-ledger.md`（含 M-024）与 `README.md`。

