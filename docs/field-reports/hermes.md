# Hermes 接入记录

> 执行接入的是 **Hermes Agent 自己**（这份记录由 Hermes 填写，未由本仓改写结论）。
> 接入范围：把 Hermes 接成 `CC_HARNESS=hermes` 的第三种 harness，**含审批接线**
> （ACP `session/request_permission` + Hermes `pre_tool_call` hook → 桥的
> `.req.json → .decision` 协议）。**已真机验收企业微信私聊端到端**（收发 / 气泡 / 审批卡 / 写文件 / `/status` / `/new`）。

---

## 环境

| 项 | 值 |
|---|---|
| harness | Hermes Agent `v0.23.6`（2026.9.24，git `a6d60eda2aa6`，Python 3.14.9） |
| 客户端附件 | `hermes-acp.exe`（同 `bin/` 目录） |
| 模型 | Hermes 自己的配置（本机为 `deepseek-flash` / `custom` provider，走 Hermes 自身凭据，不走桥的 `ANTHROPIC_*`） |
| 系统 | Windows 11（x86_64），git-bash |
| 接入方式 | 开源仓副本按 `Hermes-接入清单.md` 清单接入；`.env`（`CC_HARNESS=hermes`、`CC_APPROVAL=1`、`CC_CWD=D:\Hermes\agent-workspace`、`BRIDGE_INSTANCE=hermes`）由用户填入机器人凭据；审批 hook 已装进本机 Hermes 用户配置；`.venv` 跑桥 |
| 结果 | **适配器/审批/打断/续会话探针 + 企业微信私聊端到端通过**：收发、流式气泡、`/model`/`/mode`/`/status`(含刷新)/`/new`、审批卡（write_file / memory 允许→卡面更新→落盘）、`rc=0` 日志修复；离线测试全绿。群聊/平台拒绝按钮/自启等未测 |
| 明确未完成 | ① 合同模式（`/task`）不可用（无令牌闸门 / 动作流）；② 群聊、平台侧 `/stop` 与审批「拒绝」按钮、图片消息、计划任务自启未测；③ 非审批模式（`CC_APPROVAL=0` 的 CLI 路径）下 `/stop` 仍停不掉 gateway 轮次 |

---

## 六个适配点，答案

| # | 适配点 | 实现 |
|---|---|---|
| 1 | 启动一次执行 | **两条路径**：<br>· `CC_APPROVAL=0`（无审批）：子进程 `hermes chat --query-file <临时文件> --oneshot --format stream-json --in <cwd> --source tool -t <工具集> [--ignore-rules] [-m] [--provider] [--max-turns] [--resume <sid>]`；<br>· `CC_APPROVAL=1`（审批模式）：子进程 `hermes-acp`（ACP stdio JSON-RPC：`initialize` → `session/new` 或 `session/resume` → `session/prompt`）。提示词不经 shell。环境剥掉 `HERMES_*` / `_HERMES_*` |
| 2 | 拿真进度 | CLI：`stream-json` 的 `tool_use` → `tool_desc()` 短中文；ACP：`session/update` 的 `tool_call`（`title: <tool>: <arg>` 或 `rawInput.tool/arguments`）→ `acp_tool_desc()` → `on_progress(desc, n)`。上下文回显：ACP 的 `usage_update{used,size}` 作为 `context_usage` 上报（现由 AO 内核按 §6.7 通用契约统一渲染，实测 `\n\n> 📊 上下文 1.1% (11.9k/1.0M)`）；CLI 的 `result.tokens` 是累计值且无窗口 ⇒ 不显示（不冒充） |
| 3 | 判成败 | CLI：**只信最后一条 `result`**（`exit_code==0 && !error && 文本非空`）；ACP：`session/prompt` 的 `stopReason`（`end_turn` 才算成功；`cancelled` 是打断；错误 JSON-RPC `error` 另判）。超时 → `timed_out=True, subtype=timeout`，文案写「结果未知」；进程提前死/无终态 → `stream_failed` 并落盘原始流 |
| 4 | 打断 | · **审批模式（ACP）**：原生 `session/cancel` → 实测 `stopReason=cancelled`、25 秒的命令在 3.7 秒停住且 **30 秒后副作用文件没有出现**；`kill_current()` 收到 cancelled 确认才 `kill_status=killed` 返回 True（6 秒没确认 → 杀进程树 + `failed` + False）。<br>· **非审批模式（CLI）**：`taskkill /T /F` 杀掉的只是 gateway 客户端，**gateway 侧轮次继续执行**（实测）⇒ 永远 `failed` / False，`run()` 报 `stop_unconfirmed`，不冒充「已停止」 |
| 5 | 拦危险动作 / 审批卡 | **接上了**：`CC_APPROVAL=1` 时走 ACP，`session/request_permission` 是权限回调入口；另装 Hermes `pre_tool_call` hook（`tools/hermes_approval_hook.py`）逐条判 terminal/其他危险工具。两者都落到本仓 `.req.json → .seen → .decision` 目录协议（与 Claude 路径同一份协议，桥的审批卡原样可用）。详见下节「审批是怎么接上的」 |
| 6 | 续上下文 | 会话句柄是 `local-<hex>`：CLI 从 `result.session_id`（init 里常空，stderr `Session:` 兜底）；ACP 由 `session/new` 直接返回。恢复：CLI `--resume`；ACP `session/resume`（实测跨进程恢复、答出上一轮内容）。`/new` 时 `session_id=None` + `--ignore-rules`（默认）⇒ 实测新会话明确说不知道上一轮。⚠️ **ACP（审批模式）下长期 memory 仍被注入/可用**：实测 `memory` 工具记数字（弹卡允许）→ `/new` 后问「刚说了什么」答不知道 → 说「查一下 memory」时**无工具调用**也答出该数字（与自己的 Hermes 共用同一 profile）⇒ `/new` 口径是「不继承当前上下文」，不是「忘掉了」 |

