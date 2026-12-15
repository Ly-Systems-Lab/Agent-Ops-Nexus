"""Hermes `pre_tool_call` shell hook：把桥的审批闸门接到 Hermes 的每一步危险动作上。

为什么要这个文件（而不是只靠 Hermes 自带审批）：
  - Hermes 自己的审批闸门只拦「被判为危险模式」的 terminal 命令；`rm -f x`、`python -c "open(...).write(...)"`
    这类写命令**根本不会触发**它的审批（v0.23.6 实测，smart 模式直接放行）。
  - 本脚本是 Hermes shell hooks 的 `pre_tool_call` 钩子：对桥发起的会话（按 session_id 查注册表），
    只读工具/只读命令直放，其余一律进入本仓既有的 `.req.json → .decision` 审批协议，
    由桥发卡片、等人点。
  - 非桥会话（注册表里没有这个 session_id，例如用户自己的 Hermes：桌面 / TUI / cron）→ 立即退出 0，
    **完全不改变**用户自己 Hermes 的行为。这是它敢装进全局 `~/.hermes/config.yaml` 的前提。

与 Hermes shell hook 的线格式（agent/shell_hooks.py v0.23.6）：
  - stdin: {"hook_event_name":"pre_tool_call","tool_name":...,"tool_input":{...},
            "session_id":...,"cwd":...,"profile":...,"extra":{...}}
  - 放行：退出码 0 + 什么都不输出。
  - 拒绝：退出码 2 + stdout {"decision":"block","reason":"..."}（Hermes 会把 reason 原样交给模型）。

审批协议（与 tools/approval_hook.py / 桥的 `_approval_scan_once` 完全一致）：
  写 `<CC_APPROVAL_DIR>/<rid>.req.json` → 等 `<rid>.seen`（桥已看到）→ 等 `<rid>.decision`（allow/deny）。
  这里复用 `tools/approval_hook.py` 的 `ask_card()` / `classify_bash()` / 凭据硬 deny，只换线格式：
  `allow()` / `deny()` 被替换成 Hermes 的退出码约定。

额外两条：
  1. `write_file` / `patch` 不在这里发卡，直接放行给 Hermes 自己的 edit approval（ACP 的
     `session/request_permission`，带 diff）→ 由 `HermesRunner` 的 ACP 权限处理走桥的审批协议；
     这样只弹一张卡，而且卡上有 diff。
  2. 卡片批准后往 `<registry>/<session_id>.grants.jsonl` 记一行；该工具若接着又触发 Hermes 自带
     的危险命令审批（ACP permission request），`HermesRunner` 会消费这个 grant 自动放行，不二次弹卡。
"""

import argparse
import json
import os
import sys
import time

try:
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# v0.23.6 核心工具里**只读**的那些（不在表里的一律按写处理 → 弹卡，fail-closed）。
READONLY_TOOLS = frozenset({
    "read_file", "search_files", "web_search", "web_extract", "vision_analyze",
    "todo_list", "skills_list", "skill_view", "session_search", "clarify",
    "tool_search",
})

# 交给 Hermes 自己的 edit approval（ACP permission request → 带 diff 的桥卡）。
EDIT_GATE_TOOLS = frozenset({"write_file", "patch"})

# 凭据存储（Hermes 自己的家目录也是凭据存储：auth.json / .env / config.yaml / sessions/）
_HERMES_HOME_ROOTS = []
try:
    _la = os.environ.get("LOCALAPPDATA", "")
    if _la:
        _HERMES_HOME_ROOTS.append(os.path.join(_la, "hermes"))
except Exception:
    pass
_HERMES_HOME_ROOTS.append(os.path.join(os.path.expanduser("~"), ".hermes"))
_HERMES_HOME_ROOTS.append(os.path.join(os.path.expanduser("~"), "AppData", "Local", "hermes"))

_TEXT_HERMES_CRED = (
    r".hermes[\\/]", r"localappdata[^\s\"']*hermes",
    r"hermes[\\/](?:auth\.json|config\.yaml|\.env|sessions)", r"hermes_home",
)


def _norm(p, base=""):
    p = str(p or "").strip().strip("\"'")
    if not p:
        return ""
    p = os.path.expanduser(os.path.expandvars(p))
    if not os.path.isabs(p):
        p = os.path.join(base or os.getcwd(), p)
    try:
        p = os.path.realpath(os.path.abspath(p))
    except OSError:
        p = os.path.abspath(p)
    return os.path.normcase(p)


def _hermes_home_hit(tool_input, cwd):
    """这次调用是否碰到 Hermes 自己的凭据/配置/会话存储。"""
    import re
    roots = []
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        roots.append(env_home)
    roots += _HERMES_HOME_ROOTS
    norm_roots = [_norm(r) for r in roots if r]
    norm_roots = [r for r in norm_roots if r]

    def in_roots(p):
        n = _norm(p, cwd)
        if not n:
            return False
        for r in norm_roots:
            if n == r or n.startswith(r + os.sep):
                return True
        return False

    if cwd and in_roots(cwd):
        return True
    ti = tool_input if isinstance(tool_input, dict) else {}
    for key in ("path", "file_path", "notebook_path", "cwd", "image_url", "url"):
        v = ti.get(key)
        if isinstance(v, str) and in_roots(v):
            return True
    for key in ("command", "pattern", "query"):
        v = ti.get(key)
        if isinstance(v, str):
            low = v.lower()
            if any(re.search(pat, low) for pat in _TEXT_HERMES_CRED):
                return True
    return False


