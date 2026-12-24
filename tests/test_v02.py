"""v0.2 新增能力测试：流式输出、多轮会话、文档上传、设置与 Webhook。"""
from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bot.engine as engine_mod  # noqa: E402
import kb.ingest as ingest  # noqa: E402
import notify.webhook as webhook  # noqa: E402
from bot.engine import REFUSAL_TEXT, OpsDeskEngine  # noqa: E402
from bot.llm import LLMConfig  # noqa: E402
from kb.ingest import IngestError, parse_plain_lines, sanitize_filename  # noqa: E402
from kb.retriever import KnowledgeBase  # noqa: E402
from tickets.settings import mask_secret, mask_url  # noqa: E402
from tickets.store import TicketStore  # noqa: E402

FEISHU_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/abcdef-123456-token"
WECOM_URL = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdef-123456-token"
KEY = "sk-test-abcdefghijkl9876"


@pytest.fixture(autouse=True)
def no_env_llm(monkeypatch):
    for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("OPSDESK_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.delenv("OPSDESK_UPLOADS_DIR", raising=False)
    import app.main as main

    monkeypatch.setattr(main, "STREAM_DELAY", 0)
    main._engine = None
    with TestClient(main.app) as c:
        c.uploads = tmp_path / "uploads"
        yield c
    main._engine = None


@pytest.fixture()
def engine(tmp_path):
    return OpsDeskEngine(kb=KnowledgeBase(ROOT / "docs"), store=TicketStore(tmp_path / "e.db"))


def make_pdf(lines) -> bytes:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for page in lines:
        c.setFont("STSong-Light", 12)
        y = 780
        for line in page:
            c.drawString(60, y, line)
            y -= 24
        c.showPage()
    c.save()
    return buf.getvalue()


def sse(client, **body):
    with client.stream("POST", "/api/chat/stream", json=body) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        text = "".join(r.iter_text())
    out = []
    for block in text.strip().split("\n\n"):
        ev, data = block.split("\n", 1)
        out.append((ev.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return out


# ---------------- 流式输出 ----------------
@pytest.mark.parametrize(
    "question,status,decision",
    [("VPN 权限有效期多久？", "answered", "answer"), ("公司股票代码是多少？", "refused", "refuse"),
     ("我的电脑坏了需要报修", "ticket_draft", "ticket_draft")],
)
def test_stream_event_sequence(client, question, status, decision):
    events = sse(client, message=question)
    names = [e for e, _ in events]
    assert re.fullmatch(r"(trace,){4}(delta,)+final,done", ",".join(names))
    steps = [d for e, d in events if e == "trace"]
    assert [s["key"] for s in steps] == ["intent", "retrieval", "decision", "timing"]
    assert [s["step"] for s in steps] == [1, 2, 3, 4]
    assert steps[2]["detail"]["decision"] == decision
    final = events[-2][1]
    assert final["status"] == status
    assert "".join(d["text"] for e, d in events if e == "delta") == final["answer"]
    assert final["trace"] == steps
    assert final["ticket_draft"] == final["draft"]
    assert client.get("/api/tickets").json()["count"] == 0


def test_stream_trace_exposes_scores_and_candidates(client):
    final = sse(client, message="一线城市普通员工住宿标准是多少？")[-2][1]
    d = final["trace"][1]["detail"]
    assert d["confidence"] == final["confidence"] >= d["threshold"]
    assert 1 <= len(d["candidates"]) <= 3
    assert d["top_score"] == d["candidates"][0]["score"]
    assert d["candidates"][0]["chunk_id"] == final["citations"][0]["chunk_id"]
    assert d["candidates"][0]["cited"] is True


def test_stream_matches_plain_chat(client):
    q = "发票丢了还能报销吗？需要什么材料？"
    a = client.post("/api/chat", json={"message": q}).json()
    b = sse(client, message=q)[-2][1]
    for k in ("status", "answer", "citations", "confidence"):
        assert a[k] == b[k]


def test_stream_error_is_reported_and_terminated(client, monkeypatch):
    import app.main as main

    def boom(*a, **k):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(main.get_engine().kb, "search", boom)
    events = sse(client, message="年假有几天")
    assert [e for e, _ in events][-2:] == ["error", "done"]
    assert "secret" not in json.dumps(events)


def test_stream_unknown_session_404(client):
    assert client.post("/api/chat/stream", json={"message": "年假有几天", "session_id": "S-none"}).status_code == 404


# ---------------- 多轮会话 ----------------
def test_session_crud_and_persistence(client):
    s = client.post("/api/sessions").json()
    sid = s["id"]
    assert s["title"] == "新会话" and s["message_count"] == 0
    final = sse(client, message="年假有几天？", session_id=sid)[-2][1]
    client.post("/api/chat", json={"message": "公司股票代码是多少？", "session_id": sid})
    full = client.get(f"/api/sessions/{sid}").json()
    assert full["title"] == "年假有几天？"
    assert [m["role"] for m in full["messages"]] == ["user", "assistant"] * 2
    assert full["messages"][1]["id"] == final["message_id"] == full["messages"][1]["payload"]["message_id"]
    assert full["messages"][1]["payload"]["trace"]

    # 重启服务（重新打开同一个数据库）后仍然存在
    import app.main as main

    main._engine = None
    assert client.get("/api/sessions").json()["sessions"][0]["message_count"] == 4
    assert client.delete(f"/api/sessions/{sid}").status_code == 200
    assert client.get(f"/api/sessions/{sid}").status_code == 404
    assert client.delete(f"/api/sessions/{sid}").status_code == 404
    assert client.get("/api/sessions").json()["sessions"] == []


def test_restored_session_shows_latest_draft_state(client):
    sid = client.post("/api/sessions").json()["id"]
    r = client.post("/api/chat", json={"message": "我的电脑坏了需要报修", "session_id": sid}).json()
    client.post("/api/tickets/confirm", json={"draft_id": r["draft"]["draft_id"]})
    draft = client.get(f"/api/sessions/{sid}").json()["messages"][1]["payload"]["draft"]
    assert draft["status"] == "confirmed" and draft["ticket_id"].startswith("TK-")


def test_followup_combines_topic(engine):
    sid = engine.sessions.create()["id"]
    first = engine.chat("请事假要找谁审批？", session_id=sid)
    assert first["context"]["used"] is False
    second = engine.chat("那超过3天呢？", session_id=sid)
    assert second["context"]["used"] is True
    assert second["status"] == "answered"
    assert "审批层级" in second["citations"][0]["section_title"]
    assert "部门负责人 + 人力资源部" in second["answer"]


def test_followup_attribute_question(engine):
    sid = engine.sessions.create()["id"]
    engine.chat("VPN 权限怎么申请？", session_id=sid)
    r = engine.chat("有效期多久？", session_id=sid)
    assert r["context"]["used"] and "180 天" in r["answer"]
    r = engine.chat("那要谁审批呢？", session_id=sid)
    assert r["context"]["topic"] == "VPN 权限怎么申请？" and "信息安全部" in r["answer"]


def test_followup_with_own_topic_is_standalone(engine):
    sid = engine.sessions.create()["id"]
    engine.chat("VPN 权限怎么申请？", session_id=sid)
    r = engine.chat("那年假呢？", session_id=sid)
    assert r["context"]["used"] is False
    assert "年假" in r["citations"][0]["section_title"]


@pytest.mark.parametrize("q", ["那比特币能报吗", "那育儿嫂呢？"])
def test_followup_cannot_smuggle_unknown_concept(engine, q):
    sid = engine.sessions.create()["id"]
    engine.chat("去上海出差普通员工住宿标准是多少？", session_id=sid)
    r = engine.chat(q, session_id=sid)
    assert r["status"] == "refused" and REFUSAL_TEXT in r["answer"] and r["citations"] == []


def test_followup_ticket_uses_previous_topic(engine):
    sid = engine.sessions.create()["id"]
    engine.chat("VPN 权限怎么申请？", session_id=sid)
    r = engine.chat("帮我直接提个工单吧", session_id=sid)
    assert r["status"] == "ticket_draft"
    assert r["draft"]["category"] == "IT支持" and "VPN" in r["draft"]["title"]
    assert engine.store.count_tickets() == 0


def test_followup_ticket_reuses_pending_draft(engine):
    sid = engine.sessions.create()["id"]
    engine.chat("公司股票代码是多少？", session_id=sid)
    a = engine.chat("帮我直接提个工单吧", session_id=sid)
    b = engine.chat("帮我直接提个工单吧", session_id=sid)
    assert a["draft"]["draft_id"] == b["draft"]["draft_id"]
    assert len(engine.store.list_drafts("pending")) == 1
    engine.store.confirm_draft(a["draft"]["draft_id"], "x")
    c = engine.chat("帮我直接提个工单吧", session_id=sid)
    assert c["draft"]["draft_id"] != a["draft"]["draft_id"]


def test_sessions_are_isolated(engine):
    s1, s2 = engine.sessions.create()["id"], engine.sessions.create()["id"]
    engine.chat("VPN 权限怎么申请？", session_id=s1)
    assert engine.chat("有效期多久？", session_id=s2)["context"]["used"] is False


def test_smalltalk_creates_no_draft_and_keeps_topic(engine):
    sid = engine.sessions.create()["id"]
    engine.chat("VPN 权限怎么申请？", session_id=sid)
    r = engine.chat("好的", session_id=sid)
    assert r["status"] == "smalltalk" and r["draft"] is None
    assert engine.store.list_drafts() == []
    assert "180 天" in engine.chat("有效期多久？", session_id=sid)["answer"]


def test_eval_questions_identical_with_empty_session(engine):
    """带会话的首个问题，与不带会话的单轮结果必须一致。"""
    for case in json.loads((ROOT / "eval" / "eval_cases.json").read_text(encoding="utf-8")):
        a = engine.chat(case["question"])
        # 换一个提交人，避免第二次提问命中「沿用草稿」
        b = engine.chat(case["question"], "另一位员工", session_id=engine.sessions.create()["id"])
        assert (a["status"], a["answer"], a["confidence"], a["citations"]) == (
            b["status"], b["answer"], b["confidence"], b["citations"])


# ---------------- 文档上传 ----------------
MD = "# 班车管理办法\n\n> 编号：ADM-01\n\n## 1. 班车路线\n\n- 园区班车共 **3 条** 线路，早班 7:40 发车。\n\n## 2. 乘车规则\n\n- 凭工牌乘车。\n"


def up(client, name, data, **form):
    return client.post("/api/kb/upload", files={"file": (name, data)}, data=form)


def test_md_upload_retrieve_preview_delete(client):
    q = "园区班车早班几点发车？"
    assert client.post("/api/chat", json={"message": q}).json()["status"] == "refused"
    r = up(client, "班车管理办法.md", MD.encode())
    assert r.status_code == 201
    assert r.json()["doc"]["section_count"] == 2 and r.json()["doc"]["source"] == "uploaded"

    a = client.post("/api/chat", json={"message": q}).json()
    assert a["status"] == "answered" and "7:40" in a["answer"]
    cite = a["citations"][0]
    assert cite["doc_name"] == "班车管理办法.md"

    doc = client.get("/api/kb/doc/班车管理办法.md").json()
    sec = next(s for s in doc["sections"] if s["section_id"] == cite["chunk_id"])
    assert sec["heading"] == "1. 班车路线" and "**3 条**" in sec["content"]
    assert (sec["line_start"], sec["line_end"]) == (cite["line_start"], cite["line_end"])

    assert client.delete("/api/kb/doc/班车管理办法.md").status_code == 200
    assert not (client.uploads / "班车管理办法.md").exists()
    assert client.get("/api/kb/doc/班车管理办法.md").status_code == 404
    assert client.post("/api/chat", json={"message": q}).json()["status"] == "refused"
    actions = [x["action"] for x in client.get("/api/audit").json()["logs"]]
    assert "kb_doc_uploaded" in actions and "kb_doc_deleted" in actions


@pytest.mark.parametrize("backend", ["pdftotext", "pypdf"])
def test_pdf_upload_retrieve_preview_delete(client, monkeypatch, backend):
    if backend == "pypdf":
        monkeypatch.setattr(ingest.shutil, "which", lambda name: None)
    elif not ingest.shutil.which("pdftotext"):
        pytest.skip("未安装 pdftotext")
    pdf = make_pdf([
        ["宿舍管理规定", "一、入住申请", "员工宿舍由行政部统一分配，押金为 600 元。"],
        ["二、水电费", "宿舍水电费按每间每月 88 元定额收取。"],
    ])
    r = up(client, "宿舍管理规定.pdf", pdf)
    assert r.status_code == 201, r.text
    assert r.json()["doc"]["type"] == "pdf" and r.json()["doc"]["section_count"] == 2
    a = client.post("/api/chat", json={"message": "宿舍水电费每月收多少？"}).json()
    assert a["status"] == "answered" and "88" in a["answer"]
    assert a["citations"][0]["doc_name"] == "宿舍管理规定.pdf" and a["citations"][0]["page"] == 2
    doc = client.get("/api/kb/doc/宿舍管理规定.pdf").json()
    assert any(s["section_id"] == a["citations"][0]["chunk_id"] for s in doc["sections"])
    assert client.delete("/api/kb/doc/宿舍管理规定.pdf").status_code == 200
    assert client.post("/api/chat", json={"message": "宿舍水电费每月收多少？"}).json()["status"] == "refused"


def test_txt_upload_gbk(client):
    r = up(client, "停车.txt", "停车管理\r\n一、收费\r\n地下车库停车费每月 200 元。\r\n".encode("gb18030"))
    assert r.status_code == 201
    a = client.post("/api/chat", json={"message": "地下车库停车费每月多少？"}).json()
    assert a["status"] == "answered" and "200 元" in a["answer"]


def test_builtin_docs_protected(client):
    name = "01_请假与报销制度.md"
    assert client.delete(f"/api/kb/doc/{name}").status_code == 403
    assert up(client, name, MD.encode()).status_code == 409
    assert (ROOT / "docs" / name).exists()


def test_upload_overwrite_requires_flag(client):
    assert up(client, "a.md", MD.encode()).status_code == 201
    assert up(client, "a.md", MD.encode()).status_code == 409
    r = up(client, "A.md", MD.replace("7:40", "8:10").encode(), overwrite="true")
    assert r.status_code == 201
    assert [p.name for p in client.uploads.iterdir()] == ["a.md"]
    assert "8:10" in client.post("/api/chat", json={"message": "园区班车早班几点发车？"}).json()["answer"]


@pytest.mark.parametrize(
    "name,data,code",
    [("x.exe", b"hi", 422), ("x.md", b"", 422), ("x.pdf", b"not a pdf", 422), ("x.pdf", b"%PDF-1.4 broken", 422),
     ("x.txt", b"\x00\x01\x02", 422), ("only.md", b"# \xe6\xa0\x87\xe9\xa2\x98\n", 422)],
)
def test_upload_rejects_bad_files(client, name, data, code):
    assert up(client, name, data).status_code == code
    assert not client.uploads.exists() or list(client.uploads.iterdir()) == []
    assert client.get("/api/health").json()["docs_loaded"] == 5


def test_upload_size_limit(client):
    assert up(client, "big.txt", b"a" * (ingest.MAX_UPLOAD_BYTES + 1)).status_code == 413


def test_sanitize_filename():
    assert sanitize_filename("../../etc/passwd.md") == "passwd.md"
    assert sanitize_filename("C:\\Users\\x\\制度 V2.PDF") == "制度_V2.pdf"
    assert sanitize_filename("...hidden#1.txt") == "hidden_1.txt"
    assert sanitize_filename("con.txt") == "_con.txt"
    for bad in ("a.html", ".md", "", "a"):
        with pytest.raises(IngestError):
            sanitize_filename(bad)


def test_path_traversal_not_reachable(client):
    for name in ("..%2F..%2Frequirements.txt", "%2Fetc%2Fpasswd"):
        assert client.get(f"/api/kb/doc/{name}").status_code == 404
        assert client.delete(f"/api/kb/doc/{name}").status_code == 404


def test_pdf_timeout_is_reported(monkeypatch, tmp_path):
    def slow(*a, **k):
        assert k["timeout"] == ingest.PDF_TIMEOUT_SECONDS
        raise ingest.subprocess.TimeoutExpired("pdftotext", 1)

    monkeypatch.setattr(ingest.shutil, "which", lambda n: "/usr/bin/pdftotext")
    monkeypatch.setattr(ingest.subprocess, "run", slow)
    with pytest.raises(IngestError, match="超时"):
        ingest.extract_pdf(tmp_path / "x.pdf")


def test_plain_splitting():
    lines = ["安全手册", "第一章 总则", "1.1 目的", "为了安全。", "1.2 范围", "全体员工。", "第二章 罚则", "违者处罚。"]
    chunks = parse_plain_lines(lines, "a.txt", "a")
    assert [c.heading_path for c in chunks] == ["第一章 总则 / 1.1 目的", "第一章 总则 / 1.2 范围", "第二章 罚则"]
    assert chunks[0].content.startswith("第一章 总则")
    for c in chunks:
        assert "\n".join(lines[c.line_start - 1 : c.line_end]) == c.content
    long = parse_plain_lines(["这是一段没有标题的正文内容。" * 5] * 40, "b.txt", "b")
    assert len(long) > 1 and sum(len(c.content.splitlines()) for c in long) == 40


def test_preview_covers_every_nonblank_line():
    kb = KnowledgeBase(ROOT / "docs")
    for d in kb.doc_catalog():
        doc = kb.get_document(d["doc_name"])
        shown = "".join(("#" * s.get("heading_level", 0) + s.get("heading", "") + s["content"]) for s in doc["sections"])
        raw = (ROOT / "docs" / d["doc_name"]).read_text(encoding="utf-8")
        assert "".join(shown.split()) == "".join(raw.split())


# ---------------- 设置 ----------------
def test_settings_save_and_mask(client, tmp_path):
    d = client.get("/api/settings").json()
    assert d["llm"]["active"] is False and d["webhook"]["enabled"] is False
    r = client.post("/api/settings", json={
        "llm": {"base_url": "https://api.deepseek.com/v1/", "api_key": KEY, "model": "deepseek-chat"},
        "webhook": {"type": "feishu", "url": FEISHU_URL, "enabled": True}})
    assert r.status_code == 200
    for res in (r, client.get("/api/settings"), client.get("/api/audit")):
        assert KEY not in res.text and FEISHU_URL not in res.text and "abcdef-123456" not in res.text
    d = client.get("/api/settings").json()
    assert d["llm"]["api_key_masked"] == "sk-***9876" and d["llm"]["active"] and d["llm"]["source"] == "settings"
    assert d["webhook"]["url_set"] and d["webhook"]["url_masked"].startswith("https://open.feishu.cn/***")
    assert client.get("/api/health").json()["llm_enabled"] is True

    # 不传 Key 表示保留；传空字符串表示清除
    client.post("/api/settings", json={"llm": {"model": "deepseek-reasoner"}})
    conn = sqlite3.connect(tmp_path / "api.db")
    raw = json.loads(conn.execute("SELECT value FROM app_settings WHERE key='llm'").fetchone()[0])
    conn.close()
    assert raw["model"] == "deepseek-reasoner"
    assert raw["api_key"].startswith("dpapi:") if sys.platform == "win32" else raw["api_key"] == KEY
    d = client.post("/api/settings", json={"llm": {"api_key": ""}}).json()
    assert d["llm"]["api_key_set"] is False and d["llm"]["active"] is False


def test_settings_validation(client):
    bad = [
        {"llm": {"base_url": "ftp://x"}}, {"llm": {"base_url": "javascript:alert(1)"}}, {"llm": {"api_key": "sk-***9876"}},
        {"llm": {"model": " "}}, {"webhook": {"url": "file:///etc/passwd"}}, {"webhook": {"type": "slack"}},
        {"webhook": {"enabled": True}},
    ]
    for body in bad:
        assert client.post("/api/settings", json=body).status_code == 422, body


def test_saved_key_not_sent_to_new_host(client):
    client.post("/api/settings", json={"llm": {"base_url": "https://api.deepseek.com/v1", "api_key": KEY}})
    assert client.post("/api/settings", json={"llm": {"base_url": "https://evil.example/v1"}}).status_code == 422
    assert client.post("/api/settings", json={"llm": {"base_url": "https://api.openai.com/v1", "api_key": KEY}}).status_code == 200


def test_masking():
    assert mask_secret("") == "" and mask_secret("short") == "***" and mask_secret("plainkey123456") == "***3456"
    assert "token" not in mask_url("https://a.com/token") and mask_url("") == ""


def test_env_fallback(monkeypatch):
    assert LLMConfig.from_env() is None
    monkeypatch.setenv("LLM_API_KEY", "legacy")
    assert LLMConfig.from_env().base_url == "https://api.deepseek.com/v1"
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://x.example/v1/")
    monkeypatch.setenv("OPENAI_MODEL", "m")
    c = LLMConfig.from_env()
    assert (c.api_key, c.base_url, c.model) == ("k", "https://x.example/v1", "m")


def test_cross_site_write_blocked(client):
    r = client.post("/api/settings", json={"llm": {"model": "x"}}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert client.post("/api/settings", json={"llm": {"model": "x"}}, headers={"Origin": "http://testserver"}).status_code == 200


# ---------------- 大模型 ----------------
def test_llm_answer_must_pass_citation_check(client, monkeypatch):
    client.post("/api/settings", json={"llm": {"api_key": KEY}})
    seen = {}

    def fake(cfg, question, contexts):
        seen.update(key=cfg.api_key, question=question)
        return seen["reply"]

    monkeypatch.setattr(engine_mod, "call_llm", fake)
    seen["reply"] = "最长 180 天 [1]"
    r = client.post("/api/chat", json={"message": "VPN 权限有效期多久？"}).json()
    assert r["answer_mode"] == "llm" and r["answer"] == "最长 180 天 [1]" and seen["key"] == KEY
    for bad in ("最长 999 天", "最长 999 天 [9]", None):
        seen["reply"] = bad
        r = client.post("/api/chat", json={"message": "VPN 权限有效期多久？"}).json()
        assert r["answer_mode"] == "extractive_fallback" and "999" not in r["answer"] and "180 天" in r["answer"]


class _Recorder(BaseHTTPRequestHandler):
    """真实的本机 HTTP 服务，用来验证实际发出的请求。"""

    reply = {"code": 0}
    status = 200
    requests: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).requests.append((self.path, dict(self.headers), json.loads(body)))
        out = json.dumps(type(self).reply).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("OPSDESK_ALLOW_PRIVATE_LLM", "1")
    monkeypatch.setenv("OPSDESK_ALLOW_PRIVATE_WEBHOOK", "1")
    _Recorder.requests, _Recorder.reply, _Recorder.status = [], {"code": 0}, 200
    s = HTTPServer(("127.0.0.1", 0), _Recorder)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}", _Recorder
    s.shutdown()
    s.server_close()


def test_llm_over_real_http(client, server):
    url, rec = server
    rec.reply = {"choices": [{"message": {"content": "VPN 最长 180 天 [1]"}}]}
    client.post("/api/settings", json={"llm": {"base_url": url + "/v1", "api_key": KEY, "model": "demo"}})
    r = client.post("/api/chat", json={"message": "VPN 权限有效期多久？"}).json()
    assert r["answer_mode"] == "llm"
    path, headers, body = rec.requests[0]
    assert path == "/v1/chat/completions" and headers["Authorization"] == f"Bearer {KEY}" and body["model"] == "demo"
    rec.status = 500
    assert client.post("/api/chat", json={"message": "VPN 权限有效期多久？"}).json()["answer_mode"] == "extractive_fallback"


# ---------------- Webhook ----------------
TICKET = {
    "id": "TK-2026-0001", "title": "打印机坏了 <@all>", "category": "IT支持", "priority": "P1", "assignee_team": "IT 服务台",
    "description": "第一行\n<at id=all></at>", "requester": "张三", "status": "open", "created_at": "2026-12-24T13:00:00+09:00",
}


def test_feishu_payload():
    p = webhook.format_feishu(TICKET)
    assert p["msg_type"] == "interactive"
    assert p["card"]["header"]["template"] == "red" and "TK-2026-0001" in p["card"]["header"]["title"]["content"]
    text = json.dumps(p, ensure_ascii=False)
    assert "IT 服务台" in text and "张三" in text and "lark_md" not in text


def test_wecom_payload():
    p = webhook.format_wecom(TICKET)
    c = p["markdown"]["content"]
    assert p["msgtype"] == "markdown" and "TK-2026-0001" in c and "IT 服务台" in c
    assert "<@" not in c and "<at" not in c
    big = webhook.format_wecom({**TICKET, "description": "长" * 5000, "title": "题" * 500})
    assert len(big["markdown"]["content"].encode()) <= 4096


def test_generic_payload():
    p = webhook.format_generic(TICKET)
    assert p["event"] == "ticket.created" and p["ticket"]["id"] == TICKET["id"]


def _confirm(client):
    d = client.post("/api/chat", json={"message": "我的电脑坏了需要报修"}).json()["draft"]["draft_id"]
    r = client.post("/api/tickets/confirm", json={"draft_id": d, "actor": "张三"})
    assert r.status_code == 200
    log = client.get("/api/audit", params={"action": "webhook_delivery"}).json()["logs"][0]
    assert log["target_id"] == r.json()["ticket"]["id"]
    assert log["detail"]["webhook_status"] == r.json()["webhook_status"]
    return r.json()


def test_confirm_skips_webhook_by_default(client, monkeypatch):
    monkeypatch.setattr(webhook, "http_post_json", lambda *a: pytest.fail("不应发送"))
    assert _confirm(client)["webhook_status"] == "skipped"
    client.post("/api/settings", json={"webhook": {"url": FEISHU_URL}})
    assert _confirm(client)["webhook_status"] == "skipped"


@pytest.mark.parametrize(
    "kind,url,ok,bad",
    [("feishu", FEISHU_URL, {"code": 0}, {"code": 19021, "msg": "sign fail"}),
     ("wecom", WECOM_URL, {"errcode": 0}, {"errcode": 93000, "errmsg": "invalid webhook url"})],
)
def test_confirm_dispatches_webhook(client, monkeypatch, kind, url, ok, bad):
    calls = []
    reply = [ok]

    def fake(u, payload, timeout):
        calls.append((u, payload, timeout))
        return 200, json.dumps(reply[0])

    monkeypatch.setattr(webhook, "http_post_json", fake)
    client.post("/api/settings", json={"webhook": {"type": kind, "url": url, "enabled": True}})
    r = _confirm(client)
    assert r["webhook_status"] == "sent"
    assert calls[0][0] == url and calls[0][2] <= 5
    assert r["ticket"]["id"] in json.dumps(calls[0][1], ensure_ascii=False)
    # HTTP 200 但业务码非 0，也要算失败
    reply[0] = bad
    r = _confirm(client)
    assert r["webhook_status"] == "failed" and client.get("/api/tickets").json()["count"] == 2


def test_webhook_failure_never_breaks_ticket(client, monkeypatch):
    client.post("/api/settings", json={"webhook": {"type": "generic", "url": "https://x.example/hook/secret-token-123456", "enabled": True}})
    for exc in (TimeoutError(), OSError("https://x.example/hook/secret-token-123456"), RuntimeError("x")):
        def fail(*a, _e=exc):
            raise _e

        monkeypatch.setattr(webhook, "http_post_json", fail)
        r = _confirm(client)
        assert r["webhook_status"] == "failed" and r["ticket"]["status"] == "open"
        assert "secret-token" not in json.dumps(r)


def test_generic_webhook_over_real_http(client, server):
    url, rec = server
    client.post("/api/settings", json={"webhook": {"type": "generic", "url": url + "/hook", "enabled": True}})
    r = _confirm(client)
    assert r["webhook_status"] == "sent" and rec.requests[0][2]["ticket"]["id"] == r["ticket"]["id"]
    rec.status = 503
    assert _confirm(client)["webhook"]["http_status"] == 503


def test_test_webhook_endpoint(client, server):
    assert client.post("/api/settings/test-webhook").json()["webhook_status"] == "skipped"
    url, rec = server
    client.post("/api/settings", json={"webhook": {"type": "feishu", "url": url + "/hook", "enabled": False}})
    assert client.post("/api/settings/test-webhook").json()["webhook_status"] == "sent"
    assert rec.requests[0][2]["msg_type"] == "interactive"
    assert client.get("/api/tickets").json()["count"] == 0


# ---------------- 评测 ----------------
def test_eval_run_endpoint(client, monkeypatch, tmp_path):
    import app.main as main

    monkeypatch.setattr(main, "EVAL_SUMMARY", tmp_path / "eval_summary.json")
    monkeypatch.setattr(main, "HOLDOUT_SUMMARY", tmp_path / "holdout_summary.json")
    up(client, "班车管理办法.md", MD.encode())  # 上传的文档不影响评测
    r = client.post("/api/eval/run").json()
    assert r["metrics"]["overall_passed"] == r["total_cases"] == 30
    assert r["holdout"]["total_cases"] == 41
    assert r["holdout"]["metrics"]["tickets_written_without_confirmation"] == 0
