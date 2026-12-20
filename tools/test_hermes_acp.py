"""Hermes ACP 传输（审批模式）的离线测试：用假 `hermes-acp` 子进程跑通整条协议。

不联网、不真跑 Hermes；验证：
  - initialize → session/new → session/prompt 文本/进度/上下文 footer
  - session/resume（成功 + 找不到 ⇒ resume_failed 让内核能安全重试新会话）
  - `session/request_permission` → `.req.json → .seen → .decision` 协议（allow / deny / 超时 / 免卡 / 只读档 / grant）
  - `session/cancel` 原生打断（超时与 `/stop` 两条路径）
  - 注册表在 prompt 之前写好、结束后清理

用法： python -X utf8 tools/test_hermes_acp.py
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
from core import harness_hermes as hh          # noqa: E402

FAIL = []

FAKE_ACP = r'''
import json, os, sys, time

argv = sys.argv[1:]
reg = argv[argv.index("--registry") + 1] if "--registry" in argv else ""
marker = os.environ.get("FAKE_ACP_MARKER", "")
resumed = False
slow_pending = None

def send(o):
    sys.stdout.write(json.dumps(o, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def chunk(sid, text):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk",
                                                  "content": {"type": "text", "text": text}}}})

def reg_exists(sid):
    return os.path.isfile(os.path.join(reg, sid + ".json")) if reg else False

perm_choice = {"v": None}
prompt_sid = {"v": None}
prompt_text = {"v": ""}

def finish_prompt(stop="end_turn", extra=""):
    sid = prompt_sid["v"]
    if sid is None:
        return
    prompt_sid["v"] = None
    send({"jsonrpc": "2.0", "id": prompt_text["id"], "result": {"stopReason": stop, "usage": {}}})
    _ = extra

def read_forever():
    global resumed, slow_pending
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except Exception:
            continue
        mid = m.get("id")
        meth = m.get("method")
        params = m.get("params") or {}
        if meth == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                "agentInfo": {"name": "fake-acp", "version": "0.1"}}})
        elif meth == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "fake-sid-1"}})
        elif meth == "session/resume":
            sid = str(params.get("sessionId") or "")
            if sid.startswith("bad"):
                send({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32000, "message": "not_found", "data": {"reason": "not_found"}}})
            else:
                resumed = True
                send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid}})
        elif meth == "session/prompt":
            sid = str(params.get("sessionId") or "")
            text = ""
            for b in params.get("prompt") or []:
                if isinstance(b, dict):
                    text += str(b.get("text") or "")
            if marker:
                with open(marker, "w", encoding="utf-8") as f:
                    f.write(text)
            prompt_sid["v"] = sid
            prompt_text["id"] = mid
            prompt_text["v"] = text
            chunk(sid, "hello ")
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": sid, "update": {
                      "sessionUpdate": "tool_call", "toolCallId": "t1",
                      "title": "terminal: ls -la", "kind": "execute", "status": "in_progress"}}})
            send({"jsonrpc": "2.0", "method": "session/update",
                  "params": {"sessionId": sid, "update": {"sessionUpdate": "usage_update",
                                                          "used": 5000, "size": 200000}}})
            if "SLOW" in text:
                slow_pending = True
                continue
            if "NEED_PERM" in text:
                perm_choice["v"] = None
                send({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission",
                      "params": {"sessionId": sid,
                                 "toolCall": {"toolCallId": "c9", "title": "terminal: rm -rf x",
                                              "kind": "execute",
                                              "rawInput": {"tool": "terminal",
                                                           "arguments": {"command": "rm -rf x"}}},
                                 "options": [{"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
                                             {"optionId": "deny", "kind": "reject_once", "name": "Deny"}]}})
                # 等 read loop 收到 id=900 的响应（由下面的分支完成 prompt）
                continue
            tail = ("resumed " if resumed else "") + ("REG=1 " if reg_exists(sid) else "REG=0 ")
            chunk(sid, tail)
            finish_prompt("end_turn")
        elif meth == "session/cancel":
            if slow_pending:
                slow_pending = False
                sid = prompt_sid["v"]
                chunk(sid or "", "cancelled")
                finish_prompt("cancelled")
        elif mid == 900 and ("result" in m):
            out = (m.get("result") or {}).get("outcome") or {}
            oid = out.get("optionId") or out.get("outcome") or "none"
            perm_choice["v"] = oid
            sid = prompt_sid["v"]
            if sid is not None:
                chunk(sid, "decision=" + str(oid) + " ")
                chunk(sid, "REG=1 " if reg_exists(sid) else "REG=0 ")
                finish_prompt("end_turn")

read_forever()
'''


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


class Poller:
    def __init__(self, adir, verdict="allow", answer_seen=True):
        self.adir = adir
        self.verdict = verdict
        self.answer_seen = answer_seen
        self.reqs = []
        self.stop = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.t.start()
        return self

    def _run(self):
        done = set()
        while not self.stop.is_set():
            try:
                names = os.listdir(self.adir)
            except OSError:
                names = []
            for n in names:
                if not n.endswith(".req.json"):
                    continue
                rid = n[:-len(".req.json")]
                if rid in done:
                    continue
                try:
                    self.reqs.append(json.load(open(os.path.join(self.adir, n), encoding="utf-8")))
                except Exception:
                    continue
                done.add(rid)
                if self.answer_seen:
                    open(os.path.join(self.adir, rid + ".seen"), "w").close()
                    time.sleep(0.05)
                    with open(os.path.join(self.adir, rid + ".decision"), "w", encoding="utf-8") as f:
                        f.write(self.verdict + "\n")
            time.sleep(0.03)

    def close(self):
        self.stop.set()
        self.t.join(timeout=2)


def setup():
    tmp = tempfile.mkdtemp(prefix="ccbridge-acp-")
    script = os.path.join(tmp, "fake_acp.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write(FAKE_ACP)
    reg = os.path.join(tmp, "reg")
    adir = os.path.join(tmp, "approvals")
    work = os.path.join(tmp, "work")
    os.makedirs(reg, exist_ok=True)
    os.makedirs(adir, exist_ok=True)
    os.makedirs(work, exist_ok=True)
    return tmp, script, reg, adir, work


def make_runner(script, reg, **kw):
    r = hh.HermesRunner(exe=sys.executable, acp_exe=sys.executable, registry=reg, **kw)
    r.acp_argv = lambda: [sys.executable, script, "--registry", reg]
    return r


def ctx_env(adir, **kw):
    e = {"CC_APPROVAL_DIR": adir, "CC_APPROVAL_TARGET": "chat1|1|user1",
         "CC_APPROVAL_WAIT_SEC": "10", "CC_APPROVAL_SEEN_SEC": "3", "CC_MODE": "ask"}
    e.update(kw)
    return e


def test_basic_and_resume():
    print("\n== ACP 基本轮次：文本 / 进度 / 上下文 footer / 注册表 / resume ==")
    tmp, script, reg, adir, work = setup()
    prog = []
    r = make_runner(script, reg, timeout=30)
    res = r.run("hello", None, work, on_progress=lambda d, n: prog.append((d, n)),
                extra_env=ctx_env(adir))
    check("ok + session_id", res.get("ok") is True and res.get("session_id") == "fake-sid-1",
          repr((res.get("ok"), res.get("session_id"), res.get("subtype"))))
    check("文本拼自 agent_message_chunk", "hello " in res.get("text", "") and "REG=1" in res.get("text", ""),
          repr(res.get("text")))
    check("进度回调（ACP tool_call → 中文短语）", prog == [("运行 ls -la", 1)], repr(prog))
    check("上下文真实数值（used/size）由 harness 上报",
          res.get("context_usage") == {"used": 5000, "size": 200000},
          repr(res.get("context_usage")))
    check("默认文案由 AO 内核统一渲染（逐字契约不变）",
          hh.usage_footer_from(5000, 200000) == "\n\n> 📊 上下文 2.5% (5.0k/200.0k)",
          repr(hh.usage_footer_from(5000, 200000)))
    check("注册表文件在轮次结束后清理",
          not os.path.exists(os.path.join(reg, "fake-sid-1.json")))
    check("工具计数/事件计数", res.get("tools") == 1 and res.get("events", 0) >= 3,
          repr((res.get("tools"), res.get("events"))))
    check("rc 取 ACP 客户端进程的真实退出码（不是 None）", res.get("rc") == 0, repr(res.get("rc")))

    # resume 成功
    prog2 = []
    res2 = r.run("hello again", "fake-sid-9", work, on_progress=lambda d, n: prog2.append((d, n)),
                 extra_env=ctx_env(adir))
    check("resume 走 session/resume 且沿用 sessionId", res2.get("ok") is True
          and res2.get("session_id") == "fake-sid-9", repr((res2.get("ok"), res2.get("session_id"))))
    check("resume 后的文本包含 resumed 标记", "resumed" in res2.get("text", ""), repr(res2.get("text")))

    # resume 找不到 ⇒ resume_failed（内核 _looks_like_resume_failure 能识别并安全新建）
    res3 = r.run("hi", "bad-sid", work, extra_env=ctx_env(adir))
    check("resume 找不到 ⇒ resume_failed + session not found",
          res3.get("is_error") is True and res3.get("subtype") == "resume_failed"
          and "session not found" in res3.get("text", "").lower(),
          repr((res3.get("subtype"), res3.get("text", "")[:60])))


def test_permission_flows():
    print("\n== ACP 权限请求 → .req.json/.decision：ask allow / ask deny / auto / readonly / grant ==")
    tmp, script, reg, adir, work = setup()
    r = make_runner(script, reg, timeout=30)

    # ask + 允许
    p = Poller(adir, "allow").start()
    try:
        res = r.run("NEED_PERM please", None, work, extra_env=ctx_env(adir))
    finally:
        p.close()
    check("ask：写请求文件并等决定，批复后模型收到 allow_once",
          res.get("ok") is True and "decision=allow_once" in res.get("text", ""),
          repr(res.get("text")))
    req = p.reqs[0] if p.reqs else {}
    check("请求文件带 tool_name/tool_input/target/session_id",
          req.get("tool_name") == "terminal"
          and req.get("tool_input", {}).get("command") == "rm -rf x"
          and req.get("target") == "chat1|1|user1"
          and req.get("session_id") == "fake-sid-1",
          json.dumps(req, ensure_ascii=False)[:140])
    check("请求文件已清理", not [n for n in os.listdir(adir)
                            if n.endswith((".req.json", ".seen", ".decision"))])

    # ask + 拒绝
    p = Poller(adir, "deny").start()
    try:
        res = r.run("NEED_PERM please", None, work, extra_env=ctx_env(adir))
    finally:
        p.close()
    check("ask：拒绝 ⇒ 模型收到 deny", res.get("ok") is True
          and "decision=deny" in res.get("text", ""), repr(res.get("text")))

    # 免卡（/mode auto 或按人免卡）
    before = set(os.listdir(adir))
    res = r.run("NEED_PERM", None, work, extra_env=ctx_env(adir, CC_APPROVAL_AUTO="1", CC_MODE="auto"))
    after = set(os.listdir(adir))
    check("auto：不写卡片、直接 allow_once",
          res.get("ok") is True and "decision=allow_once" in res.get("text", "")
          and before == after, repr((res.get("text"), sorted(after - before))))

    # 只读档（CC_PLAN_ONLY=1）
    before = set(os.listdir(adir))
    res = r.run("NEED_PERM", None, work, extra_env=ctx_env(adir, CC_PLAN_ONLY="1", CC_MODE="readonly"))
    after = set(os.listdir(adir))
    check("readonly：不写卡片、直接拒绝",
          res.get("ok") is True and "decision=deny" in res.get("text", "")
          and before == after, repr((res.get("text"), sorted(after - before))))

    # grant（hook 已经用桥卡批准过）：不二次弹卡
    with open(os.path.join(reg, "fake-sid-1.grants.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), "tool": "terminal"}) + "\n")
    before = set(os.listdir(adir))
    res = r.run("NEED_PERM", None, work, extra_env=ctx_env(adir))
    after = set(os.listdir(adir))
    check("grant：自动 allow_once、不弹卡",
          res.get("ok") is True and "decision=allow_once" in res.get("text", "")
          and before == after, repr((res.get("text"), sorted(after - before))))
    check("grant 已被消费（文件清空）",
          not os.path.exists(os.path.join(reg, "fake-sid-1.grants.jsonl"))
          or open(os.path.join(reg, "fake-sid-1.grants.jsonl"), encoding="utf-8").read().strip() == "")


def test_cancel_and_timeout():
    print("\n== ACP 原生打断：超时（session/cancel）与 kill_current（/stop）==")
    tmp, script, reg, adir, work = setup()

    # 超时：1 秒超时 → 发 session/cancel → 假适配器回 stopReason=cancelled
    r = make_runner(script, reg, timeout=1)
    t0 = time.time()
    res = r.run("SLOW", None, work, extra_env=ctx_env(adir))
    el = time.time() - t0
    check("超时 ⇒ timed_out + subtype=timeout + is_error",
          res.get("timed_out") is True and res.get("subtype") == "timeout"
          and res.get("is_error") is True, repr((res.get("timed_out"), res.get("subtype"))))
    check("超时 ⇒ 取消已确认 + 结果未知",
          "已确认取消" in res.get("text", "") and "结果未知" in res.get("text", ""),
          res.get("text", "")[:80])
    check("超时在合理时间内收尾", el < 8, f"{el:.1f}s")

    # /stop：另一条线程发 kill_current → session/cancel → stopReason=cancelled ⇒ killed True
    marker = os.path.join(tmp, "prompt_started.txt")
    r2 = make_runner(script, reg, timeout=30)
    box = {}

    def run_bg():
        box["res"] = r2.run("SLOW", None, work, extra_env=ctx_env(adir, FAKE_ACP_MARKER=marker))

    th = threading.Thread(target=run_bg, daemon=True)
    th.start()
    t0 = time.time()
    while time.time() - t0 < 15 and not os.path.exists(marker):
        time.sleep(0.05)
    check("后台轮次已进入 prompt（标记文件出现）", os.path.exists(marker))
    time.sleep(0.2)
    killed = r2.kill_current()
    th.join(timeout=10)
    res2 = box.get("res") or {}
    check("kill_current：确认 cancelled ⇒ True / kill_status=killed",
          killed is True and r2.kill_status == "killed", repr((killed, r2.kill_status)))
    check("结果 stopped=True / subtype=interrupted / is_error=False",
          res2.get("stopped") is True and res2.get("subtype") == "interrupted"
          and res2.get("is_error") is False, repr((res2.get("stopped"), res2.get("subtype"))))


def test_pure_helpers():
    print("\n== 纯函数：usage_footer / acp_tool_fields / acp_tool_desc ==")
    check("footer 100% 边界", hh.usage_footer_from(200000, 200000) == "\n\n> 📊 上下文 100.0% (200.0k/200.0k)",
          repr(hh.usage_footer_from(200000, 200000)))
    check("footer 非法输入返回空", hh.usage_footer_from(0, 0) == "" and hh.usage_footer_from(None, None) == "")
    name, inp, pol = hh.acp_tool_fields({"title": "Approve edit: C:/x/a.py", "kind": "edit",
                                         "rawInput": {"tool": "write_file",
                                                      "arguments": {"path": "a.py", "content": "x"}},
                                         "content": [{"type": "diff", "path": "C:/x/a.py"}]})
    check("edit 权限请求还原成 write_file+path",
          name == "write_file" and inp.get("path") == "a.py" and "edit" in pol.lower(), repr((name, inp)))
    name2, inp2, _ = hh.acp_tool_fields({"title": "<terminal> (plugin approval rule)",
                                         "kind": "execute",
                                         "rawInput": {"command": "rm -rf x", "description": "d"}})
    check("plugin 升级审批还原成 terminal+command",
          name2 == "terminal" and inp2.get("command") == "rm -rf x", repr((name2, inp2)))
    check("acp_tool_desc 用 rawInput 时走 tool_desc",
          hh.acp_tool_desc({"rawInput": {"tool": "read_file", "arguments": {"path": "a/b.txt"}}}) == "读 a/b.txt")
    check("acp_tool_desc 解析 title", hh.acp_tool_desc({"title": "terminal: echo hi"}) == "运行 echo hi")


def main():
    test_pure_helpers()
    test_basic_and_resume()
    test_permission_flows()
    test_cancel_and_timeout()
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
