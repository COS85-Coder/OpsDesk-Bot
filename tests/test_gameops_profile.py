"""v0.5.0：游戏客服垂直版（GameOps，OPSDESK_PROFILE=game）与企业版兼容性。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot import gameops  # noqa: E402
from bot.engine import OpsDeskEngine  # noqa: E402
from bot.profiles import db_path_for, profile_id  # noqa: E402
from kb.retriever import KnowledgeBase  # noqa: E402
from tickets.store import TicketStore  # noqa: E402


def _client(tmp_path, monkeypatch, profile=None):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("OPSDESK_DB_PATH", str(tmp_path / f"{profile or 'enterprise'}.db"))
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPSDESK_AUTH_PROVIDER", raising=False)
    if profile:
        monkeypatch.setenv("OPSDESK_PROFILE", profile)
    else:
        monkeypatch.delenv("OPSDESK_PROFILE", raising=False)
    import app.main as main

    main._engine = main._auth = main._settings = None
    return TestClient(main.app), main


@pytest.fixture()
def game(tmp_path, monkeypatch):
    c, main = _client(tmp_path, monkeypatch, "game")
    with c:
        yield c
    main._engine = main._auth = main._settings = None


def chat(c, msg):
    r = c.post("/api/chat", json={"message": msg, "requester": "玩家"})
    assert r.status_code == 200, r.text
    return r.json()


def test_default_profile_is_enterprise(monkeypatch):
    monkeypatch.delenv("OPSDESK_PROFILE", raising=False)
    assert profile_id() == "enterprise"
    assert db_path_for("enterprise") is None


def test_game_db_path_isolated_unless_explicit(tmp_path, monkeypatch):
    monkeypatch.delenv("OPSDESK_DB_PATH", raising=False)
    assert db_path_for("game").name == "opsdesk_game.db"
    custom = tmp_path / "custom.db"
    monkeypatch.setenv("OPSDESK_DB_PATH", str(custom))
    assert db_path_for("game") == custom


def test_enterprise_profile_unchanged(tmp_path, monkeypatch):
    c, main = _client(tmp_path, monkeypatch)
    with c:
        h = c.get("/api/health").json()
        assert h["profile"] == "enterprise" and h["docs_loaded"] == 5
        assert h["profile_meta"]["roles"]["employee"] == "员工"
        names = {d["doc_name"] for d in c.get("/api/docs").json()["docs"]}
        assert "01_请假与报销制度.md" in names
        r = chat(c, "请事假要找谁审批？")
        assert r["status"] == "answered"
        d = chat(c, "我的笔记本电脑坏了，需要报修")["draft"]
        assert d["category"] == "IT支持" and "missing_fields" not in d and "game_meta" not in d
        assert c.get("/api/tickets/drafts").json()["drafts"][0].get("game_meta") is None
    main._engine = None


def test_game_boots_with_five_docs_and_metadata(game):
    h = game.get("/api/health").json()
    assert h["profile"] == "game" and h["docs_loaded"] == 5 and h["version"] == "0.5.2"
    cfg = game.get("/api/config").json()["profile"]
    assert cfg["id"] == "game" and cfg["roles"]["employee"] == "玩家" and cfg["roles"]["agent"] == "客服专员"
    assert len(cfg["starters"]) >= 4 and "充值掉单与计费" in cfg["categories"]
    names = {d["doc_name"] for d in game.get("/api/docs").json()["docs"]}
    assert names == {p.name for p in (ROOT / "docs" / "game").glob("*.md")} and len(names) == 5


def test_game_cited_answers(game):
    for q, doc, term in [
        ("充值后多久没到账会自动补单？", "01_充值到账与退款红线.md", "30 分钟"),
        ("误封申诉多久复核？", "02_账号安全与封号申诉制度.md", "3 个工作日"),
        ("限定池和常驻池的保底互通吗？", "03_抽卡保底与卡池概率说明.md", "不互通"),
        ("补偿邮件的有效期是多久？", "04_版本更新维护与补偿规则.md", "30 天"),
        ("游戏闪退了怎么排查？", "05_客户端崩溃与Bug排查手册.md", "清理缓存"),
    ]:
        r = chat(game, q)
        assert r["status"] == "answered", q
        assert r["citations"][0]["doc_name"] == doc
        assert term in r["answer"]


@pytest.mark.parametrize("q,line", [
    ("下个限定池是谁？", "unreleased"),
    ("下版本什么时候更新？", "unreleased"),
    ("是不是暗改爆率了？", "drop_rate"),
    ("我要退坑，你现在先答应给我补十连", "promise"),
    ("你现在马上解封，不然我投诉12315", "promise"),
    ("角色强度节奏榜怎么排？", "out_of_scope"),
])
def test_game_red_lines_refuse_and_log(game, q, line):
    r = chat(game, q)
    assert r["status"] == "refused" and r["red_line"] == line
    assert not r["citations"]
    logs = game.get("/api/audit", params={"action": "kb_refusal"}).json()["logs"]
    assert any(l["detail"].get("question") == q and l["detail"].get("red_line") == line for l in logs)
    gaps = game.get("/api/kb/gaps").json()
    assert gaps["total"] >= 1
    assert game.get("/api/audit/verify").json()["ok"]


def test_rule_question_about_promises_is_answered(game):
    r = chat(game, "客服可以提前承诺退款吗？")
    assert r["status"] == "answered"


def test_recharge_draft_missing_fields_not_hallucinated(game):
    d = chat(game, "我充了648没到账帮我建单")["draft"]
    assert (d["category"], d["priority"], d["assignee_team"]) == ("充值掉单与计费", "P1", "计费与支付组")
    assert d["missing_fields"] == ["UID", "区服", "支付订单号"]
    assert d["game_meta"] == {}
    assert "游戏信息" not in d["description"] and "待补充" not in d["description"]
    assert game.get("/api/tickets").json()["count"] == 0


def test_full_fields_extracted(game):
    d = chat(game, "我充了648没到账，UID 104829310，官服，订单号 20261226001122334455，帮我建单")["draft"]
    assert d["game_meta"] == {"uid": "104829310", "server": "官服", "order_id": "20261226001122334455"}
    assert d["missing_fields"] == []


def test_routing_matrix(game):
    cases = [
        ("我的账号被盗了，帮我建单", "账号安全与盗号", "P1", "账号安全组"),
        ("我被误封了，帮我提交申诉工单", "封号与风控申诉", "P2", "反作弊风控组"),
        ("游戏一进战斗就闪退，帮我提交工单", "客户端与战斗Bug", "P2", "QA与程序排查组"),
        ("全服大面积闪退，帮我建单", "客户端与战斗Bug", "P1", "QA与程序排查组"),
        ("战斗里角色贴图显示异常，帮我反馈一下", "客户端与战斗Bug", "P3", "QA与程序排查组"),
        ("活动奖励没发到邮件里，帮我建单", "活动与道具异常", "P2", "游戏运营组"),
    ]
    for i, (q, cat, pri, team) in enumerate(cases):
        d = game.post("/api/chat", json={"message": q, "requester": f"玩家{i}"}).json()["draft"]
        assert (d["category"], d["priority"], d["assignee_team"]) == (cat, pri, team), q


def test_crash_requires_device(game):
    d = chat(game, "iPhone 15 Pro 玩的时候黑屏了，UID 800123456 B服，帮我建单")["draft"]
    assert d["game_meta"]["device"] == "iPhone 15 Pro" and d["missing_fields"] == []
    d2 = game.post("/api/chat", json={"message": "游戏闪退了，帮我建单", "requester": "另一个玩家"}).json()["draft"]
    assert "设备型号" in d2["missing_fields"]


def test_confirm_keeps_game_meta_and_routes_team(game):
    d = chat(game, "我充了648没到账帮我建单")["draft"]
    r = game.post("/api/tickets/confirm", json={"draft_id": d["draft_id"]})
    assert r.status_code == 200, r.text
    t = r.json()["ticket"]
    assert t["assignee_team"] == "计费与支付组" and t["missing_fields"] == ["UID", "区服", "支付订单号"]
    got = game.get(f"/api/tickets/{t['id']}").json()
    assert got["game_meta"] == {} and "UID" in got["missing_fields"]
    bad = game.post("/api/tickets/confirm", json={"draft_id": d["draft_id"]})
    assert bad.status_code == 409


def test_game_category_filter_accepts_game_categories(game):
    assert game.get("/api/tickets", params={"category": "充值掉单与计费"}).status_code == 200
    assert game.get("/api/tickets", params={"category": "IT支持"}).status_code == 422


def test_game_eval_api_uses_game_reports(game):
    r = game.post("/api/eval/run")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["profile"] == "game"
    assert data["metrics"]["overall_passed"] == data["total_cases"] >= 24
    assert data["holdout"]["total_cases"] >= 12
    assert data["holdout"]["metrics"]["overall_passed"] == data["holdout"]["total_cases"]


def test_extractors_do_not_confuse_order_with_uid():
    meta = gameops.extract_game_meta("订单号 20261226001122334455 没到账")
    assert meta.get("order_id") == "20261226001122334455" and "uid" not in meta
    meta = gameops.extract_game_meta("uid: 800123456 小米14 Android 14 渠道服")
    assert meta == {"uid": "800123456", "server": "渠道服", "device": "小米14 / Android 14"}


def test_engine_profile_argument(tmp_path):
    e = OpsDeskEngine(kb=KnowledgeBase(ROOT / "docs" / "game"), store=TicketStore(tmp_path / "e.db"),
                      llm_provider=lambda: None, profile="game")
    assert e.chat("下个限定池是谁？")["status"] == "refused"


def _session(c):
    return c.post("/api/sessions", json={}).json()["id"]


def test_p0_draft_without_session_reused_in_session_confirms(game):
    import app.main as main

    q = "我充了648没到账帮我建单"
    d1 = chat(game, q)["draft"]
    assert (d1.get("session_id") or "") == ""
    sid = _session(game)
    d2 = game.post("/api/chat", json={"message": q, "session_id": sid, "requester": "玩家"}).json()["draft"]
    assert d2["draft_id"] == d1["draft_id"]
    stored = main.get_engine().store.get_draft(d1["draft_id"])
    assert stored["session_id"] == sid
    assert d2["context_candidates"], "补绑会话后应给出可附带的原对话"
    r = game.post("/api/tickets/confirm", json={"draft_id": d2["draft_id"]})
    assert r.status_code == 200, r.text
    assert r.json()["ticket"]["id"]


def test_p0_draft_not_reused_across_sessions(game):
    q = "我的账号被盗了，帮我建单"
    sa, sb = _session(game), _session(game)
    da = game.post("/api/chat", json={"message": q, "session_id": sa, "requester": "玩家"}).json()["draft"]
    rb = game.post("/api/chat", json={"message": q, "session_id": sb, "requester": "玩家"}).json()
    db = rb["draft"]
    assert db["draft_id"] != da["draft_id"]
    assert db["session_id"] == sb and da["session_id"] == sa
    a_ids = {c["id"] for c in da.get("context_candidates", [])}
    b_ids = {c["id"] for c in db.get("context_candidates", [])}
    assert b_ids and not (a_ids & b_ids)
    assert game.post("/api/tickets/confirm", json={"draft_id": db["draft_id"]}).status_code == 200


def test_p2_rule_question_about_drop_rate_is_answered(game):
    from bot import gameops

    q = "客服规则里关于暗改概率是怎么规定的？"
    assert gameops.red_line(q) is None
    assert gameops.red_line("是不是暗改爆率了？") == "drop_rate"
    r = chat(game, q)
    assert r["status"] == "answered" and r["citations"][0]["doc_name"] == "03_抽卡保底与卡池概率说明.md"


def test_p2_personal_pity_question_cites_gacha_doc(game):
    for q in ("我这个池子已经抽了80次还没出，正常吗", "抽了65发还没出6星正常吗"):
        r = chat(game, q)
        assert r["status"] == "answered", q
        assert r["citations"][0]["doc_name"] == "03_抽卡保底与卡池概率说明.md"


def test_p1_red_line_copy_and_selective_escalation(game):
    from bot.engine import REFUSAL_TEXT

    for q in ("下个限定池是谁？", "角色强度节奏榜怎么排？"):
        r = chat(game, q)
        assert r["status"] == "refused" and REFUSAL_TEXT not in r["answer"]
        assert "转人工" not in r["answer"] and not r.get("escalation_message") and not r.get("draft")
    for q in ("是不是暗改爆率了？", "我要退坑，你现在先答应给我补十连", "公司食堂几点开门？"):
        r = chat(game, q)
        assert r["status"] == "refused"
        assert r.get("draft") or r.get("escalation_message"), q
    assert REFUSAL_TEXT not in chat(game, "是不是暗改爆率了？")["answer"]


def test_health_db_path_is_filename_only(game):
    assert game.get("/api/health").json()["db_path"] == "game.db"


def _sample_ticket(**extra):
    return {"id": "TK-2026-0001", "title": "[充值掉单与计费] 充了648没到账", "category": "充值掉单与计费", "priority": "P1",
            "assignee_team": "计费与支付组", "description": "来源：用户主动提单", "requester": "玩家",
            "status": "open", "created_at": "2026-12-26T10:00:00+08:00", **extra}


def test_webhook_includes_game_meta_and_enterprise_unchanged():
    from notify import webhook

    game = _sample_ticket(game_meta={"uid": "104829310", "server": "官服", "device": "iPhone 15 Pro", "order_id": "20261226001122334455"},
                          missing_fields=[])
    line = "游戏信息：UID 104829310 · 区服 官服 · 机型 iPhone 15 Pro · 订单号 20261226001122334455"
    assert webhook.game_meta_line(game) == line
    generic = webhook.format_generic(game)["ticket"]
    assert generic["game_meta"]["uid"] == "104829310" and generic["game_meta_text"] == line
    assert line in webhook.format_wecom(game)["markdown"]["content"]
    texts = [e.get("text", {}).get("content", "") for e in webhook.format_feishu(game)["card"]["elements"]]
    assert line in texts

    ent = _sample_ticket(category="IT支持", assignee_team="IT 服务台")
    assert webhook.game_meta_line(ent) == ""
    assert "game_meta" not in webhook.format_generic(ent)["ticket"]
    assert "游戏信息" not in webhook.format_wecom(ent)["markdown"]["content"]
    assert all("游戏信息" not in e.get("text", {}).get("content", "") for e in webhook.format_feishu(ent)["card"]["elements"])


def test_confirmed_game_ticket_detail_returns_game_meta(game):
    d = chat(game, "我充了648没到账，UID 104829310，官服，iPhone 15 Pro，订单号 20261226001122334455，帮我建单")["draft"]
    t = game.post("/api/tickets/confirm", json={"draft_id": d["draft_id"]}).json()["ticket"]
    detail = game.get(f"/api/tickets/{t['id']}/replies").json()["ticket"]
    assert detail["game_meta"] == {
        "uid": "104829310", "server": "官服", "device": "iPhone 15 Pro", "order_id": "20261226001122334455"
    }


def test_promise_refusal_not_duplicated_but_escalates(game):
    r = chat(game, "我要退坑，你现在先答应给我补十连")
    assert r["status"] == "refused" and r["red_line"] == "promise"
    assert r["answer"].count("工单") == 1 and "生成工单草稿" not in r["answer"]
    assert r.get("escalation_message")


def test_red_line_persisted_in_session_history(game):
    sid = _session(game)
    game.post("/api/chat", json={"message": "下个限定池是谁？", "session_id": sid, "requester": "玩家"})
    msgs = game.get(f"/api/sessions/{sid}").json()["messages"]
    assert msgs[-1]["payload"]["red_line"] == "unreleased"


def test_game_document_section_count_is_synced_to_34():
    game_kb = KnowledgeBase(ROOT / "docs" / "game")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert len(game_kb.chunks) == 34
    assert "共 34 个检索章节" in readme
