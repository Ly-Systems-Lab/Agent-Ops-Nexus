"""Hermes 运行器（第三类 harness）：两条执行路径。

与 `Runner`（Claude Code）/ `OpencodeRunner` 同形：`run / kill_current / clear_stop /
clone / caps / live_model`，内核只通过 `HarnessCaps` 认它。

实测基线：Hermes Agent v0.23.6（2026.9.24，git `a6d60eda2aa6`，Python 3.14.9）。

两条路径（按审批开关切换，见 `run()`）：

1. **`CC_APPROVAL=1`（审批模式，走 ACP）**：子进程 `hermes-acp`，JSON-RPC
   `initialize → session/new|resume → session/prompt`。
   - 写/改文件走 Hermes 自带 edit approval 的 `session/request_permission`
     → 写本仓 `.req.json → .seen → .decision` → 回复 `allow_once / deny`；
   - terminal 等其余工具由 Hermes `pre_tool_call` hook（`tools/hermes_approval_hook.py`）
     逐条拦：只读工具/只读命令直放、凭据硬 deny、其余弹桥卡；hook 只认注册表里的桥会话
     （`data/approval-sessions/<session_id>.json`），不影响用户自己的 Hermes 会话；
   - `/stop` 用 ACP `session/cancel` 原生打断（v0.23.6 实测能真正停住 gateway 轮次）。
   - 审批前置（`hermes-acp` 存在 / hook 已配置 / 已同意）由 `bridge.py` 调
     `approval_problem()` 自检，缺一条就**拒绝启动**（fail-closed），不假装有闸门。

2. **`CC_APPROVAL=0`（无审批，走 CLI）**：`hermes chat --query-file --oneshot
   --format stream-json`。默认只给 `web,vision,todo` 三个只读工具集（没有任何写本机 /
   执行命令的工具）；要读写本机文件或跑命令，必须显式设 `CC_HERMES_TOOLSETS`。
   - v0.23.6 的 `hermes chat` 是 gateway 客户端，轮次跑在本机常驻 gateway 里：
     `taskkill /T /F` 杀掉客户端后 gateway 侧的工具**继续跑并落了副作用**（实测），
     且 `--oneshot` 非交互下没有任何审批回调。所以这条路径的 `kill_current()` 不把
     "客户端退出了"说成"任务已停止"：`kill_status=failed`、`run()` 报 `stop_unconfirmed`
     （结果未知）；`/stop` 与超时请保持 `CC_APPROVAL=1`（ACP）。
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime

from common import LOGDIR, PROGRESS_RAW_CAP, ROOT, log, read_version
from core import context_footer
from core import hermes_runner as _hr
from core.harness_caps import HarnessCaps
from core.runner import _clip, _kill_tree, _short_path

# 默认工具集：**只读**。Hermes CLI 没有 per-tool 只读档（`-t file` 把 read_file /
# write_file / patch 捆在一起），所以默认干脆不给任何写本机 / 执行命令的工具集。
# 需要读文件/跑命令时由人在 .env 显式设 CC_HERMES_TOOLSETS（如 `file,terminal,web`）。
DEFAULT_TOOLSETS = "web,vision,todo"

# 没开审批时的兜底上限：Hermes 默认不限轮次；给一个能停住的数，避免模型循环刷工具。
DEFAULT_MAX_TURNS = 24

# 停不下来时的统一说明（`run()` 与 `kill_current()` 的日志都用它，避免两处口径漂移）。
STOP_UNCONFIRMED_TEXT = (
    "⚠️ `/stop` 只终止了 Hermes CLI 客户端进程；Hermes v0.23.6 的会话轮次实际跑在"
    "本机常驻 gateway 里，实测**不会被一起停掉**（副作用可能仍在继续）。\n"
    "> 语义是**结果未知**：请先核实实际状态（文件 / 进程 / 远端），别直接重发。"
)

def tool_desc(name, inp):
    """把 Hermes 的一次 `tool_use` 压成气泡里的一行进度（只给看得懂的短描述）。"""
    inp = inp if isinstance(inp, dict) else {}
    name = name or "?"
    if name == "read_file":
        return "读 " + _short_path(inp.get("path"))
    if name in ("write_file", "patch"):
        return "改 " + _short_path(inp.get("path"))
    if name == "search_files":
        pat = _clip(str(inp.get("pattern") or ""), 40)
        return ("找 " if inp.get("target") == "files" else "搜 ") + pat
    if name == "terminal":
        return "运行 " + _clip(str(inp.get("command") or ""), 40)
    if name == "web_search":
        return "搜网 " + _clip(str(inp.get("query") or ""), 40)
    if name == "web_extract":
        urls = inp.get("urls") or []
        first = urls[0] if isinstance(urls, list) and urls else inp.get("url") or ""
        return "取网页 " + _clip(str(first), 40)
    if name == "vision_analyze":
        return "看图 " + _clip(str(inp.get("image_url") or inp.get("path") or ""), 40)
    if name == "todo_list":
        return "更新待办"
    if name == "skills_list":
        return "列技能"
    if name == "skill_view":
        return "用技能 " + _clip(str(inp.get("name") or ""), 34)
    if name == "skill_manage":
        return "改技能 " + _clip(str(inp.get("name") or ""), 34)
    if name == "memory":
        return "记笔记"
    if name == "delegate_task":
        return "派子任务 " + _clip(str(inp.get("goal") or inp.get("description") or ""), 34)
    if name == "process_manage":
        return "管进程 " + _clip(str(inp.get("action") or inp.get("pid") or ""), 30)
    if name == "execute_code":
        return "跑脚本"
    if name == "clarify":
        return "待你确认"
    if name == "session_search":
        return "搜历史会话"
    if name == "browser_exec" or name.startswith("browser"):
        return "用浏览器"
    if name == "text_to_speech":
        return "转语音"
    if name == "cronjob_manage":
        return "管定时任务"
    if name.startswith("kanban_"):
        return "看板 " + name
    if name == "computer_use":
        return "用桌面"
    return "用 " + name


_SESSION_RE = re.compile(r"(?:session_id:|Session:)\s*([A-Za-z0-9_.\-]+)")


class _StreamAcc:
    """一次 run 的 stream-json 归集（**只信最后一条 result**；坏行 / 非 JSON 跳过）。"""

    def __init__(self, on_progress=None):
        self.on_progress = on_progress
        self.result = None
        self.init = None
        self.events = 0
        self.tools = 0
        self.bad = 0
        self.last = None
        self.text_parts = []
        self.session_id = ""
        self.stderr = ""
        self.raw = []
        self.raw_bytes = 0
        self.raw_dropped = 0

    def feed(self, raw):
        line = (raw or "").strip()
        if not line:
            return
        if not line.startswith("{"):
            # 老版本会往 stdout 插一行 `Session: …` 的纯文本；其余非 JSON 行算坏行
            m = _SESSION_RE.search(line)
            if m and not self.session_id:
                self.session_id = m.group(1)
            else:
                self.bad += 1
            return
        try:
            d = json.loads(line)
        except Exception:
            self.bad += 1
            return
        if not isinstance(d, dict):
            self.bad += 1
            return
        self.events += 1
        t = d.get("type")
        self.last = t if t != "system" else f"system/{d.get('subtype')}"
        b = len(line) + 1
        if self.raw_bytes + b <= PROGRESS_RAW_CAP:
            self.raw.append(line)
            self.raw_bytes += b
        else:
            self.raw_dropped += 1
        if t == "result":
            # 多条 result 时**只信最后一条**（协议规定终态只有一条；重放/重连可能多打）
            self.result = d
            if d.get("session_id"):
                self.session_id = str(d.get("session_id"))
        elif t == "system":
            if d.get("subtype") == "init":
                self.init = d
                if d.get("session_id") and not self.session_id:
                    self.session_id = str(d.get("session_id"))
        elif t == "text":
            if d.get("text"):
                self.text_parts.append(str(d.get("text")))
        elif t == "tool_use":
            self.tools += 1
            if self.on_progress:
                try:
                    self.on_progress(tool_desc(d.get("name"), d.get("input")), self.tools)
                except Exception as e:                 # 进度是锦上添花，不能拖垮这一轮
                    log.warning("[hermes] on_progress 抛错（已忽略）: %s", e)


def _dump_raw_stream(acc):
    """失败时把原始流落盘（不重跑：工具副作用可能已经发生）。"""
    try:
        d = os.path.join(LOGDIR, "raw-stream")
        os.makedirs(d, exist_ok=True)
        fn = os.path.join(d, datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".jsonl")
        with open(fn, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(list(acc.raw)))
            f.write("\n")
        log.warning("[hermes] 原始流已落盘 %s（%d 字节，丢弃 %d 行）",
                    fn, acc.raw_bytes, acc.raw_dropped)
        try:
            return os.path.relpath(fn, ROOT)
        except Exception:
            return fn
    except Exception as e:
        log.error("[hermes] 原始流落盘失败: %s", e)
        return None


def result_from_run(acc, returncode, timed_out, stopped, dur):
    """把归集结果映射成 Runner.run 同形 dict（纯函数，离线可测）。"""
    data = acc.result if isinstance(acc.result, dict) else {}
    init = acc.init if isinstance(acc.init, dict) else {}
    text = str(data.get("text") or "") if data else "".join(acc.text_parts)
    sid = (str(data.get("session_id") or "") if data else "") or \
          str(init.get("session_id") or "") or acc.session_id or ""
    exit_code = data.get("exit_code") if data else None
    res = {
        "ok": False,
        "text": text,
        "session_id": sid or None,
        "is_error": None,
        "subtype": None,
        "denials": [],
        # Hermes 的 result.tokens 是**本轮累计**，也没有 contextWindow ——
        # 不许拿累计值冒充上下文占用；宁可不显示（CLI 路径固定无 context_usage）。
        "context_usage": None,
        "usage_footer": "",
        "timed_out": bool(timed_out),
        # 只有"没拿到终态结果"时才算被停止；结果已经读到了说明这一轮跑完了
        "stopped": bool(stopped and not timed_out and not data),
        "rc": returncode,
        "duration": dur,
        "tools": acc.tools,
        "events": acc.events,
        "init_session_id": init.get("session_id") or None,
        "raw_path": None,
        "stream_failed": False,
        "exit_code": exit_code,
        "tokens": (data.get("tokens") or {}) if data else {},
    }

    if timed_out:
        res["subtype"] = "timeout"
        res["is_error"] = True
        if not text:
            res["text"] = ("Hermes 本轮超时（结果未知：已杀 CLI 客户端进程树，但 v0.23.6 "
                           "gateway 侧的轮次可能仍在跑）—— 重试前先核实实际状态。")
        return res

    if stopped and not data:
        # 不能把"客户端被杀了"包装成"任务已停止"（见文件头红线 2）
        res["subtype"] = "stop_unconfirmed"
        res["is_error"] = True
        res["stopped"] = False
        res["text"] = STOP_UNCONFIRMED_TEXT
        return res

    if not data:
        res["stream_failed"] = True
        res["is_error"] = True
        res["subtype"] = "stream_failed"
        res["raw_path"] = _dump_raw_stream(acc)
        where = (f"\n原始流已落盘：`{res['raw_path']}`" if res["raw_path"]
                 else "\n原始流落盘失败，只剩上面这些统计。")
        err = acc.stderr or ""
        res["text"] = (
            f"没拿到 hermes 的 result 事件（rc={returncode}，用时 {dur}s，"
            f"收到 {acc.events} 条事件，最后一条 `{acc.last}`，已执行 {acc.tools} 次工具）。\n"
            f"> 语义是**结果未知**：工具可能已经真的跑过了 —— 重试前先核实实际状态，别直接重发。"
            f"{where}" + (f"\nstderr: {err.strip()[:300]}" if err.strip() else ""))
        return res

    err = str(data.get("error") or "").strip()
    if exit_code == 0 and not err and text.strip():
        res["ok"] = True
        res["is_error"] = False
        res["subtype"] = "success"
        return res

    res["is_error"] = True
    if err:
        res["subtype"] = "error"
        if err not in text:
            text = ((text + "\n\n") if text else "") + "错误：" + err
    elif exit_code not in (0, None):
        res["subtype"] = f"exit_code_{exit_code}"
    elif not text.strip():
        res["subtype"] = "empty_text"
    else:
        res["subtype"] = "error"
    if not text.strip():
        text = (f"Hermes 本轮没有给出最终答复（exit_code={exit_code}，rc={returncode}，"
                f"已执行 {acc.tools} 次工具）。")
    res["text"] = text
    return res


HOOK_SCRIPT_NAME = "hermes_approval_hook.py"
ACP_CLIENT_NAME = "agent-ops-nexus"
ACP_CLIENT_VERSION = read_version()


def default_registry_dir():
    """桥会话注册表目录（hook 靠它判断某个 session 是不是桥发起的）。"""
    env = os.environ.get("CC_HERMES_APPROVAL_REGISTRY", "").strip()
    return env or os.path.join(ROOT, "data", "approval-sessions")


def hermes_home():
    env = os.environ.get("HERMES_HOME", "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        if base:
            return os.path.join(base, "hermes")
    return os.path.join(os.path.expanduser("~"), ".hermes")


def resolve_acp_exe(hermes_exe="", acp_exe=""):
    """定位 Hermes 的 ACP 适配器（`hermes-acp`）。找不到返回 ""。"""
    cand = str(acp_exe or "").strip()
    if cand:
        return cand if os.path.isfile(cand) else (shutil.which(cand) or cand)
    if hermes_exe:
        d = os.path.dirname(hermes_exe)
        for n in ("hermes-acp.exe", "hermes-acp"):
            p = os.path.join(d, n)
            if os.path.isfile(p):
                return p
    return shutil.which("hermes-acp") or ""


def _extract_hook_command(text):
    """从 Hermes config.yaml 文本里取出含 hermes_approval_hook.py 的 command 值。"""
    for line in text.splitlines():
        s = line.strip()
        if HOOK_SCRIPT_NAME not in s:
            continue
        if s.startswith("- "):
            s = s[2:].strip()
        idx = s.find("command:")
        raw = s[idx + len("command:"):].strip() if idx >= 0 else s
        if len(raw) >= 2 and raw[0] == raw[-1] == "'":
            return raw[1:-1].replace("''", "'")
        if len(raw) >= 2 and raw[0] == raw[-1] == '"':
            return raw[1:-1].strip('"')
        return raw.strip()
    return ""


def _cmd_script_path(cmd):
    m = re.search(r'"([^"]+\.py)"', cmd or "") or re.search(r"'([^']+\.py)'", cmd or "")
    return m.group(1) if m else ""


def approval_problem(hermes_exe="", acp_exe=""):
    """审批（`CC_APPROVAL=1` + `CC_HARNESS=hermes`）启动前静态自检。返回 "" 表示就绪。

    三条缺一不可：
      ① `hermes-acp` 适配器在（ACP 的 `session/request_permission` 是权限回调入口，也是
         `session/cancel` 原生打断的入口）；
      ② Hermes 的 `config.yaml` 里配了 `hermes_approval_hook.py` 的 `pre_tool_call` hook
         （Hermes 自带闸门只拦少数「危险模式」命令；每一条写/执行命令都要经过桥卡，需要它）；
      ③ 这个 hook 已同意（allowlist 有记录，或 `hooks_auto_accept: true`）。
    """
    acp = resolve_acp_exe(hermes_exe, acp_exe)
    if not acp or not os.path.isfile(acp):
        return ("找不到 Hermes ACP 适配器（hermes-acp）；审批模式需要它（CC_HERMES_ACP_EXE 或与 "
                "hermes.exe 同目录）。装好 Hermes 再来。")
    home = hermes_home()
    cfg = os.path.join(home, "config.yaml")
    if not os.path.isfile(cfg):
        return "找不到 Hermes 配置 %s（审批 hook 没处装）" % cfg
    try:
        text = open(cfg, encoding="utf-8").read()
    except Exception as e:
        return "读不了 Hermes 配置 %s（%s）" % (cfg, e)
    cmd = _extract_hook_command(text)
    if not cmd:
        return ("Hermes 配置里没有 `%s` 的 pre_tool_call hook —— 运行 "
                "`python -X utf8 tools/install_hermes_hook.py` 安装（只追加一段 hooks）" % HOOK_SCRIPT_NAME)
    script = _cmd_script_path(cmd)
    if script and not os.path.isfile(script):
        return "hook 命令指向的脚本不存在：%s（重跑 tools/install_hermes_hook.py）" % script
    auto_accept = bool(re.search(r"(?m)^hooks_auto_accept:\s*(?:true|yes|1)\s*$", text, re.I))
    env_accept = os.environ.get("HERMES_ACCEPT_HOOKS", "").strip().lower() in ("1", "true", "yes", "on")
    allowlisted = False
    allow_path = os.path.join(home, "shell-hooks-allowlist.json")
    if os.path.isfile(allow_path):
        try:
            data = json.load(open(allow_path, encoding="utf-8-sig"))
            entries = data.get("approvals") if isinstance(data, dict) else None
            if isinstance(entries, list):
                allowlisted = any(isinstance(e, dict) and e.get("event") == "pre_tool_call"
                                  and e.get("command") == cmd for e in entries)
        except Exception as e:
            return "读不了 Hermes shell-hooks allowlist（%s）" % e
    if not (allowlisted or auto_accept or env_accept):
        return ("Hermes 审批 hook 还没同意（allowlist 无这条命令，hooks_auto_accept 也未开）—— "
                "运行 `python -X utf8 tools/install_hermes_hook.py` 写入同意")
    return ""


def _safe_sid(session_id):
    return str(session_id or "").replace("/", "_").replace("\\", "_")


def register_session(session_id, env, registry=None, cwd=""):
    """把这一轮桥的审批上下文写到注册表（hook 按 session_id 查）。

    `cwd` 必须是**会话 cwd**：shell hook 的 stdin `cwd` 是 gateway 进程的 cwd（实测可能
    在 Hermes 安装目录里），不能拿它判相对路径 / 是否落在凭据目录。
    """
    if not session_id:
        return ""
    d = registry or default_registry_dir()
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, _safe_sid(session_id) + ".json")
    body = {"session_id": session_id, "pid": os.getpid(), "created": time.time(),
            "cwd": str(cwd or ""),
            "env": {str(k): ("" if v is None else str(v)) for k, v in (env or {}).items()}}
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(body, f, ensure_ascii=False)
    os.replace(tmp, p)
    return p


def unregister_session(session_id, registry=None):
    if not session_id:
        return
    d = registry or default_registry_dir()
    for suffix in (".json", ".grants.jsonl"):
        try:
            os.remove(os.path.join(d, _safe_sid(session_id) + suffix))
        except OSError:
            pass


def consume_grant(session_id, tool_name="", registry=None, max_age=180.0):
    """hook 已经用桥卡批准过的这次调用（Hermes 自带审批再问时自动放行，不二次弹卡）。"""
    if not session_id:
        return False
    d = registry or default_registry_dir()
    p = os.path.join(d, _safe_sid(session_id) + ".grants.jsonl")
    try:
        lines = open(p, encoding="utf-8").read().splitlines()
    except OSError:
        return False
    now = time.time()
    fresh, used = [], None
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            g = json.loads(ln)
        except Exception:
            continue
        ts = float(g.get("ts") or 0)
        if now - ts > max_age:
            continue
        if used is None and (not tool_name or g.get("tool") == tool_name):
            used = g
            continue
        fresh.append(ln)
    try:
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(fresh) + ("\n" if fresh else ""))
        os.replace(tmp, p)
    except OSError:
        pass
    return used is not None


class _AcpError(Exception):
    pass


class _AcpTimeout(_AcpError):
    pass


def acp_tool_desc(update):
    """ACP `tool_call` 通知 → 一行短中文进度。"""
    upd = update if isinstance(update, dict) else {}
    raw = upd.get("rawInput") if isinstance(upd.get("rawInput"), dict) else {}
    if raw.get("tool"):
        return tool_desc(str(raw.get("tool")), raw.get("arguments") or {})
    title = str(upd.get("title") or "").strip()
    if title and ":" in title:
        name, rest = title.split(":", 1)
        name, rest = name.strip(), rest.strip()
        if name in ("read_file", "write_file", "patch"):
            return tool_desc(name, {"path": rest})
        if name == "terminal":
            return tool_desc("terminal", {"command": rest})
        if name == "search_files":
            return tool_desc("search_files", {"pattern": rest})
        if name == "web_search":
            return tool_desc("web_search", {"query": rest})
        if name == "web_extract":
            return tool_desc("web_extract", {"urls": [rest]})
        return tool_desc(name, {})
    return "用 " + _clip(title or "?", 40) if title else "调用工具"


def acp_tool_fields(tool_call):
    """把 ACP `request_permission` 的 toolCall 还原成 (tool_name, tool_input, policy)。"""
    tc = tool_call if isinstance(tool_call, dict) else {}
    raw = tc.get("rawInput") if isinstance(tc.get("rawInput"), dict) else {}
    title = str(tc.get("title") or "")
    kind = str(tc.get("kind") or "")
    if raw.get("tool"):
        return str(raw.get("tool")), raw.get("arguments") or {}, "Hermes edit approval"
    if kind == "edit":
        path = ""
        content = tc.get("content")
        if isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("path"):
                    path = str(c.get("path"))
                    break
        if not path:
            m = re.search(r"(?:Approve edit:\s*)(.+)$", title)
            path = m.group(1).strip() if m else title
        name = "patch" if "patch" in title.lower() else "write_file"
        return name, {"path": path, "summary": title}, "Hermes edit approval"
    cmd = raw.get("command") if isinstance(raw.get("command"), str) else ""
    desc = raw.get("description") if isinstance(raw.get("description"), str) else ""
    if not cmd:
        cmd = title
    inp = {"command": cmd}
    if desc:
        inp["description"] = desc
    return "terminal", inp, desc


def usage_footer_from(used, size):
    """兼容旧入口：委托给 AO 通用上下文回显渲染（默认文案见 core/context_footer.py）。

    Hermes 自己只上报 ACP `usage_update` 的 `used / size`，文案由 AO 内核统一渲染。
    """
    return context_footer.render_footer(used, size)


class _AcpRun:
    """一次 ACP 会话：initialize → session/new|resume → session/prompt（含权限请求 → 桥卡）。"""

    def __init__(self, runner, prompt, session_id, cwd, on_progress, extra_env, timeout):
        self.runner = runner
        self.prompt = str(prompt or "")
        self.resume_sid = str(session_id or "")
        self.cwd = str(cwd or os.getcwd())
        self.on_progress = on_progress
        self.extra_env = dict(extra_env or {})
        self.timeout = float(timeout or 600)
        self.registry = runner.registry
        self.proc = None
        self.session_id = ""
        self._wlock = threading.Lock()
        self._rlock = threading.Lock()
        self._next_id = 0
        self._pending = {}
        self._slock = threading.Lock()
        self._text_parts = []
        self._tools = 0
        self._tool_ids = set()
        self._events = 0
        self._last = ""
        self._usage = None
        self.stderr = ""
        self._prompt_entry = None
        self._prompt_started = False
        self._perm_threads = []
        self._closed = False
        self.exit_rc = None

    # -- transport --
    def _send(self, obj):
        try:
            with self._wlock:
                if self.proc and self.proc.stdin:
                    self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
                    self.proc.stdin.flush()
        except Exception as e:
            log.debug("[hermes-acp] 写 stdin 失败（已忽略）: %s", e)

    def _reader(self):
        try:
            for raw in self.proc.stdout:
                line = (raw or "").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if isinstance(msg, dict):
                    self._dispatch(msg)
        except Exception as e:
            log.warning("[hermes-acp] 读 stdout 中断: %s", e)
        finally:
            try:
                self.proc.stdout.close()
            except Exception:
                pass

    def _stderr_reader(self):
        buf, size = [], 0
        try:
            for raw in self.proc.stderr:
                if size < 65536:
                    buf.append(raw)
                    size += len(raw)
        except Exception:
            pass
        finally:
            self.stderr = "".join(buf)[-4000:]
            try:
                self.proc.stderr.close()
            except Exception:
                pass

    def _dispatch(self, msg):
        if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
            with self._rlock:
                entry = self._pending.pop(msg.get("id"), None)
            if entry is not None:
                entry["resp"] = msg
                entry["ev"].set()
            return
        if "method" in msg and "id" in msg:
            self._handle_agent_request(msg)
            return
        if "method" in msg:
            self._on_notification(msg)

    def _handle_agent_request(self, msg):
        meth = str(msg.get("method") or "")
        if meth == "session/request_permission":
            t = threading.Thread(target=self._permission_worker, args=(msg,), daemon=True,
                                 name="hermes-acp-perm")
            self._perm_threads.append(t)
            t.start()
            return
        self._send({"jsonrpc": "2.0", "id": msg.get("id"),
                    "error": {"code": -32601, "message": "method not supported by bridge client"}})

    def _on_notification(self, msg):
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        sid = params.get("sessionId")
        if sid and self.session_id and sid != self.session_id:
            return
        if msg.get("method") != "session/update":
            return
        upd = params.get("update") if isinstance(params.get("update"), dict) else {}
        kind = str(upd.get("sessionUpdate") or "")
        with self._slock:
            self._events += 1
            self._last = kind or "update"
        if kind == "agent_message_chunk":
            c = upd.get("content")
            txt = c.get("text") if isinstance(c, dict) else ""
            if txt:
                with self._slock:
                    self._text_parts.append(str(txt))
        elif kind == "tool_call":
            tid = str(upd.get("toolCallId") or upd.get("tool_call_id") or "")
            first, n = False, 0
            with self._slock:
                if tid and tid in self._tool_ids:
                    first = False
                else:
                    if tid:
                        self._tool_ids.add(tid)
                    self._tools += 1
                    n = self._tools
                    first = True
            if first and self.on_progress:
                try:
                    self.on_progress(acp_tool_desc(upd), n)
                except Exception as e:
                    log.warning("[hermes-acp] on_progress 抛错（已忽略）: %s", e)
        elif kind == "usage_update":
            used, size = upd.get("used"), upd.get("size")
            if isinstance(used, (int, float)) and isinstance(size, (int, float)) and size > 0:
                with self._slock:
                    self._usage = (int(used), int(size))

    def _rpc_start(self, method, params):
        with self._rlock:
            self._next_id += 1
            i = self._next_id
            entry = {"ev": threading.Event(), "resp": None}
            self._pending[i] = entry
        self._send({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        return entry

    def _rpc(self, method, params, timeout=60):
        entry = self._rpc_start(method, params)
        if not entry["ev"].wait(timeout=timeout):
            raise _AcpTimeout("%s 超时（%ss）" % (method, int(timeout)))
        resp = entry["resp"] or {}
        if resp.get("error"):
            err = resp.get("error")
            msg = err.get("message") if isinstance(err, dict) else str(err)
            data = err.get("data") if isinstance(err, dict) else None
            detail = ""
            if isinstance(data, dict) and data.get("detail"):
                detail = ": %s" % data.get("detail")
            raise _AcpError("%s%s" % (msg or "error", detail))
        return resp.get("result") or {}

    # -- approval --
    def _permission_worker(self, msg):
        try:
            allow = self._decide_permission(msg)
        except Exception as e:
            log.warning("[hermes-acp] 审批请求处理异常，按拒绝处理: %s: %s", type(e).__name__, e)
            allow = False
        try:
            self._answer_permission(msg, allow)
        except Exception as e:
            log.warning("[hermes-acp] 回审批结果失败: %s", e)

    def _decide_permission(self, msg):
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        name, tool_input, policy = acp_tool_fields(params.get("toolCall") or {})
        ctx = self.extra_env
        if not str(ctx.get("CC_APPROVAL_DIR") or "").strip():
            log.warning("[hermes-acp] 收到审批请求但没有审批目录 ⇒ 拒绝 (%s)", name)
            return False
        if str(ctx.get("CC_PLAN_ONLY") or "").strip() == "1":
            log.info("[hermes-acp] 只读档拒绝 %s", name)
            return False
        if str(ctx.get("CC_APPROVAL_AUTO") or "").strip() == "1":
            log.info("[hermes-acp] 本会话免卡 ⇒ 放行 %s", name)
            return True
        if consume_grant(self.session_id, name, registry=self.registry):
            log.info("[hermes-acp] hook 已用桥卡批准过（grant）⇒ 放行 %s", name)
            return True
        allow_list = [x.strip() for x in str(ctx.get("CC_APPROVAL_ALLOW") or "").split(",") if x.strip()]
        if name in allow_list:
            log.info("[hermes-acp] 在免卡白名单里 ⇒ 放行 %s", name)
            return True
        return self._ask_bridge_card(name, tool_input, policy)

    def _ask_bridge_card(self, name, tool_input, policy):
        ctx = self.extra_env
        adir = str(ctx.get("CC_APPROVAL_DIR") or "").strip()
        target = str(ctx.get("CC_APPROVAL_TARGET") or "").strip()
        try:
            deadline = float(ctx.get("CC_APPROVAL_WAIT_SEC") or 120)
        except (TypeError, ValueError):
            deadline = 120.0
        deadline = max(5.0, min(deadline, 280.0))
        try:
            seen_sec = float(ctx.get("CC_APPROVAL_SEEN_SEC") or 10)
        except (TypeError, ValueError):
            seen_sec = 10.0
        os.makedirs(adir, exist_ok=True)
        rid = uuid.uuid4().hex[:12]
        req = os.path.join(adir, rid + ".req.json")
        seen = os.path.join(adir, rid + ".seen")
        dec = os.path.join(adir, rid + ".decision")
        body = {"id": rid, "tool_name": name, "tool_input": tool_input,
                "session_id": self.session_id, "cwd": self.cwd, "target": target,
                "ts": time.time(), "policy": policy}
        try:
            tmp = req + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(body, ensure_ascii=False))
            os.replace(tmp, req)
            log.info("[hermes-acp] 审批请求已写 rid=%s tool=%s", rid, name)
            t0 = time.time()
            while time.time() - t0 < max(0.5, seen_sec):
                if os.path.exists(seen) or os.path.exists(dec):
                    break
                time.sleep(0.1)
            else:
                log.warning("[hermes-acp] %.1fs 内桥没有回执（没在跑？）⇒ 拒绝 rid=%s",
                            max(0.5, seen_sec), rid)
                return False
            while time.time() - t0 < deadline:
                if os.path.exists(dec):
                    break
                time.sleep(0.2)
            else:
                log.warning("[hermes-acp] 审批超时（%.0fs）⇒ 拒绝 rid=%s", deadline, rid)
                return False
            try:
                verdict = open(dec, encoding="utf-8").read().strip().lower()
            except Exception:
                verdict = ""
            log.info("[hermes-acp] 审批结果 rid=%s: %s", rid, verdict or "(空=拒绝)")
            return verdict.startswith("allow")
        finally:
            for p in (req, seen, dec, req + ".tmp"):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _answer_permission(self, msg, allow):
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        options = params.get("options") if isinstance(params.get("options"), list) else []
        oid = None
        if allow:
            for o in options:
                if isinstance(o, dict) and (o.get("optionId") == "allow_once" or o.get("kind") == "allow_once"):
                    oid = o.get("optionId")
                    break
            if oid is None:
                for o in options:
                    if isinstance(o, dict) and str(o.get("optionId") or "").startswith("allow"):
                        oid = o.get("optionId")
                        break
            if oid is None and options and isinstance(options[0], dict):
                oid = options[0].get("optionId")
        else:
            for o in options:
                if isinstance(o, dict) and (o.get("optionId") == "deny"
                                            or str(o.get("kind") or "").startswith("reject")):
                    oid = o.get("optionId")
                    break
        if oid:
            result = {"outcome": {"outcome": "selected", "optionId": oid}}
        elif allow:
            result = {"outcome": {"outcome": "cancelled"}}
        else:
            result = {"outcome": {"outcome": "cancelled"}}
        self._send({"jsonrpc": "2.0", "id": msg.get("id"), "result": result})

    # -- lifecycle --
    def _spawn(self):
        argv = self.runner.acp_argv()
        if not argv:
            raise FileNotFoundError("找不到 hermes-acp")
        env = self.runner.build_env(self.extra_env)
        kw = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                  text=True, encoding="utf-8", errors="replace", cwd=self.cwd or None, env=env,
                  bufsize=1)
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kw["start_new_session"] = True
        self.proc = subprocess.Popen(argv, **kw)
        threading.Thread(target=self._reader, daemon=True, name="hermes-acp-out").start()
        threading.Thread(target=self._stderr_reader, daemon=True, name="hermes-acp-err").start()

    def _send_cancel(self):
        if self.session_id:
            self._send({"jsonrpc": "2.0", "method": "session/cancel",
                        "params": {"sessionId": self.session_id}})

    def _kill_tree_wait(self, seconds=8.0):
        p = self.proc
        if p is None or p.poll() is not None:
            return True
        _kill_tree(p.pid)
        try:
            p.wait(timeout=seconds)
            return True
        except Exception:
            return False

    def request_stop(self):
        """桥的 `/stop`：先发 ACP `session/cancel`（原生打断），确认取消才算 killed。"""
        p = self.proc
        if p is None or p.poll() is not None:
            self.runner.kill_status = "idle"
            return False
        if not self._prompt_started:
            ok = self._kill_tree_wait(5.0)
            self.runner.kill_status = "killed" if ok else "failed"
            return ok
        self._send_cancel()
        entry = self._prompt_entry
        deadline = time.time() + 6.0
        while time.time() < deadline:
            if entry is not None and entry["ev"].is_set():
                resp = entry.get("resp") or {}
                result = resp.get("result") if isinstance(resp.get("result"), dict) else {}
                if result.get("stopReason") == "cancelled":
                    self.runner.kill_status = "killed"
                    log.info("[hermes-acp] session/cancel 已确认（stopReason=cancelled）")
                    return True
                self.runner.kill_status = "failed"
                log.warning("[hermes-acp] /stop 发出后本轮以 %s 结束（不是 cancelled）",
                            result.get("stopReason"))
                return False
            if p.poll() is not None:
                break
            time.sleep(0.1)
        self._kill_tree_wait(6.0)
        self.runner.kill_status = "failed"
        log.warning("[hermes-acp] /stop：6 秒内未收到 cancelled 确认 ⇒ 已杀进程树，**无法确认任务已停**")
        return False

    def _close(self):
        if self._closed:
            return
        self._closed = True
        p = self.proc
        for t in list(self._perm_threads):
            if t.is_alive():
                t.join(timeout=2)
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except Exception:
            pass
        try:
            p.wait(timeout=5)
        except Exception:
            self._kill_tree_wait(6.0)
        self.exit_rc = p.returncode
        for stream in (p.stdout, p.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass

    # -- main --
    def execute(self):
        t0 = time.time()
        try:
            self._spawn()
        except Exception as e:
            return {"__fatal__": "Hermes ACP 启动失败：%s: %s" % (type(e).__name__, e)}
        res = None
        try:
            try:
                self._rpc("initialize", {
                    "protocolVersion": 1,
                    "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                           "terminal": False},
                    "clientInfo": {"name": ACP_CLIENT_NAME, "version": ACP_CLIENT_VERSION},
                }, timeout=60)
            except _AcpError as e:
                res = self._fatal("Hermes ACP initialize 失败：%s" % e)
                return res
            try:
                if self.resume_sid:
                    try:
                        r = self._rpc("session/resume", {"sessionId": self.resume_sid,
                                                         "cwd": self.cwd, "mcpServers": []},
                                      timeout=60)
                        self.session_id = str((r or {}).get("sessionId") or self.resume_sid)
                    except _AcpError as e:
                        if _looks_resume_missing(str(e)):
                            res = self._fail_plain("session not found: %s" % e, "resume_failed",
                                                   time.time() - t0)
                            return res
                        res = self._fail_plain("Hermes ACP 恢复会话失败：%s" % e, "error",
                                               time.time() - t0)
                        return res
                else:
                    r = self._rpc("session/new", {"cwd": self.cwd, "mcpServers": []}, timeout=90)
                    self.session_id = str((r or {}).get("sessionId") or "")
                    if not self.session_id:
                        res = self._fail_plain("Hermes ACP session/new 没有返回 sessionId", "error",
                                               time.time() - t0)
                        return res
            except _AcpError as e:
                res = self._fail_plain("Hermes ACP 建会话失败：%s" % e, "error",
                                       time.time() - t0)
                return res
            if str(self.extra_env.get("CC_APPROVAL_DIR") or "").strip():
                try:
                    register_session(self.session_id, self.extra_env, registry=self.registry,
                                     cwd=self.cwd)
                except Exception as e:
                    log.warning("[hermes-acp] 写审批注册表失败（hook 会当作非桥会话）: %s", e)
            entry = self._rpc_start("session/prompt", {
                "sessionId": self.session_id,
                "prompt": [{"type": "text", "text": self.prompt}]})
            self._prompt_entry = entry
            self._prompt_started = True
            deadline = time.time() + self.timeout
            timed_out = False
            while True:
                if entry["ev"].wait(timeout=0.25):
                    break
                if self.proc.poll() is not None and not entry["ev"].is_set():
                    entry["ev"].wait(timeout=0.5)
                    break
                if time.time() >= deadline:
                    timed_out = True
                    self._send_cancel()
                    entry["ev"].wait(timeout=10.0)
                    break
            resp = entry["resp"] if entry["ev"].is_set() else None
            dur = round(time.time() - t0, 1)
            if timed_out and resp is None:
                self._kill_tree_wait(8.0)
            res = self._build_result(resp, timed_out, dur)
            return res
        finally:
            if self.session_id:
                unregister_session(self.session_id, registry=self.registry)
            self._close()
            if isinstance(res, dict) and not res.get("__fatal__"):
                # rc 取 ACP 客户端进程的真实退出码（_close 之后才有）；协议层结果看 subtype/stopReason
                if self.exit_rc is not None:
                    res["rc"] = self.exit_rc
                log.info("[hermes-acp] rc=%s ok=%s subtype=%s 耗时=%ss 超时=%s 停止=%s 工具=%d",
                         res.get("rc"), res.get("ok"), res.get("subtype"),
                         res.get("duration"), res.get("timed_out"), res.get("stopped"),
                         res.get("tools", 0))

    def _fatal(self, text):
        return {"__fatal__": text}

    def _fail_plain(self, text, subtype, dur):
        log.info("[hermes-acp] 失败：%s (%s)", text, subtype)
        return {"ok": False, "text": text, "session_id": self.session_id or None,
                "is_error": True, "subtype": subtype, "denials": [],
                "context_usage": None, "usage_footer": "",
                "timed_out": False, "stopped": False,
                "rc": (self.proc.poll() if self.proc else None), "duration": round(dur, 1),
                "tools": 0, "events": 0, "init_session_id": self.session_id or None,
                "raw_path": None, "stream_failed": False, "exit_code": None, "tokens": {}}

    def _build_result(self, resp, timed_out, dur):
        with self._slock:
            text = "".join(self._text_parts)
            tools, events, last = self._tools, self._events, self._last
            usage = self._usage
        stop_reason, err_text = None, ""
        if isinstance(resp, dict):
            if resp.get("error"):
                err = resp.get("error")
                msg = err.get("message") if isinstance(err, dict) else str(err)
                data = err.get("data") if isinstance(err, dict) else None
                detail = ""
                if isinstance(data, dict) and data.get("detail"):
                    detail = ": %s" % data.get("detail")
                err_text = "%s%s" % (msg or "error", detail)
                last = "error"
            elif isinstance(resp.get("result"), dict):
                stop_reason = resp["result"].get("stopReason")
                last = "result/%s" % stop_reason
        rc = self.proc.poll() if self.proc else None
        res = {
            "ok": False, "text": text, "session_id": self.session_id or None,
            "is_error": None, "subtype": None, "denials": [],
            # 只上报真实数值；默认文案与 CC_SHOW_USAGE 开关由 AO 内核统一管。
            "context_usage": context_footer.normalize_usage(
                {"used": usage[0], "size": usage[1]}) if usage else None,
            "usage_footer": "",
            "timed_out": bool(timed_out),
            "stopped": bool(self.runner._stopped and not timed_out and stop_reason == "cancelled"),
            "rc": rc, "duration": dur, "tools": tools, "events": events,
            "init_session_id": self.session_id or None, "raw_path": None,
            "stream_failed": False, "exit_code": None, "tokens": {},
            "acp_stop_reason": stop_reason,
        }
        if timed_out:
            res["subtype"] = "timeout"
            res["is_error"] = True
            confirmed = stop_reason == "cancelled"
            note = ("已确认取消（stopReason=cancelled）" if confirmed
                    else "已发 session/cancel 但未在 10 秒内确认；已杀进程树")
            if not text:
                res["text"] = ("Hermes ACP 本轮超时（%s）—— 语义是**结果未知**："
                               "重试前先核实实际状态（文件 / 进程 / 远端），别直接重发。" % note)
            else:
                res["text"] = (text + "\n\n> ⚠️ 本轮超时（%s）；语义是**结果未知**："
                               "上面只是已收到的部分输出，别当成完整结果。" % note)
            return res
        if self.runner._stopped:
            if stop_reason == "cancelled":
                res["subtype"] = "interrupted"
                res["is_error"] = False
                return res
            if resp is None:
                res["subtype"] = "stop_unconfirmed"
                res["is_error"] = True
                res["stopped"] = False
                res["text"] = STOP_UNCONFIRMED_TEXT
                return res
            # 已经自然结束（/stop 晚到）：按结果处理
            res["stopped"] = False
        if resp is None:
            res["stream_failed"] = True
            res["is_error"] = True
            res["subtype"] = "stream_failed"
            res["text"] = (
                f"Hermes ACP 进程提前结束（rc={rc}，用时 {dur}s，收到 {events} 条事件，"
                f"最后一条 `{last}`，已执行 {tools} 次工具）。\n"
                "> 语义是**结果未知**：工具可能已经真的跑过了 —— 重试前先核实实际状态，别直接重发。"
                + (f"\nstderr: {self.stderr.strip()[:300]}" if (self.stderr or "").strip() else ""))
            return res
        if err_text:
            res["is_error"] = True
            res["subtype"] = "resume_failed" if _looks_resume_missing(err_text) else "error"
            res["text"] = "Hermes ACP 报错：%s" % err_text
            return res
        if stop_reason == "cancelled":
            res["is_error"] = True
            res["subtype"] = "cancelled"
            res["stopped"] = True
            res["text"] = text or "本轮被取消。"
            return res
        if stop_reason != "end_turn":
            res["is_error"] = True
            res["subtype"] = "stop_%s" % (stop_reason or "unknown")
            res["text"] = text or ("Hermes 本轮结束原因：%s" % (stop_reason or "unknown"))
            return res
        if text.strip():
            res["ok"] = True
            res["is_error"] = False
            res["subtype"] = "success"
            return res
        res["is_error"] = True
        res["subtype"] = "empty_text"
        res["text"] = "Hermes 本轮没有给出最终答复（stopReason=end_turn，文本为空）。"
        return res


def _looks_resume_missing(text):
    t = str(text or "").lower()
    return any(s in t for s in ("not_found", "no conversation found", "session not found",
                                "could not find session", "invalid session"))


class HermesRunner:
    """与 `Runner` / `OpencodeRunner` 同形的 Hermes 适配器。"""

    name = "hermes"
    label = "Hermes"

    def __init__(self, exe="", model="", provider="", toolsets=DEFAULT_TOOLSETS,
                 timeout=600, sources="", perm_mode="", max_turns=DEFAULT_MAX_TURNS,
                 ignore_rules=True, show_usage=False, acp_exe="", registry=""):
        # 复用 `core/hermes_runner.py` 的 exe 解析（CC_HERMES_EXE 留空 = 安装器默认位置）；
        # 另外兜一层 PATH 查找（有人把 hermes 装在 PATH 里而不是默认目录）。
        resolved = _hr.resolve_exe(exe)
        if resolved and not os.path.isfile(resolved):
            resolved = shutil.which(resolved) or resolved
        self.exe = resolved
        self.acp_exe = resolve_acp_exe(self.exe, acp_exe)
        self.registry = registry or default_registry_dir()
        self.model = str(model or "").strip()
        self.provider = str(provider or "").strip()
        self.toolsets = DEFAULT_TOOLSETS if toolsets is None else str(toolsets).strip()
        self.perm_mode = perm_mode or ("readonly" if self.toolsets == DEFAULT_TOOLSETS else "custom")
        self.sources = sources or ""
        self.timeout = float(timeout or 600)
        self.max_turns = int(max_turns or 0)
        self.ignore_rules = bool(ignore_rules)
        # 兼容旧构造调用保留；开关已收归 AO 内核（CC_SHOW_USAGE，见 core/context_footer.py）。
        self.show_usage = bool(show_usage)
        self.profiles = None
        self.kill_status = "idle"
        self._lock = threading.Lock()
        self._proc = None
        self._acp = None
        self._stopped = False

    def available(self):
        return bool(self.exe) and os.path.isfile(self.exe)

    def acp_available(self):
        return bool(self.acp_exe) and os.path.isfile(self.acp_exe)

    def acp_argv(self):
        return [self.acp_exe] if self.acp_available() else []

    def clone(self):
        """每个任务一份：配置共用，`_proc` / `_stopped` / `kill_status` 各自独立。"""
        return HermesRunner(
            exe=self.exe, model=self.model, provider=self.provider,
            toolsets=self.toolsets, timeout=self.timeout, sources=self.sources,
            perm_mode=self.perm_mode, max_turns=self.max_turns,
            ignore_rules=self.ignore_rules, show_usage=self.show_usage,
            acp_exe=self.acp_exe, registry=self.registry)

    def live_model(self):
        return self.model or "(Hermes 默认)"

    def clear_stop(self):
        with self._lock:
            self._stopped = False

    def caps(self, cwd, sources=None):
        """能力清单：审批取决于「ACP 适配器 + Hermes 侧 pre_tool_call hook」是否都就绪。

        令牌闸门 / 动作流仍然没有 ⇒ 合同模式 fail-closed（与 DSH / OpenCode 一致）。
        """
        why_a = approval_problem(self.exe, self.acp_exe)
        return HarnessCaps(
            name=self.name,
            approval_gate=not why_a,
            token_gate=False,
            action_log=False,
            stream_events=True,
            # 审批模式走 ACP：session/cancel 已实测能真正停住 gateway 轮次；
            # 未开审批时是 CLI 子进程（杀客户端停不掉轮次）—— 取能力上限。
            interrupt=self.acp_available(),
            resume=True,
            why_approval=why_a or "",
            why_token="Hermes 没有执行端令牌拦截点（合同模式不可用）",
            why_action_log="Hermes 适配器没有逐动作证据流（合同模式未开放）",
        )

    def build_env(self, extra_env=None):
        """剥掉继承的 `HERMES_*` / `_HERMES_*`，再叠调用方给的 extra_env。

        为什么必须剥：桥如果本身跑在 Hermes 会话里（嵌套调用），继承这些变量会让子进程
        以为自己在 gateway 会话内、直接报 `Unsupported gateway CLI options` 或串进当前会话。
        生产环境本来也没有这些变量，剥掉无副作用。
        """
        env = {k: v for k, v in os.environ.items()
               if not (k.upper().startswith("HERMES_") or k.upper().startswith("_HERMES_"))}
        if extra_env:
            for k, v in extra_env.items():
                env[str(k)] = str(v)
        return env

    def build_cmd(self, prompt_file, session_id=None, cwd="", model=None):
        """搭命令行。提示词走 `--query-file`（不做 shell 拼接）。

        ⚠️ **必须显式传 `-t`**：不传 `-t` 在 Hermes 里等于"全部工具"（裸跑 = 把整台机器交给它）。
        ⚠️ 不传 `--run-budget`：v0.23.6 的 chat 走 gateway，网关直接拒绝这个选项
           （`Unsupported gateway CLI options: --run-budget`，实测 rc=2）。超时靠桥自己。
        """
        cmd = [self.exe, "chat", "--query-file", str(prompt_file), "--oneshot",
               "--format", "stream-json"]
        if cwd:
            cmd += ["--in", str(cwd)]
        cmd += ["--source", "tool"]
        cmd += ["-t", self.toolsets]
        if self.ignore_rules:
            cmd += ["--ignore-rules"]
        m = self.model if model is None else model
        if m:
            cmd += ["-m", str(m)]
        if self.provider:
            cmd += ["--provider", self.provider]
        if self.max_turns:
            cmd += ["--max-turns", str(self.max_turns)]
        if session_id:
            cmd += ["--resume", str(session_id)]
        return cmd

    def kill_current(self):
        """终止当前轮次。返回 True 仅当**确认任务已停**。

        · 审批模式（ACP）：先发 `session/cancel`（原生打断，实测 stopReason=cancelled、
          副作用没有发生）→ 收到 cancelled 确认才 `kill_status=killed` / 返回 True；
          6 秒内没确认 ⇒ 杀进程树、`failed`、返回 False（不冒充已停）。
        · 非审批模式（CLI 子进程）：v0.23.6 实测 `taskkill /T /F` 杀客户端后 gateway 侧
          工具继续执行并落副作用 ⇒ 永远 `failed` / False，不冒充已停。
        """
        with self._lock:
            acp = self._acp
            p = self._proc
            self._stopped = True
        if acp is not None:
            return acp.request_stop()
        if p is None or p.poll() is not None:
            self.kill_status = "idle"
            return False
        _kill_tree(p.pid)
        deadline = time.time() + 5
        while time.time() < deadline:
            if p.poll() is not None:
                self.kill_status = "failed"
                log.warning("[hermes] CLI 客户端 pid=%s 已退出，但 gateway 侧轮次**无法确认停止**"
                            "（v0.23.6 实测：/stop 后副作用仍可能继续发生）", p.pid)
                return False
            time.sleep(0.1)
        self.kill_status = "failed"
        log.error("[hermes] pid=%s 5 秒内没有退出 —— 可能还在跑，别告诉用户已清理", p.pid)
        return False

    def run(self, prompt, session_id, cwd, on_progress=None, extra_env=None):
        """审批开启（extra_env 带 `CC_APPROVAL_DIR`）走 ACP；否则走 CLI stream-json。

        为什么审批必须走 ACP：
          ① `session/new` 在**任何工具调用之前**返回 session id → 能在注册表里先登记这一轮的
             审批上下文（hook 按 session_id 查）；
          ② `session/request_permission` 是权限回调入口（edit approval / 危险命令审批）；
          ③ `session/cancel` 是原生打断（实测能真正停住 gateway 轮次）。
        """
        aenv = extra_env or {}
        if str(aenv.get("CC_APPROVAL_DIR") or "").strip():
            if not self.acp_available():
                return {"ok": False, "fatal": True,
                        "text": ("找不到 Hermes ACP 适配器（hermes-acp）—— 审批模式需要它；"
                                 "装好 Hermes，或在 .env 设 CC_HERMES_ACP_EXE。")}
            return self._run_acp(prompt, session_id, cwd, on_progress, aenv)
        return self._run_cli(prompt, session_id, cwd, on_progress, extra_env)

    def _run_acp(self, prompt, session_id, cwd, on_progress, extra_env):
        t0 = time.time()
        ar = _AcpRun(self, prompt, session_id, cwd, on_progress, extra_env, self.timeout)
        with self._lock:
            self._acp = ar
            stop_now = self._stopped
        if stop_now:
            log.warning("[hermes-acp] 启动前已收到 /stop")
        try:
            res = ar.execute()
        finally:
            with self._lock:
                self._acp = None
            self._proc = None
        if isinstance(res, dict) and res.get("__fatal__"):
            return {"ok": False, "fatal": True, "text": res["__fatal__"]}
        res["duration"] = res.get("duration", round(time.time() - t0, 1))
        return res

    def _run_cli(self, prompt, session_id, cwd, on_progress=None, extra_env=None):
        t0 = time.time()
        if not self.available():
            return {"ok": False, "fatal": True,
                    "text": (f"找不到 Hermes 可执行文件：{self.exe or '<未配置>'}\n"
                             "装 Hermes，或在 .env 里把 CC_HERMES_EXE 写成展开后的绝对路径。")}
        pf = ""
        p = None
        try:
            fd, pf = tempfile.mkstemp(prefix="cc-hermes-", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(str(prompt or ""))
            cmd = self.build_cmd(pf, session_id=session_id, cwd=cwd)
            log.info("[hermes] cmd=%s cwd=%s", " ".join(cmd[1:]), cwd)
            env = self.build_env(extra_env)
            popen_kw = dict(
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                errors="replace", cwd=cwd or None, env=env)
            if os.name == "nt":
                popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            else:
                popen_kw["start_new_session"] = True
            p = subprocess.Popen(cmd, **popen_kw)
        except FileNotFoundError as e:
            if pf:
                _unlink(pf)
            return {"ok": False, "fatal": True,
                    "text": f"找不到 hermes 可执行文件：{self.exe}\n{e}"}
        except Exception as e:                         # noqa: BLE001
            if pf:
                _unlink(pf)
            return {"ok": False, "fatal": True,
                    "text": f"Hermes 启动失败：{type(e).__name__}: {e}"}

        with self._lock:
            self._proc = p
            stop_now = self._stopped
        if stop_now:
            log.warning("[hermes] 启动瞬间已收到 /stop，终止 pid=%s（gateway 侧轮次可能仍会跑）", p.pid)
            _kill_tree(p.pid)

        acc = _StreamAcc(on_progress)
        t_out = threading.Thread(target=self._read_stdout, args=(p, acc), daemon=True,
                                 name="hermes-stdout")
        t_err = threading.Thread(target=self._read_stderr, args=(p, acc), daemon=True,
                                 name="hermes-stderr")
        t_out.start()
        t_err.start()

        timed_out = False
        kill_failed = False
        try:
            p.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(p.pid)
            try:
                p.wait(timeout=15)
            except Exception as e:                     # noqa: BLE001
                kill_failed = True
                log.error("[hermes] pid=%s 强杀后仍不退出（%s）⇒ 可能残留进程树", p.pid, e)
        finally:
            with self._lock:
                self._proc = p if kill_failed else None
                stopped = self._stopped
        t_out.join(timeout=5)
        t_err.join(timeout=5)
        if t_out.is_alive():
            log.error("[hermes] pid=%s 退出后 stdout 读线程仍未收尾（残留进程？），按已读到的内容继续",
                      p.pid)
        dur = round(time.time() - t0, 1)
        if acc.init and acc.init.get("session_id"):
            log.info("[hermes] init session=%s model=%s", acc.init.get("session_id"),
                     acc.init.get("model"))
        if (acc.stderr or "").strip():
            log.info("[hermes] stderr: %s", acc.stderr.strip()[:400])
        log.info("[hermes] 事件 %d 条（工具 %d，坏行 %d）", acc.events, acc.tools, acc.bad)
        try:
            res = result_from_run(acc, p.returncode, timed_out, stopped, dur)
            log.info("[hermes] rc=%s ok=%s subtype=%s 耗时=%ss 超时=%s 停止=%s",
                     res.get("rc"), res.get("ok"), res.get("subtype"), dur,
                     res.get("timed_out"), res.get("stopped"))
            return res
        finally:
            _unlink(pf)

    def _read_stdout(self, p, acc):
        try:
            for raw in p.stdout:
                try:
                    acc.feed(raw)
                except Exception as e:                 # noqa: BLE001
                    log.warning("[hermes] 解析事件出错（跳过该行）: %s", e)
        except Exception as e:                         # noqa: BLE001
            log.warning("[hermes] 读 stdout 中断: %s", e)
        finally:
            try:
                p.stdout.close()
            except Exception:
                pass

    def _read_stderr(self, p, acc):
        """stderr 必须有人读（管道写满会卡死子进程）；末尾 4 KB 留作诊断。"""
        buf = []
        size = 0
        try:
            for raw in p.stderr:
                if size < 65536:
                    buf.append(raw)
                    size += len(raw)
        except Exception as e:                         # noqa: BLE001
            log.info("[hermes] 读 stderr 中断: %s", e)
        finally:
            full = "".join(buf)
            acc.stderr = full[-4000:]
            if not acc.session_id:
                m = _SESSION_RE.search(full)
                if m:
                    acc.session_id = m.group(1)
            try:
                p.stderr.close()
            except Exception:
                pass


def _unlink(path):
    try:
        os.remove(path)
    except OSError:
        pass
