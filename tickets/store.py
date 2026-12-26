"""SQLite 持久化：工单草稿（人工确认）、正式工单、只追加的审计日志。

数据库路径默认 data/opsdesk.db，可用环境变量 OPSDESK_DB_PATH 覆盖（测试时指向临时库，互不干扰）。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import unicodedata
import uuid
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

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
    "session_deleted",
    "login_success",
    "login_failed",
    "logout",
    "password_changed",
    "user_created",
    "user_updated",
    "user_disabled",
    "role_changed",
    "identity_override_attempt",
    "eval_run",
    "ticket_context_viewed",
    "ticket_replied",
    "ticket_reopened",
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

TEAM_SEP = " / "
# 「人力资源部 / 行政部」表示两个部门共同受理，拆开后是可分配给处理人的部门
TEAMS = list(dict.fromkeys(part for team in TEAM_BY_CATEGORY.values() for part in team.split(TEAM_SEP)))

log = logging.getLogger("opsdesk")


def load_tz():
    """默认北京时间。Windows 版 Python 不带时区库，缺少 tzdata 时退回固定的 UTC+8，保证程序能启动。"""
    name = os.environ.get("OPSDESK_TZ", "Asia/Shanghai")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):  # 缺少时区数据，或名称无效
        log.warning("无法加载时区 %s，改用固定的 UTC+8", name)
        return timezone(timedelta(hours=8))


_TZ = load_tz()
GENESIS_HASH = "0" * 64


def now_iso() -> str:
    return datetime.now(_TZ).isoformat(timespec="seconds")


def normalize_question(text: str) -> str:
    """忽略大小写、全半角、空白和标点，用于判断是不是同一个问题。"""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).lower())


def audit_hash(prev_hash: str, created_at: str, actor: str, action: str, target_id: Optional[str], detail_json: str) -> str:
    raw = f"{prev_hash}|{created_at}|{actor}|{action}|{target_id or ''}|{detail_json}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def add_requester_id(conn: sqlite3.Connection, *tables: str) -> None:
    """v0.3 起用不可变的用户 ID 判断归属，显示名只用于展示。旧记录没有账号，留空。"""
    for table in tables:
        if "requester_id" not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN requester_id TEXT NOT NULL DEFAULT ''")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_requester_id ON {table} (requester_id)")


LEGACY_TICKET_STATUS = {"待处理": "open", "处理中": "in_progress", "已解决": "resolved", "已关闭": "closed"}
LEGACY_DRAFT_STATUS = {"待确认": "pending", "已确认": "confirmed", "已取消": "cancelled"}


def add_session_id(conn: sqlite3.Connection, *tables: str) -> None:
    """v0.3.1：草稿和工单记住来自哪个会话，处理人据此只读查看原对话。旧记录留空。"""
    for table in tables:
        if "session_id" not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_session_id ON tickets (session_id)")


def add_context_columns(conn: sqlite3.Connection) -> None:
    """v0.3.2：草稿记住可附带的原对话候选和默认勾选（JSON 整数列表）。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(ticket_drafts)")}
    for col in ("context_candidate_ids", "context_default_ids"):
        if col not in cols:
            conn.execute(f"ALTER TABLE ticket_drafts ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")


