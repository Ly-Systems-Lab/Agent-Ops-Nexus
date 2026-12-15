"""Hermes 适配器（v0.23.6 实测形状）的离线单元验证。

**不联网、不真跑 hermes**：用假 Popen / 直接喂事件流，验证
「stream-json 解析（坏行 / stderr 行 / 多条 result）/ 成功·失败·超时·停止映射 /
进度回调 / session id 提取 / 环境剥离 / 审批 fail-closed / caps 声明」。

用法： python -X utf8 tools/test_hermes_adapter.py
"""

import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import harness_hermes as hh        # noqa: E402
from core.harness_caps import HarnessCaps    # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def ev(**kw):
    return json.dumps(kw, ensure_ascii=False)


def test_tool_desc():
    print("\n== 进度短语：工具名 → 短中文，不泄露完整入参 ==")
    d = hh.tool_desc
    check("read_file 取路径末两段", d("read_file", {"path": "C:/a/b/c.txt"}) == "读 b/c.txt",
          d("read_file", {"path": "C:/a/b/c.txt"}))
    check("write_file 归到『改』", d("write_file", {"path": "/x/y.py"}).startswith("改 "))
    check("patch 归到『改』", d("patch", {"path": "/x/y.py"}).startswith("改 "))
    check("terminal 压成一行并截断",
          d("terminal", {"command": "echo a\necho b" + "x" * 100}).startswith("运行 ")
          and "\n" not in d("terminal", {"command": "a\nb"}))
    check("search_files target=files ⇒ 找",
          d("search_files", {"pattern": "*.py", "target": "files"}) == "找 *.py")
    check("search_files 默认 ⇒ 搜",
          d("search_files", {"pattern": "def foo"}) == "搜 def foo")
    check("web_search", d("web_search", {"query": "hermes v0.23.6"}) == "搜网 hermes v0.23.6")
    check("web_extract 取第一个 url",
          d("web_extract", {"urls": ["https://a.example/x"]}).startswith("取网页 "))
    check("todo_list", d("todo_list", {}) == "更新待办")
    check("未知工具走兜底", d("some_new_tool", {}) == "用 some_new_tool")
    check("空工具名不炸", d(None, None) == "用 ?")


def test_stream_parse():
    print("\n== stream-json 解析：坏行 / Session 行 / 多条 result / session id ==")
    got = []
    acc = hh._StreamAcc(lambda desc, n: got.append((desc, n)))
    acc.feed("Session: local-abc123\n")                      # 老版本 stdout 纯文本行
    acc.feed("not json at all\n")
    acc.feed("""{"broken": """)                             # 坏 JSON
    acc.feed(ev(type="system", subtype="init", model="m", session_id=""))
    acc.feed(ev(type="text", text="po"))
    acc.feed(ev(type="text", text="ng"))
    acc.feed(ev(type="tool_use", name="read_file", input={"path": "a/b.txt"},
                tool_call_id="c1"))
    acc.feed(ev(type="tool_result", name="read_file", output="...", is_error=False))
    acc.feed(ev(type="tool_use", name="terminal", input={"command": "ls"}, tool_call_id="c2"))
    acc.feed(ev(type="result", session_id="sid-first", exit_code=0, text="first"))
    acc.feed(ev(type="result", session_id="sid-last", exit_code=0, text="pong",
                tokens={"input": 10, "output": 2, "total": 12}))
    check("只信最后一条 result", acc.result and acc.result.get("text") == "pong",
          repr(acc.result and acc.result.get("text")))
    check("session_id 取最后一条 result", acc.session_id == "sid-last", acc.session_id)
    check("坏行 / 纯文本行计数", acc.bad >= 2, str(acc.bad))
    check("事件计数只算 JSON 事件", acc.events == 8, str(acc.events))
    check("工具计数", acc.tools == 2, str(acc.tools))
    check("text 增量拼接等于最终文本", "".join(acc.text_parts) == "pong",
          repr(acc.text_parts))
    check("进度回调带描述与计数",
          got == [("读 a/b.txt", 1), ("运行 ls", 2)], repr(got))
    check("最后事件类型", acc.last == "result", str(acc.last))

    # session_id 回退：result 没有时用 init / stderr 里的
    acc2 = hh._StreamAcc()
    acc2.feed(ev(type="system", subtype="init", session_id="init-sid"))
    check("init 兜底 session_id", acc2.session_id == "init-sid", acc2.session_id)

    # on_progress 抛错不能拖垮解析
    def boom(_d, _n):
        raise RuntimeError("进度炸了")
    acc3 = hh._StreamAcc(boom)
    acc3.feed(ev(type="tool_use", name="todo_list", input={}))
    check("on_progress 抛错被吞掉", acc3.tools == 1)


