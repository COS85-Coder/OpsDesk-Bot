"""工单通知：飞书 / 企业微信 / 通用 JSON。发送失败只记录状态，绝不影响工单本身。"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict

from bot.netguard import ALLOW_WEBHOOK, BlockedURL, check_url_allowed, opener

WEBHOOK_TYPES = ("feishu", "wecom", "generic")
TIMEOUT_SECONDS = 3.0
_PRIORITY_COLOR = {"P1": "red", "P2": "orange", "P3": "blue"}
_WECOM_COLOR = {"P1": "warning", "P2": "warning", "P3": "info"}


def _clip(text: Any, n: int) -> str:
    s = str(text or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


_GAME_FIELDS = (("uid", "UID"), ("server", "区服"), ("device", "机型"), ("order_id", "订单号"))


def game_meta_line(ticket: Dict[str, Any]) -> str:
    """v0.5.2：游戏版工单的游戏信息一行，只列出已提供的字段；企业版工单没有 game_meta，返回空串。"""
    meta = ticket.get("game_meta") or {}
    parts = [f"{label} {str(meta[key]).strip()}" for key, label in _GAME_FIELDS if str(meta.get(key) or "").strip()]
    missing = [str(m) for m in (ticket.get("missing_fields") or []) if str(m).strip()]
    if missing:
        parts.append("待补充 " + "、".join(missing))
    return "游戏信息：" + " · ".join(parts) if parts else ""


def format_feishu(ticket: Dict[str, Any]) -> Dict[str, Any]:
    """飞书交互卡片。用户填写的内容一律用 plain_text，避免被当成 @所有人 等标记解析。"""

    def field(label: str, value: str) -> Dict[str, Any]:
        return {"is_short": True, "text": {"tag": "plain_text", "content": f"{label}\n{value}"}}

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": _PRIORITY_COLOR.get(ticket["priority"], "blue"),
                "title": {"tag": "plain_text", "content": f"OpsDesk 新工单 · {ticket['priority']} · {ticket['id']}"},
            },
            "elements": [
                {"tag": "div", "text": {"tag": "plain_text", "content": _clip(ticket["title"], 120)}},
                {
                    "tag": "div",
                    "fields": [
                        field("分类", ticket["category"]),
                        field("受理团队", ticket["assignee_team"]),
                        field("提交人", _clip(ticket["requester"], 64)),
                        field("创建时间", ticket["created_at"]),
                    ],
                },
                {"tag": "hr"},
                *([{"tag": "div", "text": {"tag": "plain_text", "content": _clip(game_meta_line(ticket), 300)}}]
                  if game_meta_line(ticket) else []),
                {"tag": "div", "text": {"tag": "plain_text", "content": _clip(ticket["description"], 1000)}},
            ],
        },
    }


def format_wecom(ticket: Dict[str, Any]) -> Dict[str, Any]:
    """企业微信 markdown，正文上限 4096 字节。"""

    def safe(v: Any, n: int) -> str:
        # 去掉尖括号，防止用户内容注入 <@userid> 提醒或 <font> 标签；换行统一成引用行
        return _clip(v, n).replace("<", "＜").replace(">", "＞").replace("\n", "\n> ")

    color = _WECOM_COLOR.get(ticket["priority"], "info")
    content = "\n".join(
        [
            f"### OpsDesk 新工单 {ticket['id']}",
            f"**{safe(ticket['title'], 120)}**",
            f"> 优先级：<font color=\"{color}\">{ticket['priority']}</font>",
            f"> 分类：{ticket['category']}",
            f"> 受理团队：{ticket['assignee_team']}",
            f"> 提交人：{safe(ticket['requester'], 64)}",
            f"> 创建时间：{ticket['created_at']}",
            *([f"> {safe(game_meta_line(ticket), 300)}"] if game_meta_line(ticket) else []),
            "",
            f"> {safe(ticket['description'], 800)}",
        ]
    )
    return {"msgtype": "markdown", "markdown": {"content": content}}


def format_generic(ticket: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("id", "title", "category", "priority", "assignee_team", "description", "requester", "status", "created_at")
    out = {"event": "ticket.created", "source": "opsdesk-bot", "ticket": {k: ticket.get(k) for k in keys}}
    if ticket.get("game_meta") is not None:
        out["ticket"]["game_meta"] = dict(ticket.get("game_meta") or {})
        out["ticket"]["missing_fields"] = list(ticket.get("missing_fields") or [])
        out["ticket"]["game_meta_text"] = game_meta_line(ticket)
    return out


FORMATTERS = {"feishu": format_feishu, "wecom": format_wecom, "generic": format_generic}


def http_post_json(url: str, payload: Dict[str, Any], timeout: float) -> tuple[int, str]:
    check_url_allowed(url, ALLOW_WEBHOOK, resolve=True)
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"}, method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, resp.read(65536).decode("utf-8", errors="replace")


def deliver(config: Dict[str, Any], ticket: Dict[str, Any], *, force: bool = False) -> Dict[str, Any]:
    """返回 {webhook_status: sent|failed|skipped, webhook_type, ...}。错误信息里不包含地址（内含 token）。"""
    kind = config.get("type")
    base = {"webhook_type": kind}
    if not config.get("url"):
        return {**base, "webhook_status": "skipped", "reason": "未配置地址"}
    if not config.get("enabled") and not force:
        return {**base, "webhook_status": "skipped", "reason": "未启用"}
    try:
        status, body = http_post_json(config["url"], FORMATTERS[kind](ticket), TIMEOUT_SECONDS)
    except urllib.error.HTTPError as e:
        return {**base, "webhook_status": "failed", "http_status": e.code, "reason": f"对方返回 HTTP {e.code}"}
    except TimeoutError:
        return {**base, "webhook_status": "failed", "reason": f"超过 {TIMEOUT_SECONDS:g} 秒未响应"}
    except BlockedURL as e:
        return {**base, "webhook_status": "failed", "reason": str(e)}
    except (urllib.error.URLError, OSError, ValueError) as e:
        cause = getattr(e, "reason", e)
        reason = "连接超时" if isinstance(cause, TimeoutError) else f"连接失败（{type(cause).__name__}）"
        return {**base, "webhook_status": "failed", "reason": reason}
    except Exception as e:  # http.client 的协议异常等
        return {**base, "webhook_status": "failed", "reason": f"发送失败（{type(e).__name__}）"}
    # 飞书 / 企微即使失败也返回 HTTP 200，要看业务码
    if kind in ("feishu", "wecom"):
        try:
            data = json.loads(body)
            code = data.get("errcode") if kind == "wecom" else data.get("code", data.get("StatusCode"))
            msg = data.get("errmsg") if kind == "wecom" else data.get("msg", data.get("StatusMessage"))
        except (json.JSONDecodeError, AttributeError):
            code, msg = None, "返回内容无法识别"
        if code != 0:
            return {**base, "webhook_status": "failed", "http_status": status, "reason": _clip(f"业务码 {code}：{msg}", 160)}
    return {**base, "webhook_status": "sent", "http_status": status}
