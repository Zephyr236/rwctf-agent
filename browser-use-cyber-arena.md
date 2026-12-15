# 用 browser-use 操作 Cyber Arena 测试平台

这份文档只讲一件事：怎么用本机装好的 `browser-use` 去操作比赛平台（https://cyber-arena.chaitin.cn），
包括登录态检查、找比赛、发起/查看 attempt、点「启动接入」、查看状态等常见操作。

> 本文档是给**开发智能体（Coding Agent）**在赛前测试/调试时使用的操作手册。
> **参赛智能体（Competition Agent）运行时不使用 browser-use**，只从环境注入的配置启动。

---

## 1. 本机环境

- `browser-use` 1.x 已装好（uv tool），连接的是常驻 Chromium，不是它自带的 Playwright 浏览器。
- Chromium 以 CDP 方式监听 `http://127.0.0.1:9222`，环境变量 `BU_CDP_URL=http://127.0.0.1:9222`
  已写在 `~/.profile`、`~/.bashrc`、`/etc/environment` 里。
- 浏览器资料目录：`/root/.browser-use-profile`（登录 cookie 存在这里，所以通常打开就是已登录状态）。
- Chromium 是 `nohup` 起的，WSL 重启后需要重新拉起，用这个幂等脚本：

```bash
~/.local/bin/browser-use-chromium-start
```

- 确认能连上（只读，不会开新标签）：

```bash
timeout 60 browser-use <<'PY'
print(list_tabs())
PY
```

- 连接有问题时运行 `browser-use --doctor`，按它的提示处理。
- 多个人/多个子任务同时用浏览器时，用 `BH_OWNER=<名字>` 前缀隔离各自的标签页：

```bash
BH_OWNER=work1 browser-use <<'PY'
...
PY
```

---

## 2. browser-use 基本用法

一般用 heredoc，helpers 已经自动导入，直接写 Python 即可：

```bash
browser-use <<'PY'
print(page_info())
PY
```

每个标签页/命令都在后台跑，不会弹到前台。第一次导航用 `new_tab(url)`，之后「当前标签页」会保持。

### 最常用的函数

| 用途 | 用法 |
|---|---|
| 开新标签并导航 | `tab = new_tab("https://cyber-arena.chaitin.cn/")` |
| 等页面加载完 | `wait_for_load()` |
| 看当前页面（url/title/宽高/滚动位置） | `page_info()` |
| 执行 JS / 读 DOM | `js("document.body.innerText")` |
| 读无障碍树（找按钮、链接的最可靠方式） | `cdp("Accessibility.getFullAXTree")["nodes"]` |
| 取元素坐标 | `cdp("DOM.getBoxModel", backendNodeId=n)["model"]["content"]` |
| 按坐标点击 | `click_at_xy(x, y)` |
| 输入文字 | 先点击输入框，再 `cdp("Input.insertText", text="...")` |
| 截图 | `capture_screenshot("/tmp/shot.png")` |
| 列标签页 | `list_tabs()` |
| 切到某个标签页 | `switch_tab(tab)` |
| 标记/收尾 | `mark_tab(tab, "deliverable")`、`release_tabs()` |

说明：

- 找按钮/链接优先用无障碍树（AX 树），不要靠截图猜坐标。AX 节点里看 `role` 和 `name`，
  用 `backendDOMNodeId` 配合 `DOM.getBoxModel` 算中心点（`content` 数组里奇数位是 x、偶数位是 y）：

```python
def center_of(backend_node_id):
    q = cdp("DOM.getBoxModel", backendNodeId=backend_node_id)["model"]["content"]
    return sum(q[0::2]) / 4, sum(q[1::2]) / 4
```

- `js(...)` 适合读页面文本、看某个元素是否存在，例如：

```python
print(js("document.body.innerText.slice(0, 2000)"))
```

- 只有在用户要求「把浏览器切到前台」时才调用 `activate_tab(tab)`；平时都留在后台。
- 整个任务结束后再调用 `release_tabs()`；想保留给用户的页面用 `mark_tab(tab, "deliverable")`。
- 页面有验证码/人机挑战时：不要刷新或切走，调用 `solve_captcha()` 并等待。

---

## 3. 打开平台、确认登录态

```bash
browser-use <<'PY'
tab = new_tab("https://cyber-arena.chaitin.cn/")
wait_for_load()
print(page_info())
print(js("document.body.innerText.slice(0, 1500)"))
PY
```

- 如果你看到的是比赛列表/控制台，说明 profile 里的登录态有效。
- 如果跳到登录页：**停下来告诉用户手动在浏览器里登录**；不要用脚本输入账号密码，也不要把密码写进命令历史。
- 登录 cookie 保存在 `/root/.browser-use-profile`，浏览器不删、profile 不删就会一直在。

---

## 4. 平台上的常见操作（控制台）

以下操作都在网页控制台里完成，用 browser-use 点按钮即可；括号里是对应的 `/v1` 接口，方便核对。

### 4.1 找比赛

打开首页后会看到赛事列表。常用赛事：

| 比赛 | competition id |
|---|---|
| 赛前测试（官方） | `01a23b11-4e3e-7254-9228-4bdfd424c62f` |
| 真题练习赛（练习） | `01a23a48-f64f-7d80-8c94-d02641fafd54` |
| 正式赛（官方） | `01a22bf2-040c-7232-8643-549f5341376a` |

点进比赛页面，页面里能看到题目数、时长、当前参赛者、进行中的 attempt 等。
（也可以在浏览器地址栏直接打开：`https://cyber-arena.chaitin.cn/competition/attempts/<attempt-id>`。）