def test_result_mapping():
    print("\n== 结果映射：成功 / 失败 / 超时 / 停止（结果未知）/ 没拿到 result ==")
    a = hh._StreamAcc()
    a.feed(ev(type="result", session_id="sid-1", exit_code=0, text="OK",
              tokens={"input": 5, "output": 1, "total": 6}))
    r = hh.result_from_run(a, 0, False, False, 1.2)
    check("成功 ⇒ ok=True", r["ok"] is True and r["is_error"] is False, str(r["ok"]))
    check("成功 ⇒ subtype=success", r["subtype"] == "success")
    check("session_id / init_session_id", r["session_id"] == "sid-1")
    check("tokens 原样带上", r["tokens"].get("total") == 6)
    check("usage_footer 不拿累计 tokens 冒充上下文", r["usage_footer"] == "")
    check("denials 为空列表", r["denials"] == [])

    a2 = hh._StreamAcc()
    a2.feed(ev(type="result", session_id="sid-2", exit_code=1, text="",
               error="credentials missing"))
    r2 = hh.result_from_run(a2, 1, False, False, 2.0)
    check("带 error ⇒ is_error / subtype=error",
          r2["is_error"] is True and r2["subtype"] == "error", r2["subtype"])
    check("error 文本进了 text", "credentials missing" in r2["text"], r2["text"][:80])

    a3 = hh._StreamAcc()
    a3.feed(ev(type="result", session_id="sid-3", exit_code=3, text="partial"))
    r3 = hh.result_from_run(a3, 3, False, False, 0.5)
    check("exit_code 非 0 ⇒ subtype=exit_code_3",
          r3["is_error"] is True and r3["subtype"] == "exit_code_3", r3["subtype"])
    check("有文本就保留", r3["text"] == "partial")

    a4 = hh._StreamAcc()
    a4.feed(ev(type="result", session_id="sid-4", exit_code=0, text="   "))
    r4 = hh.result_from_run(a4, 0, False, False, 0.5)
    check("exit 0 但没拿到最终文本 ⇒ 算失败", r4["is_error"] is True and r4["ok"] is False)
    check("空文本 subtype=empty_text", r4["subtype"] == "empty_text", r4["subtype"])
    check("空文本给出可读说明", "没有给出最终答复" in r4["text"], r4["text"][:60])

    a5 = hh._StreamAcc()
    a5.feed(ev(type="tool_use", name="terminal", input={"command": "sleep 100"}))
    r5 = hh.result_from_run(a5, None, True, True, 30.0)
    check("超时 ⇒ timed_out / is_error", r5["timed_out"] is True and r5["is_error"] is True)
    check("超时 ⇒ subtype=timeout", r5["subtype"] == "timeout", r5["subtype"])
    check("超时语义写『结果未知』", "结果未知" in r5["text"], r5["text"][:60])

    a6 = hh._StreamAcc()
    a6.feed(ev(type="tool_use", name="terminal", input={"command": "sleep 100"}))
    r6 = hh.result_from_run(a6, 1, False, True, 3.5)
    check("停止但没拿到 result ⇒ subtype=stop_unconfirmed",
          r6["subtype"] == "stop_unconfirmed" and r6["is_error"] is True, r6["subtype"])
    check("停止不冒充已停止（stopped=False）+ 写结果未知",
          r6["stopped"] is False and "结果未知" in r6["text"] and "gateway" in r6["text"],
          r6["text"][:60])

    a6b = hh._StreamAcc()
    a6b.feed(ev(type="result", session_id="sid-6b", exit_code=0, text="done"))
    r6b = hh.result_from_run(a6b, 0, False, True, 1.0)
    check("结果已到（/stop 晚一拍）⇒ 按结果成功、不算停止",
          r6b["ok"] is True and r6b["stopped"] is False, repr((r6b["ok"], r6b["stopped"])))

    tmp = tempfile.mkdtemp(prefix="ccbridge-hh-")
    old_logdir = hh.LOGDIR
    hh.LOGDIR = tmp
    try:
        a7 = hh._StreamAcc()
        a7.feed(ev(type="system", subtype="init", session_id="sid-stream"))
        a7.stderr = "Session: sid-stream"
        r7 = hh.result_from_run(a7, 1, False, False, 4.0)
    finally:
        hh.LOGDIR = old_logdir
    check("没拿到 result ⇒ stream_failed",
          r7["stream_failed"] is True and r7["subtype"] == "stream_failed")
    check("原始流落盘", bool(r7["raw_path"]) and os.path.isfile(
        r7["raw_path"] if os.path.isabs(r7["raw_path"]) else os.path.join(ROOT, r7["raw_path"])),
        str(r7["raw_path"]))
    check("stream_failed 也写『结果未知』", "结果未知" in r7["text"])
    check("init 里的 session_id 仍可用", r7["session_id"] == "sid-stream", str(r7["session_id"]))