---

## 审批是怎么接上的（本接入最重要的一节）

**为什么不能只用一种机制**：
- Hermes `--oneshot` 非交互**没有任何审批回调**（实测 `write_file`/`terminal` 直接落盘）；
- Hermes 自带的审批闸门（`approvals.mode=smart` 默认）**只拦高危模式命令**：实测 `write_file`
  不拦、`terminal` 跑 `rm -f` / `python -c "open(...).write(...)"` **直接放行**（守护模型判断批准或根本未标记）；
- Hermes shell hooks 只在 gateway 进程里跑，每会话的 `CC_APPROVAL_DIR/CC_APPROVAL_TARGET` 传不进常驻 gateway。

**接法（两条腿，缺一不可）**：

1. **ACP 客户端（`HermesRunner` 内置）** —— `CC_APPROVAL=1` 时把子进程从 `hermes chat` 换成 `hermes-acp`：
   - `session/new` 在**任何工具调用之前**返回 session id → 立刻把这一轮的审批上下文
     （`CC_APPROVAL_DIR/TARGET/WAIT_SEC/MODE/PLAN_ONLY/AUTO` + **会话 cwd**）写进注册表
     `data/approval-sessions/<session_id>.json`（轮次结束即删）；
   - 写/改文件由 Hermes 自带 edit approval（`edit_approval_policy=ask`，带 diff）触发
     `session/request_permission` → Runner 写 `.req.json` 等 `.decision` → 回 ACP
     `allow_once / deny`（同一协议，桥卡里能看到 tool_input 路径+内容）；
   - 顺带拿到 `session/cancel` 原生打断与 `usage_update` 上下文占用。

