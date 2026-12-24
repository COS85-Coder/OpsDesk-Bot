"""v0.4.0：工单站内会话（回复闭环）、SLA、知识缺口报告、Prometheus 指标。

B1–B4 对应工单闭环，G1–G2 对应知识缺口，M1–M2 对应指标接口。
沿用 test_r1_auth 的登录/账号装置，所有用例都在启用本地登录的前提下跑。
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tickets.store import _TZ  # noqa: E402
from tests.test_r1_auth import INIT, PW, IT, HR, Api, env, main, new, admin, make, logs, chain_ok  # noqa: E402,F401
from tests.test_r1_auth import ticket as make_ticket  # noqa: E402


def reply(api, tid, body, internal=False):
    return api("POST", f"/api/tickets/{tid}/replies", json={"body": body, "internal": internal})


def thread(api, tid):
    r = api("GET", f"/api/tickets/{tid}/replies")
    assert r.status_code == 200, r.text
    return r.json()


# ---------------- B1 提交人与处理人在系统内对话 ----------------
def test_b1_requester_and_agent_talk_in_system(admin, make):
    alice = make("alice")
    t = make_ticket(alice)
    it_guy = make("itguy", "agent", IT)

    assert thread(alice, t["id"])["replies"] == []

    r1 = reply(alice, t["id"], "补充：报错是蓝屏，代码 0x0000007E。")
    assert r1.status_code == 201, r1.text
    assert r1.json()["reply"]["author_role"] == "employee"
    assert r1.json()["reply"]["internal"] is False

    r2 = reply(it_guy, t["id"], "已安排工程师上门，大概半小时到。")
    assert r2.status_code == 201, r2.text
    assert r2.json()["reply"]["author_role"] == "agent"

    # 双方都能看到完整会话，顺序按时间
    mine, theirs = thread(alice, t["id"]), thread(it_guy, t["id"])
    assert [x["body"] for x in mine["replies"]] == [x["body"] for x in theirs["replies"]]
    assert len(mine["replies"]) == 2
    assert mine["ticket"]["reply_count"] == 2
    # 处理人的外部回复才算「首次响应」
    assert mine["ticket"]["first_reply_at"]
    assert chain_ok(admin)["total"] > 0


def test_b2_internal_note_invisible_to_requester(make):
    alice = make("alice")
    t = make_ticket(alice)
    it_guy = make("itguy", "agent", IT)

    r = reply(it_guy, t["id"], "内部：这台机器序列号在召回名单里，先别修。", internal=True)
    assert r.status_code == 201, r.text
    assert r.json()["reply"]["internal"] is True

    requester_view = thread(alice, t["id"])
    assert requester_view["replies"] == []  # 提交人一条都看不到
    # 连「有几条内部备注」都不下发：否则等于告诉员工背后有人在写点什么
    assert "internal_count" not in requester_view["ticket"]
    assert requester_view["ticket"]["reply_count"] == 0
    assert requester_view["can_internal"] is False

    team_view = thread(it_guy, t["id"])
    assert len(team_view["replies"]) == 1
    assert team_view["replies"][0]["internal"] is True
    assert team_view["ticket"]["internal_count"] == 1

    # 内部备注不应被算成「已响应」
    assert requester_view["ticket"]["first_reply_at"] == ""

    # 提交人也不能伪造内部备注
    assert reply(alice, t["id"], "假装内部备注", internal=True).status_code == 403


def test_b3_cross_team_and_readonly_roles(make):
    alice = make("alice")
    bob = make("bob")
    t = make_ticket(alice)
    it_guy = make("itguy", "agent", IT)
    hr_guy = make("hrguy", "agent", HR)
    auditor = make("auditor1", "auditor")

    assert hr_guy("GET", f"/api/tickets/{t['id']}/replies").status_code == 404
    assert bob("GET", f"/api/tickets/{t['id']}/replies").status_code == 404
    assert bob("POST", f"/api/tickets/{t['id']}/replies", json={"body": "顶一下"}).status_code == 404
    assert reply(hr_guy, t["id"], "越权回复").status_code == 404

    # 审计员可读、不可写
    assert thread(auditor, t["id"])["replies"] == []
    assert reply(auditor, t["id"], "审计员不能回复").status_code == 403

    # 管理员可以回复任意工单
    assert reply(it_guy, t["id"], "正常回复").status_code == 201


def test_b4_requester_reply_reopens_resolved_ticket(admin, make):
    alice = make("alice")
    t = make_ticket(alice)
    it_guy = make("itguy", "agent", IT)

    assert it_guy("PATCH", f"/api/tickets/{t['id']}/status", json={"status": "in_progress"}).status_code == 200
    assert it_guy("PATCH", f"/api/tickets/{t['id']}/status", json={"status": "resolved"}).status_code == 200

    r = reply(alice, t["id"], "换了电源还是蓝屏，没好。")
    assert r.status_code == 201, r.text
    assert r.json()["reopened"] is True
    assert r.json()["ticket"]["status"] == "in_progress"

    reopened = logs(admin, "ticket_reopened")
    assert len(reopened) == 1 and reopened[0]["target_id"] == t["id"]

    # 关闭后只能新建工单
    assert it_guy("PATCH", f"/api/tickets/{t['id']}/status", json={"status": "closed"}).status_code == 200
    closed = reply(alice, t["id"], "又想起来了")
    assert closed.status_code == 409
    assert "重新提交" in closed.json()["detail"]


def test_b5_reply_validation(make):
    alice = make("alice")
    t = make_ticket(alice)
    assert reply(alice, t["id"], "   ").status_code == 422
    assert reply(alice, t["id"], "字" * 2001).status_code == 422
    assert alice("GET", "/api/tickets/TK-9999-9999/replies").status_code == 404


# ---------------- SLA 首次响应时限 ----------------
def test_b6_sla_deadline_and_overdue_flag(main, make):
    alice = make("alice")
    store = main.get_engine().store
    sid = alice("POST", "/api/sessions", json={}).json()["id"]
    d = store.create_draft(
        title="机房空调停机", category="IT支持", priority="P1", assignee_team=IT,
        description="机房温度报警。", source_question="机房温度报警怎么办",
        requester="alice", requester_id=alice.id, session_id=sid,
    )
    t = store.confirm_draft(d["draft_id"], "alice")
    assert t["priority"] == "P1"

    # P1 = 4 小时
    due = datetime.fromisoformat(t["sla_due_at"])
    created = datetime.fromisoformat(t["created_at"])
    assert due - created == timedelta(hours=4)

    def row():
        return next(x for x in alice("GET", "/api/tickets").json()["tickets"] if x["id"] == t["id"])

    assert row()["overdue"] is False

    # 把时限改到过去，模拟一直没人理
    with sqlite3.connect(str(store.db_path)) as conn:
        conn.execute("UPDATE tickets SET sla_due_at = ? WHERE id = ?",
                     ((datetime.now(_TZ) - timedelta(hours=1)).isoformat(timespec="seconds"), t["id"]))
    assert row()["overdue"] is True

    # 处理人一回复，超时标记消失
    it_guy = make("itguy", "agent", IT)
    assert reply(it_guy, t["id"], "已联系物业，空调在重启。").status_code == 201
    assert row()["overdue"] is False
    assert row()["first_reply_at"]


# ---------------- G1–G2 知识缺口报告 ----------------
GAP_QUESTIONS = ["团建经费怎么申请", "部门团建预算是多少", "团建可以带家属吗", "公司有没有健身房", "健身房开放时间"]


def test_g1_gaps_cluster_refused_questions(make):
    alice = make("alice")
    sid = alice("POST", "/api/sessions", json={}).json()["id"]
    statuses = []
    for q in GAP_QUESTIONS:
        r = alice("POST", "/api/chat", json={"message": q, "session_id": sid})
        assert r.status_code == 200, r.text
        statuses.append(r.json()["status"])
    assert statuses == ["refused"] * len(GAP_QUESTIONS), statuses

    admin_view = admin_gaps(make)
    assert admin_view["total"] == len(GAP_QUESTIONS)
    topics = {c["topic"]: c for c in admin_view["clusters"]}
    assert topics["团建"]["count"] == 3
    assert topics["健身"]["count"] == 2
    assert topics["团建"]["variants"] == 3
    assert len(topics["团建"]["samples"]) <= 3
    # 每条主题都给了「最接近的现有章节」字段（可能为 null，但不能缺键）
    assert all("closest" in c for c in admin_view["clusters"])
    assert len(admin_view["series"]) == 14


def admin_gaps(make):
    boss = make("boss", "admin")
    r = boss("GET", "/api/kb/gaps?days=30&limit=8")
    assert r.status_code == 200, r.text
    return r.json()


def test_g2_gaps_permissions_and_params(make):
    alice = make("alice")
    assert alice("GET", "/api/kb/gaps").status_code == 403
    auditor = make("auditor1", "auditor")
    assert auditor("GET", "/api/kb/gaps").status_code == 403
    boss = make("boss", "admin")
    assert boss("GET", "/api/kb/gaps?days=0").status_code == 422
    assert boss("GET", "/api/kb/gaps?days=400").status_code == 422
    empty = boss("GET", "/api/kb/gaps?days=7").json()
    assert empty["total"] == 0 and empty["clusters"] == []


# ---------------- M1–M2 Prometheus 指标 ----------------
def test_m1_metrics_requires_admin(make):
    alice = make("alice")
    assert alice("GET", "/metrics").status_code == 401
    boss = make("boss", "admin")
    r = boss("GET", "/metrics")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    body = r.text
    for metric in ("opsdesk_http_requests_total", "opsdesk_tickets", "opsdesk_audit_chain_ok",
                   "opsdesk_kb_chunks", "opsdesk_uptime_seconds"):
        assert metric in body, metric
    assert 'opsdesk_audit_chain_ok 1' in body


def test_m2_metrics_token_bypasses_login(main, new, monkeypatch):
    monkeypatch.setattr(main, "METRICS_TOKEN", "scrape-token-123")
    anon = new()
    assert anon("GET", "/metrics").status_code == 401
    assert anon("GET", "/metrics?token=wrong").status_code == 401
    ok = anon("GET", "/metrics?token=scrape-token-123")
    assert ok.status_code == 200 and "opsdesk_uptime_seconds" in ok.text
    assert anon("GET", "/metrics", headers={"x-metrics-token": "scrape-token-123"}).status_code == 200


# ---------------- 审计白名单 ----------------
def test_audit_actions_whitelisted():
    from tickets.store import AUDIT_ACTIONS

    assert "ticket_replied" in AUDIT_ACTIONS
    assert "ticket_reopened" in AUDIT_ACTIONS
