"""OpsDesk-Bot FastAPI 服务。

启动：uvicorn app.main:app --reload
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, Literal, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from bot.engine import OpsDeskEngine
from kb.ingest import MAX_UPLOAD_BYTES, IngestError, TooLarge, sanitize_filename, save_upload
from kb.retriever import REFUSAL_THRESHOLD, KnowledgeBase
from notify.webhook import deliver
from tickets.settings import SettingsStore
from tickets.store import _TZ, CATEGORIES, PRIORITIES, TICKET_STATUSES, Conflict, NotFound, TicketStore, now_iso

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
EVAL_SUMMARY = BASE_DIR.parent / "eval" / "eval_summary.json"
HOLDOUT_SUMMARY = BASE_DIR.parent / "eval" / "holdout_summary.json"
# 流式输出每个片段之间的间隔，只影响打字效果，不计入 latency_ms
STREAM_DELAY = float(os.environ.get("OPSDESK_STREAM_DELAY_MS", "12")) / 1000
STREAM_CHUNK_CHARS = 4

log = logging.getLogger("opsdesk")

app = FastAPI(title="OpsDesk-Bot", version="0.2.1", description="企业知识库 + 工单流转 Bot")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.middleware("http")
async def same_origin_writes(request: Request, call_next):
    """拒绝其他网站的页面在用户浏览器里悄悄调用本机接口（例如改 Webhook 地址）。"""
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD", "OPTIONS") and origin:
        if urlsplit(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "不允许跨站请求"}, status_code=403)
    return await call_next(request)


_engine: Optional[OpsDeskEngine] = None
_settings: Optional[SettingsStore] = None
_init_lock = threading.Lock()
_kb_write_lock = threading.Lock()
_eval_lock = threading.Lock()


def get_engine() -> OpsDeskEngine:
    global _engine, _settings
    with _init_lock:
        db_path = os.environ.get("OPSDESK_DB_PATH")
        if _engine is None or (db_path and str(_engine.store.db_path) != str(Path(db_path))):
            store = TicketStore(db_path) if db_path else TicketStore()
            # 上传目录默认与数据库放在一起：data/uploads/
            uploads = os.environ.get("OPSDESK_UPLOADS_DIR") or store.db_path.parent / "uploads"
            _settings = SettingsStore(store)
            _engine = OpsDeskEngine(kb=KnowledgeBase(uploads_dir=uploads), store=store, llm_provider=_settings.llm_config)
        return _engine


def get_settings() -> SettingsStore:
    get_engine()
    assert _settings is not None
    return _settings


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
    llm: Optional[LLMSettings] = None
    webhook: Optional[WebhookSettings] = None


class ConfirmRequest(BaseModel):
    actor: Optional[str] = Field(default=None, max_length=64)
    title: Optional[str] = Field(default=None, max_length=120)
    category: Optional[str] = None
    priority: Optional[str] = None
    description: Optional[str] = Field(default=None, max_length=4000)


class ConfirmByIdRequest(ConfirmRequest):
    draft_id: str = Field(..., max_length=64)


class CancelRequest(BaseModel):
    actor: Optional[str] = Field(default=None, max_length=64)


class StatusRequest(BaseModel):
    status: str
    actor: Optional[str] = Field(default=None, max_length=64)
    note: Optional[str] = Field(default="", max_length=500)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health() -> Dict[str, Any]:
    eng = get_engine()
    eng.kb.maybe_reload()
    return {
        "status": "ok",
        "version": app.version,
        "docs_loaded": len(eng.kb.list_docs()),
        "chunks": len(eng.kb.chunks),
        "refusal_threshold": REFUSAL_THRESHOLD,
        "llm_enabled": get_settings().llm_config() is not None,
        "db_path": str(eng.store.db_path),
    }


@app.get("/api/docs")
def list_docs() -> Dict[str, Any]:
    docs = get_engine().kb.list_docs()
    return {"docs": docs, "total_chunks": sum(d["chunk_count"] for d in docs)}


def _require_session(session_id: Optional[str]) -> None:
    if session_id:
        try:
            get_engine().sessions.get(session_id)
        except NotFound as e:
            raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/chat")
def chat(req: ChatRequest) -> Dict[str, Any]:
    _require_session(req.session_id)
    return get_engine().chat(req.message, req.requester or "匿名用户", req.session_id)


def _sse(event: str, data: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/chat/stream")
def chat_stream(req: ChatRequest) -> StreamingResponse:
    """SSE：trace × N → delta × N → final → done。异常时发送 error，再发送 done。"""
    _require_session(req.session_id)
    engine = get_engine()

    def events() -> Iterator[str]:
        try:
            for event, data in engine.run(req.message, req.requester or "匿名用户", req.session_id):
                if event == "final":
                    # 结果此时已落库并通过引用校验，再逐段发送；用户中途关闭页面也不会丢记录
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
def list_sessions() -> Dict[str, Any]:
    return {"sessions": get_engine().sessions.list()}


@app.post("/api/sessions", status_code=201)
def create_session(req: Optional[SessionRequest] = None) -> Dict[str, Any]:
    return get_engine().sessions.create(req.title if req else None)


@app.get("/api/sessions/{session_id}")
def get_session(session_id: str) -> Dict[str, Any]:
    _require_session(session_id)
    sessions = get_engine().sessions
    return {**sessions.get(session_id), "messages": sessions.messages(session_id)}


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str) -> Dict[str, Any]:
    _require_session(session_id)
    get_engine().sessions.delete(session_id)
    return {"ok": True}


# ---------------- 知识库 ----------------
def _doc_row(d: Dict[str, Any]) -> Dict[str, Any]:
    return {**d, "updated_at": datetime.fromtimestamp(d["updated_at"], _TZ).isoformat(timespec="seconds")}


@app.get("/api/kb/docs")
def kb_docs() -> Dict[str, Any]:
    kb = get_engine().kb
    docs = [_doc_row(d) for d in kb.doc_catalog()]
    return {
        "docs": docs, "total_sections": sum(d["section_count"] for d in docs),
        "total_chars": sum(d["char_count"] for d in docs), "errors": kb.errors,
        "max_upload_mb": MAX_UPLOAD_BYTES // 1024 // 1024,
    }


@app.get("/api/kb/doc/{doc_name}")
def kb_doc(doc_name: str) -> Dict[str, Any]:
    doc = get_engine().kb.get_document(doc_name)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"文档 {doc_name} 不存在")
    return doc


@app.post("/api/kb/upload", status_code=201)
def kb_upload(file: UploadFile = File(...), overwrite: bool = Form(default=False)) -> Dict[str, Any]:
    engine = get_engine()
    kb = engine.kb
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
    engine.store.add_audit("知识库管理员", "kb_doc_uploaded", doc["doc_name"],
                           {"section_count": doc["section_count"], "size_bytes": doc["size_bytes"], "overwrite": bool(existing)})
    return {"ok": True, "doc": _doc_row(doc)}


@app.delete("/api/kb/doc/{doc_name}")
def kb_delete(doc_name: str) -> Dict[str, Any]:
    engine = get_engine()
    kb = engine.kb
    with _kb_write_lock:
        doc = next((d for d in kb.doc_catalog() if d["doc_name"] == doc_name), None)
        if doc is None:
            raise HTTPException(status_code=404, detail=f"文档 {doc_name} 不存在")
        if not doc["deletable"]:
            raise HTTPException(status_code=403, detail="内置文档不能删除")
        # doc_name 来自索引清单而不是用户输入，因此不会越出上传目录
        (kb.uploads_dir / doc["doc_name"]).unlink(missing_ok=True)
        kb.reload()
    engine.store.add_audit("知识库管理员", "kb_doc_deleted", doc_name, {"section_count": doc["section_count"]})
    return {"ok": True}


# ---------------- 设置 ----------------
@app.get("/api/settings")
def read_settings() -> Dict[str, Any]:
    return get_settings().public()


@app.post("/api/settings")
def save_settings(req: SettingsRequest) -> Dict[str, Any]:
    llm = req.llm.model_dump() if req.llm else None
    hook = req.webhook.model_dump() if req.webhook else None
    try:
        out = get_settings().update(llm, hook)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    get_engine().store.add_audit(
        "管理员", "settings_updated", None,
        {"llm_active": out["llm"]["active"], "llm_model": out["llm"]["model"], "webhook_enabled": out["webhook"]["enabled"],
         "webhook_type": out["webhook"]["type"]},
    )
    return out


@app.post("/api/settings/test-webhook")
def test_webhook() -> Dict[str, Any]:
    sample = {
        "id": "TK-TEST", "title": "这是一条测试通知，无需处理", "category": "其他", "priority": "P3",
        "assignee_team": "综合服务台", "description": "收到这条消息，说明 OpsDesk-Bot 的 Webhook 已接通。",
        "requester": "OpsDesk-Bot", "status": "open", "created_at": now_iso(),
    }
    result = deliver(get_settings().webhook(), sample, force=True)
    get_engine().store.add_audit("管理员", "webhook_test", None, result)
    return result


@app.post("/api/tickets/confirm")
def confirm_by_id(req: ConfirmByIdRequest) -> Dict[str, Any]:
    return confirm_draft(req.draft_id, req)


@app.post("/api/tickets/drafts/{draft_id}/confirm")
def confirm_draft(draft_id: str, req: Optional[ConfirmRequest] = None) -> Dict[str, Any]:
    req = req or ConfirmRequest()
    store = get_engine().store
    try:
        draft = store.get_draft(draft_id)
        ticket = store.confirm_draft(
            draft_id,
            req.actor or draft["requester"],
            {"title": req.title, "category": req.category, "priority": req.priority, "description": req.description},
        )
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    # 工单已落库，再发通知；通知失败不会回滚工单
    hook = deliver(get_settings().webhook(), ticket)
    store.add_audit("系统", "webhook_delivery", ticket["id"], hook)
    return {"ok": True, "ticket": ticket, "webhook_status": hook["webhook_status"], "webhook": hook}


@app.post("/api/tickets/drafts/{draft_id}/cancel")
def cancel_draft(draft_id: str, req: Optional[CancelRequest] = None) -> Dict[str, Any]:
    store = get_engine().store
    try:
        draft = store.get_draft(draft_id)
        actor = (req.actor if req and req.actor else None) or draft["requester"]
        draft = store.cancel_draft(draft_id, actor)
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True, "draft": draft}


@app.get("/api/tickets/drafts")
def list_drafts(status: Optional[str] = None) -> Dict[str, Any]:
    return {"drafts": get_engine().store.list_drafts(status)}


@app.get("/api/tickets")
def list_tickets(
    status: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    priority: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    if status and status not in TICKET_STATUSES:
        raise HTTPException(status_code=422, detail=f"无效的状态：{status}")
    if category and category not in CATEGORIES:
        raise HTTPException(status_code=422, detail=f"无效的分类：{category}")
    if priority and priority not in PRIORITIES:
        raise HTTPException(status_code=422, detail=f"无效的优先级：{priority}")
    tickets = get_engine().store.list_tickets(status, category, priority)
    return {"tickets": tickets, "count": len(tickets)}


@app.get("/api/tickets/{ticket_id}")
def get_ticket(ticket_id: str) -> Dict[str, Any]:
    try:
        return get_engine().store.get_ticket(ticket_id)
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.patch("/api/tickets/{ticket_id}/status")
def update_status(ticket_id: str, req: StatusRequest) -> Dict[str, Any]:
    try:
        ticket = get_engine().store.update_status(ticket_id, req.status, req.actor or "服务台", req.note or "")
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"ok": True, "ticket": ticket}


@app.get("/api/audit")
def audit(limit: int = Query(default=100, ge=1, le=1000), action: Optional[str] = None) -> Dict[str, Any]:
    logs = get_engine().store.list_audit(limit=limit, action=action)
    return {"logs": logs, "count": len(logs)}


@app.get("/api/audit/verify")
def verify_audit() -> Dict[str, Any]:
    return get_engine().store.verify_audit_chain()


@app.get("/api/eval-report")
def eval_report() -> Dict[str, Any]:
    if not EVAL_SUMMARY.exists():
        return {"available": False, "message": "尚未运行评测，请执行 python eval/run_eval.py"}
    try:
        data = json.loads(EVAL_SUMMARY.read_text(encoding="utf-8"))
        holdout = json.loads(HOLDOUT_SUMMARY.read_text(encoding="utf-8")) if HOLDOUT_SUMMARY.exists() else None
    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail="评测结果文件损坏")
    return {"available": True, **data, "holdout": holdout}


@app.post("/api/eval/run")
def run_eval() -> Dict[str, Any]:
    from eval import run_eval as harness

    if not _eval_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="评测正在运行，请稍候")
    try:
        harness.run(verbose=False, summary_path=EVAL_SUMMARY, report_path=EVAL_SUMMARY.with_name("eval_report.md"))
        harness.run(harness.HOLDOUT_CASES_PATH, verbose=False, summary_path=HOLDOUT_SUMMARY,
                    report_path=HOLDOUT_SUMMARY.with_name("holdout_report.md"))
    finally:
        _eval_lock.release()
    return eval_report()