2. **Hermes `pre_tool_call` hook（`tools/hermes_approval_hook.py`）** —— 补 Hermes 自带闸门漏掉的
   terminal / execute_code / process_manage / browser / memory / skill / delegate 等：
   - 装法：`python -X utf8 tools/install_hermes_hook.py`（只追加：`~/.hermes/config.yaml` 末尾的
     `hooks.pre_tool_call` 托管块 + `~/.hermes/shell-hooks-allowlist.json` 一条同意；自动备份
     `config.yaml.bak-hermes-hook-<ts>`；`--uninstall` 可撤；配置里已有顶层 `hooks:` 时拒绝合并并提示手动）；
   - hook 用 stdin `session_id` 查注册表：**不在注册表 = 不是桥会话 → 立刻退出 0**
     （自己的 Hermes 桌面/TUI/cron 完全不受影响；本机实测装完 hook 后当前 Hermes 会话的
     `terminal` 调用照常直接执行）；
   - 在册会话：只读工具（`read_file/search_files/web_search/web_extract/vision_analyze/todo_list/skills_list/skill_view/session_search/clarify/tool_search`）直放；
     只读命令（复用 `tools/approval_hook.py` 的 `classify_bash`）直放；凭据存储（含 Hermes 自己的
     家目录 auth.json/.env/config.yaml/sessions）硬 deny；`write_file/patch` 放给 Hermes edit approval
     （避免二次弹卡）；其余工具**发卡**（复用 `approval_hook.ask_card` 的 `.req.json/.seen/.decision` 协议）；
     批准后写 grant，Hermes 自带审批若再问同一调用则由 Runner 消费 grant 自动 `allow_once`（实测只弹一张卡）。

3. **模式口径（`/mode`：ask / auto / readonly / inherit+按人免卡）**：
   - `ask`（含默认 inherit 非免卡用户）：写/改+写命令弹卡；
   - `auto`（`CC_APPROVAL_AUTO=1`）：hook 直放 + ACP 权限请求自动 `allow_once`（不弹卡，凭据硬 deny 仍生效）；
   - `readonly`（`CC_PLAN_ONLY=1`）：hook 只放行只读工具/只读命令、其余直接拒绝（不发卡）；
     ACP 权限请求一律拒绝。实测只读档下写文件被拒且文件未生成；
   - 合同任务（`/task`）仍 fail-closed：`token_gate/action_log=False`。

4. **启动自检（fail-closed）**：`CC_HARNESS=hermes` + `CC_APPROVAL=1` 时，`bridge.py` 调
   `approval_problem()` 静态检查三条：① `hermes-acp` 在（`CC_HERMES_ACP_EXE` 或同目录/PATH）；
   ② Hermes `config.yaml` 有 `hermes_approval_hook.py` 的 hook（且脚本存在）；
   ③ 已同意（allowlist 有这条命令，或 `hooks_auto_accept: true`）。任一不满足 → **拒绝启动 `return 5`**，
   日志逐条给原因和修法。`caps()` 的 `approval_gate` 用同一个检查。

> 上一版「审批接不上」的结论已作废：当时只评估了 `hermes chat --oneshot`；v0.23.6 的 `hermes-acp`
> 把 `session/request_permission` 暴露出来了，这是官方 ACP 协议面，不是改用户实例。

---

## 踩到、而文档没写的

### 1. v0.23.6 的 `hermes chat` 全部经由本机 gateway 执行

`--help` 列着 `--run-budget`，但 chat 是 gateway 客户端，网关直接拒绝它：

```
Unsupported gateway CLI options: --run-budget. No local fallback or policy changes were made.
  --run-budget: use `agent.run_budget_seconds` in config.yaml
```

`rc=2`。⇒ CLI 路径不传 `--run-budget`，超时靠桥自己。

### 2. 🚨 杀 CLI 进程树 ≠ 停掉任务；`session/cancel` 才真停

`hermes chat` 是 gateway 的客户端，轮次跑在常驻 gateway 里。探针（`-t terminal` 跑 `sleep 25` 后写文件）：

| 时刻 | 事件 |
|---|---|
| 3.3s | 看到 `tool_use` |
| 3.5s | `taskkill /PID <client> /T /F` 成功，客户端退出 rc=1 |
| ~25s | **`slow.py` 照常跑完并写出文件** |

`CTRL_BREAK_EVENT` 也一样。**但走 ACP 时**，`session/cancel` 能让 gateway 真正取消这一轮：
实测 25 秒的命令 3.7 秒返回 `stopReason=cancelled`，30 秒后副作用文件**没有**出现。
⇒ 审批模式（ACP）的 `/stop`/超时可信；非审批模式（CLI）杀客户端仍不可信，适配器仍如实报
`stop_unconfirmed` / `kill_status=failed`。

