"""OpsDesk-Bot 测试套件。运行：pytest -v"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.engine import REFUSAL_TEXT, OpsDeskEngine, classify_intent, extract_ticket_fields, validate_llm_answer  # noqa: E402
from kb.retriever import REFUSAL_THRESHOLD, Chunk, KnowledgeBase, content_terms, parse_markdown, tokenize  # noqa: E402
from tickets.store import Conflict, NotFound, TicketStore  # noqa: E402


@pytest.fixture()
def store(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    monkeypatch.setenv("OPSDESK_DB_PATH", str(db))
    return TicketStore(db)


@pytest.fixture()
def engine(store):
    return OpsDeskEngine(kb=KnowledgeBase(ROOT / "docs"), store=store)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("OPSDESK_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    import app.main as main

    main._engine = None
    with TestClient(main.app) as c:
        yield c
    main._engine = None


# ---------------- 知识库切分与检索 ----------------
def test_docs_parsed_into_sections():
    kb = KnowledgeBase(ROOT / "docs")
    docs = kb.list_docs()
    assert len(docs) == 5
    assert len(kb.chunks) >= 25
    for c in kb.chunks:
        assert isinstance(c, Chunk)
        assert c.line_start <= c.line_end
        assert c.section_title
        lines = (ROOT / "docs" / c.doc_name).read_text(encoding="utf-8").splitlines()
        assert "\n".join(lines[c.line_start - 1 : c.line_end]).strip() == c.content


def test_parse_markdown_tracks_line_numbers(tmp_path):
    p = tmp_path / "t.md"
    p.write_text("# 标题\n\n> 元信息\n\n## 1. 第一节\n\n- 内容 A\n- 内容 B\n\n## 2. 第二节\n\n内容 C\n", encoding="utf-8")
    chunks = parse_markdown(p)
    assert [c.section_title for c in chunks] == ["1. 第一节", "2. 第二节"]
    assert (chunks[0].line_start, chunks[0].line_end) == (7, 8)
    assert (chunks[1].line_start, chunks[1].line_end) == (12, 12)


def test_tokenizer_unigram_bigram_alnum():
    toks = tokenize("VPN 权限")
    assert "vpn" in toks and "权" in toks and "权限" in toks
    assert "vpn" in content_terms("VPN怎么申请")


@pytest.mark.parametrize(
    "question,doc,section_kw",
    [
        ("年假有几天", "01_请假与报销制度.md", "年假"),
        ("一线城市住宿标准", "01_请假与报销制度.md", "差旅"),
        ("VPN 怎么申请", "02_IT设备与账号申请.md", "VPN"),
        ("密码多久更换一次", "02_IT设备与账号申请.md", "密码"),
        ("危化品双人双锁", "03_实验室安全与试剂申购.md", "双人双锁"),
        ("废液可以倒进下水道吗", "03_实验室安全与试剂申购.md", "废液"),
        ("客户数据如何脱敏", "04_信息安全与数据合规.md", "脱敏"),
        ("试用期多久", "05_新员工入职指引.md", "试用期"),
    ],
)
def test_retrieval_top1(question, doc, section_kw):
    r = KnowledgeBase(ROOT / "docs").search(question)
    assert r.results, question
    top = r.results[0].chunk
    assert top.doc_name == doc
    assert section_kw in top.heading_path
    assert r.confidence >= REFUSAL_THRESHOLD


def test_matched_terms_present():
    r = KnowledgeBase(ROOT / "docs").search("年假有几天")
    assert "年假" in r.results[0].matched_terms


@pytest.mark.parametrize(
    "question",
    ["公司股票代码是多少", "老板的私人手机号是多少", "明年年终奖发几个月", "比特币报销标准", "今天天气怎么样", "五险一金缴纳比例"],
)
def test_out_of_scope_low_confidence(question):
    r = KnowledgeBase(ROOT / "docs").search(question)
    assert r.confidence < REFUSAL_THRESHOLD, (question, r.confidence)


def test_hot_reload_new_doc(tmp_path):
    docs = tmp_path / "docs"
    shutil.copytree(ROOT / "docs", docs)
    kb = KnowledgeBase(docs)
    before = len(kb.chunks)
    assert kb.search("公司健身房开放时间").confidence < REFUSAL_THRESHOLD
    time.sleep(0.01)
    (docs / "06_健身房使用规定.md").write_text(
        "# 健身房使用规定\n\n## 1. 开放时间\n\n- 公司健身房开放时间为工作日 7:00-22:00，需刷工牌进入。\n", encoding="utf-8"
    )
    r = kb.search("公司健身房开放时间")
    assert len(kb.chunks) > before
    assert r.results[0].chunk.doc_name == "06_健身房使用规定.md"
    assert r.confidence >= REFUSAL_THRESHOLD


# ---------------- 引擎：回答、出处、拒答 ----------------
def test_answer_with_accurate_citation(engine):
    res = engine.chat("一线城市普通员工出差住宿标准是多少？", "测试员")
    assert res["status"] == "answered"
    c = res["citations"][0]
    assert c["doc_name"] == "01_请假与报销制度.md"
    assert "差旅" in c["section_title"]
    lines = (ROOT / "docs" / c["doc_name"]).read_text(encoding="utf-8").splitlines()
    assert "\n".join(lines[c["line_start"] - 1 : c["line_end"]]).strip().replace("**", "") == c["snippet"]
    assert "450 元" in res["answer"]
    assert res["latency_ms"] >= 0


def test_refusal_offers_escalation(engine, store):
    """v0.2.1：普通提问被拒答时只给转人工入口，用户点了才生成草稿。"""
    res = engine.chat("公司股票代码是多少？", "测试员")
    assert res["status"] == "refused"
    assert REFUSAL_TEXT in res["answer"]
    assert res["citations"] == []
    assert res["draft"] is None and store.list_drafts() == []
    follow = engine.chat(res["escalation_message"], "测试员")
    assert follow["status"] == "ticket_draft" and follow["draft"]["status"] == "pending"
    assert follow["draft"]["title"] == "[其他] 公司股票代码是多少"
    assert store.count_tickets() == 0
    actions = [a["action"] for a in store.list_audit()]
    assert "kb_refusal" in actions and "ticket_drafted" in actions


def test_llm_citation_validation():
    assert validate_llm_answer("年假为 5 天 [1]", 2)
    assert not validate_llm_answer("年假为 5 天", 2)
    assert not validate_llm_answer("年假为 5 天 [3]", 2)
    assert not validate_llm_answer("INSUFFICIENT", 2)


# ---------------- 人工确认工单 ----------------
def test_intent_classification():
    assert classify_intent("帮我提个工单，打印机坏了") == "ticket"
    assert classify_intent("我的电脑坏了需要报修") == "ticket"
    assert classify_intent("申请开通 VPN 权限") == "ticket"
    assert classify_intent("VPN 怎么申请") == "kb"
    assert classify_intent("笔记本电脑使用几年后可以申请更换？") == "kb"


def test_ticket_field_extraction():
    f = extract_ticket_fields("实验室发现试剂泄漏需要紧急处理")
    assert (f["category"], f["priority"]) == ("实验室合规", "P1")
    f = extract_ticket_fields("申请开通 VPN 权限")
    assert (f["category"], f["priority"], f["assignee_team"]) == ("IT支持", "P3", "IT 服务台")
    f = extract_ticket_fields("我的电脑坏了需要报修")
    assert (f["category"], f["priority"]) == ("IT支持", "P2")


def test_draft_does_not_create_ticket_until_confirmed(engine, store):
    res = engine.chat("我的笔记本电脑坏了，需要报修", "张三")
    assert res["status"] == "ticket_draft"
    draft_id = res["draft"]["draft_id"]
    assert store.count_tickets() == 0
    assert store.get_draft(draft_id)["status"] == "pending"
    ticket = store.confirm_draft(draft_id, "张三")
    assert ticket["id"].startswith("TK-")
    assert ticket["status"] == "open"
    assert store.count_tickets() == 1
    assert store.get_draft(draft_id)["ticket_id"] == ticket["id"]
    with pytest.raises(Conflict):
        store.confirm_draft(draft_id, "张三")
    assert store.count_tickets() == 1


def test_confirm_with_user_edits(engine, store):
    res = engine.chat("帮我申请补办门禁卡", "李四")
    t = store.confirm_draft(res["draft"]["draft_id"], "李四", {"title": "补办门禁卡", "priority": "P2"})
    assert t["title"] == "补办门禁卡" and t["priority"] == "P2"


def test_cancel_draft_never_creates_ticket(engine, store):
    res = engine.chat("申请开通 VPN 权限", "王五")
    d = store.cancel_draft(res["draft"]["draft_id"], "王五")
    assert d["status"] == "cancelled"
    assert store.count_tickets() == 0
    with pytest.raises(Conflict):
        store.confirm_draft(d["draft_id"], "王五")
    assert store.count_tickets() == 0


def test_ticket_ids_increment(engine, store):
    ids = []
    for q in ["我的电脑坏了需要报修", "申请开通 VPN 权限"]:
        ids.append(store.confirm_draft(engine.chat(q)["draft"]["draft_id"], "x")["id"])
    assert ids[0].endswith("0001") and ids[1].endswith("0002")


def test_status_transitions(engine, store):
    t = store.confirm_draft(engine.chat("我的电脑坏了需要报修")["draft"]["draft_id"], "x")
    tid = t["id"]
    assert store.update_status(tid, "in_progress", "IT")["status"] == "in_progress"
    assert store.update_status(tid, "resolved", "IT")["status"] == "resolved"
    assert store.update_status(tid, "closed", "IT")["status"] == "closed"
    with pytest.raises(Conflict):
        store.update_status(tid, "open", "IT")
    with pytest.raises(ValueError):
        store.update_status(tid, "deleted", "IT")
    with pytest.raises(NotFound):
        store.update_status("TK-0000-9999", "closed", "IT")


def test_filters(engine, store):
    a = store.confirm_draft(engine.chat("我的电脑坏了需要报修")["draft"]["draft_id"], "x")
    store.confirm_draft(engine.chat("实验室发现试剂泄漏，需要紧急处理")["draft"]["draft_id"], "x")
    store.update_status(a["id"], "in_progress", "IT")
    assert [t["id"] for t in store.list_tickets(status="in_progress")] == [a["id"]]
    assert len(store.list_tickets(category="实验室合规")) == 1
    assert all(t["priority"] == "P1" for t in store.list_tickets(priority="P1"))


def test_audit_log_completeness(engine, store):
    engine.chat("年假有几天", "a")
    engine.chat("公司股票代码是多少", "a")
    d1 = engine.chat("我的电脑坏了需要报修", "a")["draft"]["draft_id"]
    d2 = engine.chat("申请开通 VPN 权限", "a")["draft"]["draft_id"]
    t = store.confirm_draft(d1, "a")
    store.cancel_draft(d2, "a")
    store.update_status(t["id"], "in_progress", "IT")
    actions = {a["action"] for a in store.list_audit(limit=100)}
    assert actions == {
        "kb_query",
        "kb_refusal",
        "ticket_drafted",
        "ticket_confirmed",
        "ticket_cancelled",
        "ticket_status_updated",
    }


# ---------------- FastAPI ----------------
def test_api_pages_and_health(client):
    r = client.get("/")
    assert r.status_code == 200 and "OpsDesk-Bot" in r.text and "确认提交工单" in r.text
    h = client.get("/api/health").json()
    assert h["status"] == "ok" and h["docs_loaded"] == 5 and h["llm_enabled"] is False
    d = client.get("/api/docs").json()
    assert len(d["docs"]) == 5 and d["total_chunks"] >= 25


def test_api_chat_flow(client):
    a = client.post("/api/chat", json={"message": "VPN 权限有效期多久？", "requester": "赵六"}).json()
    assert a["status"] == "answered" and a["citations"] and "latency_ms" in a
    r = client.post("/api/chat", json={"message": "老板的私人手机号是多少？", "requester": "赵六"}).json()
    assert r["status"] == "refused" and r["draft"] is None
    r = client.post("/api/chat", json={"message": r["escalation_message"], "requester": "赵六"}).json()
    assert r["draft"]
    t = client.post("/api/chat", json={"message": "实验室发现试剂泄漏，需要紧急处理", "requester": "赵六"}).json()
    assert t["status"] == "ticket_draft"
    assert t["draft"]["priority"] == "P1"
    assert client.get("/api/tickets").json()["count"] == 0

    draft_id = t["draft"]["draft_id"]
    ok = client.post(f"/api/tickets/drafts/{draft_id}/confirm", json={"actor": "赵六"})
    assert ok.status_code == 200
    ticket = ok.json()["ticket"]
    assert ticket["category"] == "实验室合规"
    assert client.post(f"/api/tickets/drafts/{draft_id}/confirm", json={}).status_code == 409

    cancel_id = r["draft"]["draft_id"]
    assert client.post(f"/api/tickets/drafts/{cancel_id}/cancel", json={}).status_code == 200
    assert client.post("/api/tickets/drafts/DR-notexist/cancel", json={}).status_code == 404
    assert client.get("/api/tickets").json()["count"] == 1

    tid = ticket["id"]
    assert client.patch(f"/api/tickets/{tid}/status", json={"status": "closed"}).status_code == 200
    assert client.patch(f"/api/tickets/{tid}/status", json={"status": "open"}).status_code == 409
    assert client.patch(f"/api/tickets/{tid}/status", json={"status": "weird"}).status_code == 422
    assert client.patch("/api/tickets/TK-0/status", json={"status": "closed"}).status_code == 404
    assert client.get("/api/tickets", params={"status": "closed"}).json()["count"] == 1
    assert client.get("/api/tickets", params={"status": "bad"}).status_code == 422
    assert client.get("/api/tickets", params={"category": "实验室合规", "priority": "P1"}).json()["count"] == 1

    logs = client.get("/api/audit").json()["logs"]
    actions = {l["action"] for l in logs}
    assert {"kb_query", "kb_refusal", "ticket_drafted", "ticket_confirmed", "ticket_cancelled", "ticket_status_updated"} <= actions


def test_api_eval_report(client):
    r = client.get("/api/eval-report")
    assert r.status_code == 200
    data = r.json()
    if (ROOT / "eval" / "eval_summary.json").exists():
        assert data["available"] is True and data["total_cases"] == 30


def test_eval_harness_runs():
    from eval.run_eval import run

    summary = run(write_outputs=False, verbose=False)
    assert summary["total_cases"] == 30
    m = summary["metrics"]
    assert m["answer_accuracy"] >= 0.9
    assert m["refusal_accuracy"] >= 0.9
    assert m["ticket_accuracy"] >= 0.9
    assert m["tickets_written_without_confirmation"] == 0
    cases = json.loads((ROOT / "eval" / "eval_cases.json").read_text(encoding="utf-8"))
    assert len(cases) == 30
