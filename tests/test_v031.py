"""v0.3.1：误答拦截、旧状态兜底、工单关联原对话、监听地址检查、评测审计。"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.engine import OpsDeskEngine  # noqa: E402
from kb.retriever import KnowledgeBase  # noqa: E402
from tickets.store import TicketStore  # noqa: E402

INIT, PW = "Init-Passw0rd-01", "Test-Passw0rd-99"
IT, HR = "IT 服务台", "人力资源部"


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    db = tmp_path_factory.mktemp("v031") / "e.db"
    return OpsDeskEngine(kb=KnowledgeBase(ROOT / "docs"), store=TicketStore(db), llm_provider=lambda: None)


# ---------------- S1 误答 ----------------
def test_maternity_leave_must_refuse(engine):
    r = engine.chat("产假可以休多久？")
    assert r["status"] == "refused", r
    assert r["citations"] == []
    for q in ("陪产假有几天？", "婚假有多少天", "丧假可以请几天？", "哺乳假怎么休", "探亲假有几天"):
        assert engine.chat(q)["status"] == "refused", q
    # 知识库里有的假别不受影响
    assert engine.chat("年假可以休多久？")["status"] == "answered"
    assert engine.chat("病假工资怎么算")["status"] == "answered"


def test_duration_question_without_duration_evidence_refuses(engine):
    kb = engine.kb
    # 事假章节写了天数；没有线索的文本用来验证会被拦下
    leave = next(c for c in kb.chunks if "2.2 事假" in (c.heading_path or ""))
    text = lambda c: c.content + " " + c.heading_path
    assert kb.missing_answer_signals("事假可以休多久？", text(leave)) == []
    assert kb.missing_answer_signals("事假可以休多久？", "欢迎使用本系统。") == ["duration"]
    assert kb.missing_answer_signals("补办要花多少钱？", "欢迎使用本系统。") == ["money"]
    assert kb.missing_answer_signals("请假由谁审批？", "欢迎使用本系统。") == ["approver"]
    # 端到端：问题类型核对不会误伤正常的时长问题
    assert engine.chat("报销审核通过后几天能到账？")["status"] == "answered"
    assert engine.chat("笔记本返厂维修最长需要多久？")["status"] == "answered"


def test_eval_scores_main_full_and_holdout_hr03(engine):
    from eval import run_eval as harness

    main = harness.run(verbose=False, write_outputs=False)
    hold = harness.run(harness.HOLDOUT_CASES_PATH, verbose=False, write_outputs=False)
    assert main["metrics"]["overall_passed"] == main["total_cases"] == 30
    assert hold["metrics"]["overall_passed"] >= 37
    hr03 = next(c for c in hold["cases"] if c["id"] == "HR03")
    assert hr03["passed"] and hr03["status"] == "refused"


# ---------------- S2 旧状态 ----------------
def _legacy_db(path):
    store = TicketStore(path)
    d = store.create_draft(title="旧草稿", category="IT支持", priority="P3", assignee_team=IT, description="d",
                           source_question="q", requester="alice")
    t = store.confirm_draft(d["draft_id"], "alice")
    d2 = store.create_draft(title="旧草稿2", category="IT支持", priority="P3", assignee_team=IT, description="d",
                            source_question="q2", requester="alice")
    conn = sqlite3.connect(path)
    conn.execute("UPDATE tickets SET status = '待处理' WHERE id = ?", (t["id"],))
    conn.execute("UPDATE ticket_drafts SET status = '待确认' WHERE draft_id = ?", (d2["draft_id"],))
    conn.execute("UPDATE ticket_drafts SET status = '已确认' WHERE draft_id = ?", (d["draft_id"],))
    conn.commit()
    conn.close()
    return t["id"], d["draft_id"], d2["draft_id"]


def test_migration_normalizes_chinese_statuses(tmp_path):
    path = tmp_path / "legacy.db"
    tid, d1, d2 = _legacy_db(path)
    store = TicketStore(path)  # 重新打开即执行迁移
    assert store.get_ticket(tid)["status"] == "open"
    assert store.get_draft(d1)["status"] == "confirmed"
    assert store.get_draft(d2)["status"] == "pending"
    assert store.update_status(tid, "in_progress", "it")["status"] == "in_progress"
    TicketStore(path)  # 再打开一次也不会出错


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSDESK_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.delenv("OPSDESK_AUTH_PROVIDER", raising=False)
    monkeypatch.delenv("OPSDESK_HOST", raising=False)
    import app.main as m
    from fastapi.testclient import TestClient

    m._engine = m._auth = None
    with TestClient(m.app) as c:
        yield c, m
    m._engine = m._auth = None


def test_unknown_status_returns_409_not_500(client):
    c, m = client
    sid = c.post("/api/sessions", json={}).json()["id"]
    d = c.post("/api/chat", json={"message": "我的笔记本电脑坏了，需要报修", "session_id": sid}).json()["draft"]
    tid = c.post("/api/tickets/confirm", json={"draft_id": d["draft_id"]}).json()["ticket"]["id"]
    store = m.get_engine().store
    conn = sqlite3.connect(store.db_path)
    conn.execute("UPDATE tickets SET status = '奇怪状态' WHERE id = ?", (tid,))
    conn.commit()
    conn.close()
    r = c.patch(f"/api/tickets/{tid}/status", json={"status": "in_progress"})
    assert r.status_code == 409, r.text
    assert "无法识别" in r.json()["detail"]


def test_chinese_status_migrated_on_startup(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    tid, _, _ = _legacy_db(path)
    monkeypatch.setenv("OPSDESK_DB_PATH", str(path))
    monkeypatch.delenv("OPSDESK_AUTH_PROVIDER", raising=False)
    import app.main as m
    from fastapi.testclient import TestClient

    m._engine = m._auth = None
    with TestClient(m.app) as c:
        assert c.get(f"/api/tickets/{tid}").json()["status"] == "open"
        assert c.patch(f"/api/tickets/{tid}/status", json={"status": "in_progress"}).status_code == 200
    m._engine = m._auth = None


# ---------------- B1 工单关联会话 ----------------
def test_draft_and_ticket_carry_session_id(client):
    c, _ = client
    sid = c.post("/api/sessions", json={}).json()["id"]
    d = c.post("/api/chat", json={"message": "我的笔记本电脑坏了，需要报修", "session_id": sid}).json()["draft"]
    assert d["session_id"] == sid
    t = c.post("/api/tickets/confirm", json={"draft_id": d["draft_id"]}).json()["ticket"]
    assert t["session_id"] == sid
    d2 = c.post("/api/chat", json={"message": "申请开通 VPN 权限"}).json()["draft"]
    assert d2["session_id"] == ""


def test_refusal_escalation_draft_carries_session_id(client):
    c, _ = client
    sid = c.post("/api/sessions", json={}).json()["id"]
    r = c.post("/api/chat", json={"message": "请转人工处理：产假可以休多久？", "session_id": sid}).json()
    if r.get("draft"):
        assert r["draft"]["session_id"] == sid


# ---------------- A2 监听地址 ----------------
def test_bind_guard(monkeypatch):
    import app.main as m

    monkeypatch.delenv("OPSDESK_AUTH_PROVIDER", raising=False)
    monkeypatch.delenv("OPSDESK_HOST", raising=False)
    m.check_bind_guard(argv=["uvicorn"], env_host="")
    for h in ("127.0.0.1", "localhost", "::1"):
        m.check_bind_guard(argv=["uvicorn", "--host", h], env_host="")
        m.check_bind_guard(argv=["uvicorn"], env_host=h)
    for argv, env in ((["uvicorn", "--host", "0.0.0.0"], ""), (["uvicorn", "--host=0.0.0.0"], ""),
                      (["uvicorn", "-h", "0.0.0.0"], ""), (["uvicorn"], "0.0.0.0"), (["uvicorn"], "192.168.1.5")):
        with pytest.raises(RuntimeError):
            m.check_bind_guard(argv=argv, env_host=env)
    m.check_bind_guard(argv=["pytest", "-h"], env_host="")  # -h 作为帮助选项时不当成地址
    monkeypatch.setenv("OPSDESK_AUTH_PROVIDER", "local")
    m.check_bind_guard(argv=["uvicorn", "--host", "0.0.0.0"], env_host="0.0.0.0")


def test_startup_refuses_non_loopback_without_login(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSDESK_DB_PATH", str(tmp_path / "g.db"))
    monkeypatch.delenv("OPSDESK_AUTH_PROVIDER", raising=False)
    monkeypatch.setenv("OPSDESK_HOST", "0.0.0.0")
    import app.main as m
    from fastapi.testclient import TestClient

    m._engine = m._auth = None
    with pytest.raises(RuntimeError):
        with TestClient(m.app):
            pass
    m._engine = m._auth = None


# ---------------- C2 评测审计 ----------------
def test_eval_run_is_audited(client):
    c, m = client
    r = c.post("/api/eval/run")
    assert r.status_code == 200, r.text
    logs = c.get("/api/audit?action=eval_run").json()["logs"]
    assert len(logs) == 1
    d = logs[0]["detail"]
    assert (d["main_passed"], d["main_total"]) == (30, 30)
    assert d["holdout_total"] == 41 and d["holdout_passed"] >= 37
    assert c.get("/api/audit/verify").json()["ok"] is True