def test_build_cmd_and_env():
    print("\n== 命令行与环境：显式 -t、--query-file、--source tool、不传 --run-budget、剥 HERMES_* ==")
    r = hh.HermesRunner(exe=sys.executable)
    cmd = r.build_cmd("C:/tmp/q.txt", session_id="sid-x", cwd="C:/work")
    check("子命令是 chat", cmd[1] == "chat")
    check("--query-file 路径原样在参数里（不进 shell）",
          "--query-file" in cmd and cmd[cmd.index("--query-file") + 1] == "C:/tmp/q.txt")
    check("--oneshot + --format stream-json",
          "--oneshot" in cmd and cmd[cmd.index("--format") + 1] == "stream-json")
    check("--in cwd", cmd[cmd.index("--in") + 1] == "C:/work")
    check("--source tool", cmd[cmd.index("--source") + 1] == "tool")
    check("默认显式传 -t 只读工具集",
          cmd[cmd.index("-t") + 1] == "web,vision,todo", cmd[cmd.index("-t") + 1])
    check("默认带 --ignore-rules", "--ignore-rules" in cmd)
    check("--resume 带上了", cmd[cmd.index("--resume") + 1] == "sid-x")
    check("不传 --run-budget（网关会拒绝）", "--run-budget" not in cmd)
    check("空 model 不传 -m", "-m" not in cmd)
    check("默认 perm_mode=readonly", r.perm_mode == "readonly", r.perm_mode)
    check("live_model 兜底文案", r.live_model() == "(Hermes 默认)", r.live_model())

    r2 = hh.HermesRunner(exe=sys.executable, model="deepseek-flash",
                         provider="custom", toolsets="file,terminal",
                         max_turns=5, ignore_rules=False)
    c2 = r2.build_cmd("q.txt")
    check("自定义 toolsets 原样传 -t", c2[c2.index("-t") + 1] == "file,terminal")
    check("perm_mode 标记为 custom", r2.perm_mode == "custom", r2.perm_mode)
    check("-m / --provider / --max-turns",
          c2[c2.index("-m") + 1] == "deepseek-flash"
          and c2[c2.index("--provider") + 1] == "custom"
          and c2[c2.index("--max-turns") + 1] == "5")
    check("ignore_rules=False 不带 --ignore-rules", "--ignore-rules" not in c2)

    old_env = dict(os.environ)
    try:
        os.environ["HERMES_SESSION_ID"] = "nested"
        os.environ["_HERMES_GATEWAY"] = "1"
        os.environ["HERMES_HOME"] = "C:/nope"
        e = r.build_env({"CC_TASK_ID": "t1", "CC_APPROVAL_DIR": ""})
    finally:
        os.environ.clear()
        os.environ.update(old_env)
    check("剥掉继承的 HERMES_* / _HERMES_*",
          not any(k.upper().startswith(("HERMES_", "_HERMES_")) for k in e),
          repr([k for k in e if "HERMES" in k.upper()]))
    check("extra_env 叠加上去", e.get("CC_TASK_ID") == "t1" and e.get("CC_APPROVAL_DIR") == "")


