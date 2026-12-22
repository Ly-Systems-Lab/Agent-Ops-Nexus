"""跨端点协同（v2.4.0）空白区 / 合同委托 / 探测的离线单测。

不连 broker、不起真实 Agent：用 FakeBus / FakeRunner / 真 SQLite 账本（临时目录）
验状态机、留痕、强制卡、自定义 A、仅本次、合同 scope 与判据合并、只读探测。

用法： .venv/Scripts/python.exe -X utf8 tools/test_collab.py
"""

import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
from contextlib import contextmanager

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from core import collab, control as C, criteria, task_flow          # noqa: E402
from core.bridge_core import CoreMixin                              # noqa: E402
from core.harness_caps import HarnessCaps                           # noqa: E402
from core.ledger import Ledger, new_task_id                         # noqa: E402

FAIL = []


@contextmanager
def _tmp():
    d = tempfile.mkdtemp(prefix="ao-collab-")
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


class FakeBus:
    def __init__(self, peers=("pi/opencode",), endpoint="win/claude"):
        self.peers = list(peers)
        self.endpoint = endpoint
        self.max_bytes = 65536
        self.sent = []
        self.lock = threading.Lock()

    def publish(self, to, type_, body=None, task_id="", msg_id=""):
        with self.lock:
            self.sent.append({"to": to, "type": type_, "body": body or {},
                              "task_id": task_id})
        return True

    def hello_body(self, ack=False):
        return {"device": "win", "agent": "claude", "ack": ack}

    def last(self, type_):
        with self.lock:
            for m in reversed(self.sent):
                if m["type"] == type_:
                    return m
        return None


class FakeRunner:
    name = "claude"
    label = "Claude Code"
    timeout = 600
    kill_status = "killed"

    def __init__(self, caps=None, reply="好了"):
        self._caps = caps or HarnessCaps(name="claude", approval_gate=True,
                                         token_gate=True, action_log=True,
                                         probe_ok=True)
        self.reply = reply
        self.runs = []

    def clone(self):
        return self

    def clear_stop(self):
        pass

    def kill_current(self):
        return True

    def caps(self, cwd, sources=None):
        return self._caps

    def run(self, prompt, session_id, cwd, on_progress=None, extra_env=None):
        self.runs.append({"prompt": prompt, "session_id": session_id,
                          "cwd": cwd, "extra_env": dict(extra_env or {})})
        return {"ok": True, "text": self.reply, "session_id": "s1",
                "is_error": False, "denials": [], "subtype": "success",
                "timed_out": False, "stopped": False, "rc": 0,
                "context_usage": None, "usage_footer": ""}


class FakeStore:
    def get_session(self, chatid, userid, want):
        return None, want

    def save_session(self, *a):
        pass

    def clear_session(self, *a):
        pass


class Fake(CoreMixin):
    def __init__(self, tmp, peers=("pi/opencode",), runner=None):
        self.bus = FakeBus(peers)
        self.endpoint = "win/claude"
        self.control_dir = os.path.join(tmp, "data", "control")
        os.makedirs(self.control_dir, exist_ok=True)
        self.cc_cwd = tmp
        self.cc_cwd_dm = tmp
        self._ledger = None
        self._ledger_broken = False
        self.store = FakeStore()
        self.approval_dir = ""
        self.approval_wait_sec = 120
        self.approval_allow = ""
        self.approval_auto_users = set()
        self.remote_timeout_sec = 10.0
        self.remote_approval_target = ""
        self.max_concurrent = 2
        self.progress_hb_sec = 60.0
        self._q = queue.Queue(maxsize=10)
        self._qmax = 10
        self._job_lock = threading.Lock()
        self._current = {}
        self._runners = {}
        self._remote_out = {}
        self._remote_in = {}
        self._remote_stop_req = set()
        self._remote_child = {}
        self._remote_lock = threading.Lock()
        self._peer_info = {}
        self._approval_lock = threading.Lock()
        self._approvals = {}
        self._stopped_by_deny = {}
        self._epoch_lock = threading.Lock()
        self._epoch = {}
        self._side_lock = threading.Lock()
        self._side_msgs = {}
        self._runs = {}
        self._runs_lock = threading.Lock()
        self._collab_cards = {}
        self._collab_lock = threading.Lock()
        self._pending_custom = {}
        self._collab_wait = {}
        self._collab_wait_lock = threading.Lock()
        self._probe_out = {}
        self._probe_lock = threading.Lock()
        self._probes_active = set()
        self._task_remote_evals = {}
        self.collab_card_ttl = 8.0
        self.collab_timeout = 8.0
        self.runner = runner or FakeRunner()
        self.cards = []
        self.card_updates = []
        self.texts = []
        self.delivered = []
        self._peer_info["pi/opencode"] = {
            "device": "pi", "agent": "opencode", "version": "2.4.0",
            "harness": "opencode", "approval": True, "contract_ok": False,
            "probe_ok": True, "last": time.time()}

    # -- 平台桩 --
    def _mode_get(self, chatid, chat_type):
        return "ask"

    def plat_send_text(self, chatid, chat_type, text, wait=True):
        self.texts.append(text)
        return {"sent": True}

    def plat_send_chunks(self, chatid, chat_type, text):
        self.delivered.append(text)
        return []

    def plat_send_card(self, chatid, chat_type, card, wait=True):
        self.cards.append(card)
        return {"sent": True, "token": "card-%d" % len(self.cards)}

    def plat_collab_card(self, req):
        return dict(req)

    def plat_collab_update_card(self, tok, req, choice, userid):
        self.card_updates.append((tok, dict(choice), userid))
        return True

    def plat_send_text(self, chatid, chat_type, text, wait=True):  # noqa: F811
        self.texts.append(text)
        return {"sent": True}


