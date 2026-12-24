"""进程内指标（Prometheus 文本格式）。

只回答运维最常问的几个问题：请求量和错误数、问答与工单的业务计数、知识库规模、审计链是否完整。
不引第三方依赖，也不做持久化——重启即归零，这是刻意的。
"""
from __future__ import annotations

import threading
import time
from collections import Counter
from typing import Any, Dict, Iterable, List, Tuple

_STARTED = time.time()
_LOCK = threading.Lock()
_HTTP: Counter = Counter()  # (method, status) -> 次数
_PATHS: Counter = Counter()  # 接口分组 -> 次数
_CHAT: Counter = Counter()  # answered / refused / ticket_draft / smalltalk / error
_LATENCY: Counter = Counter()  # 接口分组 -> 累计毫秒
_REPLIES = 0


def observe_http(method: str, status: int, group: str, ms: float) -> None:
    with _LOCK:
        _HTTP[(method.upper(), str(status))] += 1
        _PATHS[group] += 1
        _LATENCY[group] += ms


def observe_chat(status: str) -> None:
    with _LOCK:
        _CHAT[status or "unknown"] += 1


def observe_reply() -> None:
    global _REPLIES
    with _LOCK:
        _REPLIES += 1


def reset() -> None:
    """测试用：清空所有计数。"""
    global _STARTED, _REPLIES
    with _LOCK:
        _STARTED = time.time()
        _REPLIES = 0
        for counter in (_HTTP, _PATHS, _CHAT, _LATENCY):
            counter.clear()


def _esc(label: Any) -> str:
    return str(label).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def _block(name: str, kind: str, help_text: str, rows: Iterable[Tuple[Dict[str, str], Any]]) -> str:
    out = [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
    for labels, value in rows:
        tag = ",".join(f'{k}="{_esc(v)}"' for k, v in (labels or {}).items())
        out.append(f"{name}{{{tag}}} {value}" if tag else f"{name} {value}")
    return "\n".join(out)


def render(store=None, kb=None) -> str:
    with _LOCK:
        http = dict(_HTTP)
        paths = dict(_PATHS)
        latency = dict(_LATENCY)
        chat = dict(_CHAT)
        replies = _REPLIES
        uptime = round(time.time() - _STARTED, 3)

    blocks: List[str] = [
        _block("opsdesk_uptime_seconds", "gauge", "进程运行时长（秒）", [({}, uptime)]),
        _block("opsdesk_http_requests_total", "counter", "HTTP 请求数",
               [({"method": m, "status": s}, v) for (m, s), v in sorted(http.items())]),
        _block("opsdesk_http_requests_by_group_total", "counter", "按接口分组的请求数",
               [({"group": g}, v) for g, v in sorted(paths.items())]),
        _block("opsdesk_http_latency_sum_ms", "counter", "按接口分组的累计响应时间（毫秒）",
               [({"group": g}, round(v, 2)) for g, v in sorted(latency.items())]),
        _block("opsdesk_chat_total", "counter", "问答结果计数",
               [({"status": s}, v) for s, v in sorted(chat.items())]),
        _block("opsdesk_ticket_replies_total", "counter", "工单回复总数", [({}, replies)]),
    ]
    if store is not None:
        try:
            blocks.append(_block("opsdesk_tickets", "gauge", "工单数（按状态）",
                                 [({"status": s}, n) for s, n in store.ticket_status_counts().items()]))
            blocks.append(_block("opsdesk_audit_records", "gauge", "审计记录条数", [({}, store.count_audit())]))
            chain = store.verify_audit_chain()
            blocks.append(_block("opsdesk_audit_chain_ok", "gauge", "审计链校验结果（1 正常 / 0 异常）",
                                 [({}, 1 if chain.get("ok") else 0)]))
        except Exception:  # noqa: BLE001 - 指标接口不能因为数据库抖动整体失败
            blocks.append("# 数据库指标采集失败")
    if kb is not None:
        try:
            blocks.append(_block("opsdesk_kb_documents", "gauge", "知识库文档数", [({}, len(kb.list_docs()))]))
            blocks.append(_block("opsdesk_kb_chunks", "gauge", "知识库章节数", [({}, len(kb.chunks))]))
        except Exception:  # noqa: BLE001
            blocks.append("# 知识库指标采集失败")
    return "\n".join(blocks) + "\n"