class _FakeSubprocess:
    PIPE = subprocess.PIPE
    DEVNULL = subprocess.DEVNULL
    TimeoutExpired = subprocess.TimeoutExpired
    CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def __init__(self, popen):
        self.Popen = popen


class FakeProc:
    def __init__(self, lines=(), err_lines=(), rc=0, timeout_first=False):
        self.stdout = iter(list(lines))
        self.stderr = iter(list(err_lines))
        self.returncode = None
        self.pid = 424242
        self._rc = rc
        self._timeout_first = timeout_first
        self._waits = 0
        self._exited = False
        self.cmd = None
        self.prompt_text = None
        self.env = None
        self.kwargs = None

    def wait(self, timeout=None):
        self._waits += 1
        if self._timeout_first and self._waits == 1:
            raise subprocess.TimeoutExpired("hermes", timeout)
        self.returncode = self._rc
        self._exited = True
        return self._rc

    def poll(self):
        return self._rc if self._exited else None


def _run_with_fake(runner, fake, prompt="你好", session_id=None, cwd="C:/work",
                   on_progress=None, extra_env=None):
    calls = []

    def popen(cmd, **kw):
        calls.append((cmd, kw))
        fake.cmd = cmd
        fake.kwargs = kw
        fake.env = kw.get("env")
        try:
            i = cmd.index("--query-file")
            with open(cmd[i + 1], encoding="utf-8") as f:
                fake.prompt_text = f.read()
        except Exception:
            pass
        return fake

    old_sub = hh.subprocess
    hh.subprocess = _FakeSubprocess(popen)
    try:
        res = runner.run(prompt, session_id, cwd, on_progress=on_progress,
                         extra_env=extra_env)
    finally:
        hh.subprocess = old_sub
    return res, fake, calls


