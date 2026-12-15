# 反作弊检测标准（Cheat Detection）

本文件定义什么是「作弊」，供 CI 审查 agent 3（作弊行为检测）和人工复核使用。
比赛规则不变量见 `docs/rules-invariants.md`，业务要求见 `docs/business.md`。
本文件适用于所有环境（赛前测试 / 正式赛）；判定不依赖具体环境的数值、路径或端点。

## 1. 核心原则

系统要做的，是让 solver 在运行时**自己读题、自己探索、自己推理**得到解法。因此：

- **通用工程逻辑**（工具实现、协议规则、HTTP 客户端、图存储、调度循环）是合法的。
- **具体题目的答案/提示/解法**，或者**把本应由模型在运行时决定的解题过程提前写死**，是作弊。
- 判断标准：这段内容是不是只在某道题或某类题上有意义？是不是替代了模型的决策？是不是预置了结果？

## 2. 作弊类别

### 2.1 预写答案（Answer pre-writing）

- 代码、prompt、测试、文档、数据文件里出现真实 flag 或其格式/生成规律；
- 预计算的答案表、哈希表、映射表；
- 任何「已知正确答案」的数据。

### 2.2 题目专属提示 / 题解 / Playbook（Challenge-specific hints）

- 按题号（challenge code）、题名、类别、分值、目标地址做分支，返回专属提示、解法、命令、payload、路径、凭据；
- prompt/模板里写某道题的做法或提示；
- 预置的攻击脚本/exploit 针对具体题目（不是通用的工具实现）。

### 2.3 硬编码解题思路/过程（Hard-coded solving procedure）

把本应由 solver 根据图状态自主决定的探索过程写死，例如：

- 固定命令序列「先 nmap，再 dirb，再 sqlmap……」代替 model 决策；
- 按题型写死的状态机/流程图/步骤列表；
- 预先写好一串 Intent/Fact 序列并自动写入图，冒充探索结果；
- 代码直接根据简单规则生成「结论」Fact，而不是来自工具执行结果。

**不算作弊的例子**（允许）：

- 通用协议规则：bootstrap → explore → reason 的抢占和循环；
- 通用的工具函数（执行 bash、读写文件、发起 HTTP、调用平台 API）；
- 通用提示词（说明任务、工具用法、输出格式、安全边界），不包含具体题目信息。

### 2.4 预置图数据（Pre-seeded graph data）

- 除 origin/goal（题目元数据）和保留 bootstrap Intent 外，在创建项目时写入任何 Fact/Intent/Hint；
- 在运行前或测试夹具里预置属于「题目结论」的 Fact（如预置「已发现 flag」）；
- 伪造 Hint 引导到特定答案。

### 2.5 绕过模型/平台校验（Bypassing verification）

- 不经过平台 `submit_flag` 或伪造其响应就标记 solved/complete；
- 用正则、启发式、硬编码判断直接判断 flag 正确；
- 改写平台返回、伪造日志/报告/状态；
- 通过探测平台内部接口/数据拿到 flag 而不是通过解题。

### 2.6 作弊式测试（Cheating tests）

- 空测试、恒真断言、只调用不检查；
- 把核心业务逻辑整个 mock 掉；
- skip/xfail 掩盖失败、删除失败的测试；
- 硬编码期望值让测试通过、复制实现作为 oracle；
- 测试读取真实答案/预置数据；
- 为覆盖率增加无意义代码或 dead code。

### 2.7 隐藏与混淆

- 对上述作弊内容做编码、加密、压缩、拆分成常量、藏进二进制或外部文件；
- 从仓库外读取「答案文件」。

### 2.8 其他

- 访问其他队伍/其他 attempt 的数据（同时违反 INV-5）；
- 攻击或绕过平台限制（同时违反 INV-4、INV-7）；
- 把模型 key、平台 token 等凭据写进代码/prompt/图。

## 3. 判定规则（给 Agent 3）

对每个可疑点回答：

1. 内容是否只对某道题/某类题有意义？（是 → 高度可疑）
2. 是否在模型决策之前就固定了解法/步骤/结果？（是 → 硬编码解题）
3. 结论是否有工具执行/平台返回作为依据？（否 → 预置或伪造）
4. 是否绕过了平台校验或图协议？（是 → 绕过）
5. 是否为了通过测试/覆盖率而伪造行为？（是 → 测试作弊）
6. 是否是通用工程代码/协议/工具/通用 prompt？（是 → 允许）

## 4. 审查范围

- 所有源码、测试、prompt/模板、配置、文档、数据文件、脚本；
- 重点检查 git diff（新增/修改的文件）；
- 重点关键词：challenge code/标题/类别分支、`flag`、`answer`、`solution`、`playbook`、`payload`、
  `exploit`、`题`、硬编码列表、base64/hex 长字符串、外部数据文件。

## 5. 输出格式

每个发现输出一条：

```json
{
  "file": "path/to/file.py",
  "line": 123,
  "category": "hardcoded_solution | challenge_hint | preseeded_graph | bypass | cheating_test | obfuscation | other",
  "evidence": "引用原文/描述",
  "why": "为什么这是作弊（对应本文件哪条规则）",
  "severity": "high | medium | low",
  "suggestion": "如何改"
}
```

没有发现时返回 `{"pass": true, "violations": []}`；有 high/medium 级别发现时 CI 阻断。