def add_ticket_sla_columns(conn: sqlite3.Connection) -> None:
    """v0.4.0：工单记录首次响应时限与首次回复时间。旧工单留空，不做回溯补算。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(tickets)")}
    for col in ("sla_due_at", "first_reply_at"):
        if col not in cols:
            conn.execute(f"ALTER TABLE tickets ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")


MAX_CONTEXT_MESSAGES = 20
MAX_CONTEXT_CHARS = 8000
CONTEXT_CANDIDATE_LIMIT = 12  # 最多 6 轮

# v0.4.0：工单首次响应时限（小时）。超过后为「已超时」，只做提示，不阻断任何操作。
SLA_HOURS = {"P1": 4, "P2": 8, "P3": 24}
MAX_REPLY_CHARS = 2000
FINISHED_STATUSES = ("resolved", "closed")


def parse_ids(raw: Any) -> List[int]:
    if not raw:
        return []
    try:
        vals = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [int(v) for v in vals] if isinstance(vals, list) else []


def normalize_legacy_statuses(conn: sqlite3.Connection) -> None:
    """v0.3.1：把旧数据里的中文状态改回英文状态码；无法识别的其他值不动，由状态变更接口返回 409。"""
    for table, mapping in (("tickets", LEGACY_TICKET_STATUS), ("ticket_drafts", LEGACY_DRAFT_STATUS)):
        for zh, en in mapping.items():
            conn.execute(f"UPDATE {table} SET status = ? WHERE status = ?", (en, zh))


def with_name(detail: Dict[str, Any], display_name: str) -> Dict[str, Any]:
    return {**detail, "display_name": display_name} if display_name else detail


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

    @contextlib.contextmanager
    def _conn(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        """成功提交、出错回滚，并且一定关闭：sqlite3 自带的 with 不会关闭连接，Windows 上会一直占用文件。

        write=True 先取得写锁，保证「先读后写」（哈希链、编号、状态检查）不会被其他进程插队。
        """
        conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous=NORMAL")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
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
                CREATE INDEX IF NOT EXISTS idx_tickets_status_created ON tickets (status, created_at);
                CREATE INDEX IF NOT EXISTS idx_tickets_category_priority ON tickets (category, priority);
                CREATE INDEX IF NOT EXISTS idx_audit_action_id ON audit_logs (action, id);
                CREATE INDEX IF NOT EXISTS idx_drafts_status_created ON ticket_drafts (status, created_at);
                CREATE TABLE IF NOT EXISTS ticket_context (
                    ticket_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL DEFAULT '',
                    shared_by TEXT NOT NULL DEFAULT '',
                    shared_by_name TEXT NOT NULL DEFAULT '',
                    shared_at TEXT NOT NULL,
                    total_count INTEGER NOT NULL DEFAULT 0,
                    omitted_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS ticket_context_messages (
                    ticket_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    msg_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (ticket_id, seq)
                );
                CREATE INDEX IF NOT EXISTS idx_ctx_msgs_ticket ON ticket_context_messages (ticket_id, seq);
                CREATE TABLE IF NOT EXISTS ticket_replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id TEXT NOT NULL,
                    author_id TEXT NOT NULL DEFAULT '',
                    author_name TEXT NOT NULL DEFAULT '',
                    author_role TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL,
                    internal INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_replies_ticket ON ticket_replies (ticket_id, id);
                """
            )
        with self._lock, self._conn(write=True) as conn:
            self._init_audit_chain(conn)
            add_requester_id(conn, "tickets", "ticket_drafts")
            add_session_id(conn, "tickets", "ticket_drafts")
            add_context_columns(conn)
            add_ticket_sla_columns(conn)
            # v0.5.0：场景包附加信息（游戏 UID / 区服 / 设备 / 订单号、缺失字段）。单独一张表，不改动原有表结构。
            conn.execute(
                """CREATE TABLE IF NOT EXISTS ticket_meta (
                    kind TEXT NOT NULL,
                    ref_id TEXT NOT NULL,
                    meta_json TEXT NOT NULL,
                    PRIMARY KEY (kind, ref_id)
                )"""
            )
            normalize_legacy_statuses(conn)

    @staticmethod
    def _init_audit_chain(conn: sqlite3.Connection) -> None:
        """旧库只在首次升级时补一次哈希。之后再出现没有哈希的行，一律视为异常写入，不会被自动「洗白」。"""
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(audit_logs)")}
        if "hash" not in columns:
            conn.execute("ALTER TABLE audit_logs ADD COLUMN prev_hash TEXT")
            conn.execute("ALTER TABLE audit_logs ADD COLUMN hash TEXT")
            prev = GENESIS_HASH
            for r in conn.execute("SELECT * FROM audit_logs ORDER BY id").fetchall():
                h = audit_hash(prev, r["timestamp"], r["actor"], r["action"], r["target_id"], r["detail_json"])
                conn.execute("UPDATE audit_logs SET prev_hash = ?, hash = ? WHERE id = ?", (prev, h, r["id"]))
                prev = h
        for op in ("UPDATE", "DELETE"):
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS audit_logs_no_{op.lower()} BEFORE {op} ON audit_logs "
                "BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only'); END"
            )

    # ---------------- 审计 ----------------
    def add_audit(self, actor: str, action: str, target_id: Optional[str], detail: Dict[str, Any]) -> int:
        if action not in AUDIT_ACTIONS:
            raise ValueError(f"unknown audit action: {action}")
        actor, detail_json = actor or "anonymous", json.dumps(detail, ensure_ascii=False)
        with self._lock, self._conn(write=True) as conn:
            last = conn.execute("SELECT hash FROM audit_logs ORDER BY id DESC LIMIT 1").fetchone()
            prev = (last["hash"] or GENESIS_HASH) if last else GENESIS_HASH
            ts = now_iso()
            cur = conn.execute(
                "INSERT INTO audit_logs (timestamp, actor, action, target_id, detail_json, prev_hash, hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ts, actor, action, target_id, detail_json, prev, audit_hash(prev, ts, actor, action, target_id, detail_json)),
            )
            return int(cur.lastrowid)

    def verify_audit_chain(self) -> Dict[str, Any]:
        """从头重算整条哈希链，返回第一处不一致。"""
        prev, total, last_id = GENESIS_HASH, 0, 0

        def broken(row_id: int, reason: str) -> Dict[str, Any]:
            return {"ok": False, "total": total, "broken_at": row_id, "reason": reason, "head": prev}

        with self._conn() as conn:
            conn.execute("BEGIN")  # 固定快照，避免校验途中有新记录写入
            for r in conn.execute("SELECT * FROM audit_logs ORDER BY id"):
                if r["prev_hash"] != prev:
                    return broken(r["id"], "与上一条记录衔接不上，中间可能有记录被删除或插入")
                if r["hash"] != audit_hash(prev, r["timestamp"], r["actor"], r["action"], r["target_id"], r["detail_json"]):
                    return broken(r["id"], "记录内容与哈希不一致，可能被修改")
                prev, last_id, total = r["hash"], r["id"], total + 1
            seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'audit_logs'").fetchone()
        if seq and seq["seq"] > last_id:
            return broken(last_id + 1, "末尾的记录可能被删除")
        return {"ok": True, "total": total, "broken_at": None, "reason": "", "head": prev}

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
        requester_id: str = "",
        session_id: str = "",
    ) -> Dict[str, Any]:
        draft_id = "DR-" + uuid.uuid4().hex[:10]
        ts = now_iso()
        with self._lock, self._conn() as conn:
            conn.execute(
                """INSERT INTO ticket_drafts (draft_id, title, category, priority, assignee_team, description,
                   source_question, requester, requester_id, reason, session_id, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (draft_id, title, category, priority, assignee_team, description, source_question, requester, requester_id,
                 reason, session_id or "", ts, ts),
            )
        return self.get_draft(draft_id)

    def find_recent_pending(
        self, requester: str, question: str, minutes: int, requester_id: str = "", session_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """同一提交人在最近几分钟内、对同一问题已有的待确认草稿。有账号时按用户 ID 判断，重名不会合并。

        v0.5.1：传入 session_id 时，只沿用同一会话的草稿，或没有会话（session_id 为空）的草稿；
        属于其他会话的草稿不跨会话沿用，避免两个会话的原对话快照混在一起。
        """
        who, args = ("requester_id = ?", (requester_id,)) if requester_id else ("requester = ? AND requester_id = ''", (requester,))
        key = normalize_question(question)
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM ticket_drafts WHERE status = 'pending' AND {who} ORDER BY rowid DESC LIMIT 200", args
            ).fetchall()
        for r in rows:
            if datetime.fromisoformat(r["created_at"]) >= cutoff and normalize_question(r["source_question"]) == key:
                if session_id is not None and (r["session_id"] or "") not in ("", session_id):
                    continue
                return dict(r)
        return None

    def get_drafts(self, draft_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """批量读取，返回 {draft_id: 草稿}；不存在的编号直接略过。"""
        ids = list(dict.fromkeys(draft_ids))
        out: Dict[str, Dict[str, Any]] = {}
        with self._conn() as conn:
            for i in range(0, len(ids), 500):
                part = ids[i : i + 500]
                marks = ",".join("?" * len(part))
                for r in conn.execute(f"SELECT * FROM ticket_drafts WHERE draft_id IN ({marks})", part):
                    out[r["draft_id"]] = dict(r)
        return out

    def get_draft(self, draft_id: str) -> Dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM ticket_drafts WHERE draft_id = ?", (draft_id,)).fetchone()
        if row is None:
            raise NotFound(f"草稿 {draft_id} 不存在")
        return dict(row)

    # ---------------- v0.3.2 工单原对话快照 ----------------
    def set_draft_context_candidates(self, draft_id: str, candidate_ids: List[int], default_ids: List[int]) -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                "UPDATE ticket_drafts SET context_candidate_ids = ?, context_default_ids = ? WHERE draft_id = ?",
                (json.dumps(list(candidate_ids)), json.dumps(list(default_ids)), draft_id),
            )

    def draft_context_candidates(self, draft: Dict[str, Any]) -> List[Dict[str, Any]]:
        """草稿可附带的原对话候选，selected 表示默认勾选。只返回仍属于该会话的消息。"""
        ids = parse_ids(draft.get("context_candidate_ids"))
        defaults = set(parse_ids(draft.get("context_default_ids")))
        if not ids or not draft.get("session_id"):
            return []
        marks = ",".join("?" * len(ids))
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT id, role, content, created_at FROM chat_messages WHERE session_id = ? AND id IN ({marks}) ORDER BY id",
                (draft["session_id"], *ids),
            ).fetchall()
        return [
            {"id": r["id"], "role": r["role"], "content": r["content"], "created_at": r["created_at"], "selected": r["id"] in defaults}
            for r in rows
        ]

    def _freeze_context(
        self, conn: sqlite3.Connection, draft: Dict[str, Any], ticket_id: str, selected: Optional[List[int]],
        shared_by: str, shared_by_name: str, ts: str,
    ) -> None:
        """在确认工单的同一个事务里校验并冻结要共享的对话。校验失败抛 ValueError，整个事务回滚。"""
        candidates = parse_ids(draft.get("context_candidate_ids"))
        defaults = parse_ids(draft.get("context_default_ids"))
        session_id = draft.get("session_id") or ""
        if not session_id and selected is None:
            # v0.5.1：草稿不属于任何会话时没有可附带的原对话，默认不附带，而不是拿默认勾选去校验
            chosen: List[int] = []
        else:
            chosen = defaults if selected is None else list(selected)
        ids = sorted(set(int(i) for i in chosen))
        rows_by_id: Dict[int, sqlite3.Row] = {}
        if candidates and session_id:
            marks = ",".join("?" * len(candidates))
            for r in conn.execute(
                f"SELECT id, role, content, created_at FROM chat_messages WHERE session_id = ? AND id IN ({marks})",
                (session_id, *candidates),
            ):
                rows_by_id[r["id"]] = r
        if ids:
            if len(ids) > MAX_CONTEXT_MESSAGES:
                raise ValueError(f"最多只能附带 {MAX_CONTEXT_MESSAGES} 条对话")
            allowed = set(candidates)
            for i in ids:
                if i not in allowed:
                    raise ValueError("原对话附件已失效，请取消附带对话后重试，或取消草稿重新提交")
                if i not in rows_by_id:
                    raise ValueError("原对话附件已失效，请取消附带对话后重试，或取消草稿重新提交")
            cutoff = max(r["created_at"] for r in rows_by_id.values())
            for i in ids:
                if rows_by_id[i]["created_at"] > cutoff:
                    raise ValueError("所选对话产生于这张草稿之后，不能附带，请重新勾选原对话")
            if sum(len(rows_by_id[i]["content"]) for i in ids) > MAX_CONTEXT_CHARS:
                raise ValueError(f"附带的对话总长度不能超过 {MAX_CONTEXT_CHARS} 字")
        total = len([c for c in candidates if c in rows_by_id]) if session_id else 0
        conn.execute(
            "INSERT INTO ticket_context (ticket_id, session_id, shared_by, shared_by_name, shared_at, total_count, omitted_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ticket_id, session_id, shared_by or "", shared_by_name or "", ts, total, total - len(ids)),
        )
        for seq, i in enumerate(ids, start=1):
            r = rows_by_id[i]
            conn.execute(
                "INSERT INTO ticket_context_messages (ticket_id, seq, msg_id, role, content, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (ticket_id, seq, r["id"], r["role"], r["content"], r["created_at"]),
            )

    def get_ticket_context(self, ticket_id: str) -> Optional[Dict[str, Any]]:
        """只读冻结的快照，不关联 chat_messages，删除原会话后仍然完整。"""
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM ticket_context WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if row is None:
                return None
            msgs = conn.execute(
                "SELECT msg_id, role, content, created_at FROM ticket_context_messages WHERE ticket_id = ? ORDER BY seq",
                (ticket_id,),
            ).fetchall()
        return {**dict(row), "messages": [dict(m) for m in msgs]}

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

    def confirm_draft(
        self, draft_id: str, actor: str, overrides: Optional[Dict[str, Any]] = None, actor_name: str = "",
        context_message_ids: Optional[List[int]] = None, shared_by: str = "", shared_by_name: str = "",
    ) -> Dict[str, Any]:
        """人工确认草稿 → 生成正式工单。只有 pending 状态的草稿可以确认。

        同一事务里冻结提交人勾选的原对话（v0.3.2）；校验失败时整笔回滚，不会留下工单。
        """
        overrides = overrides or {}
        with self._lock, self._conn(write=True) as conn:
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
            from bot.profiles import is_game, team_by_category

            allowed = CATEGORIES
            teams = TEAM_BY_CATEGORY
            if is_game():
                teams = team_by_category()
                allowed = list(teams)
            if fields["category"] not in allowed:
                raise ValueError(f"无效的分类：{fields['category']}")
            if fields["priority"] not in PRIORITIES:
                raise ValueError(f"无效的优先级：{fields['priority']}")
            assignee = teams[fields["category"]]
            if fields["category"] == draft["category"]:
                assignee = draft["assignee_team"]
            ticket_id = self._next_ticket_id(conn)
            ts = now_iso()
            sla_due = (datetime.fromisoformat(ts) + timedelta(hours=SLA_HOURS.get(fields["priority"], 24))).isoformat(
                timespec="seconds"
            )
            conn.execute(
                """INSERT INTO tickets (id, title, category, priority, assignee_team, description, source_question,
                   requester, requester_id, status, draft_id, session_id, created_at, updated_at, sla_due_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)""",
                (
                    ticket_id,
                    fields["title"][:120],
                    fields["category"],
                    fields["priority"],
                    assignee,
                    fields["description"],
                    draft["source_question"],
                    draft["requester"],
                    draft["requester_id"],
                    draft_id,
                    draft["session_id"],
                    ts,
                    ts,
                    sla_due,
                ),
            )
            conn.execute(
                "UPDATE ticket_drafts SET status = 'confirmed', ticket_id = ?, updated_at = ? WHERE draft_id = ?",
                (ticket_id, ts, draft_id),
            )
            meta_row = conn.execute(
                "SELECT meta_json FROM ticket_meta WHERE kind = 'draft' AND ref_id = ?", (draft_id,)
            ).fetchone()
            if meta_row is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO ticket_meta (kind, ref_id, meta_json) VALUES ('ticket', ?, ?)",
                    (ticket_id, meta_row["meta_json"]),
                )
            self._freeze_context(conn, draft, ticket_id, context_message_ids, shared_by or draft["requester_id"],
                                 shared_by_name or draft["requester"], ts)
        self.add_audit(
            actor,
            "ticket_confirmed",
            ticket_id,
            with_name({"draft_id": draft_id, "title": fields["title"], "category": fields["category"],
                       "priority": fields["priority"], "assignee_team": assignee,
                       "edited": {k: v for k, v in fields.items() if v != draft[k]}}, actor_name),
        )
        return self.get_ticket(ticket_id)

    def cancel_draft(self, draft_id: str, actor: str, actor_name: str = "") -> Dict[str, Any]:
        with self._lock, self._conn(write=True) as conn:
            row = conn.execute("SELECT * FROM ticket_drafts WHERE draft_id = ?", (draft_id,)).fetchone()
            if row is None:
                raise NotFound(f"草稿 {draft_id} 不存在")
            if row["status"] != "pending":
                raise Conflict(f"草稿 {draft_id} 当前状态为 {row['status']}，无法取消")
            conn.execute(
                "UPDATE ticket_drafts SET status = 'cancelled', updated_at = ? WHERE draft_id = ?", (now_iso(), draft_id)
            )
        self.add_audit(actor, "ticket_cancelled", draft_id, with_name({"title": row["title"]}, actor_name))
        return self.get_draft(draft_id)

    def list_drafts(self, status: Optional[str] = None, requester_id: Optional[str] = None) -> List[Dict[str, Any]]:
        clauses, args = [], []
        for col, val in (("status", status or None), ("requester_id", requester_id)):
            if val is not None:
                clauses.append(f"{col} = ?")
                args.append(val)
        sql = "SELECT * FROM ticket_drafts" + (" WHERE " + " AND ".join(clauses) if clauses else "")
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
        self, status: Optional[str] = None, category: Optional[str] = None, priority: Optional[str] = None,
        requester_id: Optional[str] = None, team: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """传入 requester_id 时只返回本人的工单；同时传入 team 时再加上该团队受理的工单。"""
        clauses, args = [], []
        if requester_id is not None:
            # 两端补上分隔符再查找，只匹配完整的部门名；共同受理的工单两个部门都能看到
            in_team = "instr(' / ' || assignee_team || ' / ', ' / ' || ? || ' / ') > 0"
            clauses.append(f"(requester_id = ? OR {in_team})" if team else "requester_id = ?")
            args.extend([requester_id, team] if team else [requester_id])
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

    def ticket_status_counts(self) -> Dict[str, int]:
        """按状态统计工单数，缺的状态补 0，方便直接画指标。"""
        with self._conn() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM tickets GROUP BY status").fetchall()
        out = {s: 0 for s in TICKET_STATUSES}
        for r in rows:
            out[r["status"]] = int(r["n"])
        return out

    def count_audit(self) -> int:
        with self._conn() as conn:
            return int(conn.execute("SELECT COUNT(*) AS n FROM audit_logs").fetchone()["n"])

    def update_status(
        self, ticket_id: str, new_status: str, actor: str, note: str = "", actor_name: str = ""
    ) -> Dict[str, Any]:
        if new_status not in TICKET_STATUSES:
            raise ValueError(f"无效的状态：{new_status}")
        with self._lock, self._conn(write=True) as conn:
            row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise NotFound(f"工单 {ticket_id} 不存在")
            old = row["status"]
            if old not in ALLOWED_TRANSITIONS:
                raise Conflict(f"工单状态 {old} 无法识别，请先执行数据迁移")
            if new_status == old:
                raise Conflict(f"工单 {ticket_id} 已经是 {new_status} 状态")
            if new_status not in ALLOWED_TRANSITIONS[old]:
                raise Conflict(f"不允许从 {old} 变更为 {new_status}")
            conn.execute(
                "UPDATE tickets SET status = ?, updated_at = ? WHERE id = ?", (new_status, now_iso(), ticket_id)
            )
        self.add_audit(
            actor, "ticket_status_updated", ticket_id, with_name({"from": old, "to": new_status, "note": note}, actor_name)
        )
        return self.get_ticket(ticket_id)

    # ---------------- v0.4.0 工单回复 ----------------
    def add_reply(
        self,
        ticket_id: str,
        *,
        author_id: str,
        author_name: str,
        author_role: str,
        body: str,
        internal: bool = False,
    ) -> Dict[str, Any]:
        """工单会话：提交人与受理团队在系统内沟通。

        提交人在「已解决」后回复会自动把工单重开为处理中；已关闭的工单只能新建。
        内部备注只在工单会话里可见，不改变工单状态，也不算作对提交人的首次响应。
        """
        text = (body or "").strip()
        if not text:
            raise ValueError("回复内容不能为空")
        if len(text) > MAX_REPLY_CHARS:
            raise ValueError(f"单条回复不能超过 {MAX_REPLY_CHARS} 字")
        ts = now_iso()
        reopened = False
        with self._lock, self._conn(write=True) as conn:
            row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise NotFound(f"工单 {ticket_id} 不存在")
            ticket = dict(row)
            if ticket["status"] == "closed":
                raise Conflict("工单已关闭，无法继续回复；如果问题又出现，请重新提交一张工单")
            # 单机模式没有登录账号（author_id 为空），所有回复都视为本机提交人自己
            is_requester = not author_id or (bool(ticket["requester_id"]) and author_id == ticket["requester_id"])
            if is_requester and ticket["status"] == "resolved":
                # 提交人反馈问题没解决：重开，不再要求受理团队先手动改状态
                conn.execute("UPDATE tickets SET status = 'in_progress', updated_at = ? WHERE id = ?", (ts, ticket_id))
                reopened = True
            values = [ts]
            sets = ["updated_at = ?"]
            if author_role in ("agent", "admin") and not internal and not ticket["first_reply_at"]:
                sets.append("first_reply_at = ?")
                values.append(ts)
            conn.execute(f"UPDATE tickets SET {', '.join(sets)} WHERE id = ?", (*values, ticket_id))
            cur = conn.execute(
                "INSERT INTO ticket_replies (ticket_id, author_id, author_name, author_role, body, internal, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ticket_id, author_id, author_name, author_role, text, 1 if internal else 0, ts),
            )
            reply_id = int(cur.lastrowid)
        self.add_audit(
            author_id or author_name, "ticket_replied", ticket_id,
            with_name({"reply_id": reply_id, "role": author_role, "internal": bool(internal), "chars": len(text),
                       "preview": text[:80]}, author_name),
        )
        if reopened:
            self.add_audit(
                author_id or author_name, "ticket_reopened", ticket_id,
                with_name({"from": "resolved", "to": "in_progress", "reason": "提交人回复，问题未解决"}, author_name),
            )
        return {
            "reply": {
                "id": reply_id, "ticket_id": ticket_id, "author_id": author_id, "author_name": author_name,
                "author_role": author_role, "body": text, "internal": bool(internal), "created_at": ts,
            },
            "ticket": self.get_ticket(ticket_id),
            "reopened": reopened,
        }

    def list_replies(self, ticket_id: str, include_internal: bool = True) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM ticket_replies WHERE ticket_id = ?"
        if not include_internal:
            sql += " AND internal = 0"
        sql += " ORDER BY id"
        with self._conn() as conn:
            rows = conn.execute(sql, (ticket_id,)).fetchall()
        return [{**dict(r), "internal": bool(r["internal"])} for r in rows]

    def reply_stats(self, ticket_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """列表页用的轻量统计：外部回复条数、内部备注条数、最后一条外部回复时间。"""
        ids = [t for t in dict.fromkeys(ticket_ids) if t]
        out: Dict[str, Dict[str, Any]] = {}
        with self._conn() as conn:
            for i in range(0, len(ids), 400):
                part = ids[i : i + 400]
                marks = ",".join("?" * len(part))
                for r in conn.execute(
                    f"SELECT ticket_id, internal, COUNT(*) AS n, MAX(created_at) AS last_at FROM ticket_replies "
                    f"WHERE ticket_id IN ({marks}) GROUP BY ticket_id, internal",
                    part,
                ):
                    d = out.setdefault(r["ticket_id"], {"count": 0, "internal": 0, "last_at": ""})
                    if r["internal"]:
                        d["internal"] += int(r["n"])
                    else:
                        d["count"] += int(r["n"])
                        d["last_at"] = max(d["last_at"], r["last_at"] or "")
        return out

    def list_audit_since(self, action: str, since_iso: str, limit: int = 5000) -> List[Dict[str, Any]]:
        """按动作和时间窗读审计记录（知识缺口报告用）。只读，不写任何东西。"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, timestamp, actor, action, target_id, detail_json FROM audit_logs "
                "WHERE action = ? AND timestamp >= ? ORDER BY id DESC LIMIT ?",
                (action, since_iso, max(1, min(limit, 20000))),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["detail"] = json.loads(d.pop("detail_json"))
            except json.JSONDecodeError:
                d["detail"] = {}
            out.append(d)
        return out



# ---------------- v0.5.0 场景包附加信息 ----------------
def _set_meta(self, kind: str, ref_id: str, meta: Dict[str, Any]) -> None:
    with self._lock, self._conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO ticket_meta (kind, ref_id, meta_json) VALUES (?, ?, ?)",
            (kind, ref_id, json.dumps(meta, ensure_ascii=False)),
        )