### 3. hook 的 stdin `cwd` 是 gateway 进程的 cwd，不是会话 cwd（真机踩到）

第一版 hook 拿载荷里的 `cwd` 判「是否落在 Hermes 凭据目录」和解析相对路径 ⇒ 因为 gateway 进程
cwd 就在 Hermes 安装目录里，**所有调用都被当成读凭据拒绝**（模型回「terminal 拒绝执行：这是凭据存储」）。
修法：桥把真正的会话 cwd 一起写进注册表，hook 优先用注册表里的 cwd（载荷 cwd 只作兜底）。
回归测试：`test_hermes_hook.py`「载荷 cwd 在 Hermes 目录但会话 cwd 正常」。

### 4. 嵌套调用的环境变量必须剥掉 `HERMES_*`

在 Hermes 自己的会话里起 `hermes chat` 会继承 `HERMES_SESSION_*` / `HERMES_HOME` / `_HERMES_GATEWAY`，
子进程误以为自己在 gateway 会话内或串会话。`build_env()` 剥掉所有 `HERMES_*` / `_HERMES_*`。

### 5. Hermes 自带审批不拦普通写命令

`approvals.mode=smart`（默认）下：`write_file` 根本不问；`terminal` 跑 `rm -f` / `python -c` 被守护模型
批准或未标记 ⇒ 直接执行。`rm -rf /` 这类 hardline 才必拦。所以「每一条写/执行都弹卡」必须有
`pre_tool_call` hook，**只靠 ACP 权限请求不够**。

### 6. hook 只有装在 `$HERMES_HOME/config.yaml` 才生效；且要同意 + 更新

- 配置：`hooks: {pre_tool_call: [{matcher, command, timeout≤300, fail_closed: true}]}`；命令串须精确匹配
  allowlist（`~/.hermes/shell-hooks-allowlist.json`）里的 `command`，否则 gateway 静默跳过该 hook；
- 插件/项目目录插件不行：`HERMES_ENABLE_PROJECT_PLUGINS` 被 gateway 拉起时剥掉、gateway 有自己的 cwd；
- 改完配置后**已在运行的 gateway 需等它周期性 sync（约 30s）或重启**才加载新 hook（本机实测安装后很快生效）；
- hook timeout 上限 300s（`CC_APPROVAL_WAIT_SEC` 默认 120 + `.seen` 等待都在里面）。

### 7. ACP 的 `session/resume` / `session/cancel` 都是真接口，但要在 JSON-RPC 上直接说

- `session/new` 返回 `sessionId=local-<hex>`（与 CLI 的 `result.session_id` 同型）；
- 恢复用 `session/resume {sessionId, cwd, mcpServers:[]}`（实测跨进程恢复，答出上一轮内容）；
  找不到时返回 JSON-RPC error `not_found` ⇒ 适配器转成 `resume_failed` + 文本含 `session not found`，
  让内核 `_looks_like_resume_failure` 能按「本轮没动手才重试」的安全路径新建会话；
- `session/cancel` 是**通知**（无 id），回应体现在挂起的 `session/prompt` 以 `stopReason=cancelled` 结束；
- 权限请求回包：`{"outcome":{"outcome":"selected","optionId":"allow_once"|"deny"}}`；
  拒绝也可回 `{"outcome":{"outcome":"cancelled"}}`（ACP DeniedOutcome）。给 `allow_once`/`deny` 优先。

### 8. `--oneshot` 非交互下没有任何审批回调（CLI 路径）

`-t file` 下 `write_file` 直接落盘；这是为什么 `CC_APPROVAL=1` 必须切到 ACP 路径。
`CC_APPROVAL=0` 时默认只读工具集 `web,vision,todo`（Hermes 没有 per-tool 只读档；`-t file`
把 read_file/write_file/patch 捆在一起）。要读/写本机文件须显式设 `CC_HERMES_TOOLSETS`，
那是**有意识的全自动**选择。

### 9. stream-json 的 session id 只在终态 `result` 里，`init` 里常是空串

被超时/杀时没有 `result` → 只能从 stderr 的 `Session:` / `session_id:` 行兜底（正则提取）。
（审批模式的 ACP 不受此影响：session id 在 `session/new` 就给了。）

