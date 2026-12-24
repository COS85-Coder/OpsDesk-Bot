"""v0.2.1 回归测试：Windows 兼容、工单分级、草稿去重、数字核对、审计链、密钥加密、出站地址限制。"""
from __future__ import annotations

import datetime as dt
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
import bot.netguard as netguard  # noqa: E402
import notify.webhook as webhook  # noqa: E402
import tickets.dpapi as dpapi  # noqa: E402
import tickets.settings as settings_mod  # noqa: E402
import tickets.store as store_mod  # noqa: E402
from bot.engine import OpsDeskEngine, extract_ticket_fields  # noqa: E402
from bot.llm import LLMConfig, call_llm, check_llm_answer, extract_facts, validate_llm_answer  # noqa: E402
from kb.retriever import KnowledgeBase  # noqa: E402
from tickets.settings import SettingsStore  # noqa: E402
from tickets.store import TicketStore  # noqa: E402

KEY = "sk-test-abcdefghijkl9876"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("OPENAI_API_KEY", "LLM_API_KEY", "OPSDESK_ALLOW_PRIVATE_LLM", "OPSDESK_ALLOW_PRIVATE_WEBHOOK"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture()
def store(tmp_path):
    return TicketStore(tmp_path / "t.db")


@pytest.fixture()
def engine(store):
    return OpsDeskEngine(kb=KnowledgeBase(ROOT / "docs"), store=store, llm_provider=lambda: None)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("OPSDESK_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.delenv("OPSDESK_UPLOADS_DIR", raising=False)
    import app.main as main

    main._engine = None
    with TestClient(main.app) as c:
        yield c
    main._engine = None


# ---------------- A1 时区 ----------------
def test_default_timezone_is_shanghai(monkeypatch):
    monkeypatch.delenv("OPSDESK_TZ", raising=False)
    assert dt.datetime.now(store_mod.load_tz()).utcoffset() == dt.timedelta(hours=8)


def test_timezone_falls_back_without_tzdata(monkeypatch):
    def missing(name):
        raise store_mod.ZoneInfoNotFoundError(name)  # 与 Windows 缺少 tzdata 时同样的异常

    monkeypatch.setattr(store_mod, "ZoneInfo", missing)
    assert store_mod.load_tz() == dt.timezone(dt.timedelta(hours=8))
    assert store_mod.datetime.now(store_mod.load_tz()).isoformat().endswith("+08:00")


def test_windows_requirements_and_launcher():
    assert 'tzdata>=2024.1; sys_platform == "win32"' in (ROOT / "requirements.txt").read_text(encoding="utf-8")
    raw = (ROOT / "一键启动.bat").read_bytes()
    assert raw.count(b"\n") == raw.count(b"\r\n") > 0
    assert "zoneinfo.ZoneInfo('Asia/Shanghai')" in raw.decode("utf-8")


# ---------------- A2 / E1 数据库 ----------------
def test_every_connection_is_closed(tmp_path, monkeypatch):
    opened = []
    real = sqlite3.connect

    def tracking(*a, **k):
        opened.append(real(*a, **k))
        return opened[-1]

    monkeypatch.setattr(store_mod.sqlite3, "connect", tracking)
    s = TicketStore(tmp_path / "x.db")
    e = OpsDeskEngine(kb=KnowledgeBase(ROOT / "docs"), store=s, llm_provider=lambda: None)
    sid = e.sessions.create()["id"]
    d = e.chat("我的电脑坏了需要报修", session_id=sid)["draft"]
    s.confirm_draft(d["draft_id"], "x")
    with pytest.raises(store_mod.Conflict):
        s.confirm_draft(d["draft_id"], "x")
    e.sessions.messages(sid), s.verify_audit_chain()
    assert len(opened) > 10
    for c in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            c.execute("SELECT 1")


def test_connection_rolls_back_on_error(store):
    with pytest.raises(RuntimeError):
        with store._conn() as conn:
            conn.execute("INSERT INTO counters VALUES ('x', 1)")
            raise RuntimeError
    with store._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM counters").fetchone()[0] == 0


def test_wal_and_indexes(store):
    with store._conn() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"idx_tickets_status_created", "idx_tickets_category_priority", "idx_audit_action_id", "idx_drafts_status_created"} <= names


def test_session_messages_batch_loads_drafts(engine, monkeypatch):
    sid = engine.sessions.create()["id"]
    for q in ("我的电脑坏了需要报修", "申请开通 VPN 权限", "帮我申请补办门禁卡"):
        engine.chat(q, session_id=sid)
    monkeypatch.setattr(engine.store, "get_draft", lambda *_: pytest.fail("不应逐条查询"))
    drafts = [m["payload"]["draft"] for m in engine.sessions.messages(sid) if m["payload"]]
    assert len(drafts) == 3 and all(d["status"] == "pending" for d in drafts)


# ---------------- C 分类与优先级 ----------------
@pytest.mark.parametrize(
    "text",
    ["我被钓鱼邮件骗了，中了木马", "电脑中了勒索病毒", "发现服务器被黑客入侵", "账户被盗", "发现账号异常登录", "客户数据泄露了",
     "有人非法提权", "实验室电脑中了病毒"],
)
def test_security_incident_is_always_p1(text):
    f = extract_ticket_fields(text)
    assert (f["category"], f["priority"], f["assignee_team"]) == ("信息安全", "P1", "信息安全部")


def test_security_words_not_overmatched():
    assert extract_ticket_fields("申请开通系统权限，帮我提权限申请")["category"] == "IT支持"
    assert extract_ticket_fields("防病毒软件需要更新")["priority"] != "P1"


def test_phishing_statement_creates_p1_draft(engine):
    r = engine.chat("我被钓鱼邮件骗了，中了木马")
    assert r["status"] == "ticket_draft" and (r["draft"]["category"], r["draft"]["priority"]) == ("信息安全", "P1")
    assert engine.chat("收到钓鱼邮件怎么办？")["intent"] == "kb"


@pytest.mark.parametrize(
    "text,category,priority",
    [
        ("实验室的电脑连不上网", "IT支持", "P2"),
        ("会议室的电脑坏了", "IT支持", "P2"),
        ("实验室通风橱坏了", "实验室合规", "P2"),
        ("实验室试剂泄漏", "实验室合规", "P1"),
        ("硫酸洒在电脑上了", "实验室合规", "P1"),
        ("废液桶倒了", "实验室合规", "P1"),
        ("键盘洒了咖啡", "IT支持", "P2"),
        ("酸奶洒在键盘上了", "IT支持", "P2"),
        ("我的工牌丢了", "行政人事", "P3"),
        ("我的杯子不见了", "其他", "P3"),
        ("笔记本电脑丢了", "IT支持", "P1"),
        ("U盘遗失", "信息安全", "P1"),
        ("门禁卡丢了", "行政人事", "P1"),
        ("报销系统登录不了", "IT支持", "P2"),
        ("打印机和工牌", "其他", "P3"),
        ("坏了，申请处理", "其他", "P2"),
    ],
)
def test_category_and_priority(text, category, priority):
    f = extract_ticket_fields(text)
    assert (f["category"], f["priority"]) == (category, priority)


# ---------------- D 草稿 ----------------
def test_duplicate_question_reuses_draft(engine, store):
    a = engine.chat("我的电脑坏了，需要报修", "张三")["draft"]
    b = engine.chat("我的电脑坏了 需要报修！", "张三")
    assert b["draft"]["draft_id"] == a["draft_id"] and "已有一张" in b["answer"]
    assert len(store.list_drafts()) == 1
    assert [x["target_id"] for x in store.list_audit(action="ticket_draft_reused")] == [a["draft_id"]]
    assert engine.chat("我的电脑坏了，需要报修", "李四")["draft"]["draft_id"] != a["draft_id"]


def test_draft_not_reused_after_confirm_or_timeout(engine, store):
    q = "我的电脑坏了，需要报修"
    a = engine.chat(q, "张三")["draft"]["draft_id"]
    store.confirm_draft(a, "张三")
    b = engine.chat(q, "张三")["draft"]["draft_id"]
    assert b != a
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=11)).isoformat(timespec="seconds")
    with store._conn() as conn:
        conn.execute("UPDATE ticket_drafts SET created_at = ? WHERE draft_id = ?", (old, b))
    assert engine.chat(q, "张三")["draft"]["draft_id"] != b


