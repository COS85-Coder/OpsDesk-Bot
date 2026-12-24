"""SQLite 持久化：工单草稿（人工确认）、正式工单、只追加的审计日志。

数据库路径默认 data/opsdesk.db，可用环境变量 OPSDESK_DB_PATH 覆盖（测试时指向临时库，互不干扰）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "opsdesk.db"

CATEGORIES = ["IT支持", "行政人事", "实验室合规", "信息安全", "其他"]
PRIORITIES = ["P1", "P2", "P3"]
TICKET_STATUSES = ["open", "in_progress", "resolved", "closed"]
DRAFT_STATUSES = ["pending", "confirmed", "cancelled"]
AUDIT_ACTIONS = [
    "kb_query",
    "kb_refusal",
    "ticket_drafted",
    "ticket_confirmed",
    "ticket_cancelled",
    "ticket_status_updated",
    "ticket_draft_reused",
    "webhook_delivery",
    "webhook_test",
    "kb_doc_uploaded",
    "kb_doc_deleted",
    "settings_updated",
]

# 合法的工单状态流转
ALLOWED_TRANSITIONS: Dict[str, List[str]] = {
    "open": ["in_progress", "resolved", "closed"],
    "in_progress": ["resolved", "closed", "open"],
    "resolved": ["closed", "in_progress"],
    "closed": [],
}

TEAM_BY_CATEGORY = {
    "IT支持": "IT 服务台",
    "行政人事": "人力资源部 / 行政部",
    "实验室合规": "EHS 部 / 实验室管理部",
    "信息安全": "信息安全部",
    "其他": "综合服务台",
}

_TZ = ZoneInfo(os.environ.get("OPSDESK_TZ", "Asia/Tokyo"))


def now_iso() -> str:
    return datetime.now(_TZ).isoformat(timespec="seconds")


class StoreError(Exception):
    pass


class NotFound(StoreError):
    pass


class Conflict(StoreError):
    pass


class TicketStore:
    def __init__(self, db_path: Optional[str | Path] = None):
        self.db_path = Path(db_path) if db_path else Path(os.environ.get("OPSDESK_DB_PATH", DEFAULT_DB_PATH))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ticket_drafts (
                    draft_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    assignee_team TEXT NOT NULL,
                    description TEXT NOT NULL,
                    source_question TEXT NOT NULL,
                    requester TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT 'direct_request',
                    status TEXT NOT NULL DEFAULT 'pending',
                    ticket_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tickets (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    assignee_team TEXT NOT NULL,
                    description TEXT NOT NULL,
                    source_question TEXT NOT NULL,
                    requester TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    draft_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target_id TEXT,
                    detail_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS counters (
                    name TEXT PRIMARY KEY,
                    value INTEGER NOT NULL
                );
                """
            )

    # ---------------- 审计 ----------------
    def add_audit(self, actor: str, action: str, target_id: Optional[str], detail: Dict[str, Any]) -> int:
        if action not in AUDIT_ACTIONS:
            raise ValueError(f"unknown audit action: {action}")
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO audit_logs (timestamp, actor, action, target_id, detail_json) VALUES (?, ?, ?, ?, ?)",
                (now_iso(), actor or "anonymous", action, target_id, json.dumps(detail, ensure_ascii=False)),
            )
            return int(cur.lastrowid)

    def list_audit(self, limit: int = 100, action: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM audit_logs"
        args: List[Any] = []
        if action:
            sql += " WHERE action = ?"
            args.append(action)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(limit, 1000)))
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["detail"] = json.loads(d.pop("detail_json"))
            except json.JSONDecodeError:
                d["detail"] = {}
            out.append(d)
        return out

    # ---------------- 草稿 ----------------
    def create_draft(
        self,
        *,
        title: str,
        category: str,
        priority: str,
        assignee_team: str,
        description: str,
        source_question: str,
        requester: str,
        reason: str = "direct_request",
    ) -> Dict[str, Any]:
        draft_id = "DR-" + uuid.uuid4().hex[:10]
        ts = now_iso()
        with self._lock, self._conn() as conn:
            conn.execute(
                """INSERT INTO ticket_drafts (draft_id, title, category, priority, assignee_team, description,
                   source_question, requester, reason, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (draft_id, title, category, priority, assignee_team, description, source_question, requester, reason, ts, ts),
            )
        return self.get_draft(draft_id)

    def get_draft(self, draft_id: str) -> Dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM ticket_drafts WHERE draft_id = ?", (draft_id,)).fetchone()
        if row is None:
            raise NotFound(f"草稿 {draft_id} 不存在")
        return dict(row)

    def _next_ticket_id(self, conn: sqlite3.Connection) -> str:
        year = datetime.now(_TZ).year
        name = f"ticket-{year}"
        row = conn.execute("SELECT value FROM counters WHERE name = ?", (name,)).fetchone()
        value = (row["value"] if row else 0) + 1
        conn.execute(
            "INSERT INTO counters (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value",
            (name, value),
        )
        return f"TK-{year}-{value:04d}"

    def confirm_draft(self, draft_id: str, actor: str, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """人工确认草稿 → 生成正式工单。只有 pending 状态的草稿可以确认。"""
        overrides = overrides or {}
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM ticket_drafts WHERE draft_id = ?", (draft_id,)).fetchone()
            if row is None:
                raise NotFound(f"草稿 {draft_id} 不存在")
            draft = dict(row)
            if draft["status"] != "pending":
                raise Conflict(f"草稿 {draft_id} 当前状态为 {draft['status']}，不能重复确认或提交已取消的草稿")
            fields = {k: draft[k] for k in ("title", "category", "priority", "description")}
            for k in ("title", "category", "priority", "description"):
                v = overrides.get(k)
                if isinstance(v, str) and v.strip():
                    fields[k] = v.strip()
            if fields["category"] not in CATEGORIES:
                raise ValueError(f"无效的分类：{fields['category']}")
            if fields["priority"] not in PRIORITIES:
                raise ValueError(f"无效的优先级：{fields['priority']}")
            assignee = TEAM_BY_CATEGORY[fields["category"]]
            if fields["category"] == draft["category"]:
                assignee = draft["assignee_team"]
            ticket_id = self._next_ticket_id(conn)
            ts = now_iso()
            conn.execute(
                """INSERT INTO tickets (id, title, category, priority, assignee_team, description, source_question,
                   requester, status, draft_id, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?)""",
                (
                    ticket_id,
                    fields["title"][:120],
                    fields["category"],
                    fields["priority"],
                    assignee,
                    fields["description"],
                    draft["source_question"],
                    draft["requester"],
                    draft_id,
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "UPDATE ticket_drafts SET status = 'confirmed', ticket_id = ?, updated_at = ? WHERE draft_id = ?",
                (ticket_id, ts, draft_id),
            )
        self.add_audit(
            actor,
            "ticket_confirmed",
            ticket_id,
            {"draft_id": draft_id, "title": fields["title"], "category": fields["category"],
             "priority": fields["priority"], "assignee_team": assignee,
             "edited": {k: v for k, v in fields.items() if v != draft[k]}},
        )
        return self.get_ticket(ticket_id)

    def cancel_draft(self, draft_id: str, actor: str) -> Dict[str, Any]:
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM ticket_drafts WHERE draft_id = ?", (draft_id,)).fetchone()
            if row is None:
                raise NotFound(f"草稿 {draft_id} 不存在")
            if row["status"] != "pending":
                raise Conflict(f"草稿 {draft_id} 当前状态为 {row['status']}，无法取消")
            conn.execute(
                "UPDATE ticket_drafts SET status = 'cancelled', updated_at = ? WHERE draft_id = ?", (now_iso(), draft_id)
            )
        self.add_audit(actor, "ticket_cancelled", draft_id, {"title": row["title"]})
        return self.get_draft(draft_id)

    def list_drafts(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM ticket_drafts"
        args: List[Any] = []
        if status:
            sql += " WHERE status = ?"
            args.append(status)
        sql += " ORDER BY created_at DESC"
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    # ---------------- 工单 ----------------
    def get_ticket(self, ticket_id: str) -> Dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if row is None:
            raise NotFound(f"工单 {ticket_id} 不存在")
        return dict(row)

    def list_tickets(
        self, status: Optional[str] = None, category: Optional[str] = None, priority: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        clauses, args = [], []
        for col, val in (("status", status), ("category", category), ("priority", priority)):
            if val:
                clauses.append(f"{col} = ?")
                args.append(val)
        sql = "SELECT * FROM tickets" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        sql += " ORDER BY created_at DESC, id DESC"
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def count_tickets(self) -> int:
        with self._conn() as conn:
            return int(conn.execute("SELECT COUNT(*) AS n FROM tickets").fetchone()["n"])

    def update_status(self, ticket_id: str, new_status: str, actor: str, note: str = "") -> Dict[str, Any]:
        if new_status not in TICKET_STATUSES:
            raise ValueError(f"无效的状态：{new_status}")
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise NotFound(f"工单 {ticket_id} 不存在")
            old = row["status"]
            if new_status == old:
                raise Conflict(f"工单 {ticket_id} 已经是 {new_status} 状态")
            if new_status not in ALLOWED_TRANSITIONS[old]:
                raise Conflict(f"不允许从 {old} 变更为 {new_status}")
            conn.execute(
                "UPDATE tickets SET status = ?, updated_at = ? WHERE id = ?", (new_status, now_iso(), ticket_id)
            )
        self.add_audit(actor, "ticket_status_updated", ticket_id, {"from": old, "to": new_status, "note": note})
        return self.get_ticket(ticket_id)