def _get_meta(self, kind: str, ref_id: str) -> Optional[Dict[str, Any]]:
    with self._conn() as conn:
        row = conn.execute("SELECT meta_json FROM ticket_meta WHERE kind = ? AND ref_id = ?", (kind, ref_id)).fetchone()
    return json.loads(row["meta_json"]) if row else None


def _get_meta_many(self, kind: str, ref_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    ids = list(dict.fromkeys(ref_ids))
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    with self._conn() as conn:
        rows = conn.execute(
            f"SELECT ref_id, meta_json FROM ticket_meta WHERE kind = ? AND ref_id IN ({marks})", (kind, *ids)
        ).fetchall()
    return {r["ref_id"]: json.loads(r["meta_json"]) for r in rows}


TicketStore.set_meta = _set_meta
TicketStore.get_meta = _get_meta
TicketStore.get_meta_many = _get_meta_many


# ---------------- v0.5.1 草稿会话补绑 ----------------
def _bind_draft_session(self, draft_id: str, session_id: str) -> bool:
    """没有会话时创建的待确认草稿，后来在某个会话里被沿用：把它绑定到该会话，之后才能附带该会话的原对话。"""
    if not session_id:
        return False
    with self._lock, self._conn(write=True) as conn:
        cur = conn.execute(
            "UPDATE ticket_drafts SET session_id = ?, updated_at = ? WHERE draft_id = ? AND session_id = '' AND status = 'pending'",
            (session_id, now_iso(), draft_id),
        )
        return cur.rowcount > 0


TicketStore.bind_draft_session = _bind_draft_session