def test_concurrent_duplicates_create_one_draft(engine, store):
    ts = [threading.Thread(target=engine.chat, args=("申请开通 VPN 权限", "张三")) for _ in range(8)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert len(store.list_drafts()) == 1 and store.verify_audit_chain()["ok"]


@pytest.mark.parametrize("q", ["今天天气怎么样", "推荐一部电影", "公司附近哪家咖啡好喝"])
def test_chitchat_refusal_creates_no_draft(engine, store, q):
    r = engine.chat(q)
    assert r["status"] == "refused" and r["draft"] is None and r["escalation_message"]
    assert store.list_drafts() == [] and store.list_audit(action="ticket_drafted") == []


def test_refusal_with_help_intent_still_drafts(engine):
    r = engine.chat("停车位怎么申请？")
    assert r["status"] == "refused" and r["draft"]["reason"] == "refusal_escalation" and r["escalation_message"] is None


def test_repeated_refusal_drafts(engine, store):
    sid = engine.sessions.create()["id"]
    assert engine.chat("公司股票代码是多少？", session_id=sid)["draft"] is None
    assert engine.chat("公司股票代码是多少", session_id=sid)["draft"]["status"] == "pending"
    assert len(store.list_drafts()) == 1


# ---------------- B1 大模型数字核对 ----------------
SRC = ["员工累计工作满 1 年不满 10 年的，年假 5 天。逾期 3 个工作日内补交，每天 8:30-17:30 办理，上限 1,000 元，比例 80%。",
       "| 城市 | 标准（元） |\n| --- | --- |\n| 一线 | 450 |\n超过 30 天需总经理审批。"]


@pytest.mark.parametrize(
    "answer",
    ["年假为 5 天[1]", "满一年可休五天年假[1]", "三个工作日内补交即可[1]", "上限为１０００元[1]", "不超过百分之八十[1]", "上午八点半开始办理[1]",
     "下午5点半结束[1]", "一线城市每晚 450 元[2]", "以下两点需要注意：先提交，再审批[1]", "由上一级领导审批[1]", "1. 年假 5 天[1]\n2. 上限 1000 元[1]",
     "上限 0.1 万元[1]", "根据《01_请假与报销制度》§ 7. 年假，可休 5 天[1]"],
)
def test_faithful_paraphrase_accepted(answer):
    assert check_llm_answer(answer, 2, SRC) is None


@pytest.mark.parametrize(
    "answer,missing",
    [("30 天带薪年假[1]", "30天"), ("三十天带薪年假[1]", "30天"), ("年假 5 天，另补贴 200 元[1]", "200元"), ("需要 5 小时[1]", "5小时"),
     ("上午九点开始办理[1]", "9:00"), ("比例为 85%[1]", "85%"), ("一线城市 500 元[2]", "500元"), ("每次可休 5 天，最多 12 次[1]", "12")],
)
def test_fabricated_number_rejected(answer, missing):
    reason = check_llm_answer(answer, 2, SRC)
    assert reason and missing in reason
    assert not validate_llm_answer(answer, 2, SRC)


def test_number_must_be_in_the_cited_chunk():
    assert check_llm_answer("超过 30 天需总经理审批[2]", 2, SRC) is None
    assert check_llm_answer("超过 30 天需总经理审批[1]", 2, SRC) is not None


def test_all_kb_sections_pass_their_own_fact_check():
    for c in KnowledgeBase(ROOT / "docs").chunks:
        assert check_llm_answer(c.content + "[1]", 1, [c.content]) is None, c.chunk_id


def test_extract_facts_normalizes():
    assert extract_facts("３０天") == extract_facts("三十天") == {("30", "天")}
    assert extract_facts("两万元") == extract_facts("20,000 元") == extract_facts("2 万元") == {("20000", "元")}
    assert extract_facts("下午六点") == extract_facts("18:00") == {("18:00", "钟点")}
    assert extract_facts("几百元、上一级、有一点") == set()


def test_engine_falls_back_with_reason(engine, store, monkeypatch):
    engine.llm_provider = lambda: LLMConfig(api_key=KEY, base_url="https://x.example/v1", model="m")
    monkeypatch.setattr(engine_mod, "call_llm", lambda *a: "可享受 30 天带薪年假[1]")
    r = engine.chat("年假有几天？")
    assert r["answer_mode"] == "extractive_fallback" and "30 天带薪" not in r["answer"]
    detail = next(s for s in r["trace"] if s["key"] == "decision")["detail"]
    assert "30天" in detail["fallback_reason"]
    assert "30天" in store.list_audit(action="kb_query")[0]["detail"]["fallback_reason"]


def test_section_number_cannot_justify_a_fact():
    src = OpsDeskEngine._fact_source({"section_title": "9. 年假 / 9.2 天数", "snippet": "年假 5 天"})
    assert check_llm_answer("年假 9 天[1]", 1, [src]) is not None
    assert check_llm_answer("年假 5 天[1]", 1, [src]) is None


# ---------------- B2 审计链 ----------------
def test_audit_is_append_only_and_verifiable(store):
    for i in range(3):
        store.add_audit("a", "kb_query", None, {"i": i})
    assert store.verify_audit_chain()["ok"] and store.verify_audit_chain()["total"] == 3
    for sql in ("UPDATE audit_logs SET actor = 'x' WHERE id = 1", "DELETE FROM audit_logs WHERE id = 1"):
        with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError), match="append-only"):
            with store._conn() as conn:
                conn.execute(sql)
    assert store.verify_audit_chain()["ok"]


