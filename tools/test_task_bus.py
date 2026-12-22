"""跨端点任务信封（v2.4.0，信封 v2 / 端点 = device/agent）的离线单测。

**不连 broker、不开端口**：只验纯逻辑 —— 主题名、信封校验、去重、UTF-8 分片、
重组、启动配置检查。真机链路（mTLS / ACL / 心跳）在验收清单里单独过。

用法： .venv/Scripts/python.exe -X utf8 tools/test_task_bus.py
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import task_bus as B  # noqa: E402

FAIL = []


def check(name, cond, extra=""):
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


def expect_raise(name, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except Exception as e:                           # noqa: BLE001
        check(name, True, type(e).__name__)
    else:
        check(name, False, "没有抛异常")


def test_topic():
    print("\n== 主题（端点 = device/agent）==")
    check("正常端点", B.topic_in("pi/claude") == "hub/agent/pi/claude/in")
    check("带 -_", B.topic_in("cc-win_2/opencode") ==
          "hub/agent/cc-win_2/opencode/in")
    expect_raise("空端点", B.topic_in, "")
    expect_raise("缺 agent", B.topic_in, "pi")
    expect_raise("非法段", B.topic_in, "pi/evil x")
    expect_raise("多一段", B.topic_in, "pi/evil/x")
    check("split_endpoint", B.split_endpoint("pi/opencode") == ("pi", "opencode"))
    check("valid_endpoint", B.valid_endpoint("win/claude"))


def test_envelope():
    print("\n== 信封 v2 ==")
    env = B.make_envelope("request", "win/claude", "pi/opencode",
                          task_id="rt-1", body={"text": "你好"})
    check("字段齐全",
          env["v"] == 2 and env["type"] == "request"
          and env["from"] == "win/claude" and env["to"] == "pi/opencode"
          and env["task_id"] == "rt-1")
    ok, why = B.validate_envelope(B.decode(B.encode(env)), "pi/opencode",
                                  ["win/claude"])
    check("往返 + 校验通过", ok is not None, why)

    hello = B.make_envelope("hello", "win/claude", "pi/opencode",
                            body={"ack": False})
    ok, why = B.validate_envelope(hello, "pi/opencode", ["win/claude"])
    check("hello 不要求 task_id", ok is not None, why)

    for t in ("probe", "probe_result", "started"):
        e2 = B.make_envelope(t, "win/claude", "pi/opencode", task_id="pr-1",
                             body={})
        ok2, why2 = B.validate_envelope(e2, "pi/opencode", ["win/claude"])
        check("type=%s 可用" % t, ok2 is not None, why2)

    expect_raise("request 缺 task_id", B.make_envelope, "request",
                 "win/claude", "pi/opencode")
    expect_raise("未知 type", B.make_envelope, "nope", "win/claude",
                 "pi/opencode", "t")
    expect_raise("非法 from（缺 /agent）", B.make_envelope, "hello", "win",
                 "pi/opencode")

    bad = dict(env)
    bad["v"] = 1
    check("v1 旧信封被拒（不静默当普通任务）",
          B.validate_envelope(bad, "pi/opencode", ["win/claude"])[0] is None)

    bad = dict(env)
    bad["v"] = 999
    check("版本不认识被拒",
          B.validate_envelope(bad, "pi/opencode", ["win/claude"])[0] is None)

    bad = dict(env)
    bad["from"] = "dsh/claude"
    check("from 不在 peers 被拒",
          B.validate_envelope(bad, "pi/opencode", ["win/claude"])[0] is None)

    bad = dict(env)
    bad["to"] = "pi/claude"
    check("to 不是本端点被拒",
          B.validate_envelope(bad, "pi/opencode", ["win/claude"])[0] is None)

    bad = dict(env)
    bad["from"] = "pi/opencode"
    check("from 是本机（回声）被拒",
          B.validate_envelope(bad, "pi/opencode", ["pi/opencode"])[0] is None)

    big = B.make_envelope("request", "win/claude", "pi/opencode",
                          task_id="rt-2", body={"text": "x" * 5000})
    check("超过 max_bytes 被拒",
          B.validate_envelope(big, "pi/opencode", ["win/claude"],
                              max_bytes=1024)[0] is None)


def test_dedupe():
    print("\n== 去重 ==")
    t = [0.0]
    d = B.Deduper(ttl_sec=10, clock=lambda: t[0])
    check("第一次不算重复", d.seen("a") is False)
    check("第二次算重复", d.seen("a") is True)
    check("不同 id 不互相影响", d.seen("b") is False)
    t[0] = 11.0
    check("TTL 过后不再算重复", d.seen("a") is False)


def test_split():
    print("\n== 分片 / 重组 ==")
    for text in ("", "abc", "你好世界", "a你b好c", "🙂" * 20):
        for limit in (4, 5, 7, 13):
            parts = B.split_text(text, limit)
            ok = ("".join(parts) == text
                  and all(len(p.encode("utf-8")) <= limit for p in parts))
            check(f"{text[:6]!r} limit={limit}", ok,
                  "%d 片" % len(parts) if ok else "切坏")
    expect_raise("limit=0", B.split_text, "x", 0)
    expect_raise("limit=1（装不下中文）", B.split_text, "你", 1)

    r = B.Reassembler()
    check("缺片返回 None", r.add("t1", 1, 2, "你") is None)
    check("收齐拼回", r.add("t1", 2, 2, "好") == "你好")
    check("任务隔离", r.add("t2", 1, 1, "世界") == "世界")
    r2 = B.Reassembler()
    check("乱序也能拼", (r2.add("t3", 2, 2, "B") is None
                        and r2.add("t3", 1, 2, "A") == "AB"))
    r3 = B.Reassembler()
    r3.add("t4", 1, 3, "a")
    expect_raise("parts 不一致", r3.add, "t4", 2, 2, "b")


def test_client_callbacks():
    """不连 broker，直接喂 paho 回调：验订阅主题/hello/入队/去重。"""
    print("\n== BusClient 回调 ==")

    class Info:
        rc = 0

    class FakeMqtt:
        def __init__(self):
            self.subs, self.pubs = [], []

        def subscribe(self, topic, qos=0):
            self.subs.append((topic, qos))

        def publish(self, topic, payload, qos=0):
            self.pubs.append((topic, payload, qos))
            return Info()

    class RC:
        is_failure = False

    got = []
    b = B.BusClient("pi/opencode", ["win/claude"], "h",
                    on_envelope=got.append, contract_ok=False, probe_ok=True)
    fm = FakeMqtt()
    b._mqtt = fm
    b._on_connect(fm, None, None, RC(), None)
    check("on_connect 订阅自己的收件箱",
          fm.subs == [("hub/agent/pi/opencode/in", 1)], repr(fm.subs))
    check("on_connect 发了 hello",
          len(fm.pubs) == 1 and fm.pubs[0][0] == "hub/agent/win/claude/in")
    env = B.decode(fm.pubs[0][1])
    check("hello 的 from/to/ack 正确",
          env["type"] == "hello" and env["from"] == "pi/opencode"
          and env["to"] == "win/claude" and env["body"]["ack"] is False)
    check("hello 带端点能力位",
          env["body"].get("device") == "pi" and env["body"].get("agent") == "opencode"
          and env["body"].get("probe_ok") is True
          and env["body"].get("contract_ok") is False)

    class Msg:
        def __init__(self, payload):
            self.payload = payload
            self.topic = "hub/agent/pi/opencode/in"

    req = B.make_envelope("request", "win/claude", "pi/opencode",
                          task_id="rt-9", body={"text": "hi"})
    b._on_message(None, None, Msg(B.encode(req)))
    queued = b._q.get(timeout=1)
    check("合法信封入队", queued["task_id"] == "rt-9")

    b._on_message(None, None, Msg(B.encode(req)))
    check("重复 id 不再入队", b._q.empty())

    bad = dict(req)
    bad["from"] = "dsh/claude"
    b._on_message(None, None, Msg(B.encode(bad)))
    check("非 peers 的消息丢弃", b._q.empty())
    check("丢弃计数 > 0", b.status()["counters"]["dropped"] >= 1)


def test_config():
    print("\n== 启动配置 ==")
    check("合法配置", B.config_problem("win/claude", "1.2.3.4",
                                    ["pi/claude"], 8883) == "")
    check("peers 也接受逗号字符串",
          B.config_problem("win/claude", "h", "pi/claude,pi/opencode",
                           8883) == "")
    check("空端点", B.config_problem("", "h", ["pi/claude"], 8883) != "")
    check("旧式只有 device（缺 agent）被拒",
          B.config_problem("win", "h", ["pi/claude"], 8883) != "")
    check("非法端点", B.config_problem("w in/claude", "h", ["pi/claude"],
                                    8883) != "")
    check("peers 用旧式 device 被拒",
          B.config_problem("win/claude", "h", ["pi"], 8883) != "")
    check("空 host", B.config_problem("win/claude", "", ["pi/claude"],
                                      8883) != "")
    check("空 peers", B.config_problem("win/claude", "h", [], 8883) != "")
    check("peers 含本机",
          B.config_problem("win/claude", "h", ["win/claude"], 8883) != "")
    check("端口越界", B.config_problem("win/claude", "h", ["pi/claude"],
                                     70000) != "")
    check("端口不是数字", B.config_problem("win/claude", "h",
                                       ["pi/claude"], "x") != "")
    check("只有 cert 没私钥",
          B.config_problem("win/claude", "h", ["pi/claude"], 8883,
                           cert="/tmp/x") != "")
    with tempfile.TemporaryDirectory() as d:
        ca = os.path.join(d, "ca.pem")
        open(ca, "wb").close()
        check("文件存在就通过",
              B.config_problem("win/claude", "h", ["pi/claude"], 8883,
                               ca=ca) == "")
        check("文件不存在就拒",
              B.config_problem("win/claude", "h", ["pi/claude"], 8883,
                               ca=os.path.join(d, "nope.pem")) != "")


class _FakeMqtt:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, qos=0):
        self.sent.append((topic, payload, qos))
        return type("Info", (), {"rc": 0})()


def test_publish_msg_id():
    print("\n== publish 固定 id（验去重用的排障开关） ==")
    b = B.BusClient("win/claude", ["pi/opencode"], "127.0.0.1")
    b._mqtt = _FakeMqtt()
    b._connected.set()
    ok1 = b.publish("pi/opencode", "request", body={"text": ""},
                    task_id="rt-1", msg_id="fixed-1")
    ok2 = b.publish("pi/opencode", "request", body={"text": ""},
                    task_id="rt-1", msg_id="fixed-1")
    ids = [B.decode(p).get("id") for _, p, _ in b._mqtt.sent]
    check("两次发了同一个 id", ok1 and ok2 and ids == ["fixed-1", "fixed-1"],
          str(ids))
    check("主题按端点分层",
          b._mqtt.sent[0][0] == "hub/agent/pi/opencode/in")
    b.publish("pi/opencode", "request", body={"text": ""}, task_id="rt-2")
    ids = [B.decode(p).get("id") for _, p, _ in b._mqtt.sent]
    check("不给 id 则每次新生成", bool(ids[2]) and ids[2] != "fixed-1", ids[2])


def main():
    test_topic()
    test_envelope()
    test_dedupe()
    test_split()
    test_client_callbacks()
    test_publish_msg_id()
    test_config()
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
