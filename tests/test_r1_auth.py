"""v0.3 登录、权限与身份审计测试（OPSDESK_AUTH_PROVIDER=local）。T1–T11 对应需求单 R1 的用例编号。"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tickets.auth as auth_mod  # noqa: E402
from bot.engine import OpsDeskEngine, _clean_snippet  # noqa: E402
from kb.retriever import KnowledgeBase  # noqa: E402
from tickets.settings import SettingsStore  # noqa: E402
from tickets.store import AUDIT_ACTIONS, TicketStore  # noqa: E402

INIT, PW = "Init-Passw0rd-01", "Test-Passw0rd-99"
IT, HR = "IT 服务台", "人力资源部"
KEY = "sk-test-abcdefghijkl9876"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for k in ("OPENAI_API_KEY", "LLM_API_KEY", "OPSDESK_AUTH_SECRET", "OPSDESK_SESSION_HOURS", "OPSDESK_COOKIE_SECURE",
              "OPSDESK_UPLOADS_DIR", "OPSDESK_ALLOW_PRIVATE_LLM", "OPSDESK_ALLOW_PRIVATE_WEBHOOK"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPSDESK_AUTH_PROVIDER", "local")
    monkeypatch.setenv("OPSDESK_ADMIN_INIT_PASSWORD", INIT)
    monkeypatch.setenv("OPSDESK_DB_PATH", str(tmp_path / "auth.db"))
    monkeypatch.setenv("OPSDESK_STREAM_DELAY_MS", "0")
    monkeypatch.setattr(auth_mod, "SCRYPT_N", 2**10)  # 只为加快测试；正式参数另有用例检查
    monkeypatch.setattr(auth_mod, "SCRYPT_P", 1)


class Api:
    """像浏览器一样保存 Cookie，并自动带上 CSRF Token。"""

    def __init__(self, main):
        from fastapi.testclient import TestClient

        self.http = TestClient(main.app)
        self.csrf = True

    def __call__(self, method, path, **kw):
        headers = dict(kw.pop("headers", {}))
        if self.csrf and self.http.cookies.get("opsdesk_csrf"):
            headers.setdefault("X-CSRF-Token", self.http.cookies["opsdesk_csrf"])
        return self.http.request(method, path, headers=headers, **kw)

    def login(self, username, password=PW):
        return self("POST", "/api/auth/login", json={"username": username, "password": password})


@pytest.fixture()
def main():
    import app.main as m

    m._engine = m._auth = None
    yield m
    m._engine = m._auth = None


@pytest.fixture()
def new(main):
    return lambda: Api(main)


@pytest.fixture()
def admin(new):
    a = new()
    assert a.login("admin", INIT).status_code == 200
    r = a("POST", "/api/auth/change-password", json={"old_password": INIT, "new_password": PW})
    assert r.status_code == 200, r.text
    return a


@pytest.fixture()
def make(admin, new):
    def _make(username, role="employee", department="研发部", display_name=None):
        r = admin("POST", "/api/users", json={"username": username, "display_name": display_name or username, "department": department,
                                              "role": role, "password": INIT})
        assert r.status_code == 201, r.text
        a = new()
        assert a.login(username, INIT).status_code == 200
        assert a("POST", "/api/auth/change-password", json={"old_password": INIT, "new_password": PW}).status_code == 200
        a.id = r.json()["user"]["id"]
        return a

    return _make


def logs(admin, action):
    return admin("GET", f"/api/audit?limit=1000&action={action}").json()["logs"]


def draft(api, message="我的笔记本电脑坏了，需要报修", **extra):
    r = api("POST", "/api/chat", json={"message": message, **extra})
    assert r.status_code == 200, r.text
    return r.json()["draft"]


def ticket(api, message="我的笔记本电脑坏了，需要报修"):
    r = api("POST", "/api/tickets/confirm", json={"draft_id": draft(api, message)["draft_id"]})
    assert r.status_code == 200, r.text
    return r.json()["ticket"]


def chain_ok(admin):
    r = admin("GET", "/api/audit/verify").json()
    assert r["ok"], r
    return r


# ---------------- T1 必须登录 ----------------
def test_t1_every_api_requires_login(main, new):
    """遍历真实路由表，以后新增接口忘了加登录也会在这里失败。"""
    anon, seen = new(), 0
    for route in main.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/") or path in ("/api/health", "/api/auth/login", "/api/auth/me"):
            continue
        for method in route.methods - {"HEAD", "OPTIONS"}:
            r = anon(method, re.sub(r"{\w+}", "x", path), json={} if method != "GET" else None)
            assert r.status_code == 401, (method, path, r.status_code)
            seen += 1
    assert seen >= 25


def test_t1_public_endpoints(new):
    anon = new()
    h = anon("GET", "/api/health")
    assert h.status_code == 200 and "db_path" not in h.json()
    assert anon("GET", "/api/auth/me").json() == {"authenticated": False, "provider": "local"}
    assert anon("GET", "/").status_code == 200


def test_t1_host_header_cannot_bypass_login(new):
    for host in ("x/?", "x/static/#", "x\\"):
        assert new()("GET", "/api/tickets", headers={"Host": host}).status_code in (400, 401)


# ---------------- T2 会话令牌 ----------------
def test_t2_tampered_cookie_rejected(admin, new):
    token = admin.http.cookies["opsdesk_session"]
    step = max(1, len(token) // 40)
    for i in [*range(0, len(token), step), len(token) - 1]:
        bad = new()
        bad.http.cookies.set("opsdesk_session", token[:i] + ("A" if token[i] != "A" else "B") + token[i + 1:])
        assert bad("GET", "/api/tickets").status_code == 401, i


@pytest.mark.parametrize("token", ["", ".", "abc", "e30.", "a.b.c", "e30." + "0" * 64, "é.é"])
def test_t2_garbage_cookie_rejected(new, token):
    r = new()("GET", "/api/tickets", headers={"Cookie": f"opsdesk_session={token}".encode("utf-8")})
    assert r.status_code == 401


def test_t2_forged_role_with_other_secret_rejected(admin, new, main, tmp_path):
    other = auth_mod.AuthService(TicketStore(tmp_path / "other.db"), SettingsStore(TicketStore(tmp_path / "other.db")))
    bad = new()
    bad.http.cookies.set("opsdesk_session", other.issue_token(main.get_auth().users.get("u_admin")))
    assert bad("GET", "/api/users").status_code == 401


def test_token_payload_and_cookie_flags(new, monkeypatch):
    monkeypatch.setenv("OPSDESK_SESSION_HOURS", "2")
    monkeypatch.setenv("OPSDESK_COOKIE_SECURE", "1")
    r = new().login("admin", INIT)
    session, csrf = (next(c for c in r.headers.get_list("set-cookie") if c.startswith(n)) for n in ("opsdesk_session", "opsdesk_csrf"))
    assert "HttpOnly" in session and "SameSite=lax" in session and "Secure" in session and "Max-Age=7200" in session
    assert "HttpOnly" not in csrf and "Secure" in csrf
    payload = json.loads(base64.urlsafe_b64decode(session.split("=", 1)[1].split(".")[0].strip('"')))
    assert set(payload) == {"user_id", "role", "department", "token_version", "iat", "exp"}
    assert payload["exp"] - payload["iat"] == 7200


def test_expired_token_rejected(admin, monkeypatch):
    real = auth_mod.time.time
    monkeypatch.setattr(auth_mod.time, "time", lambda: real() + 8 * 3600 - 60)
    assert admin("GET", "/api/users").status_code == 200
    monkeypatch.setattr(auth_mod.time, "time", lambda: real() + 8 * 3600 + 1)
    assert admin("GET", "/api/users").status_code == 401


def test_secret_persists_across_restart(admin, main):
    main._engine = main._auth = None
    assert admin("GET", "/api/users").status_code == 200
    assert "secret" not in admin("GET", "/api/settings").text.replace("secret_", "")


def test_frontend_never_uses_local_storage():
    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert "localStorage" not in js and "sessionStorage" not in js


# ---------------- T3 防爆破 ----------------
def test_t3_lock_after_five_failures(admin, make, new, main, monkeypatch):
    make("alice")
    a = new()
    assert [a.login("alice", "wrong").status_code for _ in range(5)] == [401] * 5
    r = a.login("ALICE")  # 大小写不能绕过
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 800 and "分钟" in r.json()["detail"]
    assert new().login("admin").status_code == 200  # 不影响其他账号
    now = main.get_auth().limiter.now
    monkeypatch.setattr(main.get_auth().limiter, "now", lambda: now() + 15 * 60 + 1, raising=False)
    assert a.login("alice", "wrong").status_code == 401  # 到期后重新计数，不会错一次又锁
    assert a.login("alice").status_code == 200
    reasons = [x["detail"]["reason"] for x in logs(admin, "login_failed")]
    assert reasons.count("bad_password") == 6 and reasons.count("locked") == 1


def test_t3_success_resets_counter(admin, make, new):
    make("alice")
    a = new()
    for _ in range(3):
        assert [a.login("alice", "wrong").status_code for _ in range(4)] == [401] * 4
        assert a.login("alice").status_code == 200


def test_t3_ip_lock_after_twenty_failures(new):
    a = new()
    assert {a.login(f"nobody{i}", "wrong").status_code for i in range(20)} == {401}
    assert a.login("admin", INIT).status_code == 429


def test_t3_parallel_guesses_cannot_exceed_limit(main):
    auth, results = main.get_auth(), []

    def guess():
        try:
            auth.login("admin", "wrong", "10.0.0.1", "")
        except Exception as e:
            results.append(type(e).__name__)

    threads = [threading.Thread(target=guess) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("LoginFailed") == 5 and results.count("Locked") == 15


def test_login_error_does_not_reveal_whether_user_exists(admin, make, new):
    bob = make("bob")
    admin("PATCH", f"/api/users/{bob.id}", json={"is_active": False, "confirm": True})
    a = new()
    answers = {(r.status_code, r.text) for r in (a.login("nobody", "wrong"), a.login("admin", "wrong"), a.login("bob"))}
    assert len(answers) == 1


# ---------------- T4 / T5 数据隔离 ----------------
def test_t4_employee_sees_only_own_data(admin, make):
    a, b = make("alice"), make("bob")
    ta, tb = ticket(a), ticket(b)
    sa = a("POST", "/api/sessions", json={}).json()["id"]
    b("POST", "/api/sessions", json={})
    assert [t["id"] for t in a("GET", "/api/tickets").json()["tickets"]] == [ta["id"]]
    assert [s["id"] for s in a("GET", "/api/sessions").json()["sessions"]] == [sa]
    assert {d["requester_id"] for d in a("GET", "/api/tickets/drafts").json()["drafts"]} == {a.id}
    assert {t["id"] for t in admin("GET", "/api/tickets").json()["tickets"]} == {ta["id"], tb["id"]}
    assert a("GET", "/api/sessions?scope=all").status_code == 403
    assert len(admin("GET", "/api/sessions?scope=all").json()["sessions"]) == 2


def test_t4_same_display_name_never_shares_data(make):
    """两个人都叫「张伟」：工单、会话、草稿查重都必须分开。"""
    a, b = make("zhangwei1", display_name="张伟"), make("zhangwei2", display_name="张伟")
    da, db = draft(a), draft(b)
    assert da["draft_id"] != db["draft_id"] and da["requester"] == db["requester"] == "张伟"
    assert draft(a)["draft_id"] == da["draft_id"]  # 同一个人仍然沿用
    ta = ticket(a)
    assert ta["requester_id"] == a.id
    assert b("GET", "/api/tickets").json()["count"] == 0 and b("GET", f"/api/tickets/{ta['id']}").status_code == 404


def test_t4_renaming_user_keeps_ownership(admin, make):
    a = make("alice", display_name="旧名字")
    t = ticket(a)
    assert admin("PATCH", f"/api/users/{a.id}", json={"display_name": "新名字"}).status_code == 200
    assert [x["id"] for x in a("GET", "/api/tickets").json()["tickets"]] == [t["id"]]


@pytest.mark.parametrize("role,dept", [("employee", "研发部"), ("agent", HR)])
def test_t5_others_resources_look_nonexistent(make, role, dept):
    a, b = make("alice"), make("bob", role, dept)
    sid = a("POST", "/api/sessions", json={}).json()["id"]
    did, tid = draft(a, "键盘坏了，需要报修")["draft_id"], ticket(a)["id"]
    cases = [
        ("GET", "/api/sessions/{}", sid, None), ("DELETE", "/api/sessions/{}?confirm=true", sid, None), ("DELETE", "/api/sessions/{}", sid, None),
        ("POST", "/api/chat", sid, {"message": "你好", "session_id": "{}"}),
        ("POST", "/api/chat/stream", sid, {"message": "你好", "session_id": "{}"}),
        ("POST", "/api/tickets/confirm", did, {"draft_id": "{}"}),
        ("POST", "/api/tickets/drafts/{}/confirm", did, {}), ("POST", "/api/tickets/drafts/{}/cancel", did, {}),
        ("GET", "/api/tickets/{}", tid, None), ("PATCH", "/api/tickets/{}/status", tid, {"status": "closed"}),
    ]
    for method, path, real, body in cases:
        got = []
        for rid in (real, real[:-1] + ("x" if real[-1] != "x" else "y")):
            js = json.loads(json.dumps(body).replace("{}", rid)) if body else body
            r = b(method, path.replace("{}", rid), json=js)
            got.append((r.status_code, r.text.replace(rid, "ID")))
        assert got[0] == got[1] and got[0][0] == 404, (method, path, got)


def test_admin_can_read_but_not_speak_in_others_session(admin, make):
    a = make("alice")
    sid = a("POST", "/api/sessions", json={}).json()["id"]
    assert admin("GET", f"/api/sessions/{sid}").status_code == 200
    assert admin("POST", "/api/chat", json={"message": "你好", "session_id": sid}).status_code == 404


# ---------------- T6 / T7 角色 ----------------
def calls(sid, did, tid, uid):
    return [
        ("POST", "/api/chat", {"message": "你好"}), ("POST", "/api/sessions", {}), ("DELETE", f"/api/sessions/{sid}?confirm=true", None),
        ("POST", "/api/tickets/confirm", {"draft_id": did}), ("POST", f"/api/tickets/drafts/{did}/cancel", {}),
        ("PATCH", f"/api/tickets/{tid}/status", {"status": "in_progress"}), ("DELETE", "/api/kb/doc/a.md?confirm=true", None),
        ("POST", "/api/settings", {"confirm": True}), ("POST", "/api/settings/test-webhook", None), ("POST", "/api/eval/run", None),
        ("POST", "/api/users", {"username": "x1", "display_name": "x"}), ("PATCH", f"/api/users/{uid}", {"display_name": "x"}),
    ]


def test_t6_auditor_is_read_only(make):
    a, aud = make("alice"), make("audrey", "auditor", "审计部")
    sid = a("POST", "/api/sessions", json={}).json()["id"]
    did, tid = draft(a, "键盘坏了，需要报修")["draft_id"], ticket(a)["id"]
    for method, path, body in calls(sid, did, tid, a.id):
        assert aud(method, path, json=body).status_code == 403, (method, path)
    assert aud("POST", "/api/kb/upload", files={"file": ("a.md", b"# a\nb")}).status_code == 403
    for path in ("/api/audit", "/api/audit/verify", "/api/eval-report", "/api/tickets", f"/api/tickets/{tid}", "/api/kb/docs"):
        assert aud("GET", path).status_code == 200, path
    assert aud("GET", "/api/tickets").json()["count"] == 1
    for path in ("/api/users", "/api/settings"):
        assert aud("GET", path).status_code == 403
    assert a("GET", f"/api/tickets/{tid}").json()["status"] == "open"


@pytest.mark.parametrize("role,dept", [("employee", "研发部"), ("agent", IT)])
def test_staff_cannot_reach_admin_areas(make, role, dept):
    u = make("user1", role, dept)
    for method, path, body in [("GET", "/api/audit", None), ("GET", "/api/audit/verify", None), ("GET", "/api/settings", None),
                               ("GET", "/api/users", None), ("GET", "/api/eval-report", None), *calls("x", "x", "x", "u_admin")[6:]]:
        assert u(method, path, json=body).status_code == 403, (method, path)
    assert u("POST", "/api/kb/upload", files={"file": ("a.md", b"# a\nb")}).status_code == 403
    assert u("GET", "/api/kb/docs").status_code == 200


def test_employee_cannot_change_own_ticket_status(make):
    a = make("alice")
    assert a("PATCH", f"/api/tickets/{ticket(a)['id']}/status", json={"status": "closed"}).status_code == 403


def test_agent_team_scope(admin, make):
    a, agent = make("alice"), make("itguy", "agent", IT)
    it, hr = ticket(a), ticket(a, "申请办理在职证明")
    assert it["assignee_team"] == IT and hr["assignee_team"] == HR
    assert [t["id"] for t in agent("GET", "/api/tickets").json()["tickets"]] == [it["id"]]
    assert agent("GET", f"/api/tickets/{hr['id']}").status_code == 404
    r = agent("PATCH", f"/api/tickets/{it['id']}/status", json={"status": "in_progress", "note": "已联系本人"})
    assert r.status_code == 200 and r.json()["ticket"]["status"] == "in_progress"
    log = logs(admin, "ticket_status_updated")[0]
    assert log["actor"] == agent.id and log["detail"]["note"] == "已联系本人" and log["detail"]["display_name"] == "itguy"
    # 自己提交、别的团队受理：看得到，不能改状态
    own = ticket(agent, "申请办理在职证明")
    assert agent("GET", f"/api/tickets/{own['id']}").status_code == 200
    assert agent("PATCH", f"/api/tickets/{own['id']}/status", json={"status": "closed"}).status_code == 403
    # 换部门立即生效，不需要重新登录
    admin("PATCH", f"/api/users/{agent.id}", json={"department": HR})
    assert {t["id"] for t in agent("GET", "/api/tickets").json()["tickets"]} == {hr["id"], own["id"]}


def test_jointly_assigned_ticket_visible_to_both_departments(make):
    a = make("alice")
    did = draft(a)["draft_id"]
    joint = a("POST", "/api/tickets/confirm", json={"draft_id": did, "category": "行政人事"}).json()["ticket"]
    assert joint["assignee_team"] == "人力资源部 / 行政部"
    hr, office, it = make("hr1", "agent", HR), make("office1", "agent", "行政部"), make("it1", "agent", IT)
    for who, status in ((hr, "in_progress"), (office, "resolved")):
        assert who("GET", "/api/tickets").json()["count"] == 1
        assert who("PATCH", f"/api/tickets/{joint['id']}/status", json={"status": status}).status_code == 200
    assert it("GET", "/api/tickets").json()["count"] == 0 and it("GET", f"/api/tickets/{joint['id']}").status_code == 404


def test_agent_department_must_be_a_team(admin):
    r = admin("POST", "/api/users", json={"username": "x1", "display_name": "x", "role": "agent", "department": "IT服务台"})
    assert r.status_code == 422 and IT in r.json()["detail"]


def test_t7_admin_full_access(admin, make, main, monkeypatch):
    a = make("alice")
    sid = a("POST", "/api/sessions", json={}).json()["id"]
    did, tid = draft(a, "键盘坏了，需要报修")["draft_id"], ticket(a)["id"]
    from eval import run_eval as harness

    monkeypatch.setattr(harness, "run", lambda *x, **k: None)
    assert admin("POST", "/api/kb/upload", files={"file": ("a.md", "# 测试\n内容".encode())}).status_code == 201
    for method, path, body in calls(sid, did, tid, a.id):
        assert admin(method, path, json=body).status_code in ((200, 201, 409) if "cancel" in path else (200, 201)), (method, path)
    for path in ("/api/audit", "/api/users", "/api/settings", "/api/eval-report", "/api/tickets/drafts"):
        assert admin("GET", path).status_code == 200


# ---------------- T8 身份冒用 ----------------
@pytest.mark.parametrize("path", ["/api/chat", "/api/chat/stream"])
def test_t8_spoofed_requester_ignored_and_audited(admin, make, path):
    a = make("alice", display_name="艾丽斯")
    assert a("POST", path, json={"message": "我的笔记本电脑坏了，需要报修", "requester": "老板"}).status_code == 200
    d = a("GET", "/api/tickets/drafts").json()["drafts"][0]
    assert (d["requester"], d["requester_id"]) == ("艾丽斯", a.id)
    log = logs(admin, "identity_override_attempt")
    assert len(log) == 1 and log[0]["actor"] == a.id
    assert log[0]["detail"]["attempted"] == "老板" and log[0]["detail"]["display_name"] == "艾丽斯" and log[0]["detail"]["path"] == path
    assert all(x["actor"] != "老板" for x in admin("GET", "/api/audit?limit=1000").json()["logs"])


def test_t8_own_identity_is_not_flagged(admin, make):
    a = make("alice", display_name="艾丽斯")
    for name in ("alice", "艾丽斯", a.id, " 艾丽斯 ", "", None):
        assert a("POST", "/api/chat", json={"message": "你好", "requester": name}).status_code == 200
    a("POST", "/api/chat", json={"message": "你好"})
    assert logs(admin, "identity_override_attempt") == []


def test_t8_spoofed_actor_ignored(admin, make):
    a, agent = make("alice"), make("itguy", "agent", IT)
    did = draft(a)["draft_id"]
    t = a("POST", f"/api/tickets/drafts/{did}/confirm", json={"actor": "admin"}).json()["ticket"]
    agent("PATCH", f"/api/tickets/{t['id']}/status", json={"status": "closed", "actor": "alice"})
    assert logs(admin, "ticket_confirmed")[0]["actor"] == a.id
    assert logs(admin, "ticket_status_updated")[0]["actor"] == agent.id
    assert [x["detail"]["attempted"] for x in logs(admin, "identity_override_attempt")] == ["alice", "admin"]


# ---------------- T9 令牌失效 ----------------
def clone(api, new):
    c = new()
    for k in ("opsdesk_session", "opsdesk_csrf"):
        c.http.cookies.set(k, api.http.cookies[k])
    return c


def test_t9_change_password_revokes_old_tokens(admin, make, new):
    a = make("alice")
    old = clone(a, new)
    assert old("GET", "/api/tickets").status_code == 200
    assert a("POST", "/api/auth/change-password", json={"old_password": PW, "new_password": "Another-Pass-1"}).status_code == 200
    assert old("GET", "/api/tickets").status_code == 401
    assert a("GET", "/api/tickets").status_code == 200  # 当前页面拿到了新令牌
    assert new().login("alice", PW).status_code == 401 and new().login("alice", "Another-Pass-1").status_code == 200
    log = logs(admin, "password_changed")[0]
    assert log["actor"] == a.id and "Another" not in json.dumps(log)


@pytest.mark.parametrize("change", [{"role": "auditor"}, {"is_active": False}, {"password": "Reset-Passw0rd"}])
def test_t9_admin_change_revokes_tokens(admin, make, change):
    a = make("alice")
    assert admin("PATCH", f"/api/users/{a.id}", json={**change, "confirm": True}).status_code == 200
    assert a("GET", "/api/tickets").status_code == 401


def test_change_password_rules(make):
    a = make("alice")
    for old, new_pw in (("wrong", "Another-Pass-1"), (PW, "short"), (PW, PW)):
        assert a("POST", "/api/auth/change-password", json={"old_password": old, "new_password": new_pw}).status_code == 422
    for _ in range(5):
        a("POST", "/api/auth/change-password", json={"old_password": "wrong", "new_password": "Another-Pass-1"})
    assert a("POST", "/api/auth/change-password", json={"old_password": PW, "new_password": "Another-Pass-1"}).status_code == 429


def test_must_change_password_is_enforced_by_server(new, admin):
    r = admin("POST", "/api/users", json={"username": "newbie", "display_name": "新人"})
    a = new()
    me = a.login("newbie", r.json()["initial_password"]).json()
    assert me["user"]["must_change_password"] is True and "password_hash" not in me["user"]
    blocked = a("GET", "/api/tickets")
    assert blocked.status_code == 403 and blocked.json()["code"] == "password_change_required"
    assert a("GET", "/api/auth/me").json()["authenticated"] is True
    r = a("POST", "/api/auth/change-password", json={"old_password": r.json()["initial_password"], "new_password": PW})
    assert r.json()["user"]["must_change_password"] is False and a("GET", "/api/tickets").status_code == 200


# ---------------- T10 CSRF ----------------
def test_t10_csrf(admin, new):
    admin.csrf = False
    post = lambda **h: admin("POST", "/api/sessions", json={}, headers=h).status_code  # noqa: E731
    assert post() == 403
    assert post(Origin="https://evil.example") == 403
    assert post(Origin="null") == 403
    assert post(Origin="http://[") == 403
    assert post(**{"X-CSRF-Token": "0" * 64}) == 403
    assert post(**{"X-CSRF-Token": "é".encode()}) == 403
    assert post(Origin="http://testserver") == 201
    assert post(**{"X-CSRF-Token": admin.http.cookies["opsdesk_csrf"]}) == 201
    # 双重提交也要与会话绑定：自己种一个相同的 Cookie 和请求头不能通过
    admin.http.cookies.set("opsdesk_csrf", "evil")
    assert post(**{"X-CSRF-Token": "evil"}) == 403
    assert new()("POST", "/api/auth/login", json={"username": "admin", "password": PW}, headers={"Origin": "https://evil.example"}).status_code == 403


@pytest.mark.parametrize("method,path", [("PATCH", "/api/users/u_admin"), ("DELETE", "/api/sessions/x"), ("POST", "/api/auth/logout")])
def test_t10_csrf_covers_all_write_methods(admin, method, path):
    admin.csrf = False
    assert admin(method, path, json={}, headers={"Origin": "https://evil.example"}).status_code == 403


# ---------------- T11 与认证审计 ----------------
def test_t11_audit_whitelist(main):
    store = main.get_engine().store
    with pytest.raises(ValueError):
        store.add_audit("x", "not_allowed", None, {})
    assert {"login_success", "login_failed", "logout", "password_changed", "user_created", "user_disabled", "role_changed",
            "identity_override_attempt"} <= set(AUDIT_ACTIONS)


def test_login_audit_details(admin, make, new):
    a = make("alice", display_name="艾丽斯")
    b = new()
    b("POST", "/api/auth/login", json={"username": "alice", "password": "wrong"}, headers={"User-Agent": "UA/1"})
    b("POST", "/api/auth/login", json={"username": "alice", "password": PW}, headers={"User-Agent": "UA/2"})
    assert b("POST", "/api/auth/logout").status_code == 200
    assert b("GET", "/api/tickets").status_code == 401
    fail, ok, out = (logs(admin, x)[0] for x in ("login_failed", "login_success", "logout"))
    assert fail["actor"] == "anonymous" and fail["target_id"] == a.id
    assert fail["detail"] == {"username": "alice", "provider": "local", "client_ip": "testclient", "user_agent": "UA/1", "reason": "bad_password"}
    assert ok["actor"] == a.id and ok["detail"]["user_agent"] == "UA/2" and ok["detail"]["display_name"] == "艾丽斯"
    assert out["actor"] == a.id
    dump = json.dumps(admin("GET", "/api/audit?limit=1000").json())
    assert PW not in dump and INIT not in dump
    chain_ok(admin)


def test_actor_is_user_id_everywhere(admin, make):
    a = make("alice", display_name="艾丽斯")
    ticket(a)
    a("POST", "/api/chat", json={"message": "请事假要找谁审批？"})
    a("POST", "/api/tickets/drafts/" + draft(a, "键盘坏了，需要报修")["draft_id"] + "/cancel")
    for action in ("kb_query", "ticket_drafted", "ticket_confirmed", "ticket_cancelled"):
        log = logs(admin, action)[0]
        assert log["actor"] == a.id and log["detail"]["display_name"] == "艾丽斯", action
    chain_ok(admin)


# ---------------- 敏感操作确认 ----------------
def test_confirm_required_and_audited(admin, make, monkeypatch):
    a = make("alice")
    admin("POST", "/api/kb/upload", files={"file": ("临时.md", "# 测试\n内容".encode())})
    sid = a("POST", "/api/sessions", json={"title": "旧会话"}).json()["id"]
    hook = "https://open.feishu.cn/open-apis/bot/v2/hook/11112222-secret-token"
    admin("POST", "/api/settings", json={"llm": {"api_key": KEY}, "confirm": True})
    cases = [
        (admin, "DELETE", "/api/kb/doc/临时.md", None, "kb_doc_deleted"),
        (a, "DELETE", f"/api/sessions/{sid}", None, "session_deleted"),
        (admin, "POST", "/api/settings", {"llm": {"api_key": "sk-new-000000001234"}, "webhook": {"url": hook}}, "settings_updated"),
        (admin, "PATCH", f"/api/users/{a.id}", {"role": "auditor"}, "role_changed"),
        (admin, "PATCH", f"/api/users/{a.id}", {"is_active": False}, "user_disabled"),
    ]
    for i, (who, method, path, body, action) in enumerate(cases):
        count = len(logs(admin, action))
        for bad in ("", "?confirm=false"):
            r = who(method, path + bad, json=body)
            assert r.status_code == 422 and "confirm=true" in r.json()["detail"], (method, path)
        assert len(logs(admin, action)) == count
        r = who(method, path, json={**body, "confirm": True}) if body and i % 2 == 0 else who(method, path + "?confirm=true", json=body)
        assert r.status_code == 200, r.text
        d = logs(admin, action)[0]["detail"]
        assert "before" in d and "after" in d and d["before"] != d["after"], action
    s = logs(admin, "settings_updated")[0]["detail"]
    assert s["before"]["llm"]["api_key_masked"] == "sk-***9876" and s["after"]["llm"]["api_key_masked"] == "sk-***1234"
    assert KEY not in json.dumps(s) and "11112222" not in json.dumps(s)
    assert logs(admin, "role_changed")[0]["detail"]["before"]["role"] == "employee"
    chain_ok(admin)


# ---------------- 用户管理 ----------------
def test_user_crud(admin, new):
    body = {"username": "alice", "display_name": "艾丽斯", "department": "研发部", "role": "employee"}
    r = admin("POST", "/api/users", json=body)
    assert r.status_code == 201 and re.fullmatch(r"u_[0-9a-f]{12}", r.json()["user"]["id"]) and len(r.json()["initial_password"]) == 16
    uid = r.json()["user"]["id"]
    assert admin("POST", "/api/users", json={**body, "username": "ALICE"}).status_code == 409
    for bad in ({"username": "a b"}, {"username": "x"}, {"role": "root"}, {"display_name": " "}, {"password": "short"}):
        assert admin("POST", "/api/users", json={**body, "username": "other", **bad}).status_code == 422, bad
    r = admin("PATCH", f"/api/users/{uid}", json={"department": "市场部"})
    assert r.json()["user"]["department"] == "市场部"
    assert logs(admin, "user_updated")[0]["detail"]["before"]["department"] == "研发部"
    assert admin("PATCH", "/api/users/u_none", json={"department": "x"}).status_code == 404
    assert admin("PATCH", f"/api/users/{uid}", json={"password": "Reset-Passw0rd"}).status_code == 200
    assert new().login("alice", "Reset-Passw0rd").json()["user"]["must_change_password"] is True
    text = admin("GET", "/api/users").text
    assert "scrypt" not in text and "password_hash" not in text and "token_version" not in text


def test_last_admin_is_protected(admin, make):
    for change in ({"role": "employee"}, {"is_active": False}):
        assert admin("PATCH", "/api/users/u_admin", json={**change, "confirm": True}).status_code == 409
    assert admin("PATCH", "/api/users/u_admin", json={"password": "Reset-Passw0rd"}).status_code == 409
    make("root2", "admin", "系统管理")
    assert admin("PATCH", "/api/users/u_admin", json={"role": "employee", "confirm": True}).status_code == 200


# ---------------- 初始化与配置 ----------------
def test_bootstrap_prints_random_password_once(main, monkeypatch, capsys):
    monkeypatch.delenv("OPSDESK_ADMIN_INIT_PASSWORD")
    from fastapi.testclient import TestClient

    with TestClient(main.app) as c:  # 启动时就创建，不等第一次访问
        out = capsys.readouterr().out
        password = re.search(r"密码：\s+(\S{16})\n", out).group(1)
        me = c.post("/api/auth/login", json={"username": "admin", "password": password}).json()["user"]
        assert (me["id"], me["role"], me["department"], me["must_change_password"]) == ("u_admin", "admin", "系统管理", True)
    main._engine = main._auth = None
    main.get_auth()
    assert "密码" not in capsys.readouterr().out
    assert password.encode() not in Path(main.get_engine().store.db_path).read_bytes()


def test_production_scrypt_parameters(monkeypatch):
    monkeypatch.undo()
    a, b = auth_mod.hash_password(PW), auth_mod.hash_password(PW)
    assert a != b and a.startswith("scrypt$16384$8$5$") and len(bytes.fromhex(a.split("$")[4])) == 16
    assert auth_mod.verify_password(PW, a) and not auth_mod.verify_password(PW + "x", a) and not auth_mod.verify_password(PW, "broken")


@pytest.mark.parametrize("value", ["ldap", "oidc", "locall"])
def test_unsupported_provider_refuses_to_start(main, monkeypatch, value):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("OPSDESK_AUTH_PROVIDER", value)
    with pytest.raises(RuntimeError, match="OPSDESK_AUTH_PROVIDER"):
        with TestClient(main.app):
            pass


def test_short_secret_refused(main, monkeypatch):
    monkeypatch.setenv("OPSDESK_AUTH_SECRET", "123")
    with pytest.raises(RuntimeError, match="OPSDESK_AUTH_SECRET"):
        main.get_auth()


def test_console_password_reset(admin, new, capsys):
    assert auth_mod.main(["reset-password", "admin"]) == 0
    password = re.search(r"密码：\s+(\S{16})\n", capsys.readouterr().out).group(1)
    assert admin("GET", "/api/users").status_code == 401
    assert new().login("admin", password).json()["user"]["must_change_password"] is True
    assert auth_mod.main(["reset-password", "nobody"]) == 1 and auth_mod.main([]) == 2


def test_none_mode_unchanged(main, monkeypatch, new):
    monkeypatch.delenv("OPSDESK_AUTH_PROVIDER")
    c = new()
    assert c("GET", "/api/auth/me").json() == {"authenticated": False, "provider": "none"}
    assert c("GET", "/api/users").status_code == 404 and c.login("admin", INIT).status_code == 404
    d = draft(c, requester="王五")
    assert (d["requester"], d["requester_id"]) == ("王五", "")
    sid = c("POST", "/api/sessions", json={}).json()["id"]
    assert c("DELETE", f"/api/sessions/{sid}").status_code == 200
    log = c("GET", "/api/audit?action=ticket_drafted").json()["logs"][0]
    assert log["actor"] == "王五" and "display_name" not in log["detail"]
    assert c("GET", "/api/audit?action=session_deleted").json()["count"] == 0


# ---------------- 从 v0.2.1 升级 ----------------
def make_v021_db(path):
    """按 v0.2.1 的表结构手工建库；哈希算法在这里独立实现一遍，用来证明算法没有变。"""
    ts, prev = "2026-12-24T12:00:00+08:00", "0" * 64
    conn = sqlite3.connect(path)
    cols = "title TEXT NOT NULL, category TEXT NOT NULL, priority TEXT NOT NULL, assignee_team TEXT NOT NULL, description TEXT NOT NULL, " \
           "source_question TEXT NOT NULL, requester TEXT NOT NULL"
    conn.executescript(f"""
        CREATE TABLE ticket_drafts (draft_id TEXT PRIMARY KEY, {cols}, reason TEXT NOT NULL DEFAULT 'direct_request',
            status TEXT NOT NULL DEFAULT 'pending', ticket_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE tickets (id TEXT PRIMARY KEY, {cols}, status TEXT NOT NULL DEFAULT 'open', draft_id TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
            target_id TEXT, detail_json TEXT NOT NULL, prev_hash TEXT, hash TEXT);
        CREATE TABLE counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
        CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
            payload_json TEXT, created_at TEXT NOT NULL);
        CREATE TRIGGER audit_logs_no_update BEFORE UPDATE ON audit_logs BEGIN SELECT RAISE(ABORT, 'append-only'); END;
        CREATE TRIGGER audit_logs_no_delete BEFORE DELETE ON audit_logs BEGIN SELECT RAISE(ABORT, 'append-only'); END;
    """)
    row = ("旧工单", "IT支持", "P2", IT, "描述", "电脑坏了", "alice")
    conn.execute(f"INSERT INTO tickets VALUES ('TK-OLD-1', {','.join('?' * 7)}, 'open', NULL, ?, ?)", (*row, ts, ts))
    conn.execute(f"INSERT INTO ticket_drafts VALUES ('DR-OLD', {','.join('?' * 7)}, 'direct_request', 'pending', NULL, ?, ?)", (*row, ts, ts))
    conn.execute("INSERT INTO chat_sessions VALUES ('S-OLD', '旧会话', ?, ?)", (ts, ts))
    for actor, action, target, detail in (("alice", "kb_query", None, '{"question": "年假"}'), ("alice", "ticket_confirmed", "TK-OLD-1", "{}")):
        h = hashlib.sha256(f"{prev}|{ts}|{actor}|{action}|{target or ''}|{detail}".encode()).hexdigest()
        conn.execute("INSERT INTO audit_logs (timestamp, actor, action, target_id, detail_json, prev_hash, hash) VALUES (?,?,?,?,?,?,?)",
                     (ts, actor, action, target, detail, prev, h))
        prev = h
    conn.commit()
    rows = conn.execute("SELECT * FROM audit_logs ORDER BY id").fetchall()
    conn.close()
    return rows


@pytest.fixture()
def old_rows(tmp_path):
    return make_v021_db(tmp_path / "auth.db")


def test_migration_from_v021(old_rows, main, admin, make):
    store = main.get_engine().store
    with store._conn() as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM audit_logs ORDER BY id LIMIT 2")] == old_rows  # 历史记录一个字节都没动
    assert chain_ok(admin)["total"] > 2
    assert admin("GET", "/api/tickets/TK-OLD-1").json()["requester_id"] == ""
    assert "S-OLD" in [s["id"] for s in admin("GET", "/api/sessions").json()["sessions"]]
    # 旧记录里填的名字恰好和新账号相同，也不会自动归给这个账号
    a = make("alice", display_name="alice")
    assert a("GET", "/api/tickets").json()["count"] == 0
    for path in ("/api/tickets/TK-OLD-1", "/api/sessions/S-OLD"):
        assert a("GET", path).status_code == 404
    assert a("POST", "/api/tickets/confirm", json={"draft_id": "DR-OLD"}).status_code == 404
    # 旧工单仍由受理团队处理；重复打开数据库不会出错
    agent = make("itguy", "agent", IT)
    assert [t["id"] for t in agent("GET", "/api/tickets").json()["tickets"]] == ["TK-OLD-1"]
    OpsDeskEngine(kb=KnowledgeBase(ROOT / "docs"), store=TicketStore(store.db_path))
    chain_ok(admin)


# ---------------- 脱敏手机号显示 ----------------
def test_masked_phone_keeps_asterisks_in_answer(admin):
    assert _clean_snippet("**重点**：手机号（如 138****5678）") == "重点：手机号（如 138****5678）"
    r = admin("POST", "/api/chat", json={"message": "客户数据用于演示前手机号要怎么脱敏？"}).json()
    assert r["status"] == "answered" and "138****5678" in r["answer"]


@pytest.mark.skipif(not shutil.which("node"), reason="需要 Node.js 才能运行前端函数")
def test_masked_phone_rendering_in_frontend():
    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    src = "\n".join(re.search(p, js, re.S | re.M).group(0) for p in (r"^const esc = .*?$", r"^function inline\(s\) {.*?^}"))
    cases = ["138****5678 和 139****1234", "**电话 138****5678**", "**粗** 与 `a`", "<b>"]
    out = subprocess.run(["node", "-e", src + f"\nconsole.log(JSON.stringify({json.dumps(cases)}.map(inline)))"],
                         capture_output=True, encoding="utf-8", check=True).stdout
    assert json.loads(out) == ["138****5678 和 139****1234", "<b>电话 138****5678</b>", "<b>粗</b> 与 <code>a</code>", "&lt;b&gt;"]



# ---------------- v0.3.1 B1：处理人只读查看工单原对话 ----------------
def _linked_ticket(api, message="我的笔记本电脑坏了，需要报修"):
    sid = api("POST", "/api/sessions", json={}).json()["id"]
    d = draft(api, message, session_id=sid)
    t = api("POST", "/api/tickets/confirm", json={"draft_id": d["draft_id"]}).json()["ticket"]
    assert t["session_id"] == sid
    return sid, t


def test_assigned_team_agent_reads_linked_session_readonly(admin, make):
    a = make("alice")
    sid, t = _linked_ticket(a)
    assert t["assignee_team"] == IT
    agent = make("itguy", "agent", IT)
    r = agent("GET", f"/api/sessions/{sid}")
    assert r.status_code == 404  # v0.3.2：处理人不再能读取别人的会话，改为读取工单的冻结快照
    # 只读：不能发言、不能删除
    assert agent("POST", "/api/chat", json={"message": "你好", "session_id": sid}).status_code == 404
    assert agent("POST", "/api/chat/stream", json={"message": "你好", "session_id": sid}).status_code == 404
    assert agent("DELETE", f"/api/sessions/{sid}?confirm=true").status_code == 404
    assert len(a("GET", f"/api/sessions/{sid}").json()["messages"]) == 2
    # 不出现在处理人的会话列表里
    assert sid not in [s["id"] for s in agent("GET", "/api/sessions").json()["sessions"]]
    chain_ok(admin)


def test_joint_team_agents_read_linked_session(make):
    a = make("alice")
    sid = a("POST", "/api/sessions", json={}).json()["id"]
    d = draft(a, session_id=sid)
    t = a("POST", "/api/tickets/confirm", json={"draft_id": d["draft_id"], "category": "行政人事"}).json()["ticket"]
    assert t["assignee_team"] == "人力资源部 / 行政部"
    for who in (make("hr1", "agent", HR), make("office1", "agent", "行政部")):
        assert who("GET", f"/api/sessions/{sid}").status_code == 404  # v0.3.2


def test_other_team_agent_and_other_employee_cannot_read_linked_session(make):
    a = make("alice")
    sid, _ = _linked_ticket(a)
    for who in (make("hr1", "agent", HR), make("bob"), make("audit1", "auditor")):
        assert who("GET", f"/api/sessions/{sid}").status_code == 404


def test_agent_cannot_read_session_linked_only_to_draft(make):
    a = make("alice")
    sid = a("POST", "/api/sessions", json={}).json()["id"]
    draft(a, "我的笔记本电脑坏了，需要报修", session_id=sid)  # 未确认，没有正式工单
    agent = make("itguy", "agent", IT)
    assert agent("GET", f"/api/sessions/{sid}").status_code == 404


def test_agent_department_change_applies_to_linked_session(admin, make):
    a = make("alice")
    sid, _ = _linked_ticket(a)
    agent = make("itguy", "agent", IT)
    assert agent("GET", f"/api/sessions/{sid}").status_code == 404  # v0.3.2
    admin("PATCH", f"/api/users/{agent.id}", json={"department": HR})
    assert agent("GET", f"/api/sessions/{sid}").status_code == 404