@pytest.mark.parametrize(
    "sql,row",
    [("UPDATE audit_logs SET detail_json = '{}' WHERE id = 2", 2), ("DELETE FROM audit_logs WHERE id = 2", 3),
     ("DELETE FROM audit_logs WHERE id = 3", 3),
     ("INSERT INTO audit_logs (timestamp, actor, action, detail_json) VALUES ('t', 'x', 'kb_query', '{}')", 4)],
)
def test_audit_tampering_detected(store, sql, row):
    for i in range(3):
        store.add_audit("a", "kb_query", None, {"i": i})
    with store._conn() as conn:  # 模拟绕过触发器直接改库
        conn.execute("DROP TRIGGER audit_logs_no_update")
        conn.execute("DROP TRIGGER audit_logs_no_delete")
        conn.execute(sql)
    v = TicketStore(store.db_path).verify_audit_chain()  # 重新打开也不会被「洗白」
    assert v["ok"] is False and v["broken_at"] == row and v["reason"]


def test_v02_database_is_migrated(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, actor TEXT NOT NULL, "
                 "action TEXT NOT NULL, target_id TEXT, detail_json TEXT NOT NULL)")
    conn.executemany("INSERT INTO audit_logs (timestamp, actor, action, target_id, detail_json) VALUES (?, 'a', 'kb_query', NULL, '{}')",
                     [(f"2026-12-24T13:00:0{i}+09:00",) for i in range(3)])
    conn.commit()
    conn.close()
    for _ in range(2):  # 重复打开不会重复迁移
        s = TicketStore(db)
        assert s.verify_audit_chain()["total"] == 3 and s.verify_audit_chain()["ok"]
    s.add_audit("b", "kb_query", None, {})
    assert s.verify_audit_chain() | {"head": ""} == {"ok": True, "total": 4, "broken_at": None, "reason": "", "head": ""}


