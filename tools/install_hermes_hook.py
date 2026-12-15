"""把 Hermes 审批 hook 装进 Hermes 用户配置（`~/.hermes/config.yaml` + shell-hooks allowlist）。

只做两件**追加式**改动，可一键卸载：
  1. 在 Hermes 的 `config.yaml` 末尾追加一段带标记的 `hooks.pre_tool_call`（调用
     `tools/hermes_approval_hook.py --registry <本仓>/data/approval-sessions`）；
  2. 在 `~/.hermes/shell-hooks-allowlist.json` 里为这条命令记一次同意（Hermes 的首次同意机制）。

对用户自己 Hermes 的影响：hook 脚本只对「注册表里登记的桥会话」生效；其它会话（桌面/TUI/cron）
进入 hook 后查不到 session_id → 立即退出 0，行为与装之前一致。

用法：
  python -X utf8 tools/install_hermes_hook.py            # 安装（或刷新 allowlist / mtime）
  python -X utf8 tools/install_hermes_hook.py --check    # 只检查，不改文件
  python -X utf8 tools/install_hermes_hook.py --uninstall
  python -X utf8 tools/install_hermes_hook.py --dry-run
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK_SCRIPT = os.path.join(ROOT, "tools", "hermes_approval_hook.py")
HOOK_SCRIPT_NAME = "hermes_approval_hook.py"
DEFAULT_REGISTRY = os.path.join(ROOT, "data", "approval-sessions")

MARK_BEGIN = "# >>> agent-ops-nexus hermes approval hook (managed) >>>"
MARK_END = "# <<< agent-ops-nexus hermes approval hook (managed) <<<"

HOOK_MATCHER = ("terminal|write_file|patch|execute_code|process_manage|browser_exec|browser_.*|"
                "computer_use|cronjob_manage|skill_manage|memory|delegate_task|read_file|"
                "search_files|vision_analyze|web_extract|kanban_.*|image_generate|text_to_speech")


def hermes_home():
    env = os.environ.get("HERMES_HOME", "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        if base:
            return os.path.join(base, "hermes")
    return os.path.join(os.path.expanduser("~"), ".hermes")


def build_command(python_exe, hook_path=HOOK_SCRIPT, registry=DEFAULT_REGISTRY):
    return '"%s" "%s" --registry "%s"' % (python_exe, hook_path, registry)


def _yaml_single_quote(s):
    return "'" + str(s).replace("'", "''") + "'"


def make_block(command):
    return "\n".join([
        MARK_BEGIN,
        "hooks:",
        "  pre_tool_call:",
        "    - matcher: %s" % _yaml_single_quote(HOOK_MATCHER),
        "      command: %s" % _yaml_single_quote(command),
        "      timeout: 300",
        "      fail_closed: true",
        MARK_END,
    ]) + "\n"


def _utc_now_iso():
    return datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _mtime_iso(path):
    try:
        return datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except OSError:
        return None


def _extract_managed_command(text):
    """从 config.yaml 文本里取出已装的 managed hook 的 command（未装返回 ""）。"""
    if MARK_BEGIN not in text or MARK_END not in text:
        return ""
    seg = text.split(MARK_BEGIN, 1)[1].split(MARK_END, 1)[0]
    for line in seg.splitlines():
        s = line.strip()
        if s.startswith("command:"):
            raw = s[len("command:"):].strip()
            if len(raw) >= 2 and raw[0] == raw[-1] == "'":
                return raw[1:-1].replace("''", "'")
            if len(raw) >= 2 and raw[0] == raw[-1] == '"':
                return raw[1:-1].strip('"')
            return raw
    return ""


def check(home=None, require_script=True):
    """返回 {ok, problems[], home, config, command, allowlist, allowlisted}。"""
    home = home or hermes_home()
    cfg = os.path.join(home, "config.yaml")
    allow = os.path.join(home, "shell-hooks-allowlist.json")
    out = {"ok": False, "problems": [], "home": home, "config": cfg,
           "command": "", "allowlist": allow, "allowlisted": False}
    if not os.path.isfile(cfg):
        out["problems"].append("找不到 Hermes 配置：%s" % cfg)
        return out
    try:
        text = open(cfg, encoding="utf-8").read()
    except Exception as e:
        out["problems"].append("读不了 Hermes 配置（%s）" % e)
        return out
    cmd = _extract_managed_command(text)
    if not cmd:
        if HOOK_SCRIPT_NAME in text:
            out["problems"].append("配置里出现了 %s 但不是本工具装的托管块（请手写合并或改用本安装器）"
                                   % HOOK_SCRIPT_NAME)
        else:
            out["problems"].append("Hermes 配置里没装 pre_tool_call 审批 hook（运行本安装器安装）")
        return out
    out["command"] = cmd
    if require_script and not os.path.isfile(HOOK_SCRIPT):
        out["problems"].append("hook 脚本不存在：%s" % HOOK_SCRIPT)
    # 同意凭证：allowlist 里有这条 (event, command)，或开了 hooks_auto_accept / HERMES_ACCEPT_HOOKS
    auto_accept = bool(re.search(r"(?m)^hooks_auto_accept:\s*(?:true|yes|1)\s*$", text, re.I))
    env_accept = os.environ.get("HERMES_ACCEPT_HOOKS", "").strip().lower() in ("1", "true", "yes", "on")
    allowed = False
    if os.path.isfile(allow):
        try:
            data = json.load(open(allow, encoding="utf-8-sig"))
            entries = data.get("approvals") if isinstance(data, dict) else None
            if isinstance(entries, list):
                allowed = any(isinstance(e, dict) and e.get("event") == "pre_tool_call"
                              and e.get("command") == cmd for e in entries)
        except Exception as e:
            out["problems"].append("allowlist 读不了（%s）" % e)
    out["allowlisted"] = allowed or auto_accept or env_accept
    if not out["allowlisted"]:
        out["problems"].append("hook 尚未同意：allowlist 里没有这条命令，且 hooks_auto_accept 未开")
    out["ok"] = not out["problems"]
    return out


def install(home=None, python_exe=None, hook_path=HOOK_SCRIPT, registry=DEFAULT_REGISTRY,
            dry_run=False):
    home = home or hermes_home()
    python_exe = python_exe or sys.executable
    cfg = os.path.join(home, "config.yaml")
    allow = os.path.join(home, "shell-hooks-allowlist.json")
    res = {"home": home, "config": cfg, "allowlist": allow, "changed_config": False,
           "changed_allowlist": False, "backup": "", "command": "", "errors": []}
    if not os.path.isdir(home):
        res["errors"].append("Hermes home 不存在：%s" % home)
        return res
    if not os.path.isfile(hook_path):
        res["errors"].append("hook 脚本不存在：%s" % hook_path)
        return res
    cmd = build_command(python_exe, hook_path, registry)

    # ---- config.yaml ----
    try:
        text = open(cfg, encoding="utf-8").read() if os.path.isfile(cfg) else ""
    except Exception as e:
        res["errors"].append("读不了 %s（%s）" % (cfg, e))
        return res
    block = make_block(cmd)
    new_text = text
    if MARK_BEGIN in text and MARK_END in text:
        pre, rest = text.split(MARK_BEGIN, 1)
        _, post = rest.split(MARK_END, 1)
        old_cmd = _extract_managed_command(text)
        if old_cmd == cmd:
            new_text = text                     # 完全一致，不重写
        else:
            new_text = pre + block + post.lstrip("\n")
    else:
        if HOOK_SCRIPT_NAME in text:
            res["errors"].append("配置里已手工写了 %s 的 hook；本安装器不覆盖手工配置，请自行合并" % HOOK_SCRIPT_NAME)
            return res
        if re.search(r"(?m)^hooks:\s*", text):
            res["errors"].append("config.yaml 已有顶层 hooks: 段；本安装器只做追加，请手动把 pre_tool_call 合并进去")
            return res
        sep = "" if (not text or text.endswith("\n")) else "\n"
        new_text = text + sep + ("\n" if text else "") + block
    if new_text != text:
        res["changed_config"] = True
        res["command"] = cmd
        res["new_config_text"] = new_text
        res["backup"] = cfg + ".bak-hermes-hook-" + time.strftime("%Y%m%d-%H%M%S")

    # ---- allowlist ----
    data = {"approvals": []}
    if os.path.isfile(allow):
        try:
            raw = json.load(open(allow, encoding="utf-8-sig"))
        except Exception as e:
            res["errors"].append("现存的 allowlist 解析失败（%s）—— 不敢覆盖，请先修它：%s" % (e, allow))
            return res
        if isinstance(raw, dict) and isinstance(raw.get("approvals"), list):
            data = raw
        else:
            res["errors"].append("现存的 allowlist 结构不认识（缺 approvals 列表）—— 不敢覆盖：%s" % allow)
            return res
    entry = {"event": "pre_tool_call", "command": cmd, "approved_at": _utc_now_iso(),
             "script_mtime_at_approval": _mtime_iso(hook_path)}
    entries = [e for e in data.get("approvals", []) if not (isinstance(e, dict) and e.get("command") == cmd)]
    entries.append(entry)
    new_data = dict(data)
    new_data["approvals"] = entries
    res["changed_allowlist"] = True
    res["new_allowlist"] = new_data
    res["registry"] = registry
    res["command"] = cmd

    if dry_run:
        res["dry_run"] = True
        return res
    if res["changed_config"]:
        try:
            if os.path.isfile(cfg):
                with open(res["backup"], "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
            with open(cfg, "w", encoding="utf-8", newline="\n") as f:
                f.write(new_text)
        except Exception as e:
            res["errors"].append("写 config.yaml 失败（%s）" % e)
            return res
    try:
        os.makedirs(os.path.dirname(allow), exist_ok=True)
        tmp = allow + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(new_data, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, allow)
    except Exception as e:
        res["errors"].append("写 allowlist 失败（%s）" % e)
        return res
    return res


def uninstall(home=None, dry_run=False):
    home = home or hermes_home()
    cfg = os.path.join(home, "config.yaml")
    allow = os.path.join(home, "shell-hooks-allowlist.json")
    res = {"home": home, "config": cfg, "allowlist": allow, "changed_config": False,
           "changed_allowlist": False, "errors": []}
    try:
        text = open(cfg, encoding="utf-8").read() if os.path.isfile(cfg) else ""
        if MARK_BEGIN in text and MARK_END in text:
            pre, rest = text.split(MARK_BEGIN, 1)
            _, post = rest.split(MARK_END, 1)
            new_text = (pre.rstrip("\n") + "\n" + post.lstrip("\n")).strip("\n") + "\n"
            if not dry_run:
                with open(cfg, "w", encoding="utf-8", newline="\n") as f:
                    f.write(new_text)
            res["changed_config"] = True
    except Exception as e:
        res["errors"].append("处理 config.yaml 失败（%s）" % e)
    try:
        if os.path.isfile(allow):
            data = json.load(open(allow, encoding="utf-8-sig"))
            ents = data.get("approvals") if isinstance(data, dict) else None
            if isinstance(ents, list):
                kept = [e for e in ents if not (isinstance(e, dict) and HOOK_SCRIPT_NAME in str(e.get("command") or ""))]
                if len(kept) != len(ents):
                    data["approvals"] = kept
                    res["changed_allowlist"] = True
                    if not dry_run:
                        tmp = allow + ".tmp"
                        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
                        os.replace(tmp, allow)
    except Exception as e:
        res["errors"].append("处理 allowlist 失败（%s）" % e)
    if dry_run:
        res["dry_run"] = True
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description="安装/卸载 Hermes 审批 hook（只追加，可回滚）")
    ap.add_argument("--hermes-home", default="")
    ap.add_argument("--python", dest="python_exe", default="")
    ap.add_argument("--registry", default=DEFAULT_REGISTRY)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    home = a.hermes_home or None
    if a.check:
        c = check(home)
        print(json.dumps(c, ensure_ascii=False, indent=2))
        return 0 if c["ok"] else 1
    if a.uninstall:
        r = uninstall(home, dry_run=a.dry_run)
        print(json.dumps({k: r[k] for k in ("home", "config", "allowlist", "changed_config",
                                            "changed_allowlist", "errors")}, ensure_ascii=False, indent=2))
        return 0 if not r["errors"] else 1
    r = install(home, python_exe=a.python_exe or None, registry=a.registry, dry_run=a.dry_run)
    out = {k: r.get(k) for k in ("home", "config", "allowlist", "changed_config",
                                 "changed_allowlist", "backup", "command", "registry", "errors", "dry_run")}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if not r["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())
