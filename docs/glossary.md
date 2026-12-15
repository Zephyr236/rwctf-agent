# 术语表（Glossary）

本文件约定项目里统一使用的中英文术语。后续设计、代码、日志、文档都用这里的叫法。

## 角色与运行单元

| 中文 | English | 含义 |
|---|---|---|
| 调度者 | Dispatcher | 全局唯一，由 LLM 决策。能看到整个 attempt 的资源、在线环境、各题与图的状态，负责开关在线环境和分配 solver。 |
| 解题者 | Solver | 自主解题的智能体实例。一道题可以有多个 solver，它们在同一个 Challenge Graph 上探索、协作。 |
| 解题会话 / 尝试 | Attempt | 平台上的一次完整挑战（赛前测试：10 题、5 小时、覆盖全部题目）。 |
| 一轮 / 轮次 | Turn | solver 调用一次模型并执行相应工具动作的过程。 |
| 测评 | Run / Campaign | 本地启动一次 attempt 的完整运行记录（日志、状态、遥测）。 |

## 题目图（参考 Cairn 的 Fact–Intent 图）

| 中文 | English | 含义 |
|---|---|---|
| 题目图 / 探索图 | Challenge Graph | 每道题一张的共享有向无环图；由 Fact（节点）和 Intent（边）组成。 |
| 项目 | Project | 一道题对应的图实例；包含 origin、goal、facts、intents、hints。 |
| 事实 / 事实节点 | Fact | 图中的节点：已确认的客观事实，只有描述文本，无状态标记，只增不改、永久保留。 |
| 起点 / 终点 | Origin / Goal | 项目创建时写入的两个特殊 Fact；Intent 的 `from` 不能包含 `goal`。 |
| 意图 / 探索意图 | Intent | 图中的边：从一个或多个 Fact（`from` 数组）出发的一次探索；`to` 为 null 表示尚无结论，非空表示已结论并指向新 Fact。 |
| 超边 | Hyperedge | `from` 包含多个 Fact 的 Intent，表示多个已知事实共同支撑一次探索。 |
| 提示 | Hint | 图外的补充输入（策略建议、态势评估），不属于图；读图时可参考。 |
| 未认领 | Unclaimed | Intent 尚无结论且 `worker` 为空，等待 solver 认领。 |
| 进行中 | Working / Claimed | Intent 尚无结论且 `worker` 有值（持有租约）。 |
| 已结论 | Concluded | Intent 的 `to` 不为空，已产出结论 Fact，不可再修改。 |
| 抢占 / 认领 | Claim | solver 通过 heartbeat 取得某个未认领（或租约已超时）Intent 的独占权；同一时刻只能有一个 worker。 |
| 心跳 / 续约 | Heartbeat | 认领后持续续约；超过 `intent_timeout` 无心跳则 `worker` 清空，Intent 回到未认领。 |
| 释放 | Release | 当前 worker 主动放弃 Intent，使其立即可被其他 solver 重新认领。 |
| 结论 | Conclude | 原子操作：产出一个新 Fact 并把 Intent 标为已结论。 |
| 完成 | Complete | 判定若干 Fact 已满足 goal，创建指向 goal 的完成边，并把项目标为 completed。 |
| 重开 | Reopen | 外部验证发现完成判断有误（如 flag 被平台拒绝）时，撤销完成态并追加纠错 Fact，项目回到 active。 |
| 持久化图存储 | Persistent Graph Store | 保存每道题 Challenge Graph 的持久化存储；只共享图和在线环境，其他文件在各自目录中。 |

## 图上的任务与理念（参考 Cairn）

| 中文 | English | 含义 |
|---|---|---|
| 起步直推 | Bootstrap | 初始态的一次直接解题尝试（保留 Intent：`from=["origin"]`、`description="bootstrap"`）。 |
| 推理 / 规划 | Reason | 读全图，判断是否已满足 goal、是否需要提出新 Intent；单项目同一时刻最多一个 reason。 |
| 探索 | Explore | 认领一个 Intent，执行探索，产出结论 Fact。 |
| 观察-判断-决策-行动 | OODA Loop | solver 每轮：读全图（Observe）→ 判断局势（Orient）→ 决定下一步（Decide）→ 执行（Act）。 |
| 黑板架构 | Blackboard Architecture | 多个 solver 共享同一块图（黑板），各自读图、写 Fact，彼此不直接通信。 |
| 间接协作 / 信息素 | Stigmergy | solver 之间只通过改变共享图（留下 Fact/Intent）间接协调。 |
| 项目级推理租约 | Reason Lease | 单项目同一时刻只允许一个求解者在做 reason 判断的互斥租约（`project.reason`）。 |

## 环境与资源

| 中文 | English | 含义 |
|---|---|---|
| 在线环境 / 靶场 | Online Environment | 平台为在线题提供的可访问靶机环境。 |
| 环境槽位 | Slot | 在线环境名额（平台限制：同时最多 3 个）。 |
| 环境状态 | Env State | 在线环境的生命周期状态（如 idle / starting / ready / closed 等）。 |
| 资源预算 | Resource Budget | 根据机器实测资源（可用内存、CPU 等）算出的可以养多少 solver 的额度。 |
| 内存利用率 | Memory Utilization | 调度者优化的主要目标：在不超过安全余量的前提下尽量把内存资源用满。 |

## 题目与平台

| 中文 | English | 含义 |
|---|---|---|
| 赛前测试 | Pre-test | 正式比赛前平台提供的测试赛事（10 题、5 小时、可重复发起）。 |
| 题面 / 附件 | Challenge Brief / Handout | 题目描述与平台提供的附件文件。 |
| Flag | Flag | 题目答案；提交给平台校验。 |