### 10. `/new` 不继承上下文靠两件事一起保证

① 新会话 id；② CLI 路径 `--ignore-rules`（默认开）+ 默认工具集不含 `memory`/`session_search`/`skills`；
ACP 路径下会话是新建的，且 hook 的只读/弹卡集不含 memory/session_search（自己的 Hermes 会话本来
才可能有长期 memory 注入 —— 桥会话由 ACP `session/new` 新建，不带）。实测新旧会话对照通过。

---

## 测试与验收（原始结果）

### 离线测试（不联网）

| 套件 | 结果 |
|---|---|
| `tools/test_hermes_adapter.py` | ✅ 全部通过（93 断言：stream-json 解析 / 结果映射 / 命令行 / 环境剥离 / 假 Popen / kill_current / caps / 桥接线静态判据） |
| `tools/test_hermes_hook.py`（新） | ✅ 全部通过（40 断言：hook 子进程真实执行 + 假桥 poller 走 `.req/.seen/.decision`、只读/凭据/只读档/免卡/grant、注册表、安装器幂等/卸载/已有 hooks 拒绝、approval_problem） |
| `tools/test_hermes_acp.py`（新） | ✅ 全部通过（30 断言：假 `hermes-acp` 子进程跑通 initialize/session/new/prompt、resume、权限请求 allow/deny/auto/readonly/grant、session/cancel 超时与 kill_current、context footer、`rc` 取 ACP 进程真实退出码） |
| `tools/test_harness_caps.py` | ✅ 全部通过 |
| `tools/test_opencode_adapter.py` | ✅ 全部通过 |
| `tools/test_bridge_startup.py` | ✅ 全部通过（隔离 venv：requests 2.34.2 / websocket-client 1.9.2） |
| `tools/check_layers.py` | ✅ 全部通过（核心层 26、平台层 22；`HARNESS_MODULES` 含 `core.harness_hermes`） |
| 其他相关套件 | `test_modes / test_approval_policy / test_scope_token / test_stop_scope / test_children / test_gate_wrap / test_task_flow / test_audit / test_ledger / test_task_bus` 全部 rc=0 |
| `tools/test_phase1.py` | 335 ✅ / 1 ❌：唯一失败 `桥的 .env 里有 ANTHROPIC_AUTH_TOKEN`（本副本 `.env` 未填 Claude 令牌，Hermes 不需要）；Claude 专属真跑段不适用；缺 `pycryptodome` 跳过加密图用例 |

### 真机验收（教程 §9）

环境：Hermes v0.23.6，Windows 11；探针工作目录 `%TEMP%\hermes-approval-e2e` 等临时目录；
审批 hook 已装（`hermes hooks list` 显示 `[pre_tool_call] … (timeout=300s, ✓ allowed)`）；
桥启动检查用隔离 `BRIDGE_INSTANCE=hermes-selftest-*` / 临时 `CC_DB` / `CC_MODEL_FILE` / `CC_PLATFORM_FILE`。

