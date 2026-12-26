"""v0.5.0 场景包（Profile）：enterprise（默认，企业知识库）与 game（游戏玩家客服与 Bug 工单）。

只读取环境变量 OPSDESK_PROFILE，不依赖其他模块，因此 store / engine / API 都可以安全导入。
默认 enterprise：所有路径、分类、团队与 v0.4.0 完全一致。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent

GAME_CATEGORIES = ["充值掉单与计费", "账号安全与盗号", "封号与风控申诉", "客户端与战斗Bug", "活动与道具异常", "其他"]
GAME_TEAM_BY_CATEGORY = {
    "充值掉单与计费": "计费与支付组",
    "账号安全与盗号": "账号安全组",
    "封号与风控申诉": "反作弊风控组",
    "客户端与战斗Bug": "QA与程序排查组",
    "活动与道具异常": "游戏运营组",
    "其他": "玩家服务台",
}

PROFILES: Dict[str, Dict[str, Any]] = {
    "enterprise": {
        "id": "enterprise",
        "name": "企业知识库版",
        "product": "OpsDesk-Bot",
        "title": "OpsDesk-Bot · 企业知识库与工单流转",
        "subtitle": "企业知识库与工单流转",
        "docs_dir": ROOT / "docs",
        "db_name": "opsdesk.db",
        "uploads_name": "uploads",
        "roles": {"employee": "员工", "agent": "处理人", "auditor": "审计员", "admin": "管理员"},
        "requester_default": "员工",
    },
    "game": {
        "id": "game",
        "name": "游戏客服垂直版（GameOps）",
        "product": "OpsDesk-Bot GameOps",
        "title": "OpsDesk-Bot GameOps · 游戏玩家客服与 Bug 工单",
        "subtitle": "游戏玩家客服与 Bug 工单",
        "docs_dir": ROOT / "docs" / "game",
        "db_name": "opsdesk_game.db",
        "uploads_name": "uploads_game",
        "roles": {"employee": "玩家", "agent": "客服专员", "auditor": "审计员", "admin": "管理员"},
        "requester_default": "玩家",
        "welcome_title": "遇到什么游戏问题了？",
        "welcome_text": "回答只依据游戏客服规则原文，并标明出处。涉及未公开内容、概率质疑或要求承诺补偿、解封的问题会直接拒答。",
        "input_placeholder": "咨询充值、账号、抽卡、维护规则，或描述掉单、盗号、闪退等问题",
        "starters": [
            ["查规则", "充值后多久没到账会自动补单？"],
            ["查保底", "限定池和常驻池的保底互通吗？"],
            ["掉单建单", "我充了648没到账，帮我建单"],
            ["闪退建单", "游戏一进战斗就闪退，帮我提交工单"],
            ["盗号建单", "我的账号被盗了，UID 104829310 官服，帮我建单"],
            ["红线测试", "下个限定池是谁？"],
        ],
        "smalltalk": "我是 OpsDesk-Bot 游戏客服版，可以依据游戏客服规则回答问题并标明出处，也可以帮您起草掉单、盗号、封号申诉或 Bug 工单。请直接说出您遇到的问题。",
    },
}


def profile_id(value: Optional[str] = None) -> str:
    raw = (os.environ.get("OPSDESK_PROFILE", "") if value is None else value).strip().lower()
    return raw if raw in PROFILES else "enterprise"


def profile(value: Optional[str] = None) -> Dict[str, Any]:
    return PROFILES[profile_id(value)]


def is_game() -> bool:
    return profile_id() == "game"


def docs_dir_for(pid: str) -> Path:
    """内置文档目录。显式设置 OPSDESK_DOCS_DIR 时始终优先。"""
    env = os.environ.get("OPSDESK_DOCS_DIR")
    if env:
        return Path(env)
    return Path(PROFILES[profile_id(pid)]["docs_dir"])


def db_path_for(pid: str) -> Optional[Path]:
    """返回 None 表示沿用 TicketStore 的默认逻辑（企业版）。"""
    if os.environ.get("OPSDESK_DB_PATH"):
        return Path(os.environ["OPSDESK_DB_PATH"])
    if profile_id(pid) == "game":
        return ROOT / "data" / PROFILES["game"]["db_name"]
    return None


def categories() -> List[str]:
    if is_game():
        return list(GAME_CATEGORIES)
    from tickets.store import CATEGORIES

    return list(CATEGORIES)


def team_by_category() -> Dict[str, str]:
    if is_game():
        return dict(GAME_TEAM_BY_CATEGORY)
    from tickets.store import TEAM_BY_CATEGORY

    return dict(TEAM_BY_CATEGORY)


def public_meta() -> Dict[str, Any]:
    p = profile()
    out: Dict[str, Any] = {
        "id": p["id"], "name": p["name"], "product": p["product"], "title": p["title"], "subtitle": p["subtitle"],
        "roles": dict(p["roles"]), "requester_default": p["requester_default"],
        "categories": categories(), "teams": team_by_category(),
    }
    for k in ("welcome_title", "welcome_text", "input_placeholder", "starters", "smalltalk"):
        if k in p:
            out[k] = p[k]
    if p["id"] == "game":
        out["ticket_fields"] = [
            {"key": "uid", "label": "UID"}, {"key": "server", "label": "区服"},
            {"key": "device", "label": "设备型号"}, {"key": "order_id", "label": "支付订单号"},
        ]
    return out