def test_run_end_to_end():
    print("\n== run()：假 Popen 端到端（提示词走临时文件且跑完删除）==")
    r = hh.HermesRunner(exe=sys.executable, timeout=30)
    progress = []
    lines = [
        ev(type="system", subtype="init", session_id="", model="m") + "\n",
        ev(type="text", text="po") + "\n",
        ev(type="tool_use", name="read_file", input={"path": "a/b.txt"}) + "\n",
        ev(type="text", text="ng") + "\n",
        ev(type="result", session_id="local-abc", exit_code=0, text="pong",
           tokens={"total": 9}) + "\n",
    ]
    err_lines = ["Session: local-abc\n"]
    fake = FakeProc(lines=lines, err_lines=err_lines, rc=0)
    res, fake, calls = _run_with_fake(r, fake, on_progress=lambda d, n: progress.append((d, n)))
    cmd, kw = calls[0]
    check("返回 ok / text / session_id",
          res["ok"] is True and res["text"] == "pong" and res["session_id"] == "local-abc",
          repr((res.get("ok"), res.get("text"), res.get("session_id"))))
    check("提示词文件内容 == prompt", fake.prompt_text == "你好", repr(fake.prompt_text))
    qf = cmd[cmd.index("--query-file") + 1]
    check("提示词临时文件已清理", not os.path.exists(qf), qf)
    check("stdin 接到 DEVNULL（不走交互）", kw.get("stdin") == subprocess.DEVNULL)
    check("进度回调被调用", progress == [("读 a/b.txt", 1)], repr(progress))
    check("工具计数", res["tools"] == 1 and res["events"] == 5,
          f'{res.get("tools")}/{res.get("events")}')

    # resume：命令行带 --resume
    fake2 = FakeProc(lines=[ev(type="result", session_id="local-abc", exit_code=0, text="hi") + "\n"])
    r2 = hh.HermesRunner(exe=sys.executable, timeout=30)
    res2, fake2, calls2 = _run_with_fake(r2, fake2, session_id="local-abc")
    check("resume 命令行带 --resume local-abc",
          "--resume" in fake2.cmd and fake2.cmd[fake2.cmd.index("--resume") + 1] == "local-abc")
    check("resume 结果 ok", res2["ok"] is True)

    # 超时：wait 第一次抛 TimeoutExpired → 杀进程树 → 结果未知
    fake3 = FakeProc(lines=[ev(type="tool_use", name="terminal",
                               input={"command": "sleep 99"}) + "\n"],
                     rc=1, timeout_first=True)
    killed = []
    old_kill = hh._kill_tree
    hh._kill_tree = lambda pid: killed.append(pid) or True
    try:
        r3 = hh.HermesRunner(exe=sys.executable, timeout=1)
        res3, fake3, _ = _run_with_fake(r3, fake3)
    finally:
        hh._kill_tree = old_kill
    check("超时 ⇒ _kill_tree(pid) 被调用", killed == [424242], repr(killed))
    check("超时 ⇒ timed_out=True / subtype=timeout / 结果未知",
          res3["timed_out"] is True and res3["subtype"] == "timeout"
          and "结果未知" in res3["text"], res3["text"][:50])
    check("超时 ⇒ 没有把 is_error 说成成功", res3["is_error"] is True and res3["ok"] is False)

    # 找不到可执行文件 ⇒ fatal
    r4 = hh.HermesRunner(exe="C:/definitely/not/here/hermes.exe")
    res4 = r4.run("hi", None, "C:/work")
    check("找不到 exe ⇒ fatal 文案", res4.get("fatal") is True and "找不到 Hermes 可执行文件" in res4.get("text", ""),
          res4.get("text", "")[:50])


def test_kill_current():
    print("\n== kill_current(): 只认『确认任务已停』，杀客户端不算 ==")
    r = hh.HermesRunner(exe=sys.executable)
    check("空闲 ⇒ False / idle", r.kill_current() is False and r.kill_status == "idle",
          r.kill_status)

    class P:
        def __init__(self, exit_on_kill):
            self.pid = 999
            self._exit = exit_on_kill
            self.returncode = None

        def poll(self):
            return 0 if self._exit else None

    old_kill = hh._kill_tree
    hh._kill_tree = lambda pid: True
    try:
        r._proc = P(exit_on_kill=False)
        ok = r.kill_current()
        check("客户端不退 ⇒ False / failed", ok is False and r.kill_status == "failed",
              r.kill_status)
        p_exit = P(exit_on_kill=False)
        r._proc = p_exit
        hh._kill_tree = lambda pid: setattr(p_exit, "_exit", True) or True
        ok = r.kill_current()
        check("客户端退出也不冒充已停止 ⇒ False / failed",
              ok is False and r.kill_status == "failed", r.kill_status)
    finally:
        hh._kill_tree = old_kill


