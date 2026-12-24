"""v0.3.2：工单原对话冻结快照。A1–A9 对应验收条件。"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.test_r1_auth import INIT, PW, IT, HR, Api, env, main, new, admin, make, logs, chain_ok  # noqa: E402,F401


def session(api):
    return api("POST", "/api/sessions", json={}).json()["id"]


def say(api, sid, message):
    r = api("POST", "/api/chat", json={"message": message, "session_id": sid})
    assert r.status_code == 200, r.text
    return r.json()


def confirm(api, draft_id, **extra):
    return api("POST", "/api/tickets/confirm", json={"draft_id": draft_id, **extra})


def msg_ids(api, sid):
    return [m["id"] for m in api("GET", f"/api/sessions/{sid}").json()["messages"]]


def two_team_session(a):
    """同一会话：先问年假，再报修电脑（IT 工单），再说申请在职证明（人事工单）。"""
    sid = session(a)
    say(a, sid, "年假有几天？")
    d_it = say(a, sid, "我的笔记本电脑坏了，需要报修")["draft"]
    t_it = confirm(a, d_it["draft_id"]).json()["ticket"]
    d_hr = say(a, sid, "申请办理在职证明")["draft"]
    t_hr = confirm(a, d_hr["draft_id"]).json()["ticket"]
    assert t_it["assignee_team"] == IT and "人力资源部" in t_hr["assignee_team"], (t_it, t_hr)
    return sid, t_it, t_hr


def test_a1_same_session_two_tickets_are_isolated(make):
    a = make("alice")
    sid, t_it, t_hr = two_team_session(a)
    it_guy, hr_guy = make("itguy", "agent", IT), make("hrguy", "agent", HR)
    assert hr_guy("GET", f"/api/tickets/{t_it['id']}/context").status_code == 404
    assert it_guy("GET", f"/api/tickets/{t_hr['id']}/context").status_code == 404
    hr = hr_guy("GET", f"/api/tickets/{t_hr['id']}/context")
    it = it_guy("GET", f"/api/tickets/{t_it['id']}/context")
    assert hr.status_code == 200 and it.status_code == 200
    hr_text = " ".join(m["content"] for m in hr.json()["messages"])
    it_text = " ".join(m["content"] for m in it.json()["messages"])
    assert "在职证明" in hr_text and "笔记本电脑" not in hr_text and "年假有几天" not in hr_text
    assert "笔记本电脑" in it_text and "在职证明" not in it_text and "年假有几天" not in it_text


def test_a2_agent_cannot_read_other_sessions(admin, make):
    a = make("alice")
    sid, t_it, _ = two_team_session(a)
    it_guy = make("itguy", "agent", IT)
    assert it_guy("GET", f"/api/sessions/{sid}").status_code == 404
    assert admin("GET", f"/api/sessions/{sid}").status_code == 200
    assert a("GET", f"/api/sessions/{sid}").status_code == 200


def test_a3_confirm_with_empty_list_shares_nothing(make):
    a = make("alice")
    sid = session(a)
    d = say(a, sid, "我的笔记本电脑坏了，需要报修")["draft"]
    assert [c["selected"] for c in d["context_candidates"]] == [True, True]
    t = confirm(a, d["draft_id"], context_message_ids=[]).json()["ticket"]
    agent = make("itguy", "agent", IT)
    ctx = agent("GET", f"/api/tickets/{t['id']}/context")
    assert ctx.status_code == 200
    body = ctx.json()
    assert body["messages"] == [] and body["total_count"] == 2 and body["omitted_count"] == body["total_count"]
    got = agent("GET", f"/api/tickets/{t['id']}").json()
    assert got["title"] == t["title"] and got["description"] == t["description"]


def test_a4_later_messages_never_appear(make):
    a = make("alice")
    sid = session(a)
    d = say(a, sid, "我的笔记本电脑坏了，需要报修")["draft"]
    t = confirm(a, d["draft_id"], context_message_ids=[c["id"] for c in d["context_candidates"]]).json()["ticket"]
    say(a, sid, "我的工资条为什么比上月少")
    agent = make("itguy", "agent", IT)
    for _ in range(3):
        text = " ".join(m["content"] for m in agent("GET", f"/api/tickets/{t['id']}/context").json()["messages"])
        assert "工资条" not in text and "笔记本电脑" in text


def test_a5_snapshot_survives_session_delete(make):
    a = make("alice")
    sid = session(a)
    say(a, sid, "年假有几天？")
    d = say(a, sid, "我的笔记本电脑坏了，需要报修")["draft"]
    ids = [c["id"] for c in d["context_candidates"]]
    before = [m for m in a("GET", f"/api/sessions/{sid}").json()["messages"] if m["id"] in ids]
    t = confirm(a, d["draft_id"], context_message_ids=ids).json()["ticket"]
    assert a("DELETE", f"/api/sessions/{sid}?confirm=true").status_code == 200
    agent = make("itguy", "agent", IT)
    r = agent("GET", f"/api/tickets/{t['id']}/context")
    assert r.status_code == 200
    got = r.json()["messages"]
    assert [(m["id"], m["role"], m["content"], m["created_at"]) for m in got] == \
        [(m["id"], m["role"], m["content"], m["created_at"]) for m in before]
    assert len(got) == 4


def test_a6_closed_ticket_blocks_agent(admin, make):
    a = make("alice")
    sid = session(a)
    d = say(a, sid, "我的笔记本电脑坏了，需要报修")["draft"]
    t = confirm(a, d["draft_id"]).json()["ticket"]
    agent = make("itguy", "agent", IT)
    assert agent("PATCH", f"/api/tickets/{t['id']}/status", json={"status": "closed"}).status_code == 200
    r = agent("GET", f"/api/tickets/{t['id']}/context")
    assert r.status_code == 403 and "工单已关闭" in r.json()["detail"]
    assert admin("GET", f"/api/tickets/{t['id']}/context").status_code == 200
    assert a("GET", f"/api/tickets/{t['id']}/context").status_code == 200


def test_a7_reads_are_audited(admin, make):
    a = make("alice")
    sid = session(a)
    d = say(a, sid, "我的笔记本电脑坏了，需要报修")["draft"]
    t = confirm(a, d["draft_id"]).json()["ticket"]
    agent = make("itguy", "agent", IT)
    before = len(logs(admin, "ticket_context_viewed"))
    assert agent("GET", f"/api/tickets/{t['id']}/context").status_code == 200
    assert a("GET", f"/api/tickets/{t['id']}/context").status_code == 200
    rows = logs(admin, "ticket_context_viewed")
    assert len(rows) == before + 2
    assert rows[0]["target_id"] == t["id"] and rows[0]["detail"]["viewer_id"] == a.id
    assert rows[0]["detail"]["shown"] == 2
    chain_ok(admin)


def test_a8_invalid_selection_is_422_and_creates_no_ticket(make, main):
    a = make("alice")
    store = main.get_engine().store

    def count():
        return store.count_tickets()

    sid = session(a)
    say(a, sid, "年假有几天？")
    d = say(a, sid, "我的笔记本电脑坏了，需要报修")["draft"]
    cands = [c["id"] for c in d["context_candidates"]]
    other = session(a)
    say(a, other, "我的笔记本电脑坏了，需要报修")
    other_ids = msg_ids(a, other)
    cases = {
        "other-session": [other_ids[0]],
        "too-many": list(range(1000, 1021)),
    }
    for name, ids in cases.items():
        n = count()
        r = confirm(a, d["draft_id"], context_message_ids=ids)
        assert r.status_code == 422, (name, r.status_code, r.text)
        assert count() == n, name
        assert store.get_draft(d["draft_id"])["status"] == "pending"

    # 草稿之后产生的消息
    say(a, sid, "我的工资条为什么比上月少")
    later = [i for i in msg_ids(a, sid) if i not in cands]
    n = count()
    r = confirm(a, d["draft_id"], context_message_ids=[later[-1]])
    assert r.status_code == 422 and count() == n

    # 非候选：会话里早于候选窗口的消息（候选最多 12 条）
    assert confirm(a, d["draft_id"], context_message_ids=[]).status_code == 200  # 先确认，避免下一张草稿沿用它
    sid2 = session(a)
    for i in range(7):
        say(a, sid2, "我的工资条为什么比上月少？")
    d2 = say(a, sid2, "我的笔记本电脑坏了，需要报修")["draft"]
    cand2 = [c["id"] for c in d2["context_candidates"]]
    assert len(cand2) == 12
    early = [i for i in msg_ids(a, sid2) if i not in cand2]
    assert early
    n = count()
    r = confirm(a, d2["draft_id"], context_message_ids=[early[0]])
    assert r.status_code == 422 and count() == n

    # 超过 8000 字
    conn = sqlite3.connect(store.db_path)
    conn.execute("UPDATE chat_messages SET content = ? WHERE id = ?", ("长" * 8001, cand2[-1]))
    conn.commit()
    conn.close()
    n = count()
    r = confirm(a, d2["draft_id"], context_message_ids=[cand2[-1]])
    assert r.status_code == 422 and count() == n
    # 合法确认仍然成功
    assert confirm(a, d2["draft_id"], context_message_ids=[cand2[0]]).status_code == 200


def test_a9_legacy_upgrade_and_unshared_ticket(tmp_path, monkeypatch):
    """模拟 v0.3.1 数据库：没有快照表，也没有候选列；里面有一张带 session_id 的旧工单。"""
    from tickets.store import TicketStore

    path = tmp_path / "auth.db"
    store = TicketStore(path)
    d = store.create_draft(title="旧工单", category="IT支持", priority="P2", assignee_team=IT, description="描述",
                           source_question="电脑坏了", requester="alice", session_id="S-OLD")
    t = store.confirm_draft(d["draft_id"], "alice")
    conn = sqlite3.connect(path)
    conn.executescript("""
        DROP TABLE ticket_context_messages;
        DROP TABLE ticket_context;
        ALTER TABLE ticket_drafts DROP COLUMN context_candidate_ids;
        ALTER TABLE ticket_drafts DROP COLUMN context_default_ids;
    """)
    conn.commit()
    conn.close()

    monkeypatch.setenv("OPSDESK_DB_PATH", str(path))
    import app.main as m
    from fastapi.testclient import TestClient

    m._engine = m._auth = None
    with TestClient(m.app) as c:
        api = Api(m)
        assert api.login("admin", INIT).status_code == 200
        assert api("POST", "/api/auth/change-password", json={"old_password": INIT, "new_password": PW}).status_code == 200
        r = api("POST", "/api/users", json={"username": "itguy", "display_name": "itguy", "department": IT,
                                            "role": "agent", "password": INIT})
        assert r.status_code == 201, r.text
        agent = Api(m)
        assert agent.login("itguy", INIT).status_code == 200
        assert agent("POST", "/api/auth/change-password", json={"old_password": INIT, "new_password": PW}).status_code == 200
        for who in (api, agent):
            res = who("GET", f"/api/tickets/{t['id']}/context")
            assert res.status_code == 404, res.text
            assert res.json()["detail"] == "该工单未共享对话"
    m._engine = m._auth = None
    conn = sqlite3.connect(path)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ticket_drafts)")}
    conn.close()
    assert {"ticket_context", "ticket_context_messages"} <= names
    assert {"context_candidate_ids", "context_default_ids"} <= cols
    TicketStore(path)  # 再打开一次不出错