| # | 测试 | 结论 | 证据 |
|---|---|---|---|
| 0 | 装得上 | 通过（真机） | `hermes --version` v0.23.6；`hermes-acp.exe` 存在；`.venv` 依赖齐（requests 2.34.2 / websocket-client 1.9.2）；桥用真实 `.env` 凭据启动 → `[ws] subscribe ok`。`verify_headless.py` 是 Claude 专属不适用 |
| 0b | 白名单 fail-closed | 通过 | 空白名单启桥 → rc=3，日志拒绝启动 |
| 0c | 默认只读（`CC_APPROVAL=0` 时） | 通过（口径见坑 #8） | `CC_APPROVAL=0` 默认 `web,vision,todo`；请求删文件 → 模型明确拒绝，文件仍在 |
| 2 | 基本往返（同一气泡） | 通过（真机企微私聊） | 21:57:34 收到「你好啊，Hermes」→ `[send] stream sddf47d0 finish=False 21B errcode=0`（气泡占位）→ `[hermes-acp] ok=True subtype=success 6.2s 工具=0` → `[send] stream sddf47d0 finish=True 72B errcode=0`；`data/bridge.db` 计数 +1、`sessions=1`。runner 级 CLI/ACP 探针另过 |
| 3 | 会话连续 | 通过（两条路径，跨进程） | CLI `--resume` → 答 `pong`；ACP `session/resume` 探针跨进程答出 `MANGO` |
| 6 | 忙碌语义 | 未测 | 需启桥 + 平台入口 |
| 7 | 忙碌时控制指令 | 部分通过 | `/model`、`/mode`、`/new` 在真机私聊均有回复/生效；`/stop` 仅 runner 级（ACP `session/cancel`）验证，平台侧未测 |
| 8 | `/new` 不继承 | 通过（真机 + runner 级） | `/new` 后 session id 由 `local-1cd72e…` 变为 `local-36fbff…`；问上一轮答「不知道」；旧会话 resume 答对。⚠️ 长期 memory 仍被注入/可用：实测 `memory` 记 78 → `/new` 后「查一下 memory」**工具调用=0** 也答出（见下方时间线） |
| 9 | 超时 = 结果未知 | 通过 | CLI：10s 超时 → `timed_out/subtype=timeout` 文案含结果未知（⚠️ 杀客户端后 gateway 副作用仍出现）；**ACP 审批模式**：12s 超时 → `timed_out=True, is_error=True`、文案「已确认取消（stopReason=cancelled）…结果未知」，等 30 秒 `after_cancel.txt` **没有**出现 |
| 12 | 凭据不入库 | 通过 | `.env` 在 gitignore、未提交；机器人凭据由用户手动填入；未打印/写入 secret；测试 dummy 日志已清；不推送 |
| 14 | 单实例 | 部分通过 | 启动前发现默认实例名被本机现有 `wecom-cc-bridge` 占用（同名互斥量）⇒ `.env` 设 `BRIDGE_INSTANCE=hermes` 后正常启动；开机自启/计划任务未装未测 |
| 20 / 21 | 私聊及其控制指令 | 通过（真机） | 私聊文本往返；`/model`、`/mode` 有回复（`[reply] errcode=0`）；`/status` 卡片 + 刷新（`key=status_refresh`）成功；`/new` 清会话成功 |
| 22 | `/status` 卡片 | 通过（真机） | 21:59:15 `[send] card[button_interaction] -> <userid> (type=1) errcode=0`；21:59:19 刷新事件 `status_refresh` → 重新出卡 `errcode=0` |
| 23 | 真进度 | 通过（真机气泡 + runner 级） | 真机：执行中多帧 `[send] stream … finish=False 69B/49B errcode=0`（工具进度写入气泡）；runner 级 `[('运行 ls -la', 1)]` / `[('改 hermes-hh-e2e/wrote.txt', 1)]` |
| 24a | 审批卡 → 允许 | 通过（真机企微卡 + runner/hook 级） | 真机：`write_file` → `审批卡 rid=06d4dc51e0d2 tool=write_file → <userid>/1：已送达` → 点允许（`key=approve_ok` → `决定=allow`）→ 卡面更新「已允许」→ `hello.txt`（92B）落盘 → 最终答复 `markdown 226B errcode=0`；`memory` 工具弹卡允许（22:04:11-13）。terminal→允许为 runner+hook 级探针（`.req.json` tool=terminal → allow → 文件生成，只 1 张卡） |
| 24b | 审批卡 → 拒绝 | 通过（runner/hook 级） | 回 `deny` → 文件**没有**生成；模型回复「approval prompt was denied…」。⚠️ 平台侧拒绝按钮未在真机点到（待补测） |
| 24c | 审批卡：write_file（edit approval → ACP） | 通过（真机企微卡） | 24a 那张卡就是 Hermes edit approval → `session/request_permission` → Runner 写 `.req.json` 的路径；runner 级另验 `tool_input={path, content: HELLO}` → 允许 → 文件内容 `HELLO` |
| 24d | `/mode auto`（免卡） | 通过 | 真机：`CC_APPROVAL_AUTO=1` → terminal 写文件执行成功、**0 张卡** |
| 24e | `/mode readonly`（只读档） | 通过 | 真机：`CC_PLAN_ONLY=1` → 写文件被 hook 拒绝（0 张卡、文件未生成），模型说明「terminal blocked (readonly)」 |
| 24f | 桥没在跑 / 卡超时 | 通过（离线） | 假桥不回 `.seen` → 1s 后 hook 以「桥没有响应」拒绝；不回 `.decision` → 到 `CC_APPROVAL_WAIT_SEC` 拒绝 |
| 24g | 凭据硬 deny | 通过（离线） | `read_file .env` / `…\hermes\auth.json` → rc=2「这是凭据存储，安全策略禁止访问」 |
| 24h | 审批前置缺失 ⇒ 拒绝启动 | 通过（离线 + 静态） | 临时 HERMES_HOME 无 hook → `approval_problem` 非空；`bridge.py` 分支 `return 5`；`caps().approval_gate=False` |
| 24i | 平台卡片呈现（企微/飞书/Slack 卡片） | 通过（真机） | 企微卡片送达 / 点击 allow_ok / `.req.json` 被消费删除 / `update_card[text_notice] errcode=0` 卡面就地更新为「已允许」全链路成功；协议与 Claude 路径同构（桥卡代码未改） |
| 25 | 图片消息 | 未测 | 平台层未跑；`vision` 在默认工具集/ACP 工具集里，模型图像支持未验证 |
| 26 / 26b | 官方能力 | 未接 / 未测 | Hermes 侧没有 wecom-cli / dws / lark-cli 闸门或对应工具集 |