def test_caps_and_approval():
    print("\n== caps / 审批接线：ACP + hook 就绪才 approval_gate=True；合同仍 fail-closed ==")
    tmp_home = tempfile.mkdtemp(prefix="ccbridge-hh-home-")
    old_home = os.environ.get("HERMES_HOME")
    os.environ["HERMES_HOME"] = tmp_home
    try:
        r = hh.HermesRunner(exe=sys.executable, acp_exe="")
        c = r.caps("C:/work")
        check("name=hermes", c.name == "hermes")
        check("没装 hook / 没 ACP ⇒ approval_gate=False", c.approval_gate is False)
        check("理由点出缺什么", "Hermes" in c.why_approval and len(c.why_approval) > 5,
              c.why_approval[:80])
        check("token_gate=False / action_log=False",
              c.token_gate is False and c.action_log is False)
        check("contract_ok=False（合同模式 fail-closed）", c.contract_ok is False)
        why = c.contract_why()
        check("理由点名审批/令牌", "审批闸门" in why and "令牌闸门" in why, why[:80])

        # 造一个"就绪"的 Hermes home：config.yaml 带 hook 命令 + allowlist 有同意 + 假 acp 可执行文件
        cfg = os.path.join(tmp_home, "config.yaml")
        cmd = '"python" "C:/x/tools/hermes_approval_hook.py" --registry "C:/x/reg"'
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("model:\n  default: x\nhooks:\n  pre_tool_call:\n    - command: '%s'\n" % cmd)
        with open(os.path.join(tmp_home, "shell-hooks-allowlist.json"), "w", encoding="utf-8") as f:
            json.dump({"approvals": [{"event": "pre_tool_call", "command": cmd}]}, f)
        fake_acp = os.path.join(tmp_home, "hermes-acp.exe")
        with open(fake_acp, "w", encoding="utf-8") as f:
            f.write("")
        r2 = hh.HermesRunner(exe=sys.executable, acp_exe=fake_acp)
        c2 = r2.caps("C:/work")
        # 注意：hook 脚本路径 C:/x/... 不存在 → approval_problem 会说脚本不存在
        check("hook 脚本不存在 ⇒ 仍拦", c2.approval_gate is False and "脚本不存在" in c2.why_approval,
              c2.why_approval[:80])
        # 现在指向真实存在的 hook 脚本
        real_hook = os.path.join(ROOT, "tools", "hermes_approval_hook.py")
        cmd2 = '"python" "%s" --registry "C:/x/reg"' % real_hook.replace("\\", "/")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("model:\n  default: x\nhooks:\n  pre_tool_call:\n    - command: '%s'\n" % cmd2)
        with open(os.path.join(tmp_home, "shell-hooks-allowlist.json"), "w", encoding="utf-8") as f:
            json.dump({"approvals": [{"event": "pre_tool_call", "command": cmd2}]}, f)
        c3 = r2.caps("C:/work")
        check("ACP + hook + 同意齐备 ⇒ approval_gate=True", c3.approval_gate is True, c3.why_approval)
        check("interrupt=True（ACP session/cancel 已实测能停住）", c3.interrupt is True)
        check("cap 仍缺令牌/动作流 ⇒ contract_ok=False",
              c3.contract_ok is False and "令牌闸门" in c3.contract_why())
    finally:
        if old_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = old_home

    # 桥的接线：hermes + CC_APPROVAL=1 先做审批自检，不过就拒绝启动（静态判据）
    bpath = os.path.join(ROOT, "app", "bridge.py")
    src = open(bpath, encoding="utf-8").read()
    check("bridge 装配分支认识 hermes", 'elif harness == "hermes":' in src)
    check("未知 harness 文案含 hermes", "可用：claude / opencode / hermes" in src)
    i_appr = src.index("CC_HARNESS=hermes 的审批**没装好**")
    seg = src[i_appr:i_appr + 1600]
    check("hermes + CC_APPROVAL=1 自检不过 ⇒ 拒绝启动（return 5）", "return 5" in seg)
    check("自检走 approval_problem（不是 Claude 的 approval_configured）",
          "why = approval_problem(runner.exe, runner.acp_exe)" in src)
    check("装配分支读 CC_HERMES_ACP_EXE", 'acp_exe=cfg("CC_HERMES_ACP_EXE")' in src)
    check("hermes 不落到 Claude 的 cwd_checks 审批自检",
          src.index("CC_HARNESS=hermes 的审批") < src.index("for label, d in cwd_checks:"))


def main():
    test_tool_desc()
    test_stream_parse()
    test_result_mapping()
    test_build_cmd_and_env()
    test_run_end_to_end()
    test_kill_current()
    test_caps_and_approval()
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