def test_audit_verify_endpoint(client):
    client.post("/api/chat", json={"message": "年假有几天"})
    v = client.get("/api/audit/verify").json()
    assert v["ok"] is True and v["total"] == 1 and re.fullmatch(r"[0-9a-f]{64}", v["head"])


# ---------------- B3 密钥保存 ----------------
def test_storage_mode_reported(client):
    d = client.get("/api/settings").json()
    assert d["secret_storage_mode"] == ("dpapi" if sys.platform == "win32" else "file_0600")
    assert d["secret_encrypted"] is (sys.platform == "win32") and d["secret_unreadable"] is False


@pytest.fixture()
def fake_windows(monkeypatch):
    """用可逆的假加密代替 DPAPI，验证前缀、迁移和降级逻辑；真正的系统调用由下面的 Windows 专用测试覆盖。"""
    monkeypatch.setattr(settings_mod.sys, "platform", "win32")
    monkeypatch.setattr(dpapi, "available", lambda: True)
    monkeypatch.setattr(dpapi, "protect", lambda b: b"E" + b[::-1])
    monkeypatch.setattr(dpapi, "unprotect", lambda b: b[1:][::-1])


def _raw_settings(store, key):
    with store._conn() as conn:
        return json.loads(conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()[0])


def test_secrets_encrypted_on_windows(store, fake_windows):
    s = SettingsStore(store)
    s.update({"api_key": KEY}, {"url": "https://x.example/hook/secret-token", "enabled": True})
    assert _raw_settings(store, "llm")["api_key"].startswith("dpapi:")
    assert _raw_settings(store, "webhook")["url"].startswith("dpapi:")
    assert KEY.encode() not in Path(store.db_path).read_bytes()
    assert s.llm_config().api_key == KEY and s.webhook()["url"].endswith("secret-token")
    assert s.public()["secret_storage_mode"] == "dpapi" and KEY not in json.dumps(s.public())