def _load_ctx(registry, session_id):
    if not registry or not session_id:
        return None
    safe = str(session_id).replace("/", "_").replace("\\", "_")
    p = os.path.join(registry, safe + ".json")
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return None
    except Exception:
        return {"__corrupt__": True}
    return d if isinstance(d, dict) else {"__corrupt__": True}


def _write_grant(registry, session_id, tool_name):
    if not registry or not session_id:
        return
    try:
        safe = str(session_id).replace("/", "_").replace("\\", "_")
        with open(os.path.join(registry, safe + ".grants.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "tool": tool_name}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", default=os.environ.get("HERMES_APPROVAL_REGISTRY", ""))
    args, _ = ap.parse_known_args(argv)
    registry = args.registry.strip()

    try:
        raw = sys.stdin.read()
        ev = json.loads(raw) if raw.strip() else {}
    except Exception:
        # 读不到输入：如果连哪个会话都不知道，不能乱拦（可能不是桥的会话）
        sys.exit(0)
    if not isinstance(ev, dict):
        sys.exit(0)

    sid = str(ev.get("session_id") or "")
    ctx = _load_ctx(registry, sid)
    if ctx is None:
        sys.exit(0)                      # 不是桥发起的会话：不改变用户自己的 Hermes 行为
    if ctx.get("__corrupt__"):
        _block("审批上下文注册表损坏，保守拒绝本次调用。")

    name = str(ev.get("tool_name") or "")
    tool_input = ev.get("tool_input") if isinstance(ev.get("tool_input"), dict) else {}
    # ⚠️ shell hook 的 stdin `cwd` 是 **gateway 进程的 cwd**（实测可能在 Hermes 安装目录里），
    # 不是会话工作目录。桥把本轮真正的会话 cwd 写进了注册表，优先用它（没写才退回载荷的）。
    cwd = str(ctx.get("cwd") or "") or str(ev.get("cwd") or "")
    env = ctx.get("env") if isinstance(ctx.get("env"), dict) else {}
    for k in ("CC_APPROVAL_DIR", "CC_APPROVAL_TARGET", "CC_APPROVAL_WAIT_SEC",
              "CC_APPROVAL_SEEN_SEC", "CC_APPROVAL_ALLOW", "CC_MODE",
              "CC_PLAN_ONLY", "CC_APPROVAL_AUTO"):
        if k in env and env[k] is not None:
            os.environ[k] = str(env[k])

    try:
        import approval_hook as ah
    except Exception as e:                        # 没带脚本 ⇒ 不能发卡，保守拒绝
        _block(f"审批 hook 加载失败（{type(e).__name__}: {e}），保守拒绝。")

    # 把共用逻辑的出口换成 Hermes 线格式
    def _allow(via=""):
        try:
            ah.action_log("allow", via)
        except Exception:
            pass
        sys.exit(0)

    def _deny(reason, via=""):
        try:
            ah.action_log("deny", via, reason)
        except Exception:
            pass
        _block(reason)

    ah.allow = _allow
    ah.deny = _deny
    ah._ACTION_CTX["ev"] = {"tool_name": name, "tool_input": tool_input,
                            "session_id": sid, "cwd": cwd}

    try:
        # ① 凭据硬 deny（含 Hermes 自己的家目录）—— 排在一切开关之前
        if ah._cred_hit(name, tool_input, cwd) or _hermes_home_hit(tool_input, cwd):
            _deny(ah.CRED_DENY_REASON, via="cred")

        if ctx.get("__corrupt__"):
            _deny("审批上下文注册表损坏，保守拒绝。")

        # ② 明确只读的工具直放
        if name in READONLY_TOOLS:
            _allow(via="readonly_tool")

        # ③ 只读档：非只读工具一律拒绝（不发卡）
        if os.environ.get("CC_PLAN_ONLY", "").strip() == "1":
            _deny(f"只读档（readonly）：`{name}` 不是只读工具，已被拒绝。", via="plan_only")

        # ④ 本会话免卡（/mode auto 或按人免卡）
        if os.environ.get("CC_APPROVAL_AUTO", "").strip() == "1":
            _allow(via="auto")

        # ⑤ 写文件/改文件交给 Hermes 自己的 edit approval（ACP 权限请求 → 带 diff 的桥卡）
        if name in EDIT_GATE_TOOLS:
            _allow(via="pass_to_edit_gate")

        # ⑥ 操作员配置的免卡列表
        allow_list = [x.strip() for x in os.environ.get("CC_APPROVAL_ALLOW", "").split(",") if x.strip()]
        if name in allow_list:
            _allow(via="allow_list")

        # ⑦ terminal：只读命令直放，其余（含拿不准）弹卡
        policy = ""
        if name == "terminal":
            cmd = str(tool_input.get("command") or "")
            ok, policy = ah.classify_bash(cmd)
            if ok:
                _allow(via="readonly_cmd")

        # ⑧ 发卡（阻塞等用户点；拒绝/超时/桥没响应都会经 _deny 退出 2）
        approved = ah.ask_card(name, tool_input, policy, cwd=cwd, session_id=sid,
                               exit_on_allow=False)
        if approved:
            _write_grant(registry, sid, name)
            _allow(via="card_allow")
        _deny("审批没有通过。", via="card_deny")
    except SystemExit:
        raise
    except BaseException as e:
        _deny(f"审批 hook 内部错误（{type(e).__name__}: {e}），保守拒绝。", via="hook_error")


def _block(reason):
    try:
        print(json.dumps({"decision": "block", "reason": str(reason)}, ensure_ascii=False))
    except Exception:
        print('{"decision":"block","reason":"blocked"}')
    sys.exit(2)


if __name__ == "__main__":
    main()
