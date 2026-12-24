"""多轮会话与应用设置的 SQLite 持久化（与工单共用同一个数据库文件）。"""
from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List, Optional

from tickets.store import NotFound, TicketStore, add_requester_id, now_iso


class SessionStore:
    def __init__(self, base: TicketStore):
        self.base = base
        with base._lock, base._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS chat_sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    payload_json TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages (session_id, id);
                """
            )

        with base._lock, base._conn(write=True) as conn:
            add_requester_id(conn, "chat_sessions")

    def create(self, title: Optional[str] = None, requester_id: str = "") -> Dict[str, Any]:
        sid = "S-" + uuid.uuid4().hex[:12]
        ts = now_iso()
        with self.base._lock, self.base._conn() as conn:
            conn.execute(
                "INSERT INTO chat_sessions (id, title, requester_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (sid, (title or "").strip()[:60] or "新会话", requester_id, ts, ts),
            )
        return self.get(sid)

    def get(self, session_id: str) -> Dict[str, Any]:
        with self.base._conn() as conn:
            row = conn.execute(
                "SELECT s.*, (SELECT COUNT(*) FROM chat_messages m WHERE m.session_id = s.id) AS message_count "
                "FROM chat_sessions s WHERE s.id = ?", (session_id,)
            ).fetchone()
        if row is None:
            raise NotFound(f"会话 {session_id} 不存在")
        return dict(row)

    def list(self, limit: int = 50, owners: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """owners 为 None 时返回全部；否则只返回这些用户 ID 名下的会话。"""
        where = "" if owners is None else f"WHERE s.requester_id IN ({','.join('?' * len(owners))}) "
        with self.base._conn() as conn:
            rows = conn.execute(
                "SELECT s.*, (SELECT COUNT(*) FROM chat_messages m WHERE m.session_id = s.id) AS message_count "
                f"FROM chat_sessions s {where}ORDER BY s.updated_at DESC, s.rowid DESC LIMIT ?", (*(owners or []), limit)
            ).fetchall()
        return [dict(r) for r in rows]

    def delete(self, session_id: str) -> None:
        self.get(session_id)
        with self.base._lock, self.base._conn() as conn:
            conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM chat_sessions WHERE id = ?", (session_id,))

    def add_turn(self, session_id: str, question: str, payload: Dict[str, Any]) -> int:
        """一问一答在同一个事务里写入，避免出现只有提问没有回答的半截记录。"""
        ts = now_iso()
        with self.base._lock, self.base._conn() as conn:
            row = conn.execute("SELECT title FROM chat_sessions WHERE id = ?", (session_id,)).fetchone()
            if row is None:
                raise NotFound(f"会话 {session_id} 不存在")
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, created_at) VALUES (?, 'user', ?, ?)",
                (session_id, question, ts),
            )
            cur = conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, payload_json, created_at) VALUES (?, 'assistant', ?, ?, ?)",
                (session_id, payload.get("answer", ""), json.dumps(payload, ensure_ascii=False), ts),
            )
            title = question.strip()[:30] if row["title"] == "新会话" else row["title"]
            conn.execute("UPDATE chat_sessions SET title = ?, updated_at = ? WHERE id = ?", (title, ts, session_id))
            return int(cur.lastrowid)

    def messages(self, session_id: str) -> List[Dict[str, Any]]:
        self.get(session_id)
        with self.base._conn() as conn:
            rows = conn.execute("SELECT * FROM chat_messages WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()
        return self._rows(rows)

    def last_payload(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self.base._conn() as conn:
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE session_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return self._rows([row])[0]["payload"] if row else None

    def _rows(self, rows) -> List[Dict[str, Any]]:
        out = []
        for r in rows:
            d = dict(r)
            raw = d.pop("payload_json")
            d["payload"] = json.loads(raw) if raw else None
            out.append(d)
        # 草稿可能在之后被确认 / 取消，这里一次性换成数据库中的最新状态
        payloads = [d["payload"] for d in out if d["payload"]]
        drafts = self.base.get_drafts(p["draft"]["draft_id"] for p in payloads if p.get("draft"))
        for d in out:
            p = d["payload"]
            if not p:
                continue
            if p.get("draft"):
                p["draft"] = p["ticket_draft"] = drafts.get(p["draft"]["draft_id"], p["draft"])
            p["message_id"] = d["id"]
        return out
