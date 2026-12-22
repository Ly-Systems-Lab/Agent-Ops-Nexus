#!/usr/bin/env python3
"""`agentctl` —— **执行 Agent 用**的协同窄接口（v2.4.0）。

    python -X utf8 %CC_AGENTCTL% endpoints [--json]
    python -X utf8 %CC_AGENTCTL% probe --endpoint pi/opencode --text "看看…" \
        [--timeout 60] [--json]
    python -X utf8 %CC_AGENTCTL% delegate --to pi/opencode --text "帮我…" \
        [--timeout 660] [--wait 900] [--json]

三条边界：
  · **只在这轮 AO 任务里可用**：`probe/delegate` 必须带桥注入的 `CC_RUN_ID`，
    桥把它映射回真实会话/任务 —— 别处冒用会被拒。
  · 只是控制目录协议的一个客户端（`data/control/runs/<req_id>.json` 收结果）；
    真正的强制协同卡、留痕、派发、停止都在桥里 —— 本脚本不做授权决定。
  · `delegate` 会同步等到远端结果 / 用户拒绝 / 自定义 / 超时；一次一条。
"""

import argparse
import json
import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import collab                                  # noqa: E402
from core.control import (control_dir, submit, wait_result)  # noqa: E402
from core.platform_switch import pid_alive, runtime_path  # noqa: E402
from core.runtime_file import read_runtime               # noqa: E402


def _instance():
    inst = (os.environ.get("BRIDGE_INSTANCE") or "").strip()
    if inst:
        return inst
    try:
        with open(os.path.join(ROOT, ".env"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("BRIDGE_INSTANCE="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _live():
    rt = read_runtime(runtime_path(ROOT, _instance()))
    if not rt:
        return False
    return bool(pid_alive(rt.get("pid")))


def _emit(obj, as_json=False, text=""):
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        print(text or "")


def main():
    ap = argparse.ArgumentParser(description="AO 协同窄接口（probe / delegate）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_ep = sub.add_parser("endpoints", help="列出总线端点（只读）")
    p_ep.add_argument("--json", action="store_true")
    p_pr = sub.add_parser("probe", help="只读探测某端点（不弹协同卡；问题请简短具体）")
    p_pr.add_argument("--endpoint", required=True)
    p_pr.add_argument("--text", required=True)
    p_pr.add_argument("--timeout", type=float, default=60.0)
    p_pr.add_argument("--wait", type=float, default=150.0)
    p_pr.add_argument("--json", action="store_true")
    p_dl = sub.add_parser("delegate", help="提交协同草案（桥会弹强制选择卡）")
    p_dl.add_argument("--to", required=True, help="目标端点，如 pi/opencode")
    p_dl.add_argument("--text", required=True, help="派活正文")
    p_dl.add_argument("--timeout", type=float, default=660.0,
                      help="远端子任务超时（秒）")
    p_dl.add_argument("--wait", type=float, default=900.0,
                      help="本地等待结果文件的总秒数（含用户选卡时间）")
    p_dl.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if not _live():
        print("❌ 桥没有应答（未运行，或跑的是旧版本）。", file=sys.stderr)
        return 2
    base = control_dir(ROOT)

    if args.cmd == "endpoints":
        cid, done = submit(base, "agent_endpoints", {}, by="agentctl:endpoints",
                           wait=8)
        if not done:
            print("❌ 桥没有在规定时间内回执。", file=sys.stderr)
            return 3
        if args.json:
            print(json.dumps(done, ensure_ascii=False, indent=2))
        else:
            print(done.get("text") or "")
        return 0 if done.get("ok") else 1

    run_id = (os.environ.get("CC_RUN_ID") or "").strip()
    req_id = uuid.uuid4().hex[:20]
    if args.cmd == "probe":
        cmd, payload = "agent_probe", {
            "req_id": req_id, "run_id": run_id, "cwd": os.getcwd(),
            "endpoint": args.endpoint, "text": args.text,
            "timeout_sec": args.timeout}
        wait_sec = args.wait
    else:
        cmd, payload = "agent_delegate", {
            "req_id": req_id, "run_id": run_id, "cwd": os.getcwd(),
            "endpoint": args.to, "text": args.text,
            "timeout_sec": args.timeout}
        wait_sec = args.wait

    cid, done = submit(base, cmd, payload, by="agentctl:" + args.cmd, wait=8)
    if not done:
        print("❌ 桥没有在规定时间内受理（结果未知，不是失败）。", file=sys.stderr)
        return 3
    if not done.get("ok"):
        print("❌ " + (done.get("text") or "桥拒绝了该请求"), file=sys.stderr)
        return 1
    res = wait_result(base, req_id, wait_sec)
    if res is None:
        print("⏱ 等待结果超时（%.0f 秒）—— 结果未知，不是失败；"
              "桥里的任务/卡片可能仍在进行。" % wait_sec, file=sys.stderr)
        return 3
    if args.json:
        _emit(res, True)
    else:
        _emit(res, False, collab.format_result_text(res))
    if res.get("ok") or res.get("kind") in ("custom", "reject"):
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