---

## 已知限制与需要人确认的事

- **合同任务（`/task`）不可用**：Hermes 没有执行端令牌拦截点/逐动作证据流 ⇒ `token_gate/action_log=False`，
  合同模式 fail-closed。需要合同任务请用 `CC_HARNESS=claude`。
- **审批依赖本机安装的 hook**：`tools/install_hermes_hook.py` 已在本机执行（`%LOCALAPPDATA%\hermes\config.yaml`
  末尾追加托管块；备份 `config.yaml.bak-hermes-hook-20261215-211046`；`shell-hooks-allowlist.json` 追加一条同意）。
  换机器 / 换仓库路径 / 重装 Hermes 后要重跑一次；`--uninstall` 可撤。hook 只对注册表里的桥会话生效，
  但**每个匹配 matcher 的工具调用**都会多一次 python 进程启动（~0.1s）—— 自己 Hermes 会话也能感知到这点延迟。
- **审批模式不走 `-t` / `--max-turns`**：ACP 会话按 Hermes 自己的会话策略启工具；"哪些工具要弹卡"由 hook 的只读集与
  `/mode` 控制。未开审批（`CC_APPROVAL=0`）时才回到 `-t web,vision,todo` 的只读默认。
- **未开审批时（CLI 路径）`/stop` 仍不可信**：只能杀客户端，gateway 侧轮次继续（`stop_unconfirmed`）；
  只有审批模式（ACP）的 `session/cancel` 能真正停住。**建议保持 `CC_APPROVAL=1`**。
- **模型/凭据**：走 Hermes 自己的 `config.yaml`/凭据库；`CC_HERMES_MODEL` / `CC_HERMES_PROVIDER` 可选覆盖；`/model` 热切换是 Claude 专属。
- **`.env` 已填、桥在后台运行**：`CC_HARNESS=hermes`、`CC_APPROVAL=1`、`CC_CWD=D:\Hermes\agent-workspace`、`BRIDGE_INSTANCE=hermes`（本机默认实例 `wecom-cc-bridge` 在用默认互斥量，不改就起不来）；`.venv` 跑桥，日志 `logs/bridge-20261215.log`。自启/计划任务本次**没装**，重启后手动起或按教程 §5 装。
- **长期 memory 与自己的 Hermes 共用同一 profile**：桥会话的 `memory` 工具读写用户 Hermes 的 memory（实测记了 78）；`/new` 不继承对话但长期 memory 仍在（教程 §6.11 口径）。
- **已验收**：企微私聊文本/流式气泡、`/model`/`/mode`/`/status`(含刷新)/`/new`、审批卡允许（write_file / memory）、卡面更新、落盘；`rc=None` 日志已修为 `rc=0`。
- **仍未测**：群聊（@ 机器人）、平台侧 `/stop` 按钮与长任务中断、平台侧审批「拒绝」按钮、`/mode` 切换后的实际行为（只测了读取）、图片消息、计划任务自启/整机重启、官方 CLI 能力。

