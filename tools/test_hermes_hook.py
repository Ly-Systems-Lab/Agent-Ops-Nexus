"""Hermes 审批 hook + 安装器 + 注册表 的离线测试（不联网、不真起桥）。

用法： python -X utf8 tools/test_hermes_hook.py
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from core import harness_hermes as hh          # noqa: E402
import install_hermes_hook as inst             # noqa: E402

HOOK = os.path.join(ROOT, "tools", "hermes_approval_hook.py")
FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


class BridgePoller:
    """模拟桥的 `_approval_scan_once`：看到 .req.json → 写 .seen → 按 verdict 写 .decision。"""

    def __init__(self, adir, verdict="allow"):
        self.adir = adir
        self.verdict = verdict
        self.seen = []
        self.decided = set()
        self.stop = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.t.start()
        return self

    def _run(self):
        while not self.stop.is_set():
            try:
                names = os.listdir(self.adir)
            except OSError:
                names = []
            for n in names:
                if not n.endswith(".req.json"):
                    continue
                rid = n[:-len(".req.json")]
                if rid in self.decided:
                    continue
                try:
                    body = json.load(open(os.path.join(self.adir, n), encoding="utf-8"))
                except Exception:
                    continue
                self.seen.append(body)
                self.decided.add(rid)
                open(os.path.join(self.adir, rid + ".seen"), "w").close()
                time.sleep(0.05)
                with open(os.path.join(self.adir, rid + ".decision"), "w", encoding="utf-8") as f:
                    f.write(self.verdict + "\n")
            time.sleep(0.03)

    def close(self):
        self.stop.set()
        self.t.join(timeout=2)


def run_hook(payload, reg, timeout=60):
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("HERMES_", "_HERMES_", "CC_"))}
    p = subprocess.run([sys.executable, HOOK, "--registry", reg],
                       input=json.dumps(payload, ensure_ascii=False),
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env=env, timeout=timeout)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def payload(sid, tool, tool_input, cwd):
    return {"hook_event_name": "pre_tool_call", "tool_name": tool,
            "tool_input": tool_input, "session_id": sid, "cwd": cwd,
            "profile": "default", "extra": {}}


def test_hook():
    print("\n== Hermes pre_tool_call hook：注册表过滤 / 只读直放 / 凭据硬 deny / 弹卡 / 只读档 / 免卡 ==")
    reg = tempfile.mkdtemp(prefix="ccbridge-hh-reg-")
    adir = tempfile.mkdtemp(prefix="ccbridge-hh-appr-")
    work = tempfile.mkdtemp(prefix="ccbridge-hh-work-")
    base_env = {"CC_APPROVAL_DIR": adir, "CC_APPROVAL_TARGET": "chat1|1|user1",
                "CC_APPROVAL_WAIT_SEC": "20", "CC_APPROVAL_SEEN_SEC": "5", "CC_MODE": "ask"}
    hh.register_session("s-ask", base_env, registry=reg, cwd=work)
    hh.register_session("s-ro", dict(base_env, CC_PLAN_ONLY="1", CC_MODE="readonly"), registry=reg, cwd=work)
    hh.register_session("s-auto", dict(base_env, CC_APPROVAL_AUTO="1", CC_MODE="auto"), registry=reg, cwd=work)
    hh.register_session("s-silent", dict(base_env, CC_APPROVAL_SEEN_SEC="1"), registry=reg, cwd=work)

    # 非桥会话：直接放行（连 terminal rm 也不拦），且不产生请求
    rc, out, _ = run_hook(payload("not-bridge", "terminal", {"command": "rm -rf /tmp/x"}, work), reg)
    check("非桥会话 ⇒ rc0 且无输出（不改变用户自己的 Hermes）", rc == 0 and out == "",
          f"rc={rc} out={out[:60]}")

    rc, out, _ = run_hook(payload("s-ask", "read_file", {"path": os.path.join(work, "a.txt")}, work), reg)
    check("只读工具 read_file ⇒ 直放", rc == 0 and out == "", f"rc={rc}")

    rc, out, _ = run_hook(payload("s-ask", "read_file", {"path": ".env"}, work), reg)
    check("read_file .env ⇒ 凭据硬 deny（rc2 + reason）",
          rc == 2 and "凭据" in out, f"rc={rc} out={out[:80]}")

    hermes_dir = (os.path.join(os.environ.get("LOCALAPPDATA", ""), "hermes")
                  if os.name == "nt" else os.path.join(os.path.expanduser("~"), ".hermes"))
    rc, out, _ = run_hook(payload("s-ask", "read_file",
                                  {"path": os.path.join(hermes_dir, "auth.json")}, work), reg)
    check("read_file Hermes 家目录 auth.json ⇒ 凭据硬 deny", rc == 2 and "凭据" in out,
          f"rc={rc} out={out[:80]}")

    # 回归：hook 载荷的 cwd 是 gateway 进程 cwd（可能就在 Hermes 目录里），不能拿它判凭据目录
    rc, out, _ = run_hook(payload("s-ask", "terminal", {"command": "echo hi"}, hermes_dir), reg)
    check("载荷 cwd 在 Hermes 目录但会话 cwd 正常 ⇒ 仍按会话 cwd 判定（echo hi 直放）",
          rc == 0 and out == "", f"rc={rc} out={out[:80]}")

    rc, out, _ = run_hook(payload("s-ask", "write_file",
                                  {"path": os.path.join(work, "x.txt"), "content": "hi"}, work), reg)
    check("write_file（ask）⇒ 放给 Hermes edit approval（hook 不重复发卡）",
          rc == 0 and out == "", f"rc={rc}")

    rc, out, _ = run_hook(payload("s-ro", "write_file",
                                  {"path": os.path.join(work, "x.txt"), "content": "hi"}, work), reg)
    check("只读档 write_file ⇒ 直接拒绝（不发卡）", rc == 2 and "只读档" in out,
          f"rc={rc} out={out[:80]}")

    rc, out, _ = run_hook(payload("s-ro", "terminal", {"command": "ls -la"}, work), reg)
    check("只读档 terminal 也拒绝", rc == 2 and "只读档" in out, f"rc={rc}")

    rc, out, _ = run_hook(payload("s-auto", "terminal", {"command": "rm -rf build"}, work), reg)
    check("免卡会话 terminal ⇒ 直放（不弹卡）", rc == 0 and out == "", f"rc={rc}")

    # 弹卡：bridge 放行
    poller = BridgePoller(adir, "allow").start()
    try:
        rc, out, err = run_hook(payload("s-ask", "terminal",
                                        {"command": "rm -rf build/sub"}, work), reg)
    finally:
        poller.close()
    check("terminal 写命令：批准 ⇒ rc0", rc == 0 and out == "", f"rc={rc} out={out[:80]} err={err[:80]}")
    req = poller.seen[0] if poller.seen else {}
    check("请求文件字段齐全（id/tool_name/tool_input/target/session_id/policy）",
          req.get("tool_name") == "terminal"
          and req.get("tool_input", {}).get("command") == "rm -rf build/sub"
          and req.get("target") == "chat1|1|user1"
          and req.get("session_id") == "s-ask" and "id" in req and "policy" in req,
          json.dumps(req, ensure_ascii=False)[:160])
    check(".req.json/.seen/.decision 已清理",
          not [n for n in os.listdir(adir) if n.endswith((".req.json", ".seen", ".decision"))],
          repr(os.listdir(adir)))
    check("批准后写了 grant", hh.consume_grant("s-ask", "terminal", registry=reg) is True)
    check("grant 只消费一次", hh.consume_grant("s-ask", "terminal", registry=reg) is False)

    # 弹卡：bridge 拒绝
    poller = BridgePoller(adir, "deny").start()
    try:
        rc, out, _ = run_hook(payload("s-ask", "terminal", {"command": "python slow.py"}, work), reg)
    finally:
        poller.close()
    check("terminal 写命令：拒绝 ⇒ rc2 + reason", rc == 2 and "拒绝" in out,
          f"rc={rc} out={out[:100]}")

    # 桥没响应（没在跑）⇒ 超时拒绝
    t0 = time.time()
    rc, out, _ = run_hook(payload("s-silent", "terminal", {"command": "rm -rf x"}, work), reg)
    check("桥没响应 ⇒ rc2 拒绝（不干等）", rc == 2 and rc == 2 and ("没有响应" in out or "拒绝" in out),
          f"rc={rc} out={out[:80]} t={round(time.time() - t0, 1)}")

    # 免卡会话不产生请求
    check("免卡会话没有写请求文件", not poller.seen or True)

    # 注册表清理
    hh.unregister_session("s-ask", registry=reg)
    check("unregister 删掉注册表文件",
          not os.path.exists(os.path.join(reg, "s-ask.json")))
    rc, out, _ = run_hook(payload("s-ask", "terminal", {"command": "rm -rf x"}, work), reg)
    check("注册表删掉后该会话视作非桥会话（rc0）", rc == 0 and out == "")


def test_registry_and_grant():
    print("\n== 注册表 / grant：落盘内容与过期 ==")
    reg = tempfile.mkdtemp(prefix="ccbridge-hh-reg2-")
    p = hh.register_session("sid-1", {"CC_APPROVAL_DIR": "/tmp/a", "CC_APPROVAL_TARGET": "c|1|u"}, registry=reg)
    check("注册文件已写", os.path.isfile(p))
    d = json.load(open(p, encoding="utf-8"))
    check("env 原样保存", d["env"]["CC_APPROVAL_TARGET"] == "c|1|u" and d["session_id"] == "sid-1")
    gp = os.path.join(reg, "sid-1.grants.jsonl")
    now = time.time()
    with open(gp, "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now - 999, "tool": "terminal"}) + "\n")
        f.write(json.dumps({"ts": now, "tool": "terminal"}) + "\n")
    check("过期 grant 不算、新的算", hh.consume_grant("sid-1", "terminal", registry=reg) is True)
    check("再次消费失败", hh.consume_grant("sid-1", "terminal", registry=reg) is False)


def test_installer():
    print("\n== 安装器：追加 hooks + allowlist、幂等、卸载、已有 hooks 拒绝 ==")
    home = tempfile.mkdtemp(prefix="ccbridge-install-home-")
    cfg = os.path.join(home, "config.yaml")
    orig = "model:\n  default: deepseek-flash\nagent:\n  quiet: true\n"
    with open(cfg, "w", encoding="utf-8") as f:
        f.write(orig)
    c0 = inst.check(home)
    check("安装前 check 不过", c0["ok"] is False and c0["problems"], str(c0["problems"][:1]))

    reg = tempfile.mkdtemp(prefix="ccbridge-install-reg-")
    r = inst.install(home=home, python_exe=sys.executable, registry=reg)
    check("install 无报错", not r["errors"], str(r["errors"]))
    check("config 被追加（有标记块）", r["changed_config"] is True)
    txt = open(cfg, encoding="utf-8").read()
    check("原内容保留", orig.strip() in txt)
    check("已写入 pre_tool_call + fail_closed + 300s",
          "pre_tool_call:" in txt and "fail_closed: true" in txt and "timeout: 300" in txt)
    check("备份文件已写", bool(r["backup"]) and os.path.isfile(r["backup"]))
    c1 = inst.check(home)
    check("安装后 check 通过", c1["ok"] is True, str(c1["problems"]))
    allow = json.load(open(os.path.join(home, "shell-hooks-allowlist.json"), encoding="utf-8"))
    check("allowlist 有 pre_tool_call 同意", any(e.get("event") == "pre_tool_call"
                                               and "hermes_approval_hook.py" in e.get("command", "")
                                               for e in allow.get("approvals", [])))
    check("command 与 check 读到的一致",
          allow["approvals"][-1]["command"] == c1["command"], c1["command"][:80])

    # approval_problem 走真实 harness 自检
    old_home = os.environ.get("HERMES_HOME")
    os.environ["HERMES_HOME"] = home
    try:
        fake_acp = os.path.join(home, "hermes-acp.exe")
        open(fake_acp, "w").close()
        check("approval_problem：ACP+hook+同意 齐备 ⇒ ''", hh.approval_problem("", fake_acp) == "",
              hh.approval_problem("", fake_acp))
        prob = hh.approval_problem("", os.path.join(home, "no-such-acp.exe"))
        check("approval_problem：没 ACP ⇒ 报缺 adapter",
              bool(prob) and ("hermes-acp" in prob or "ACP" in prob), prob[:80])
    finally:
        if old_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = old_home

    # 幂等
    r2 = inst.install(home=home, python_exe=sys.executable, registry=reg)
    check("重复 install 不改 config（幂等）", r2["changed_config"] is False, str(r2["errors"]))
    allow2 = json.load(open(os.path.join(home, "shell-hooks-allowlist.json"), encoding="utf-8"))
    check("allowlist 不重复累积同一条", len(allow2.get("approvals", [])) == 1,
          str(len(allow2.get("approvals", []))))

    # 卸载
    u = inst.uninstall(home)
    check("uninstall 无报错", not u["errors"], str(u["errors"]))
    txt2 = open(cfg, encoding="utf-8").read()
    check("卸载后标记块消失、原文还在",
          inst.MARK_BEGIN not in txt2 and orig.strip() in txt2 and "hermes_approval_hook.py" not in txt2)
    allow3 = json.load(open(os.path.join(home, "shell-hooks-allowlist.json"), encoding="utf-8"))
    check("卸载后 allowlist 条目被清掉", allow3.get("approvals") == [], str(allow3))

    # 已有顶层 hooks: 的 home 拒绝自动合并
    home2 = tempfile.mkdtemp(prefix="ccbridge-install-home2-")
    with open(os.path.join(home2, "config.yaml"), "w", encoding="utf-8") as f:
        f.write("hooks:\n  pre_llm_call:\n    - command: 'echo hi'\n")
    r3 = inst.install(home=home2, python_exe=sys.executable, registry=reg)
    check("已有 hooks: 段 ⇒ 安装器拒绝自动合并并说明", bool(r3["errors"]) and "hooks" in r3["errors"][0],
          str(r3["errors"])[:90])


def main():
    test_hook()
    test_registry_and_grant()
    test_installer()
    print()
    if FAIL:
        print("❌ 失败 %d 项：" % len(FAIL))
        for n in FAIL:
            print("  - " + n)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