@pytest.mark.skipif(sys.platform == "win32", reason="先以 POSIX 方式写入明文")
def test_plaintext_secret_upgraded_on_windows(store, monkeypatch, request):
    SettingsStore(store).update({"api_key": KEY})
    assert _raw_settings(store, "llm")["api_key"] == KEY
    request.getfixturevalue("fake_windows")
    s = SettingsStore(store)
    assert _raw_settings(store, "llm")["api_key"].startswith("dpapi:") and s.llm_config().api_key == KEY


def test_dpapi_unavailable_is_reported(store, monkeypatch):
    monkeypatch.setattr(settings_mod.sys, "platform", "win32")
    monkeypatch.setattr(dpapi, "available", lambda: False)
    s = SettingsStore(store)
    s.update({"api_key": KEY})
    assert s.llm_config().api_key == KEY
    assert s.public()["secret_storage_mode"] == "plaintext" and s.public()["secret_encrypted"] is False


def test_undecryptable_secret_is_reported(store):
    s = SettingsStore(store)
    with store._conn() as conn:
        conn.execute("INSERT INTO app_settings VALUES ('llm', ?, 't')", (json.dumps({"api_key": "dpapi:AAAA"}),))
    assert s.public()["secret_unreadable"] is True and s.llm_config() is None


@pytest.mark.skipif(sys.platform != "win32", reason="需要真实的 Windows DPAPI")
def test_real_dpapi_roundtrip():
    assert dpapi.available()
    sealed = dpapi.protect(KEY.encode())
    assert KEY.encode() not in sealed and dpapi.unprotect(sealed) == KEY.encode()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 权限")
def test_posix_file_mode(store):
    SettingsStore(store)
    assert os.stat(store.db_path).st_mode & 0o777 == 0o600