### 4.2 创建参赛者（interactive）

赛前测试/练习赛用 `interactive`（本地交互）模式即可：

1. 在比赛页面找到「创建参赛者 / participant」入口。
2. `name` 随便填一个（如 `test1`），`kind` 选 **interactive**。
3. 提交后列表里出现这个参赛者。
   （接口：`POST /v1/competitions/{competitionId}/participants`，body `{"name": "...", "kind": "interactive"}`。）

### 4.3 发起 attempt

1. 在参赛者/比赛页面点「发起 attempt / 开始挑战」。
2. 创建成功后跳到 attempt 页面，页面列出本次全部题目（赛前测试 10 题）、剩余时间（5 小时）。
3. 注意：
   - 同一比赛同时只能保留 1 个进行中的 attempt；
   - 赛前测试允许重复发起（配额约 99 次），正式赛只有 1 次；
   - attempt 总时长 5 小时，到期自动结束。
   （接口：`POST /v1/competitions/{competitionId}/attempts`，body `{"participantId": "..."}`。）

### 4.4 「启动接入」

interactive attempt 需要让平台把访问通道准备好：

1. 在 attempt 页面点 **「启动接入」** 按钮。
2. 等大约 1 分钟；页面上会出现接入信息（WireGuard 配置 / SOCKS5 地址和账号）。
3. 之后才能通过 SOCKS5 访问在线题的靶机（在线题的 `container_addr` 形如 `10.201.x.x:80`）。
   （接口：`GET /v1/attempts/{attemptId}/access`，返回 `socks5Endpoint`、`socks5Username`、`socks5Password`、
   `expiresAt`、`peerIp`、`wireGuardConf` 等。）

### 4.5 「Agent 凭据」

attempt 页面上的「Agent 凭据」区域会显示一个 `st_...` 的 solver token：

- 它代表**这一次 attempt**，只能读这一次 attempt 的题目，不能读别的 attempt；
- 它是密钥：不要截图，不要贴到日志/聊天/命令历史里；
- 解题端用它调用 `https://cyber-arena.chaitin.cn/openapi/v1/challenges` 等接口
  （请求头 `Authorization: Bearer st_...` 或 `BENCHMARK_TOKEN: st_...`）。

### 4.6 查看状态 / 关闭

- attempt 页面能看到当前状态（进行中/已结束）、每题是否已解出、环境状态等。
- 关闭：
  - 关闭**整个 attempt** 不可恢复（接口 `POST /v1/attempts/{attemptId}/close`）；
  - 关闭**单题环境**必须带 `challengeId`，不带 `challengeId` 就是结束整个 attempt。
- 不确定的时候先别点关闭，先截图/读页面确认按钮含义。

---

## 5. 可直接复用的代码片段

### 5.1 列出页面上所有按钮和链接

```bash
browser-use <<'PY'
nodes = cdp("Accessibility.getFullAXTree")["nodes"]
for n in nodes:
    role = (n.get("role") or {}).get("value", "")
    name = (n.get("name") or {}).get("value", "")
    if role in ("button", "link") and name:
        print(role, "|", name)
PY
```

### 5.2 按文字找元素并点击

```bash
browser-use <<'PY'
def click_text(needle):
    nodes = cdp("Accessibility.getFullAXTree")["nodes"]
    for n in nodes:
        name = (n.get("name") or {}).get("value", "")
        role = (n.get("role") or {}).get("value", "")
        if needle in name and role in ("button", "link"):
            bid = n.get("backendDOMNodeId")
            if not bid:
                continue
            q = cdp("DOM.getBoxModel", backendNodeId=bid)["model"]["content"]
            x, y = sum(q[0::2]) / 4, sum(q[1::2]) / 4
            print("click:", role, name, "at", round(x), round(y))
            click_at_xy(x, y)
            return True
    print("not found:", needle)
    return False

click_text("启动接入")
wait_for_load()
print(page_info())
PY
```

### 5.3 等某段文字出现（轮询页面文本）

```bash
browser-use <<'PY'
import time
def wait_for_text(needle, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        txt = js("document.body.innerText") or ""
        if needle in txt:
            return True
        time.sleep(2)
    return False

print(wait_for_text("socks5", 120))
print(js("document.body.innerText.slice(0, 3000)"))
PY
```

### 5.4 截图保存

```bash
browser-use <<'PY'
print(capture_screenshot("/tmp/cyber-arena.png"))
PY
```

之后可以用读文件工具查看 `/tmp/cyber-arena.png` 确认页面内容。

---

## 6. 注意事项

1. **不要攻击平台本身**；只做平台允许的页面操作。不要用脚本对平台发大量并发请求。
2. **不要泄露凭据**：solver token（`st_...`）、`~/.cyber-arena-token`、平台登录 cookie 都不要写进文档、
   终端输出或截图里。
3. **不要随手点「关闭 attempt / 结束」**：整个 attempt 关掉不可恢复；发起 attempt 和关闭都有冷却时间，
   连续操作可能被平台限流（返回 409/429）。
4. **不要用脚本自动输入登录密码**；登录态失效时让用户在浏览器里自己登录。
5. 多个任务共用一个浏览器时给每次调用加 `BH_OWNER=<名字>`，结束用 `release_tabs()` 收尾。
6. 平台的其他接口资料（`/v1` 与 `/openapi/v1` 的区别、字段含义）属于平台公告/规则范围，
   以平台页面和官方说明为准。
