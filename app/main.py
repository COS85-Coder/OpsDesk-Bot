"""OpsDesk-Bot FastAPI 服务。

启动：uvicorn app.main:app --reload
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Literal, Optional
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from bot.engine import OpsDeskEngine
from bot import profiles
from app import metrics as metrics_mod
from kb.gaps import build_report as build_gap_report
from kb.ingest import MAX_UPLOAD_BYTES, IngestError, TooLarge, sanitize_filename, save_upload
from kb.retriever import REFUSAL_THRESHOLD, KnowledgeBase
from notify.webhook import deliver
from tickets.auth import MAX_PASSWORD, AuthService, Locked, LoginFailed, User, auth_enabled, auth_provider, session_seconds
from tickets.settings import SettingsStore
from tickets.store import (
    parse_ids,
    _TZ, CATEGORIES, FINISHED_STATUSES, MAX_REPLY_CHARS, PRIORITIES, SLA_HOURS, TEAM_SEP, TICKET_STATUSES,
    Conflict, NotFound, TicketStore, now_iso, with_name,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
EVAL_SUMMARY = BASE_DIR.parent / "eval" / "eval_summary.json"
HOLDOUT_SUMMARY = BASE_DIR.parent / "eval" / "holdout_summary.json"
# 流式输出每个片段之间的间隔，只影响打字效果，不计入 latency_ms
STREAM_DELAY = float(os.environ.get("OPSDESK_STREAM_DELAY_MS", "12")) / 1000
STREAM_CHUNK_CHARS = 4

log = logging.getLogger("opsdesk")

SESSION_COOKIE, CSRF_COOKIE = "opsdesk_session", "opsdesk_csrf"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
PUBLIC_API = ("/api/health", "/api/auth/login", "/api/auth/me")
# 使用初始密码登录后，改密之前只能访问这几个接口
PASSWORD_CHANGE_API = ("/api/auth/change-password", "/api/auth/logout")


LOOPBACK_HOSTS = {"", "127.0.0.1", "localhost", "::1"}


def configured_hosts(argv: Optional[list] = None, env_host: Optional[str] = None) -> list:
    """收集本次启动用到的监听地址：环境变量 OPSDESK_HOST，以及命令行里的 --host / -h。"""
    argv = list(sys.argv if argv is None else argv)
    hosts = []
    env_host = os.environ.get("OPSDESK_HOST", "") if env_host is None else env_host
    if env_host.strip():
        hosts.append(env_host)
    for i, arg in enumerate(argv):
        if arg.startswith("--host="):
            hosts.append(arg.split("=", 1)[1])
        elif arg in ("--host", "-h") and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
            hosts.append(argv[i + 1])
    return hosts


def check_bind_guard(argv: Optional[list] = None, env_host: Optional[str] = None) -> None:
    """未启用登录时，只允许本机访问；监听地址不是本机就拒绝启动（启动脚本之外再加一道 Python 层检查）。"""
    if auth_provider() != "none":
        return
    bad = [h for h in configured_hosts(argv, env_host) if h.strip().strip("[]").lower() not in LOOPBACK_HOSTS]
    if bad:
        raise RuntimeError(
            f"未启用多人登录（OPSDESK_AUTH_PROVIDER 不是 local）时，只能监听本机地址，当前为 {', '.join(bad)}。"
            "请改回 127.0.0.1，或先设置 OPSDESK_AUTH_PROVIDER=local。"
        )


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    check_bind_guard()
    if auth_enabled():  # 启动时就创建管理员并显示初始密码，不等第一次访问；配置写错也在这里直接报错
        await run_in_threadpool(get_auth)
    yield


app = FastAPI(title="OpsDesk-Bot", version="0.5.2", description="企业知识库 + 工单流转 Bot", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# 结构化日志：OPSDESK_LOG_JSON=1 时每条请求输出一行 JSON，方便被 Loki / ELK 直接采集
LOG_JSON = os.environ.get("OPSDESK_LOG_JSON", "").strip().lower() in ("1", "true", "yes", "on")
METRICS_TOKEN = os.environ.get("OPSDESK_METRICS_TOKEN", "").strip()
REQUEST_ID_HEADER = "x-request-id"


class _JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = getattr(record, "payload", None)
        if payload is None:
            payload = {"level": record.levelname, "logger": record.name, "message": record.getMessage()}
        return json.dumps(payload, ensure_ascii=False)


def _setup_logging() -> None:
    if not LOG_JSON:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(_JsonLogFormatter())
    log.handlers = [handler]
    log.propagate = False
    log.setLevel(logging.INFO)


def _log_request(request: Request, status: int, ms: float, group: str) -> None:
    """一行一条请求日志：只记路径分组和账号 ID，不记查询串与请求体，避免把敏感内容写进日志。"""
    user = getattr(request.state, "user", None)
    payload = {
        "ts": now_iso(), "level": "INFO", "request_id": getattr(request.state, "request_id", ""),
        "method": request.method, "group": group, "status": status, "ms": round(ms, 2),
        "actor": user.id if user else "", "path": request.scope.get("path", ""),
    }
    if LOG_JSON:
        log.info("request", extra={"payload": payload})
    else:
        log.debug("%s %s -> %s %.1fms", payload["method"], payload["path"], status, ms)


def _group(path: str) -> str:
    """把路径归到接口分组，避免指标标签数量随工单编号无限膨胀。"""
    parts = [p for p in path.split("/") if p]
    if not parts:
        return "/"
    if parts[0] == "api":
        return "/api/" + (parts[1] if len(parts) > 1 else "")
    if parts[0] == "static":
        return "/static"
    return "/" + parts[0]


_setup_logging()


def _same_origin(request: Request, origin: str) -> bool:
    try:
        return urlsplit(origin).netloc == request.headers.get("host")
    except ValueError:
        return False


def _deny(status: int, detail: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"detail": detail, **extra}, status_code=status)


async def _json_body(request: Request) -> Dict[str, Any]:
    if "json" not in request.headers.get("content-type", ""):
        return {}
    try:
        body = json.loads(await request.body())
    except (ValueError, RecursionError):
        return {}  # 格式错误交给接口自己返回 422
    return body if isinstance(body, dict) else {}


@app.middleware("http")
async def guard(request: Request, call_next):
    """外层只做三件事：编号、计时、记录；权限判断仍在 _dispatch 里，保持单一入口。"""
    started = time.perf_counter()
    request.state.request_id = request.headers.get(REQUEST_ID_HEADER) or secrets.token_hex(8)
    response = None
    try:
        response = await _dispatch(request, call_next)
        return response
    finally:
        ms = (time.perf_counter() - started) * 1000
        status = getattr(response, "status_code", 500)
        group = _group(request.scope.get("path", ""))
        metrics_mod.observe_http(request.method, status, group, ms)
        _log_request(request, status, ms, group)
        if response is not None:
            response.headers.setdefault(REQUEST_ID_HEADER, request.state.request_id)


async def _dispatch(request: Request, call_next):
    """统一入口：未启用登录时只拦截跨站写入；启用后依次检查登录、CSRF、初始密码、只读角色和身份冒用。

    新增的 /api/ 接口默认需要登录，不会因为漏写检查而公开。
    """
    path = request.scope["path"]  # 不用 request.url.path：它受 Host 请求头影响，可能被伪造
    origin, unsafe = request.headers.get("origin"), request.method not in SAFE_METHODS
    same = bool(origin) and _same_origin(request, origin)
    cross_site = unsafe and bool(origin) and not same
    if not auth_enabled() or not path.startswith("/api/"):
        # 拒绝其他网站的页面在用户浏览器里悄悄调用本机接口（例如改 Webhook 地址）
        return _deny(403, "不允许跨站请求") if cross_site else await call_next(request)

    auth = await run_in_threadpool(get_auth)
    token = request.cookies.get(SESSION_COOKIE, "")
    user = await run_in_threadpool(auth.authenticate, token) if token else None
    request.state.user = user
    if path in PUBLIC_API:
        if cross_site:
            return _deny(403, "不允许跨站请求")
    else:
        if user is None:
            return _deny(401, "请先登录")
        if unsafe and not same and not auth.valid_csrf(token, request.headers.get("x-csrf-token")):
            return _deny(403, "请求校验失败，请刷新页面后重试")
        if user.must_change_password and path not in PASSWORD_CHANGE_API:
            return _deny(403, "请先修改初始密码", code="password_change_required")
        if unsafe:
            body = request.state.json_body = await _json_body(request)
            await run_in_threadpool(_check_identity, user, path, body)
            if user.role == "auditor" and not path.startswith("/api/auth/"):
                return _deny(403, "审计员只能查看，不能修改")
    response = await call_next(request)
    response.headers.setdefault("Cache-Control", "no-store")
    return response


def _check_identity(user: User, path: str, body: Dict[str, Any]) -> None:
    """请求里自带的身份一律不采用；与登录账号不符时留下审计记录。"""
    for field in ("requester", "actor"):
        value = body.get(field)
        claimed = str(value).strip() if value is not None else ""
        if claimed and claimed not in (user.id, user.username, user.display_name):
            _audit(user, "", "identity_override_attempt", None, {"field": field, "attempted": claimed[:200], "path": path})


_engine: Optional[OpsDeskEngine] = None
_settings: Optional[SettingsStore] = None
_auth: Optional[AuthService] = None
_init_lock = threading.Lock()
_kb_write_lock = threading.Lock()
_eval_lock = threading.Lock()


def get_engine() -> OpsDeskEngine:
    global _engine, _settings
    with _init_lock:
        db_path = os.environ.get("OPSDESK_DB_PATH")
        pid = profiles.profile_id()
        profile_db = profiles.db_path_for(pid)
        stale = _engine is not None and (
            (db_path and str(_engine.store.db_path) != str(Path(db_path)))
            or getattr(_engine, "profile", "enterprise") != pid
            or (not db_path and profile_db is not None and str(_engine.store.db_path) != str(profile_db))
        )
        if _engine is None or stale:
            if db_path:
                store = TicketStore(db_path)
            elif profile_db is not None:
                store = TicketStore(profile_db)
            else:
                store = TicketStore()
            # 上传目录默认与数据库放在一起：data/uploads/（游戏版为 data/uploads_game/，与企业版隔离）
            uploads = os.environ.get("OPSDESK_UPLOADS_DIR") or store.db_path.parent / profiles.profile(pid)["uploads_name"]
            _settings = SettingsStore(store)
            docs = profiles.docs_dir_for(pid) if (pid == "game" or os.environ.get("OPSDESK_DOCS_DIR")) else None
            kb = KnowledgeBase(docs, uploads_dir=uploads) if docs else KnowledgeBase(uploads_dir=uploads)
            _engine = OpsDeskEngine(kb=kb, store=store, llm_provider=_settings.llm_config, profile=pid)
        return _engine


def get_settings() -> SettingsStore:
    get_engine()
    assert _settings is not None
    return _settings


def get_auth() -> AuthService:
    global _auth
    engine, settings = get_engine(), get_settings()
    with _init_lock:
        if _auth is None or _auth.base is not engine.store:
            auth = AuthService(engine.store, settings)
            auth.bootstrap()
            _auth = auth
        return _auth


# ---------------- 身份与权限 ----------------
def current_user(request: Request) -> Optional[User]:
    """未启用登录时返回 None，各接口保持单机行为。"""
    if not auth_enabled():
        return None
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录")
    return user


def allow(*roles: str):
    def check(user: Optional[User] = Depends(current_user)) -> Optional[User]:
        if user and user.role not in roles:
            raise HTTPException(status_code=403, detail="没有权限执行这个操作")
        return user

    return check


ANY_ROLE = Depends(current_user)
MEMBER = Depends(allow("employee", "agent", "admin"))
REVIEWER = Depends(allow("auditor", "admin"))
ADMIN = Depends(allow("admin"))


def require_confirm(request: Request, user: Optional[User]) -> None:
    """敏感操作要带 confirm=true（网址参数或 JSON 字段）。单机模式下带不带都可以。"""
    if user is None or request.query_params.get("confirm", "").lower() in ("true", "1"):
        return
    if getattr(request.state, "json_body", {}).get("confirm") is not True:
        raise HTTPException(status_code=422, detail="这是敏感操作，需要带上 confirm=true 确认")


def _audit(user: Optional[User], fallback: str, action: str, target: Optional[str], detail: Dict[str, Any]) -> None:
    get_engine().store.add_audit(
        user.id if user else fallback, action, target, with_name(detail, user.display_name if user else "")
    )


def _own_only(user: Optional[User]) -> bool:
    return user is not None and user.role in ("employee", "agent")


class ChatRequest(BaseModel):
    message: str = Field(..., max_length=2000)
    requester: Optional[str] = Field(default="匿名用户", max_length=64)
    session_id: Optional[str] = Field(default=None, max_length=64)


class SessionRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=60)


class LLMSettings(BaseModel):
    enabled: Optional[bool] = None
    base_url: Optional[str] = Field(default=None, max_length=500)
    api_key: Optional[str] = Field(default=None, max_length=500)
    model: Optional[str] = Field(default=None, max_length=120)


class WebhookSettings(BaseModel):
    enabled: Optional[bool] = None
    type: Optional[Literal["feishu", "wecom", "generic"]] = None
    url: Optional[str] = Field(default=None, max_length=1000)


class SettingsRequest(BaseModel):
    confirm: Optional[bool] = None
    llm: Optional[LLMSettings] = None
    webhook: Optional[WebhookSettings] = None


class ConfirmRequest(BaseModel):
    actor: Optional[str] = Field(default=None, max_length=64)
    title: Optional[str] = Field(default=None, max_length=120)
    category: Optional[str] = None
    priority: Optional[str] = None
    description: Optional[str] = Field(default=None, max_length=4000)
    # v0.3.2：附带的原对话消息编号。不传 = 用默认（触发本轮）；[] = 不附带；[id...] = 只附带这些
    context_message_ids: Optional[List[int]] = Field(default=None, max_length=100)


class ConfirmByIdRequest(ConfirmRequest):
    draft_id: str = Field(..., max_length=64)


class CancelRequest(BaseModel):
    actor: Optional[str] = Field(default=None, max_length=64)


class StatusRequest(BaseModel):
    status: str
    actor: Optional[str] = Field(default=None, max_length=64)
    note: Optional[str] = Field(default="", max_length=500)


class ReplyRequest(BaseModel):
    body: str = Field(..., min_length=1, max_length=MAX_REPLY_CHARS)
    # 内部备注只在工单会话里对受理团队和管理员可见，不会进入提交人的进度页
    internal: bool = False
    actor: Optional[str] = Field(default=None, max_length=64)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=MAX_PASSWORD)


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., max_length=MAX_PASSWORD)
    new_password: str = Field(..., max_length=MAX_PASSWORD)


class UserCreateRequest(BaseModel):
    username: str = Field(..., max_length=32)
    display_name: str = Field(..., max_length=32)
    department: str = Field(default="", max_length=64)
    role: str = "employee"
    password: Optional[str] = Field(default=None, max_length=MAX_PASSWORD)


class UserPatchRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=32)
    department: Optional[str] = Field(default=None, max_length=64)
    role: Optional[str] = None
    is_active: Optional[bool] = None
    password: Optional[str] = Field(default=None, max_length=MAX_PASSWORD)
    confirm: Optional[bool] = None


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health() -> Dict[str, Any]:
    eng = get_engine()
    eng.kb.maybe_reload()
    out = {
        "status": "ok",
        "version": app.version,
        "docs_loaded": len(eng.kb.list_docs()),
        "chunks": len(eng.kb.chunks),
        "refusal_threshold": REFUSAL_THRESHOLD,
        "llm_enabled": get_settings().llm_config() is not None,
        "sla_hours": SLA_HOURS,
        "profile": profiles.profile_id(),
        "profile_meta": profiles.public_meta(),
    }
    if not auth_enabled():  # 这个接口不需要登录，多人模式下不公开服务器路径
        out["db_path"] = eng.store.db_path.name  # v0.5.1：只返回文件名，不暴露服务器上的完整路径
    return out


@app.get("/api/config")
def ui_config() -> Dict[str, Any]:
    """前端启动时读取的场景包信息：标题、角色称呼、快捷问题、工单分类与团队。不含任何敏感配置。"""
    return {"version": app.version, "profile": profiles.public_meta()}


@app.get("/metrics", include_in_schema=False)
def prometheus_metrics(request: Request, token: str = Query(default="")) -> Response:
    """Prometheus 抓取口。

    启用登录后默认只允许管理员（用会话 Cookie），或配置 OPSDESK_METRICS_TOKEN 后由抓取端带 token；
    单机模式下直接可读，因为本来就只有本机能访问。
    """
    if auth_enabled():
        given = token or request.headers.get("x-metrics-token", "")
        allowed = bool(METRICS_TOKEN) and secrets.compare_digest(given, METRICS_TOKEN)
        if not allowed:
            cookie = request.cookies.get(SESSION_COOKIE, "")
            user = get_auth().authenticate(cookie) if cookie else None
            if user is None or user.role != "admin":
                raise HTTPException(
                    status_code=401, detail="指标接口需要管理员登录，或提供正确的 OPSDESK_METRICS_TOKEN"
                )
    eng = get_engine()
    return Response(metrics_mod.render(eng.store, eng.kb), media_type="text/plain; version=0.0.4; charset=utf-8")


# ---------------- 登录 ----------------
def _set_cookies(response: Response, user: User) -> None:
    token = get_auth().issue_token(user)
    common = {"max_age": session_seconds(), "samesite": "lax", "path": "/",
              "secure": os.environ.get("OPSDESK_COOKIE_SECURE", "").strip() == "1"}
    response.set_cookie(SESSION_COOKIE, token, httponly=True, **common)
    response.set_cookie(CSRF_COOKIE, get_auth().csrf_token(token), httponly=False, **common)


def _me(user: Optional[User]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"authenticated": user is not None, "provider": auth_provider()}
    return {**out, "user": user.public()} if user else out


def _require_local() -> None:
    if not auth_enabled():
        raise HTTPException(status_code=404, detail="当前是单机模式，没有启用登录")


@app.get("/api/auth/me")
def auth_me(request: Request) -> Dict[str, Any]:
    return _me(getattr(request.state, "user", None))


@app.post("/api/auth/login", dependencies=[Depends(_require_local)])
def auth_login(req: LoginRequest, request: Request, response: Response) -> Dict[str, Any]:
    ip = request.client.host if request.client else "unknown"
    try:
        user = get_auth().login(req.username, req.password, ip, request.headers.get("user-agent", ""))
    except Locked as e:
        raise HTTPException(status_code=429, detail=str(e), headers={"Retry-After": str(e.retry_after)})
    except LoginFailed as e:
        raise HTTPException(status_code=401, detail=str(e))
    _set_cookies(response, user)
    return _me(user)


@app.post("/api/auth/logout", dependencies=[Depends(_require_local)])
def auth_logout(response: Response, user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    _audit(user, "", "logout", user.id, {"username": user.username})
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return {"ok": True}


@app.post("/api/auth/change-password", dependencies=[Depends(_require_local)])
def auth_change_password(req: ChangePasswordRequest, response: Response, user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    try:
        updated = get_auth().change_password(user, req.old_password, req.new_password)
    except Locked as e:
        raise HTTPException(status_code=429, detail=str(e), headers={"Retry-After": str(e.retry_after)})
    except (LoginFailed, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e))
    _set_cookies(response, updated)  # 其他设备上的登录全部失效，当前页面继续可用
    return _me(updated)


# ---------------- 用户管理 ----------------
@app.get("/api/users", dependencies=[Depends(_require_local)])
def list_users(user: Optional[User] = ADMIN) -> Dict[str, Any]:
    users = [u.public() for u in get_auth().users.list()]
    return {"users": users, "count": len(users)}


@app.post("/api/users", status_code=201, dependencies=[Depends(_require_local)])
def create_user(req: UserCreateRequest, user: Optional[User] = ADMIN) -> Dict[str, Any]:
    generated = None if req.password else secrets.token_urlsafe(12)
    try:
        created = get_auth().users.create(
            username=req.username, display_name=req.display_name, department=req.department, role=req.role,
            password=req.password or generated,
        )
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    _audit(user, "", "user_created", created.id, {"username": created.username, "after": _profile(created)})
    out: Dict[str, Any] = {"ok": True, "user": created.public()}
    if generated:
        out["initial_password"] = generated  # 只在这一次返回
    return out


def _profile(u: User) -> Dict[str, Any]:
    return {"display_name": u.display_name, "department": u.department, "role": u.role, "is_active": u.is_active}


@app.patch("/api/users/{user_id}", dependencies=[Depends(_require_local)])
def patch_user(user_id: str, req: UserPatchRequest, request: Request, user: Optional[User] = ADMIN) -> Dict[str, Any]:
    users = get_auth().users
    try:
        target = users.get(user_id)
        if req.password is not None and target.id == user.id:
            raise HTTPException(status_code=409, detail="修改自己的密码请使用「改密」，需要验证当前密码")
        if (req.role is not None and req.role != target.role) or (req.is_active is False and target.is_active):
            require_confirm(request, user)
        before, after = users.update(
            user_id, display_name=req.display_name, department=req.department, role=req.role,
            is_active=req.is_active, password=req.password,
        )
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    change = {"username": after.username, "before": _profile(before), "after": _profile(after)}
    if before.role != after.role:
        _audit(user, "", "role_changed", after.id, change)
    if before.is_active and not after.is_active:
        _audit(user, "", "user_disabled", after.id, change)
    if (before.display_name, before.department) != (after.display_name, after.department) or after.is_active > before.is_active:
        _audit(user, "", "user_updated", after.id, change)
    if req.password is not None:
        _audit(user, "", "password_changed", after.id, {"username": after.username, "method": "admin_reset"})
    return {"ok": True, "user": after.public()}


@app.get("/api/docs")
def list_docs(user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    docs = get_engine().kb.list_docs()
    return {"docs": docs, "total_chunks": sum(d["chunk_count"] for d in docs)}


def _require_session(
    session_id: Optional[str], user: Optional[User], *, chatting: bool = False
) -> None:
    """别人的会话和不存在的会话返回同样的 404。管理员能查看全部，但不能在别人的会话里发言。

    v0.3.2 起处理人不能再读取别人的会话；工单相关的原对话改为读取工单自己的冻结快照。
    """
    if not session_id:
        return
    try:
        owner = get_engine().sessions.get(session_id)["requester_id"]
        if user and owner != user.id and not (user.role == "admin" and (not chatting or owner == "")):
            raise NotFound(f"会话 {session_id} 不存在")
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


def _identity(req: ChatRequest, user: Optional[User]) -> Dict[str, str]:
    if user:
        return {"requester": user.display_name, "requester_id": user.id}
    return {"requester": req.requester or "匿名用户"}


def _attach_draft_context(result: Dict[str, Any], session_id: Optional[str]) -> None:
    """本轮消息写入 chat_messages 之后，为结果里的草稿记录可附带的原对话候选。

    候选 = 该会话截至本轮回答的最后 12 条消息；默认只勾选触发本轮的一问一答。
    沿用早先的草稿时保留原默认勾选，候选只在为空时补上，早先无关的对话不会被自动勾选。
    """
    draft = result.get("draft") if isinstance(result, dict) else None
    if not session_id or not draft or not draft.get("draft_id") or not result.get("message_id"):
        return
    store = get_engine().store
    assistant_id = int(result["message_id"])
    with store._conn() as conn:
        rows = conn.execute(
            "SELECT id, role FROM chat_messages WHERE session_id = ? AND id <= ? ORDER BY id", (session_id, assistant_id)
        ).fetchall()
        row = conn.execute("SELECT * FROM ticket_drafts WHERE draft_id = ?", (draft["draft_id"],)).fetchone()
    if row is None:
        return
    stored = dict(row)
    candidates = [r["id"] for r in rows][-12:]
    trigger = [r["id"] for r in rows if r["id"] <= assistant_id][-2:]
    trigger = [i for i in trigger if i in candidates]
    if not (stored.get("session_id") or "") and store.bind_draft_session(draft["draft_id"], session_id):
        # v0.5.1：无会话时创建的草稿在会话中被沿用，补绑到当前会话，并按本轮重新计算可附带的原对话
        stored.update(session_id=session_id, context_candidate_ids="", context_default_ids="")
        draft["session_id"] = session_id
    if (stored.get("session_id") or "") != session_id:
        return  # 草稿属于其他会话：不改写它的原对话候选
    old_candidates = parse_ids(stored.get("context_candidate_ids"))
    old_defaults = parse_ids(stored.get("context_default_ids"))
    new_candidates = old_candidates or candidates
    new_defaults = old_defaults or trigger
    if (new_candidates, new_defaults) != (old_candidates, old_defaults):
        store.set_draft_context_candidates(draft["draft_id"], new_candidates, new_defaults)
    stored.update(context_candidate_ids=json.dumps(new_candidates), context_default_ids=json.dumps(new_defaults))
    draft["context_candidate_ids"] = stored["context_candidate_ids"]
    draft["context_default_ids"] = stored["context_default_ids"]
    draft["context_candidates"] = store.draft_context_candidates(stored)
    if result.get("ticket_draft") is not None:
        result["ticket_draft"] = draft


@app.post("/api/chat")
def chat(req: ChatRequest, user: Optional[User] = MEMBER) -> Dict[str, Any]:
    _require_session(req.session_id, user, chatting=True)
    result = get_engine().chat(req.message, session_id=req.session_id, **_identity(req, user))
    _attach_draft_context(result, req.session_id)
    metrics_mod.observe_chat(result.get("status", "unknown"))
    return result


def _sse(event: str, data: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/chat/stream")
def chat_stream(req: ChatRequest, user: Optional[User] = MEMBER) -> StreamingResponse:
    """SSE：trace × N → delta × N → final → done。异常时发送 error，再发送 done。"""
    _require_session(req.session_id, user, chatting=True)
    engine = get_engine()

    def events() -> Iterator[str]:
        try:
            for event, data in engine.run(req.message, session_id=req.session_id, **_identity(req, user)):
                if event == "final":
                    # 结果此时已落库并通过引用校验，再逐段发送；用户中途关闭页面也不会丢记录
                    _attach_draft_context(data, req.session_id)
                    metrics_mod.observe_chat(data.get("status", "unknown"))
                    answer = data["answer"]
                    for i in range(0, len(answer), STREAM_CHUNK_CHARS):
                        yield _sse("delta", {"text": answer[i : i + STREAM_CHUNK_CHARS]})
                        if STREAM_DELAY:
                            time.sleep(STREAM_DELAY)
                yield _sse(event, data)
        except Exception:
            log.exception("chat stream failed")
            yield _sse("error", {"message": "处理时出错，请重试"})
        yield _sse("done", {})

    return StreamingResponse(
        events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


# ---------------- 会话 ----------------
@app.get("/api/sessions")
def list_sessions(scope: Literal["own", "all"] = "own", user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    """默认只列自己的会话；管理员还能看到启用登录之前的旧会话，scope=all 时列出全部。"""
    owners = None
    if user:
        if scope == "all" and user.role != "admin":
            raise HTTPException(status_code=403, detail="没有权限执行这个操作")
        owners = None if scope == "all" else [user.id, ""] if user.role == "admin" else [user.id]
    return {"sessions": get_engine().sessions.list(owners=owners)}


@app.post("/api/sessions", status_code=201)
def create_session(req: Optional[SessionRequest] = None, user: Optional[User] = MEMBER) -> Dict[str, Any]:
    return get_engine().sessions.create(req.title if req else None, user.id if user else "")


@app.get("/api/sessions/{session_id}")
def get_session(session_id: str, user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    _require_session(session_id, user)
    sessions = get_engine().sessions
    return {**sessions.get(session_id), "messages": sessions.messages(session_id)}


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str, request: Request, user: Optional[User] = MEMBER) -> Dict[str, Any]:
    _require_session(session_id, user)
    require_confirm(request, user)
    sessions = get_engine().sessions
    before = sessions.get(session_id)
    sessions.delete(session_id)
    if user:
        _audit(user, "", "session_deleted", session_id, {
            "before": {k: before[k] for k in ("title", "requester_id", "message_count")}, "after": None})
    return {"ok": True}


# ---------------- 知识库 ----------------
def _doc_row(d: Dict[str, Any]) -> Dict[str, Any]:
    return {**d, "updated_at": datetime.fromtimestamp(d["updated_at"], _TZ).isoformat(timespec="seconds")}


@app.get("/api/kb/docs")
def kb_docs(user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    kb = get_engine().kb
    docs = [_doc_row(d) for d in kb.doc_catalog()]
    return {
        "docs": docs, "total_sections": sum(d["section_count"] for d in docs),
        "total_chars": sum(d["char_count"] for d in docs), "errors": kb.errors,
        "max_upload_mb": MAX_UPLOAD_BYTES // 1024 // 1024,
    }


@app.get("/api/kb/gaps")
def kb_gaps(
    days: int = Query(default=30, ge=1, le=180),
    limit: int = Query(default=8, ge=1, le=30),
    user: Optional[User] = ADMIN,
) -> Dict[str, Any]:
    """知识缺口报告：最近 N 天被拒答的问题，按主题聚类。

    这是「知识运营」的入口：管理员据此判断该补哪份文档，而不是靠猜。
    """
    eng = get_engine()
    return build_gap_report(eng.store, eng.kb, days=days, limit=limit)


@app.get("/api/kb/doc/{doc_name}")
def kb_doc(doc_name: str, user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    doc = get_engine().kb.get_document(doc_name)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"文档 {doc_name} 不存在")
    return doc


@app.post("/api/kb/upload", status_code=201)
def kb_upload(
    file: UploadFile = File(...), overwrite: bool = Form(default=False), user: Optional[User] = ADMIN
) -> Dict[str, Any]:
    kb = get_engine().kb
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    try:
        name = sanitize_filename(file.filename or "")
        with _kb_write_lock:
            existing = next((d for d in kb.doc_catalog() if d["doc_name"].lower() == name.lower()), None)
            if existing and existing["source"] == "builtin":
                raise HTTPException(status_code=409, detail=f"{name} 与内置文档重名，请改名后上传")
            if existing and not overwrite:
                raise HTTPException(status_code=409, detail=f"{name} 已存在，请先删除旧文件或选择覆盖")
            assert kb.uploads_dir is not None
            # 大小写不同也算同一个文件，沿用已有文件名
            save_upload(kb.uploads_dir, existing["doc_name"] if existing else name, data)
            kb.reload()
    except TooLarge as e:
        raise HTTPException(status_code=413, detail=str(e))
    except IngestError as e:
        raise HTTPException(status_code=422, detail=str(e))
    doc = next(d for d in kb.doc_catalog() if d["doc_name"].lower() == name.lower())
    _audit(user, "知识库管理员", "kb_doc_uploaded", doc["doc_name"],
           {"section_count": doc["section_count"], "size_bytes": doc["size_bytes"], "overwrite": bool(existing)})
    return {"ok": True, "doc": _doc_row(doc)}


@app.delete("/api/kb/doc/{doc_name}")
def kb_delete(doc_name: str, request: Request, user: Optional[User] = ADMIN) -> Dict[str, Any]:
    kb = get_engine().kb
    with _kb_write_lock:
        doc = next((d for d in kb.doc_catalog() if d["doc_name"] == doc_name), None)
        if doc is None:
            raise HTTPException(status_code=404, detail=f"文档 {doc_name} 不存在")
        if not doc["deletable"]:
            raise HTTPException(status_code=403, detail="内置文档不能删除")
        require_confirm(request, user)
        # doc_name 来自索引清单而不是用户输入，因此不会越出上传目录
        (kb.uploads_dir / doc["doc_name"]).unlink(missing_ok=True)
        kb.reload()
    detail: Dict[str, Any] = {"section_count": doc["section_count"]}
    if user:
        detail.update(before={k: doc[k] for k in ("doc_name", "section_count", "char_count", "size_bytes")}, after=None)
    _audit(user, "知识库管理员", "kb_doc_deleted", doc_name, detail)
    return {"ok": True}


# ---------------- 设置 ----------------
@app.get("/api/settings")
def read_settings(user: Optional[User] = ADMIN) -> Dict[str, Any]:
    return get_settings().public()


@app.post("/api/settings")
def save_settings(req: SettingsRequest, request: Request, user: Optional[User] = ADMIN) -> Dict[str, Any]:
    require_confirm(request, user)
    before = get_settings().public()
    llm = req.llm.model_dump() if req.llm else None
    hook = req.webhook.model_dump() if req.webhook else None
    try:
        out = get_settings().update(llm, hook)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    detail: Dict[str, Any] = {
        "llm_active": out["llm"]["active"], "llm_model": out["llm"]["model"], "webhook_enabled": out["webhook"]["enabled"],
        "webhook_type": out["webhook"]["type"],
    }
    if user:  # public() 里的 Key 和 Webhook 地址都已打码
        detail.update(before={k: before[k] for k in ("llm", "webhook")}, after={k: out[k] for k in ("llm", "webhook")})
    _audit(user, "管理员", "settings_updated", None, detail)
    return out


@app.post("/api/settings/test-webhook")
def test_webhook(user: Optional[User] = ADMIN) -> Dict[str, Any]:
    sample = {
        "id": "TK-TEST", "title": "这是一条测试通知，无需处理", "category": "其他", "priority": "P3",
        "assignee_team": "综合服务台", "description": "收到这条消息，说明 OpsDesk-Bot 的 Webhook 已接通。",
        "requester": "OpsDesk-Bot", "status": "open", "created_at": now_iso(),
    }
    result = deliver(get_settings().webhook(), sample, force=True)
    _audit(user, "管理员", "webhook_test", None, result)
    return result


def _get_draft(draft_id: str, user: Optional[User]) -> Dict[str, Any]:
    draft = get_engine().store.get_draft(draft_id)
    if _own_only(user) and draft["requester_id"] != user.id:
        raise NotFound(f"草稿 {draft_id} 不存在")
    _attach_meta("draft", [draft], "draft_id")
    return draft


def _get_ticket(ticket_id: str, user: Optional[User]) -> Dict[str, Any]:
    ticket = get_engine().store.get_ticket(ticket_id)
    if _own_only(user) and ticket["requester_id"] != user.id and not _is_team_ticket(ticket, user):
        raise NotFound(f"工单 {ticket_id} 不存在")
    return ticket


def _is_team_ticket(ticket: Dict[str, Any], user: User) -> bool:
    return user.role == "agent" and user.department in ticket["assignee_team"].split(TEAM_SEP)


@app.post("/api/tickets/confirm")
def confirm_by_id(req: ConfirmByIdRequest, user: Optional[User] = MEMBER) -> Dict[str, Any]:
    return _confirm(req.draft_id, req, user)


@app.post("/api/tickets/drafts/{draft_id}/confirm")
def confirm_draft(
    draft_id: str, req: Optional[ConfirmRequest] = None, user: Optional[User] = MEMBER
) -> Dict[str, Any]:
    return _confirm(draft_id, req or ConfirmRequest(), user)


def _confirm(draft_id: str, req: ConfirmRequest, user: Optional[User]) -> Dict[str, Any]:
    store = get_engine().store
    try:
        draft = _get_draft(draft_id, user)
        ticket = store.confirm_draft(
            draft_id,
            user.id if user else req.actor or draft["requester"],
            {"title": req.title, "category": req.category, "priority": req.priority, "description": req.description},
            actor_name=user.display_name if user else "",
            context_message_ids=req.context_message_ids,
            shared_by=user.id if user else "",
            shared_by_name=user.display_name if user else (req.actor or draft["requester"]),
        )
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    # 工单已落库，再发通知；通知失败不会回滚工单
    _attach_meta("ticket", [ticket], "id")  # v0.5.2：游戏版通知里带上 UID / 区服等游戏信息
    hook = deliver(get_settings().webhook(), ticket)
    store.add_audit("系统", "webhook_delivery", ticket["id"], hook)
    return {"ok": True, "ticket": ticket, "webhook_status": hook["webhook_status"], "webhook": hook}


@app.post("/api/tickets/drafts/{draft_id}/cancel")
def cancel_draft(
    draft_id: str, req: Optional[CancelRequest] = None, user: Optional[User] = MEMBER
) -> Dict[str, Any]:
    store = get_engine().store
    try:
        draft = _get_draft(draft_id, user)
        actor = user.id if user else (req.actor if req and req.actor else None) or draft["requester"]
        draft = store.cancel_draft(draft_id, actor, user.display_name if user else "")
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True, "draft": draft}


@app.get("/api/tickets/drafts")
def list_drafts(status: Optional[str] = None, user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    store = get_engine().store
    drafts = store.list_drafts(status, user.id if _own_only(user) else None)
    for d in drafts:
        d["context_candidates"] = store.draft_context_candidates(d)
    _attach_meta("draft", drafts, "draft_id")
    return {"drafts": drafts}


def _attach_meta(kind: str, rows: List[Dict[str, Any]], key: str) -> None:
    """游戏版：把 UID / 区服 / 设备 / 订单号与缺失字段附到草稿和工单上。企业版响应保持不变。"""
    if not profiles.is_game() or not rows:
        return
    metas = get_engine().store.get_meta_many(kind, [r[key] for r in rows])
    for r in rows:
        meta = metas.get(r[key])
        if meta:
            r.update({k: v for k, v in meta.items() if k in ("game_meta", "missing_fields", "profile")})


def _decorate_tickets(tickets: List[Dict[str, Any]], user: Optional[User] = None) -> List[Dict[str, Any]]:
    """工单列表与详情统一补上回复统计和响应时限状态，前端不用再逐张查。

    内部备注的条数只对本团队 / 管理员 / 审计员下发；提交人只看得到外部回复数，
    不然「+1 内部备注」就等于告诉员工有人在背后写了点什么。
    """
    if not tickets:
        return tickets
    stats = get_engine().store.reply_stats([t["id"] for t in tickets])
    now = now_iso()
    for t in tickets:
        s = stats.get(t["id"], {})
        internal_ok = user is None or user.role in ("admin", "auditor") or _is_team_ticket(t, user)
        t["reply_count"] = int(s.get("count", 0))
        if internal_ok:
            t["internal_count"] = int(s.get("internal", 0))
        else:
            t.pop("internal_count", None)
        t["last_reply_at"] = s.get("last_at", "")
        t["sla_due_at"] = t.get("sla_due_at") or ""
        t["first_reply_at"] = t.get("first_reply_at") or ""
        t["overdue"] = (
            bool(t["sla_due_at"]) and not t["first_reply_at"]
            and t["status"] not in FINISHED_STATUSES and t["sla_due_at"] < now
        )
    _attach_meta("ticket", tickets, "id")
    return tickets


@app.get("/api/tickets")
def list_tickets(
    status: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    priority: Optional[str] = Query(default=None),
    user: Optional[User] = ANY_ROLE,
) -> Dict[str, Any]:
    if status and status not in TICKET_STATUSES:
        raise HTTPException(status_code=422, detail=f"无效的状态：{status}")
    if category and category not in profiles.categories():
        raise HTTPException(status_code=422, detail=f"无效的分类：{category}")
    if priority and priority not in PRIORITIES:
        raise HTTPException(status_code=422, detail=f"无效的优先级：{priority}")
    tickets = _decorate_tickets(get_engine().store.list_tickets(
        status, category, priority, requester_id=user.id if _own_only(user) else None,
        team=user.department if user and user.role == "agent" else None,
    ), user)
    return {"tickets": tickets, "count": len(tickets)}


@app.get("/api/tickets/{ticket_id}")
def get_ticket(ticket_id: str, user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    try:
        return _decorate_tickets([_get_ticket(ticket_id, user)], user)[0]
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


def _reply_view(ticket: Dict[str, Any], user: Optional[User]) -> Dict[str, Any]:
    """谁能读内部备注、谁能回复，由服务端算好告诉前端，避免前端各自猜权限。"""
    internal_ok = user is None or user.role in ("admin", "auditor") or _is_team_ticket(ticket, user)
    mine = user is None or ticket["requester_id"] == user.id
    team = user is None or user.role == "admin" or _is_team_ticket(ticket, user)
    return {
        "include_internal": internal_ok,
        "can_reply": (mine or team) and ticket["status"] != "closed",
        "can_internal": internal_ok and (user is None or user.role in ("agent", "admin")),
        "is_requester": mine,
        "is_team": team,
    }


@app.get("/api/tickets/{ticket_id}/replies")
def list_ticket_replies(ticket_id: str, user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    """工单会话。跨团队处理人看不到这张单（404），非本团队的内部备注也不会返回。"""
    try:
        ticket = _decorate_tickets([_get_ticket(ticket_id, user)], user)[0]
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    view = _reply_view(ticket, user)
    replies = get_engine().store.list_replies(ticket_id, include_internal=view["include_internal"])
    return {"ticket_id": ticket_id, "ticket": ticket, "replies": replies, **view}


@app.post("/api/tickets/{ticket_id}/replies", status_code=201)
def add_ticket_reply(ticket_id: str, req: ReplyRequest, user: Optional[User] = MEMBER) -> Dict[str, Any]:
    """提交人与受理团队在系统内对话。提交人在「已解决」后回复会自动重开为处理中。"""
    try:
        ticket = _get_ticket(ticket_id, user)
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    view = _reply_view(ticket, user)
    if not (view["is_requester"] or view["is_team"]):
        raise HTTPException(status_code=403, detail="只有提交人本人或受理团队可以回复这张工单")
    if ticket["status"] == "closed":
        raise HTTPException(status_code=409, detail="工单已关闭，无法继续回复；如果问题又出现，请重新提交一张工单")
    if req.internal and not view["can_internal"]:
        raise HTTPException(status_code=403, detail="内部备注仅受理团队和管理员可以填写")
    role = user.role if user else "admin"
    name = user.display_name if user else (req.actor or "本机用户")
    try:
        out = get_engine().store.add_reply(
            ticket_id,
            author_id=user.id if user else "",
            author_name=name,
            author_role=role,
            body=req.body,
            internal=req.internal,
        )
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    metrics_mod.observe_reply()
    ticket = _decorate_tickets([out["ticket"]], user)[0]
    replies = get_engine().store.list_replies(ticket_id, include_internal=view["include_internal"])
    return {"ok": True, "reply": out["reply"], "reopened": out["reopened"], "ticket": ticket,
            "replies": replies, **_reply_view(ticket, user)}


@app.get("/api/tickets/{ticket_id}/context")
def ticket_context(ticket_id: str, user: Optional[User] = ANY_ROLE) -> Dict[str, Any]:
    """工单确认时冻结的原对话快照。只读 ticket_context 表，不回查会话，删除会话后仍然完整。"""
    try:
        ticket = _get_ticket(ticket_id, user)
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    if user is not None and user.role == "auditor":
        raise HTTPException(status_code=404, detail=f"工单 {ticket_id} 不存在")
    if (user is not None and ticket["status"] == "closed" and user.role == "agent"
            and ticket["requester_id"] != user.id):
        raise HTTPException(status_code=403, detail="工单已关闭，如需再次查看请让提交人补充说明")
    store = get_engine().store
    ctx = store.get_ticket_context(ticket_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="该工单未共享对话")
    msgs = ctx["messages"]
    store.add_audit(
        user.id if user else "本机用户", "ticket_context_viewed", ticket_id,
        with_name({"viewer_id": user.id if user else "", "shown": len(msgs), "omitted": ctx["omitted_count"]},
                  user.display_name if user else ""),
    )
    return {
        "ticket_id": ticket_id, "title": ticket["title"], "shared_at": ctx["shared_at"],
        "total_count": ctx["total_count"], "omitted_count": ctx["omitted_count"],
        "messages": [{"id": m["msg_id"], "role": m["role"], "content": m["content"], "created_at": m["created_at"]} for m in msgs],
    }


@app.patch("/api/tickets/{ticket_id}/status")
def update_status(ticket_id: str, req: StatusRequest, user: Optional[User] = MEMBER) -> Dict[str, Any]:
    try:
        ticket = _get_ticket(ticket_id, user)  # 看不到的工单先返回 404，再判断有没有修改权限
        if _own_only(user) and not _is_team_ticket(ticket, user):
            raise HTTPException(status_code=403, detail="只有受理团队可以变更这张工单的状态")
        ticket = get_engine().store.update_status(
            ticket_id, req.status, user.id if user else req.actor or "服务台", req.note or "", user.display_name if user else ""
        )
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"ok": True, "ticket": ticket}


@app.get("/api/audit")
def audit(
    limit: int = Query(default=100, ge=1, le=1000), action: Optional[str] = None, user: Optional[User] = REVIEWER
) -> Dict[str, Any]:
    logs = get_engine().store.list_audit(limit=limit, action=action)
    return {"logs": logs, "count": len(logs)}


@app.get("/api/audit/verify")
def verify_audit(user: Optional[User] = REVIEWER) -> Dict[str, Any]:
    return get_engine().store.verify_audit_chain()


@app.get("/api/eval-report")
def eval_report(user: Optional[User] = REVIEWER) -> Dict[str, Any]:
    return _eval_report()


def _eval_paths():
    if profiles.is_game():
        base = EVAL_SUMMARY.parent
        return base / "game_eval_summary.json", base / "game_holdout_summary.json"
    return EVAL_SUMMARY, HOLDOUT_SUMMARY


def _eval_report() -> Dict[str, Any]:
    main_summary, holdout_summary = _eval_paths()
    if not main_summary.exists():
        cmd = "python eval/run_eval.py --profile game" if profiles.is_game() else "python eval/run_eval.py"
        return {"available": False, "message": f"尚未运行评测，请执行 {cmd}", "profile": profiles.profile_id()}
    try:
        data = json.loads(main_summary.read_text(encoding="utf-8"))
        holdout = json.loads(holdout_summary.read_text(encoding="utf-8")) if holdout_summary.exists() else None
    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail="评测结果文件损坏")
    return {"available": True, **data, "holdout": holdout, "profile": profiles.profile_id()}


@app.post("/api/eval/run")
def run_eval(user: Optional[User] = ADMIN) -> Dict[str, Any]:
    from eval import run_eval as harness

    if not _eval_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="评测正在运行，请稍候")
    main_summary, holdout_summary = _eval_paths()
    pid = profiles.profile_id()
    try:
        harness.run(harness.GAME_CASES_PATH if pid == "game" else harness.CASES_PATH, verbose=False, summary_path=main_summary, report_path=main_summary.with_name(
            "game_eval_report.md" if pid == "game" else "eval_report.md"), profile=pid)
        harness.run(harness.HOLDOUT_CASES_PATH if pid != "game" else harness.GAME_HOLDOUT_CASES_PATH, verbose=False,
                    summary_path=holdout_summary,
                    report_path=holdout_summary.with_name("game_holdout_report.md" if pid == "game" else "holdout_report.md"),
                    profile=pid)
    finally:
        _eval_lock.release()
    report = _eval_report()
    m = report.get("metrics") or {}
    h = report.get("holdout") or {}
    hm = h.get("metrics") or {}
    _audit(user, "管理员", "eval_run", None, {
        "main_passed": m.get("overall_passed"), "main_total": report.get("total_cases"),
        "holdout_passed": hm.get("overall_passed"), "holdout_total": h.get("total_cases"),
    })
    return report