# ---------------- E3 出站地址 ----------------
PRIVATE = ["http://127.0.0.1:11434/v1", "http://localhost:8000", "http://10.1.2.3/x", "http://172.16.0.9/x", "http://192.168.1.1/x",
           "http://169.254.169.254/latest", "http://[::1]/x", "http://[fd00::1]/x", "http://[::ffff:127.0.0.1]/x", "http://2130706433/x",
           "http://127.1/x"]


@pytest.mark.parametrize("url", PRIVATE)
def test_private_url_blocked_by_default(client, monkeypatch, url):
    for body, env in (({"webhook": {"url": url}}, "OPSDESK_ALLOW_PRIVATE_WEBHOOK"), ({"llm": {"base_url": url}}, "OPSDESK_ALLOW_PRIVATE_LLM")):
        r = client.post("/api/settings", json=body)
        assert r.status_code == 422 and env in r.json()["detail"]
        monkeypatch.setenv(env, "1")
        assert client.post("/api/settings", json=body).status_code == 200


def test_public_and_fake_ip_not_blocked(monkeypatch):
    for url in ("https://open.feishu.cn/x", "https://8.8.8.8/x", "http://172.32.0.1/x"):
        netguard.check_url_allowed(url, "NOPE")
    monkeypatch.setattr(netguard.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("198.18.0.7", 443))])
    netguard.check_url_allowed("https://api.deepseek.com/v1", "NOPE", resolve=True)


def test_domain_resolving_to_private_blocked_at_send(monkeypatch):
    monkeypatch.setattr(netguard.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("192.168.0.5", 443))])
    cfg = {"type": "generic", "url": "https://intranet.example/hook/secret-token", "enabled": True}
    ticket = dict.fromkeys(("id", "title", "category", "priority", "assignee_team", "description", "requester", "status", "created_at"), "x")
    r = webhook.deliver(cfg, ticket)
    assert r["webhook_status"] == "failed" and "OPSDESK_ALLOW_PRIVATE_WEBHOOK" in r["reason"] and "secret-token" not in r["reason"]
    with pytest.raises(netguard.BlockedURL):
        call_llm(LLMConfig(KEY, "https://intranet.example/v1", "m"), "q", [])


def test_blocked_llm_falls_back_with_reason(engine):
    engine.llm_provider = lambda: LLMConfig(KEY, "http://127.0.0.1:9/v1", "m")
    r = engine.chat("年假有几天？")
    assert r["status"] == "answered" and r["answer_mode"] == "extractive_fallback"
    assert "OPSDESK_ALLOW_PRIVATE_LLM" in r["trace"][2]["detail"]["fallback_reason"]


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_llm_redirect_not_followed(monkeypatch, code):
    monkeypatch.setenv("OPSDESK_ALLOW_PRIVATE_LLM", "1")
    seen = []

    class H(BaseHTTPRequestHandler):
        def _handle(self):
            seen.append((self.path, self.headers.get("Authorization")))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(code if self.path != "/stolen" else 200)
            self.send_header("Location", "/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = _handle

        def log_message(self, *a):
            pass

    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        assert call_llm(LLMConfig(KEY, f"http://127.0.0.1:{s.server_port}/v1", "m"), "q", []) is None
    finally:
        s.shutdown()
        s.server_close()
    assert [p for p, _ in seen] == ["/v1/chat/completions"]


# ---------------- E2 / E4 前端与版本 ----------------
def test_version_consistent(client):
    assert client.get("/api/health").json()["version"] == "0.2.1"
    html = client.get("/").text
    assert "v0.2.1" in html and "app.js?v=0.2.1" in html
    assert "v0.2.1" in (ROOT / "README.md").read_text(encoding="utf-8")
    assert "OpsDesk-Bot v0.2.1" in (ROOT / "一键启动.bat").read_text(encoding="utf-8")


def test_scanned_pdf_suggests_ocr(client):
    from tests.test_v02 import make_pdf

    r = client.post("/api/kb/upload", files={"file": ("扫描.pdf", make_pdf([[], []]))})
    assert r.status_code == 422 and "扫描件" in r.json()["detail"] and "OCR" in r.json()["detail"]