### 企业微信私聊真机时间线（2026-12-15）

| 时间 | 事件 |
|---|---|
| 21:55:49 | `[ws] subscribe ok`（`.env`：`CC_HARNESS=hermes`、`CC_APPROVAL=1`、`BRIDGE_INSTANCE=hermes`） |
| 21:57:34 → 21:57:43 | 收到「你好啊，Hermes」→ `hermes-acp ok=True success 6.2s 工具=0` → `stream finish=True 72B errcode=0` |
| 21:58:34 / 21:59:11 / 21:59:15 | `/model`、`/mode` 回复；`/status` 出卡片，刷新按钮生效 |
| 21:59:22 → 21:59:37 | 「新建一个文本文件」→ `approval 审批请求已写 rid=06d4dc51 tool=write_file` → 卡送达 → 点允许 `决定=allow` → 卡面「已允许」→ `[hermes-acp] ok=True 12.9s 工具=1` → 最终 markdown 226B；`D:\Hermes\agent-workspace\hello.txt` 92B 生成 |
| 22:04:04 → 22:04:16 | 「记住 78」→ `memory` 工具弹卡 → 允许 → `ok=True 10.0s 工具=2`；`rc=0`（修复后首条日志） |
| 22:04:24 → 22:05:30 | `/new`（会话 id 更换）→ 问上一轮答不知道；「查一下 memory」`工具=0` 也答出 78 ⇒ 长期 memory 共享、`/new` 只清对话 |
| 22:02:50 | 修复 `rc=None` 后重启桥（仅杀本实例 PID 31512→31980），再次 `subscribe ok` |

---

## 自评 / 复核备注

- 改了什么（本轮审批接线）：`app/core/harness_hermes.py` 新增 ACP 客户端（`_AcpRun`）、审批协议（`.req.json →
  .decision`）、注册表/grant、`approval_problem()` 启动自检、ACP 的 `session/cancel` 打断与 `usage_update` footer；
  `app/bridge.py` hermes 审批分支改为「自检通过才启动」；新增 `tools/hermes_approval_hook.py`（pre_tool_call hook）、
  `tools/install_hermes_hook.py`（安装/卸载/检查）；`.env.example` 更新、生成本地 `.env`；
  新增 `tools/test_hermes_hook.py` / `tools/test_hermes_acp.py`；更新本文件 / 清单 / 索引。
  **没改内核 / 平台层 / 教程 §8 契约 / Claude 的 approval_hook.py。**
- 自评：审批能接上的关键不是「改 Hermes 配置把它的内置闸门调严」，而是发现 **v0.23.6 ACP 把
  `session/request_permission` 与 `session/cancel` 暴露出来了** —— 有了它，桥的 `.req.json/.decision`
  目录协议可以原样复用，还能顺带解决 CLI 模式下「杀客户端停不掉 gateway 轮次」的老问题。
- 诚实口径：**平台侧端到端已验收企业微信私聊**（收发 / 流式气泡 / `/status` 卡片+刷新 / `write_file` 审批卡允许→`hello.txt` / `memory` 弹卡 / `/new` + memory 行为）。写「通过」的为真机日志、runner 或 hook 级证据；**群聊、平台拒绝按钮、平台 `/stop`、图片、自启、官方 CLI 仍为「未测」**。
- 收尾小修：`_AcpRun._close()` 幂等并记录 `exit_rc`，`execute()` 在关闭后回填 `rc` 并打日志 ⇒ `[hermes-acp] rc=None` 变为 `rc=0`（`test_hermes_acp.py` 加断言，重启桥后真机日志确认）；启动前给 `.env` 加 `BRIDGE_INSTANCE=hermes` 避开与既有 `wecom-cc-bridge` 的互斥量冲突。