def make_task(b, parent_id, chatid="c1", chat_type=2, userid="u1", mode="contract"):
    led = b._ledger_opt()
    led.create_task(parent_id, chatid, chat_type, userid, mode, "测试任务",
                    "a" * 64, actor="claude", cwd=b.cc_cwd, status="running")
    return led


def wait_for(fn, timeout=5.0, step=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


def test_pure():
    print("\n== 纯逻辑：端点选项 / 卡片 key / 结果文案 ==")
    check("ep key", collab.ep_key(2) == "collab_ep_2")
    check("parse ep", collab.parse_card_key("collab_ep_1") == ("ep", 1))
    check("parse custom", collab.parse_card_key(collab.COLLAB_CUSTOM_KEY)
          == ("custom", None))
    check("parse reject", collab.parse_card_key(collab.COLLAB_REJECT_KEY)
          == ("reject", None))
    check("未知 key", collab.parse_card_key("nope") == (None, None))
    ep = {"endpoint": "pi/opencode", "online": True, "harness": "opencode",
          "probe_ok": True, "contract_ok": False}
    line = collab.endpoint_option_line(0, ep)
    check("端点行带在线/能力", "pi/opencode" in line and "在线" in line
          and "可探测" in line and "合同" not in line, line)
    row_line = collab.endpoint_row_line(ep)
    check("企微短行不超过 30 字符", len(row_line) <= 30
          and "pi/opencode" in row_line and "可探测" in row_line, row_line)
    check("错误结果文案提示不要自动重试",
          "不要自动重复" in collab.format_result_text(
              {"ok": False, "kind": "error", "error": "boom"}))
    check("自定义结果文案",
          "用户选择自定义：换个办法" in collab.format_result_text(
              {"ok": False, "kind": "custom", "text": "换个办法"}))
    check("拒绝结果文案",
          "拒绝" in collab.format_result_text(
              {"ok": False, "kind": "reject", "reason": "用户选择拒绝"}))
    ov = collab.format_result_text({
        "ok": True, "kind": "result", "endpoint": "pi/claude",
        "proposed_endpoint": "pi/opencode", "overridden": True,
        "child_id": "ch-1", "text": "清单"})
    check("改选端点的结果文案明确提示 Agent 按实际端点回答",
          "用户改选了端点" in ov and "实际在 `pi/claude` 上执行" in ov
          and "不要沿用原拟端点" in ov
          and "实际执行端点是 pi/claude（用户改选；原拟 pi/opencode）" in ov,
          ov[:220])


def test_criteria_endpoints():
    print("\n== 判据：scope.endpoints / item.endpoint ==")
    doc = {
        "schema": criteria.SCHEMA, "task_id": "t-1", "request_sha256": "a" * 64,
        "scope": {"dirs": [], "endpoints": ["pi/opencode"], "deny": []},
        "budget": {"max_seconds": 10, "max_tool_calls": 1},
        "action_class": {"max": "reversible", "irreversible_requires": "human"},
        "items": [
            {"id": "c1", "title": "本地文件存在", "weight": "required",
             "machine_check": {"kind": "path_exists", "path": "x"}},
            {"id": "c2", "title": "远端文件存在", "weight": "required",
             "endpoint": "pi/opencode",
             "machine_check": {"kind": "path_exists", "path": "/tmp/y"}},
        ],
    }
    criteria.validate(doc)
    check("合法判据通过", True)
    check("按端点切分（本地）",
          [x["id"] for x in criteria.items_for_endpoint(doc, "")] == ["c1"])
    check("按端点切分（远端）",
          [x["id"] for x in criteria.items_for_endpoint(doc, "pi/opencode")]
          == ["c2"])
    bad = json.loads(json.dumps(doc))
    bad["items"][1]["endpoint"] = "pi/claude"
    try:
        criteria.validate(bad)
        check("不在 scope.endpoints 的项被拒", False)
    except criteria.CriteriaError as e:
        check("不在 scope.endpoints 的项被拒", "scope.endpoints" in str(e), str(e))
    bad2 = json.loads(json.dumps(doc))
    bad2["items"][0]["machine_check"] = {"kind": "manual", "question": "好吗"}
    bad2["items"][0]["endpoint"] = "pi/opencode"
    try:
        criteria.validate(bad2)
        check("manual 不许带远端 endpoint", False)
    except criteria.CriteriaError:
        check("manual 不许带远端 endpoint", True)

    with _tmp() as d:
        open(os.path.join(d, "x"), "w").write("1")
        res_l, _ = criteria.evaluate(doc, base=d, endpoint="")
        check("本地求值只含本机项", [r["id"] for r in res_l] == ["c1"])
        res_r, _ = criteria.evaluate(doc, base=d, endpoint="pi/opencode")
        check("远端求值只含远端项", [r["id"] for r in res_r] == ["c2"]
              and res_r[0].get("endpoint") == "pi/opencode")

    txt = task_flow.format_confirm_text(doc)
    check("确认卡显示协同端点", "协同端点" in txt and "pi/opencode" in txt, txt)
    check("确认卡标注远端判据", "在 `pi/opencode` 判" in txt)
    pr = task_flow.build_prompt("做点事", endpoints=[
        {"endpoint": "pi/opencode", "online": True, "probe_ok": True,
         "harness": "opencode"}])
    check("起草提示带可用端点", "pi/opencode" in pr and "可探测" in pr)


def test_delegate_card_and_result():
    print("\n== 普通委托：强制卡 → 派发 → 留痕 → 收口 ==")
    with _tmp() as d:
        b = Fake(d)
        pid = new_task_id()
        make_task(b, pid, mode="light")
        rid = b._register_run({"chatid": "c1", "chat_type": 2, "userid": "u1",
                               "parent_id": pid, "task_id": "",
                               "contract_doc": None, "mode": "ask"})
        req_id = "req-test-1"
        ok, msg, post, extra = b._control_agent_delegate({
            "req_id": req_id, "run_id": rid, "endpoint": "pi/opencode",
            "text": "帮我看看 notes", "timeout_sec": 6}, "tester")
        check("受理 delegate", ok and extra.get("pending"), msg)
        post()
        check("强制协同卡已弹出", wait_for(lambda: len(b.cards) == 1))
        card = b.cards[0]
        check("卡片是单选端点+自定义+拒绝",
              card.get("endpoints") and card.get("proposed_endpoint") == "pi/opencode")
        collab_id = card["collab_id"]
        b._on_collab_card_action(collab.ep_key(0), "u1", "c1", 2, collab_id,
                                 reply_token="click-tok-1")
        req = wait_for(lambda: b.bus.last("request"))
        check("选端点后派发 request", bool(req) and req["to"] == "pi/opencode",
              str(req))
        body = (req or {}).get("body") or {}
        check("request 是普通 task + parent/child",
              body.get("kind") == "task" and body.get("parent_task_id") == pid
              and str(body.get("child_id") or "").startswith("ch-"), str(body))
        child_id = body.get("child_id")
        rec = b._collab_wait_rec(child_id)
        b._collab_on_accept({"task_id": child_id, "body": {"ok": True}}, rec)
        b._collab_on_started({"task_id": child_id,
                              "body": {"started_at": time.time()}}, rec)
        b._collab_on_result({"task_id": child_id, "body": {
            "text": "远端答完了", "is_error": False, "stopped": False,
            "elapsed": 1.2, "part": 1, "parts": 1}}, rec)
        res = C.wait_result(b.control_dir, req_id, 5)
        check("CLI 拿到结果", bool(res) and res.get("ok") is True
              and res.get("text") == "远端答完了", str(res))
        led = b._ledger_opt()
        evs = led.get_events(pid)
        types = [e["type"] for e in evs]
        for t in ("collab_draft", "collab_card_shown", "collab_decision",
                  "collab_dispatched", "collab_accepted", "collab_started",
                  "collab_result"):
            check("账本留痕 %s" % t, t in types, str(types))
        reg = b._children()
        kid = reg.get(child_id) or {}
        check("child 登记 host=pi/opencode", kid.get("host") == "pi/opencode",
              str(kid))
        check("卡片已就地更新为已选择", any(
            c[1].get("kind") == "endpoint" for c in b.card_updates))
        check("卡片更新使用点击事件的 reply_token",
              any(c[0] == "click-tok-1" for c in b.card_updates),
              str(b.card_updates))
        check("结果收口后 child 已停止",
              (reg.get(child_id) or {}).get("status") == "stopped")


def test_delegate_override_endpoint():
    print("\n== 固定端点改选：真实派给所选端点 + 结果明确告知 Agent ==")
    with _tmp() as d:
        b = Fake(d, peers=("pi/claude", "pi/opencode"))
        b._peer_info["pi/claude"] = {
            "device": "pi", "agent": "claude", "version": "2.4.0",
            "harness": "claude", "approval": True, "contract_ok": True,
            "probe_ok": True, "last": time.time()}
        pid = new_task_id()
        make_task(b, pid, mode="light")
        rid = b._register_run({"chatid": "c1", "chat_type": 2, "userid": "u1",
                               "parent_id": pid, "task_id": "",
                               "contract_doc": None, "mode": "ask"})
        req_id = "req-override-1"
        ok, msg, post, extra = b._control_agent_delegate({
            "req_id": req_id, "run_id": rid, "endpoint": "pi/opencode",
            "text": "列出 jjlin 目录", "timeout_sec": 6}, "tester")
        check("受理 delegate（拟用 pi/opencode）", ok and extra.get("pending"), msg)
        post()
        check("强制协同卡已弹出", wait_for(lambda: len(b.cards) == 1))
        card = b.cards[0]
        eps = [e.get("endpoint") for e in (card.get("endpoints") or [])]
        check("卡片拟用 pi/opencode 且列出 pi/claude",
              card.get("proposed_endpoint") == "pi/opencode"
              and "pi/claude" in eps and "pi/opencode" in eps, str(eps))
        idx = eps.index("pi/claude")
        b._on_collab_card_action(collab.ep_key(idx), "u1", "c1", 2,
                                 card["collab_id"], reply_token="click-tok-ov")
        req = wait_for(lambda: b.bus.last("request"))
        check("用户改选 pi/claude ⇒ request 真实发往 pi/claude",
              bool(req) and req["to"] == "pi/claude", str(req))
        body = (req or {}).get("body") or {}
        child_id = body.get("child_id")
        rec = b._collab_wait_rec(child_id)
        b._collab_on_accept({"task_id": child_id, "body": {"ok": True}}, rec)
        b._collab_on_started({"task_id": child_id,
                              "body": {"started_at": time.time()}}, rec)
        b._collab_on_result({"task_id": child_id, "body": {
            "text": "jjlin 清单", "is_error": False, "stopped": False,
            "elapsed": 1.0, "part": 1, "parts": 1}}, rec)
        res = C.wait_result(b.control_dir, req_id, 5)
        check("结果文件 endpoint=实际 pi/claude",
              bool(res) and res.get("endpoint") == "pi/claude"
              and res.get("proposed_endpoint") == "pi/opencode"
              and res.get("overridden") is True, str(res))
        txt = collab.format_result_text(res or {})
        check("给 Agent 的返回文本明确标注改选并要求写实际端点",
              "用户改选了端点" in txt and "实际在 `pi/claude` 上执行" in txt
              and "不要沿用原拟端点" in txt, txt[:220])


def test_delegate_reject_and_custom_and_only_once():
    print("\n== 普通委托：拒绝 / 自定义 A / 每份新草案都弹卡 ==")
    with _tmp() as d:
        b = Fake(d)
        pid = new_task_id()
        make_task(b, pid, mode="light")
        rid = b._register_run({"chatid": "c1", "chat_type": 2, "userid": "u1",
                               "parent_id": pid, "task_id": "",
                               "contract_doc": None, "mode": "ask"})
        # 1) 拒绝
        req_id = "req-rej"
        ok, msg, post, _ = b._control_agent_delegate({
            "req_id": req_id, "run_id": rid, "endpoint": "pi/opencode",
            "text": "不做了", "timeout_sec": 5}, "tester")
        post()
        wait_for(lambda: len(b.cards) == 1)
        cid1 = b.cards[0]["collab_id"]
        b._on_collab_card_action(collab.COLLAB_REJECT_KEY, "u1", "c1", 2, cid1)
        res = C.wait_result(b.control_dir, req_id, 5)
        check("拒绝：结果 kind=reject", bool(res) and res.get("kind") == "reject",
              str(res))
        check("拒绝：没有发任何 request", b.bus.last("request") is None)
        # 2) 自定义 A
        req_id2 = "req-custom"
        ok, msg, post, _ = b._control_agent_delegate({
            "req_id": req_id2, "run_id": rid, "endpoint": "pi/opencode",
            "text": "原草案", "timeout_sec": 5}, "tester")
        post()
        wait_for(lambda: len(b.cards) == 2)
        cid2 = b.cards[1]["collab_id"]
        b._on_collab_card_action(collab.COLLAB_CUSTOM_KEY, "u1", "c1", 2, cid2)
        check("自定义等待期已登记", ("c1", 2) in b._pending_custom)
        check("自定义输入被消费",
              b._consume_custom_reply("c1", 2, "u1", "换个办法，只读"))
        res2 = C.wait_result(b.control_dir, req_id2, 5)
        check("自定义：结果 kind=custom 且带回原话",
              bool(res2) and res2.get("kind") == "custom"
              and res2.get("text") == "换个办法，只读", str(res2))
        check("自定义：没有派发", b.bus.last("request") is None)
        # 3) 重新提交 → 新草案必须再弹一张卡（不是每会话只问一次）
        req_id3 = "req-again"
        ok, msg, post, _ = b._control_agent_delegate({
            "req_id": req_id3, "run_id": rid, "endpoint": "pi/opencode",
            "text": "按用户意见改过的草案", "timeout_sec": 5}, "tester")
        post()
        check("新草案再次弹卡", wait_for(lambda: len(b.cards) == 3))
        cid3 = b.cards[2]["collab_id"]
        b._on_collab_card_action(collab.COLLAB_REJECT_KEY, "u1", "c1", 2, cid3)
        C.wait_result(b.control_dir, req_id3, 5)


def test_contract_delegate_and_merge():
    print("\n== 合同委托：scope 校验 / 无卡直派 / 判据合并 ==")
    with _tmp() as d:
        b = Fake(d, peers=("pi/opencode", "pi/claude"))
        tid = new_task_id()
        led = make_task(b, tid, mode="contract")
        open(os.path.join(d, "local.txt"), "w").write("ok")
        doc = {
            "schema": criteria.SCHEMA, "task_id": tid,
            "request_sha256": "a" * 64,
            "scope": {"dirs": [], "endpoints": ["pi/opencode"], "deny": []},
            "budget": {"max_seconds": 30, "max_tool_calls": 10},
            "action_class": {"max": "reversible", "irreversible_requires": "human"},
            "items": [
                {"id": "c1", "title": "本地文件存在", "weight": "required",
                 "machine_check": {"kind": "path_exists", "path": "local.txt"}},
                {"id": "c2", "title": "远端文件存在", "weight": "required",
                 "endpoint": "pi/opencode",
                 "machine_check": {"kind": "path_exists", "path": "/tmp/y"}},
                {"id": "c3", "title": "远端另一项", "weight": "required",
                 "endpoint": "pi/opencode",
                 "machine_check": {"kind": "path_exists", "path": "/tmp/z"}},
            ],
        }
        rid = b._register_run({"chatid": "c1", "chat_type": 2, "userid": "u1",
                               "parent_id": tid, "task_id": tid,
                               "contract_doc": doc, "mode": "ask"})
        # 不在 scope 的端点被拒
        _r = b._control_agent_delegate({
            "req_id": "req-bad", "run_id": rid, "endpoint": "pi/claude",
            "text": "越界", "timeout_sec": 5}, "tester")
        ok, msg = _r[0], _r[1]
        check("不在 scope.endpoints 被拒", not ok and "scope.endpoints" in msg, msg)
        # 在 scope 内 → 不弹协同卡，直接派发
        req_id = "req-contract"
        ok, msg, post, _ = b._control_agent_delegate({
            "req_id": req_id, "run_id": rid, "endpoint": "pi/opencode",
            "text": "在远端创建 y/z", "timeout_sec": 6}, "tester")
        check("合同委托受理", ok, msg)
        post()
        req = wait_for(lambda: b.bus.last("request"))
        check("合同委托不弹协同卡（合同确认卡即授权）", len(b.cards) == 0)
        body = (req or {}).get("body") or {}
        check("request kind=contract", body.get("kind") == "contract", str(body))
        cblk = body.get("contract") or {}
        ids = [x.get("id") for x in (cblk.get("items") or [])]
        check("只发该端点的判据子集 c2/c3", ids == ["c2", "c3"], str(ids))
        check("带冻结判据 hash",
              cblk.get("criteria_hash") == criteria.criteria_hash(doc))
        child_id = body.get("child_id")
        rec = b._collab_wait_rec(child_id)
        b._collab_on_accept({"task_id": child_id, "body": {"ok": True}}, rec)
        b._collab_on_result({"task_id": child_id, "body": {
            "text": "远端做完", "is_error": False, "stopped": False,
            "part": 1, "parts": 1, "elapsed": 1.0,
            "evaluation": {
                "criteria_hash": criteria.criteria_hash(doc),
                "endpoint": "pi/opencode",
                "results": [
                    {"id": "c2", "title": "远端文件存在", "weight": "required",
                     "verdict": "pass", "detail": "存在", "evidence_ref": "path:/tmp/y"},
                    # c3 故意缺失 → fail-closed unknown
                ],
                "evidence": [{"ref": "path:/tmp/y", "kind": "path",
                              "path": "/tmp/y"}],
                "enforcement": {"harness": "opencode", "token_gate": False,
                                "action_log": False},
            }}}, rec)
        res = C.wait_result(b.control_dir, req_id, 5)
        check("合同委托 CLI 拿到结果", bool(res) and res.get("ok"),
              str(res))
        # 跑桥侧收尾：本地 c1 求值 + 合并远端 c2（c3 缺失 → unknown）
        b._task_finish(tid, doc, {"text": "主端完成", "stopped": False,
                                  "timed_out": False, "is_error": False},
                       d, "c1", 2)
        receipt = b.texts[-1] if b.texts else ""
        check("回执含远端 c2 通过", "`c2`" in receipt and "远端文件存在" in receipt
              and "（在 `pi/opencode` 判）" in receipt, receipt[:500])
        check("缺失的远端 c3 记 unknown（不当通过）",
              "`c3`" in receipt and "待人工判定" in receipt, receipt[:500])
        check("本地 c1 通过", "`c1`" in receipt, receipt[:500])
        latest = {r["item_id"]: r for r in led.latest_verdicts(tid)}
        check("账本 c2 记 remote-bridge 判定",
              latest.get("c2", {}).get("checker") == "remote-bridge:pi/opencode",
              str(latest.get("c2")))
        check("账本 c3 = unknown", latest.get("c3", {}).get("verdict")
              == "unknown", str(latest.get("c3")))
        check("回执列出远端执行约束（OpenCode 无令牌闸门/动作流）",
              "远端执行约束" in receipt and "`pi/opencode`" in receipt
              and "令牌闸门=无" in receipt and "动作流=无" in receipt,
              receipt[-500:])
        evs = led.get_events(tid)
        crs = [e for e in evs if e["type"] == "collab_result"]
        crp = json.loads(crs[-1]["payload_json"]) if crs else {}
        check("账本 collab_result 事件带 evaluation/enforcement",
              isinstance(crp.get("evaluation"), dict)
              and (crp["evaluation"].get("enforcement") or {}).get("token_gate")
              is False, str(crp)[:400])
        eev = [e for e in evs if e["type"] == "evaluated"]
        eep = json.loads(eev[-1]["payload_json"]) if eev else {}
        check("账本 evaluated 事件记录远端 enforcement",
              any(x.get("endpoint") == "pi/opencode"
                  and (x.get("enforcement") or {}).get("token_gate") is False
                  for x in (eep.get("remote_enforcement") or [])),
              str(eep)[:400])


def test_probe_readonly():
    print("\n== 只读探测 ==")
    with _tmp() as d:
        runner = FakeRunner(caps=HarnessCaps(name="opencode", approval_gate=True,
                                             probe_ok=True))
        peer = Fake(d, runner=runner)
        peer.endpoint = "pi/opencode"
        peer._peer_on_probe({"from": "win/claude", "task_id": "pr-1", "body": {
            "probe_id": "pr-1", "question": "看看目录",
            "budget": {"timeout_sec": 10, "max_turns": 4}}})
        mr = peer.bus.last("probe_result")
        check("对端回了 probe_result", bool(mr) and mr["to"] == "win/claude")
        check("探测文本回传", (mr or {}).get("body", {}).get("text") == "好了")
        check("OpenCode 探测走 CC_MODE=readonly",
              runner.runs and runner.runs[0]["extra_env"].get("CC_MODE") == "readonly",
              str(runner.runs[:1]))
        check("探测不弹审批卡", peer.cards == [])
        # Claude 只读探测：CC_PLAN_ONLY + 明确提示 Bash 不可用、用 Glob/Grep/Read、回答从简
        runner_c = FakeRunner(caps=HarnessCaps(name="claude", approval_gate=True,
                                               probe_ok=True))
        peer_c = Fake(d, runner=runner_c)
        peer_c.endpoint = "pi/claude"
        peer_c._peer_on_probe({"from": "win/claude", "task_id": "pr-1c", "body": {
            "probe_id": "pr-1c",
            "question": "只读探测：请仅用只读命令（ls/find 等）列出工作区顶层条目",
            "budget": {"timeout_sec": 10, "max_turns": 4}}})
        rp = (runner_c.runs[0] if runner_c.runs else {})
        ptxt = rp.get("prompt") or ""
        check("Claude 探测走 CC_PLAN_ONLY 且提示用 Glob 而非 Bash",
              rp.get("extra_env", {}).get("CC_PLAN_ONLY") == "1"
              and "Bash 不在只读白名单" in ptxt and "Glob" in ptxt
              and "保持简短" in ptxt, ptxt[:160])
        # 不能保证强制只读的 harness 必须拒绝
        runner2 = FakeRunner(caps=HarnessCaps(name="hermes", approval_gate=True,
                                              probe_ok=False))
        peer2 = Fake(d, runner=runner2)
        peer2.endpoint = "pi/opencode"
        peer2._peer_on_probe({"from": "win/claude", "task_id": "pr-2", "body": {
            "probe_id": "pr-2", "question": "看看", "budget": {"timeout_sec": 5}}})
        mr2 = peer2.bus.last("probe_result")
        check("probe_ok=False ⇒ 明确拒绝且不跑",
              mr2 and mr2["body"].get("is_error") and runner2.runs == [])
        # 发起端：没宣告 probe_ok 的端点被 handler 拒绝
        b2 = Fake(d)
        b2._peer_info["pi/opencode"]["probe_ok"] = False
        pid = new_task_id()
        make_task(b2, pid, mode="light")
        rid = b2._register_run({"chatid": "c1", "chat_type": 2, "userid": "u1",
                                "parent_id": pid, "task_id": "",
                                "contract_doc": None, "mode": "ask"})
        _r2 = b2._control_agent_probe({
            "req_id": "req-pr", "run_id": rid, "endpoint": "pi/opencode",
            "text": "看看"}, "tester")
        ok, msg = _r2[0], _r2[1]
        check("发起端拒绝 probe_ok=False 的端点", not ok and "probe_ok" in msg, msg)


def test_devices_and_hook():
    print("\n== /devices 分组 + hook 的 agentctl 识别 ==")
    with _tmp() as d:
        b = Fake(d, peers=("pi/claude", "pi/opencode"))
        b._peer_info["pi/claude"] = {
            "device": "pi", "agent": "claude", "version": "2.4.0",
            "harness": "claude", "approval": True, "contract_ok": True,
            "probe_ok": True, "last": time.time()}
        txt = b._devices_text()
        check("/devices 按设备分组", "**pi**" in txt and "`claude`" in txt
              and "`opencode`" in txt, txt)
        check("/devices 显示能力位", "探测=可" in txt and "合同=可" in txt
              and "合同=否" in txt, txt)

    try:
        from platforms.wecom.render import WeComRenderMixin

        class _W(WeComRenderMixin):
            user_labels = {}

        w = _W()
        eps = [
            {"endpoint": "pi/claude", "online": True, "harness": "claude",
             "probe_ok": True, "contract_ok": True},
            {"endpoint": "pi/opencode", "online": True, "harness": "opencode",
             "probe_ok": True, "contract_ok": False},
        ]
        req = collab.build_card_request(
            "cl-1", "c1", 1, "u1", "很长的草案" * 30, "pi/opencode", eps, 180)
        card = w._collab_card(req)
        vals = [r["value"] for r in card.get("horizontal_content_list") or []]
        check("企微卡片每行值不超 30 字符",
              bool(vals) and all(len(v) <= 30 for v in vals), str(vals))
        check("企微卡片每个端点各占一行",
              any("pi/claude" in v for v in vals)
              and any("pi/opencode" in v for v in vals), str(vals))
        intro = w._collab_intro(req)
        check("企微详情含完整草案与两个端点",
              "很长的草案" in intro and "pi/claude" in intro
              and "pi/opencode" in intro, intro[:120])

        # 真机 MRO 回归：WeComBridge 的基类顺序是 CoreMixin 在前、RenderMixin 在后。
        # 若 CoreMixin 里有同名 `_collab_update_card`，会遮蔽渲染器的方法，
        # plat_collab_update_card 调 self._collab_update_card(...) 就会 TypeError。
        from platforms.wecom.adapter import WeComPlatformMixin

        class _BridgeLike(CoreMixin, WeComPlatformMixin, WeComRenderMixin):
            user_labels = {}

            def __init__(self):
                self.updated = []

            def send_update_card(self, req_id, card):
                self.updated.append((req_id, card))
                return {"sent": True}

        b = _BridgeLike()
        ok = b.plat_collab_update_card(
            "click-tok-1", req,
            {"kind": "endpoint", "endpoint": "pi/claude"}, "u1")
        check("企微 MRO：协同卡更新落到渲染器（不被内核同名方法遮蔽）",
              ok and len(b.updated) == 1
              and b.updated[0][0] == "click-tok-1"
              and "已选择" in (b.updated[0][1].get("main_title") or {}).get("title", ""),
              str(b.updated[:1])[:160])
        ov_title = (b.updated[0][1].get("main_title") or {}).get("title", "")
        ov_sub = b.updated[0][1].get("sub_title_text", "")
        check("企微改选卡片标题/说明标明实际派发端点",
              "改选" in ov_title and "实际派给 pi/claude" in ov_sub
              and "原拟 pi/opencode" in ov_sub,
              ov_title + " | " + ov_sub)
    except Exception as e:                             # noqa: BLE001
        check("导入 WeCom 渲染器测试", False, str(e))

    try:
        import approval_hook as H
        p = os.path.join(ROOT, "tools", "agentctl.py").replace("\\", "/")
        check("hook 识别 probe",
              H._agentctl_kind('python "%s" probe --endpoint pi/opencode --text "hi"' % p,
                               ROOT) == "probe")
        check("hook 识别 delegate",
              H._agentctl_kind('python "%s" delegate --to pi/opencode --text "做"'
                               % p, ROOT) == "delegate")
        os.environ["CC_AGENTCTL"] = p
        check("hook 识别 $CC_AGENTCTL 写法",
              H._agentctl_kind('python "$CC_AGENTCTL" endpoints', ROOT)
              == "endpoints")
        check("hook 拒绝拼接命令",
              H._agentctl_kind('python "%s" delegate --to pi/opencode; rm x' % p,
                               ROOT) == "")
        check("hook 拒绝别的脚本冒充",
              H._agentctl_kind('python /tmp/agentctl.py delegate --to pi/opencode',
                               ROOT) == "")
    except Exception as e:                             # noqa: BLE001
        check("导入 approval_hook 做识别测试", False, str(e))



def test_origin_probe_worker():
    print("\n== 发起端只读探测：worker → 收 probe_result → 结果文件/留痕 ==")
    with _tmp() as d:
        b = Fake(d)
        pid = new_task_id()
        make_task(b, pid, mode="light")
        rid = b._register_run({"chatid": "c1", "chat_type": 2, "userid": "u1",
                               "parent_id": pid, "task_id": "",
                               "contract_doc": None, "mode": "ask"})
        run = b._lookup_run(rid)
        t = threading.Thread(target=b._agent_probe_worker,
                             args=(run, "req-probe-1", "pi/opencode",
                                   "看看目录", 5.0), daemon=True)
        t.start()
        pr = wait_for(lambda: b.bus.last("probe"), 3.0)
        check("发出 probe 信封", bool(pr) and pr["to"] == "pi/opencode"
              and pr["body"].get("question") == "看看目录", str(pr))
        probe_id = (pr or {}).get("task_id") or ""
        b._on_probe_result({"type": "probe_result", "from": "pi/opencode",
                            "task_id": probe_id,
                            "body": {"probe_id": probe_id, "text": "目录有 a.txt",
                                     "is_error": False, "timed_out": False,
                                     "elapsed": 0.5}})
        t.join(3)
        res = C.wait_result(b.control_dir, "req-probe-1", 3)
        check("探测结果文件写好且 ok",
              bool(res) and res.get("ok") and "a.txt" in (res.get("text") or ""),
              str(res))
        evs = b._ledger_opt().get_events(pid)
        check("账本记了 collab_probe",
              any(e["type"] == "collab_probe" for e in evs),
              str([e["type"] for e in evs]))


def test_peer_contract_execution():
    print("\n== 对端合同子任务：按端点 /mode、本地令牌、桥侧判据求值 ==")
    with _tmp() as d:
        b = Fake(d, peers=("win/claude",))
        b.endpoint = "pi/claude"
        b.approval_dir = os.path.join(d, "appr")
        os.makedirs(b.approval_dir, exist_ok=True)
        b.remote_approval_target = "cpi|1|upi"
        b._mode_get = lambda chatid, chat_type: (
            "auto" if (str(chatid), str(chat_type)) == ("cpi", "1") else "ask")
        b.approval_auto_users = set()
        # 远端文件存在供判据求值
        remote_file = os.path.join(d, "done.txt")
        open(remote_file, "w").write("remote ok")
        doc = {
            "schema": criteria.SCHEMA, "task_id": "t-origin", "request_sha256": "a" * 64,
            "scope": {"dirs": [], "endpoints": ["pi/claude"], "deny": []},
            "budget": {"max_seconds": 30, "max_tool_calls": 10},
            "action_class": {"max": "reversible", "irreversible_requires": "human"},
            "items": [
                {"id": "c1", "title": "远端产物存在", "weight": "required",
                 "endpoint": "pi/claude",
                 "machine_check": {"kind": "path_exists", "path": remote_file}},
            ],
        }
        chash = criteria.criteria_hash(doc)
        child = "ch-peertest01"
        body = {"kind": "contract", "text": "写 done.txt", "conv": "c1:2",
                "deadline_sec": 30, "parent_task_id": "t-origin",
                "child_id": child,
                "contract": {"criteria_hash": chash,
                             "scope": doc["scope"], "items": doc["items"]}}
        b._remote_on_request({"type": "request", "from": "win/claude",
                              "task_id": child, "body": body})
        acc = b.bus.last("accept")
        check("合同子任务被接受", acc and acc["body"].get("ok") is True,
              str(acc))
        job = b._q.get_nowait()
        b._do_job(job)
        started = b.bus.last("started")
        check("开工时发 started 信封", started and started["task_id"] == child)
        run0 = b.runner.runs[0]["extra_env"] if b.runner.runs else {}
        check("子任务走端点窗口 /mode=auto（不强制审批卡）",
              run0.get("CC_MODE") == "auto" and run0.get("CC_APPROVAL_AUTO") == "1",
              str({k: run0.get(k) for k in ("CC_MODE", "CC_APPROVAL_AUTO", "CC_PLAN_ONLY")}))
        check("合同子任务注入本地令牌 + 动作流",
              run0.get("CC_TASK_ID") == child and bool(run0.get("CC_SCOPE_TOKEN_FILE"))
              and bool(run0.get("CC_ACTION_LOG")), str(list(run0.keys())))
        check("注入 run_id / agentctl（对端也可观测）",
              bool(run0.get("CC_RUN_ID")) and run0.get("CC_AGENTCTL", "").endswith("agentctl.py"))
        # 令牌在任务结束后被吊销
        import core.scope_token as st
        v = st.verify_file(b._root_dir(), child)
        check("子任务令牌任务结束后已吊销", v.get("ok") is False, str(v))
        res_env = b.bus.last("result")
        check("结果回传带 evaluation", res_env and isinstance(
            res_env["body"].get("evaluation"), dict), str(res_env))
        check("结果本身不是桥内部错误",
              res_env and res_env["body"].get("is_error") is False
              and "桥内部错误" not in (res_env["body"].get("text") or ""),
              str((res_env or {}).get("body", {}).get("text")))
        ev = (res_env or {}).get("body", {}).get("evaluation") or {}
        rr = ev.get("results") or []
        check("对端桥求得 c1=pass 且带 endpoint",
              bool(rr) and rr[0].get("id") == "c1" and rr[0].get("verdict") == "pass"
              and rr[0].get("endpoint") == "pi/claude", str(rr))
        check("判据哈希原样带回", ev.get("criteria_hash") == chash)
        check("enforcement 如实标注 Claude 有令牌/动作流",
              (ev.get("enforcement") or {}).get("token_gate") is True
              and (ev.get("enforcement") or {}).get("action_log") is True,
              str(ev.get("enforcement")))

        # OpenCode 端点：无令牌闸门/动作流 → 仍可执行并由桥评判据，enforcement 如实为 False
        b2 = Fake(d + os.sep + "oc", peers=("win/claude",))
        os.makedirs(b2.cc_cwd, exist_ok=True)
        b2.endpoint = "pi/opencode"
        b2.approval_dir = ""
        b2.remote_approval_target = ""
        b2.runner = FakeRunner(caps=HarnessCaps(
            name="opencode", approval_gate=True, token_gate=False,
            action_log=False, probe_ok=True))
        doc2 = json.loads(json.dumps(doc))
        doc2["scope"]["endpoints"] = ["pi/opencode"]
        doc2["items"][0]["endpoint"] = "pi/opencode"
        child2 = "ch-peertest02"
        b2._remote_on_request({"type": "request", "from": "win/claude",
                               "task_id": child2, "body": {
            "kind": "contract", "text": "写 done.txt", "conv": "c1:2",
            "deadline_sec": 30, "parent_task_id": "t-origin",
            "child_id": child2,
            "contract": {"criteria_hash": criteria.criteria_hash(doc2),
                         "scope": doc2["scope"], "items": doc2["items"]}}})
        job2 = b2._q.get_nowait()
        b2._do_job(job2)
        run2 = b2.runner.runs[0]["extra_env"] if b2.runner.runs else {}
        check("OpenCode 子任务不注入令牌闸门/动作流",
              "CC_TASK_ID" not in run2 and "CC_SCOPE_TOKEN_FILE" not in run2
              and "CC_ACTION_LOG" not in run2, str(list(run2.keys())))
        ev2 = (b2.bus.last("result") or {}).get("body", {}).get("evaluation") or {}
        check("OpenCode 子任务仍由对端桥求值",
              (ev2.get("results") or [{}])[0].get("verdict") == "pass",
              str(ev2.get("results")))
        check("enforcement 如实标注 token_gate=False/action_log=False",
              (ev2.get("enforcement") or {}).get("token_gate") is False
              and (ev2.get("enforcement") or {}).get("action_log") is False,
              str(ev2.get("enforcement")))



def test_cwd_fallback_and_stop_remote_child():
    print("\n== run_id 缺失时按 cwd 唯一兜底；远端子任务 stop 传播/回执 ==")
    with _tmp() as d:
        b = Fake(d)
        pid = new_task_id()
        make_task(b, pid, mode="light")
        rid = b._register_run({"chatid": "c1", "chat_type": 2, "userid": "u1",
                               "parent_id": pid, "task_id": "", "cwd": d,
                               "contract_doc": None, "mode": "ask"})
        r1 = b._resolve_agent_run({"run_id": "", "cwd": d})
        check("cwd 唯一匹配 → 找到本轮 run",
              bool(r1) and r1.get("run_id") == rid)
        b._register_run({"chatid": "c2", "chat_type": 2, "userid": "u2",
                         "parent_id": new_task_id(), "task_id": "", "cwd": d,
                         "contract_doc": None, "mode": "ask"})
        check("cwd 有多个在跑的 run → 拒绝猜测",
              b._resolve_agent_run({"run_id": "", "cwd": d}) is None)
        # 收掉第二个 run，保留第一个
        with b._runs_lock:
            for k in list(b._runs):
                if k != rid:
                    b._runs.pop(k, None)

        tid = new_task_id()
        make_task(b, tid, mode="contract")
        reg = b._children()
        row = reg.register(tid, label="remote", session={"chat_id": "c1",
                                                        "chat_type": 2},
                           host="pi/opencode")
        ev = threading.Event()
        with b._collab_wait_lock:
            b._collab_wait[row["child_id"]] = {
                "event": ev, "run_id": rid, "collab_id": "cl-x",
                "child_id": row["child_id"], "parent_id": tid,
                "endpoint": "pi/opencode", "result": None, "done": False}
        ack_box = {}
        t = threading.Thread(target=lambda: ack_box.update(
            ack=b._stop_scope({"kind": "task", "task_id": tid},
                              actor="user:u1")), daemon=True)
        t.start()
        stop_env = wait_for(lambda: b.bus.last("stop"), 2.0)
        check("向远端子任务发 stop 信封",
              bool(stop_env) and stop_env["to"] == "pi/opencode"
              and stop_env["task_id"] == row["child_id"], str(stop_env))
        with b._collab_wait_lock:
            rec = b._collab_wait[row["child_id"]]
            rec["result"] = {"stopped": True, "status": "stopped"}
            rec["done"] = True
        ev.set()
        t.join(3.0)
        ack = ack_box.get("ack") or {}
        kids = [e for e in ack.get("inventory") or []
                if e.get("kind") == "child" and e.get("id") == row["child_id"]]
        check("收到 stopped 回执 ⇒ ack 写 stopped/ok",
              bool(kids) and kids[0].get("after") == "stopped"
              and kids[0].get("ok") is True, str(kids))
        check("没有谎称 partial（全部已停）", ack.get("verdict") == "all_stopped",
              str(ack.get("verdict")))


def main():
    test_pure()
    test_criteria_endpoints()
    test_delegate_card_and_result()
    test_delegate_override_endpoint()
    test_delegate_reject_and_custom_and_only_once()
    test_contract_delegate_and_merge()
    test_probe_readonly()
    test_origin_probe_worker()
    test_peer_contract_execution()
    test_cwd_fallback_and_stop_remote_child()
    test_devices_and_hook()
    print()
    if FAIL:
        print("❌ 失败 %d 项：" % len(FAIL))
        for f in FAIL:
            print("   -", f)
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
