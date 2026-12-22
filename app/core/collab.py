"""跨端点协同（v2.4.0）的纯逻辑：卡片选项、摘要、结果文案。

**不碰网络、不碰平台、不碰账本** —— 状态机在 `bridge_core.py`，
这里只放可离线单测的小函数（与 `task_flow.py` 同一个分工）。

设计见 `notes/v2.4.0-plan.md`。核心边界：
  AO 只管「草案 → 强制选择卡 → 派发 → 对端接受 → 开工」这段空白区 + 结果收口；
  两端执行都是日常任务，各按自己窗口的 `/mode`。
"""

import hashlib

CARD_BUTTON_MAX_ENDPOINTS = 4      # 平台按钮数有限（企微按钮文字 2 字）；超出走文字兜底提示
COLLAB_CUSTOM_KEY = "collab_custom"
COLLAB_REJECT_KEY = "collab_reject"


def ep_key(idx):
    return "collab_ep_%d" % int(idx)


def parse_card_key(key):
    """卡片按钮 key → `(kind, idx)`：`("ep", 0)` / `("custom", None)` / `("reject", None)`。"""
    k = str(key or "").strip()
    if k == COLLAB_CUSTOM_KEY:
        return "custom", None
    if k == COLLAB_REJECT_KEY:
        return "reject", None
    if k.startswith("collab_ep_"):
        try:
            return "ep", int(k[len("collab_ep_"):])
        except ValueError:
            return None, None
    return None, None


def clip(text, n=200):
    s = " ".join(str(text or "").split())
    if len(s) <= n:
        return s
    return s[: max(0, n - 1)] + "…"


def text_sha(text):
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def build_card_request(collab_id, chatid, chat_type, userid, draft,
                       proposed_endpoint, endpoints, ttl_sec):
    """平台无关的协同选择卡描述（各平台渲染成自己的卡片）。

    `endpoints`：[{endpoint, online, harness, probe_ok, contract_ok, ...}]（按顺序单选）。
    """
    return {
        "collab_id": str(collab_id or ""),
        "chatid": chatid,
        "chat_type": chat_type,
        "userid": userid or "",
        "draft": str(draft or ""),
        "proposed_endpoint": str(proposed_endpoint or ""),
        "endpoints": list(endpoints or []),
        "ttl_sec": int(ttl_sec or 0),
    }


def endpoint_option_line(idx, ep):
    """给卡片正文用的一行端点说明（1 起编号）。"""
    if isinstance(ep, dict):
        eid = ep.get("endpoint") or "?"
        flags = []
        if ep.get("online"):
            flags.append("在线")
        if ep.get("harness"):
            flags.append(str(ep["harness"]))
        if ep.get("probe_ok"):
            flags.append("可探测")
        if ep.get("contract_ok"):
            flags.append("合同可")
        return "%d. %s（%s）" % (int(idx) + 1, eid, " · ".join(flags) or "—")
    return "%d. %s" % (int(idx) + 1, ep)


def endpoint_row_line(ep, limit=28):
    """企微横向行专用的短端点说明：最多 30 字符以内，避免被平台截断。

    企微 `horizontal_content_list` 的 value 只有很短的显示额度；完整信息
    （含 harness / 合同能力等）由卡片前的 Markdown 详情消息给出。
    """
    if isinstance(ep, dict):
        eid = ep.get("endpoint") or "?"
        flags = ["在线" if ep.get("online") else "离线"]
        if ep.get("probe_ok"):
            flags.append("可探测")
        if ep.get("contract_ok"):
            flags.append("合同")
        s = "%s · %s" % (eid, " · ".join(flags))
    else:
        s = str(ep)
    return clip(s, limit)


def format_result_text(res):
    """把 worker 的结果 dict 变成给 Agent 的 stdout 文本。"""
    if not isinstance(res, dict):
        return "❌ 协同失败：没有结果"
    kind = res.get("kind") or ""
    if kind == "custom":
        return "用户选择自定义：%s" % (res.get("text") or "")
    if kind == "reject":
        return "用户拒绝了本次协同（%s）。没有派发任何远端任务。" % (
            res.get("reason") or "用户选择拒绝")
    if res.get("ok"):
        endpoint = str(res.get("endpoint") or "")
        proposed = str(res.get("proposed_endpoint") or "")
        overridden = (bool(res.get("overridden"))
                      or bool(proposed and endpoint and proposed != endpoint))
        parts = []
        if endpoint:
            parts.append("端点=%s" % endpoint)
        if res.get("child_id"):
            parts.append("child=%s" % res["child_id"])
        head = ("[协同完成%s]\n" % (" " + " ".join(parts) if parts else ""))
        if overridden:
            head = (
                "⚠️ **用户改选了端点**：你原拟 `%s`，但用户在选择卡上实际选了 `%s`；"
                "任务已派发并实际在 `%s` 上执行（不是 `%s`）。\n"
                "请在给用户的最终回复里如实写明实际执行端点是 `%s`，"
                "不要沿用原拟端点 `%s`。\n" % (
                    proposed, endpoint, endpoint, proposed, endpoint, proposed)
                + head)
            tail_override = (
                "\n\n[提醒：本次实际执行端点是 %s（用户改选；原拟 %s）。]"
                % (endpoint, proposed))
        else:
            tail_override = ""
        ev = res.get("evaluation")
        tail = ""
        if isinstance(ev, dict) and ev.get("results"):
            lines = []
            for r in ev["results"]:
                lines.append("- %s: %s%s" % (
                    r.get("id"), r.get("verdict"),
                    (" — " + str(r.get("detail"))) if r.get("detail") else ""))
            tail = "\n\n[对端判据求值]\n" + "\n".join(lines)
        return head + str(res.get("text") or "") + tail + tail_override
    endpoint = str(res.get("endpoint") or "")
    proposed = str(res.get("proposed_endpoint") or "")
    overridden = (bool(res.get("overridden"))
                  or bool(proposed and endpoint and proposed != endpoint))
    warn = ""
    if overridden:
        warn = ("⚠️ 用户改选了端点：原拟 `%s` → 实际 `%s`。\n"
                % (proposed, endpoint))
    return (warn + "❌ 协同失败（%s）：%s\n"
            "（这是协同链路/对端错误，不是用户拒绝；请把失败原因如实告诉用户，"
            "不要自动重复提交同一草案。）" % (
                res.get("status") or res.get("kind") or "error",
                res.get("error") or res.get("text") or "未知原因"))
