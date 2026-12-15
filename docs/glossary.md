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

## 题目图

| 中文 | English | 含义 |
|---|---|---|
| 题目图 / 探索图 | Challenge Graph | 每道题一张的共享图；solver 在图上探索、协作完成解题。 |
| 节点 | Node | 图上的一个状态/信息单元（具体语义待确认：发现、事实、假设或子目标）。 |
| 边 | Edge | 节点之间的转移或关系（如一次动作及其结果、一次推导）。 |
| 前沿 | Frontier | 当前可以继续探索的节点集合。 |
| 抢占 / 认领 | Claim (preemptive) | solver 以抢占方式从 frontier 取得要探索的节点。 |
| 持久化图存储 | Persistent Graph Store | 保存每道题 Challenge Graph 的持久化存储；只共享图和在线环境，其他文件在各自目录中。 |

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
