"""OpsDesk-Bot 编排引擎：意图识别 → 知识库检索 / 拒答 / 工单草稿（人工确认）。

核心原则：
1. 回答只能来自知识库原文（抽取式），或在配置了 LLM 时由大模型基于检索片段生成并通过引用校验；
2. 检索置信度低于阈值时明确拒答，并自动生成「转人工」工单草稿；
3. 任何工单都必须经过用户点击确认才会写入 tickets 表，Bot 绝不自动提交。

run() 是唯一的处理流程，边执行边产出轨迹事件；chat() 与 SSE 接口都只是它的消费者，因此两者结果一致。
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from bot.context import ContextResult, resolve
from bot.llm import LLMConfig, call_llm, validate_llm_answer  # noqa: F401  （测试与外部从这里导入）
from kb.retriever import KnowledgeBase, REFUSAL_THRESHOLD, RetrievalResponse
from tickets.sessions import SessionStore
from tickets.store import TEAM_BY_CATEGORY, TicketStore

REFUSAL_TEXT = "知识库中未检索到与此问题相关的正式制度或操作规范，为避免误导，我不进行猜测。"

# ---------------- 意图识别 ----------------
_SMALLTALK = re.compile(
    r"(你好|您好|hi|hello|嗨|在吗|谢谢你?|多谢|感谢|好的?|嗯+|ok|收到|明白了?|知道了|再见|你是谁|你能做什么|你会什么)[\s！!。.~～？?]*",
    re.IGNORECASE,
)
SMALLTALK_TEXT = "我是 OpsDesk-Bot，可以依据公司制度回答问题并标明出处，也可以帮您起草工单。请直接说您想问的事或要办的事。"
_EXPLICIT_TICKET = re.compile(
    r"(提|提交|创建|新建|开|发起|生成|报|下|建)(一个|个|一张|张)?工单|工单(报修|申请)|帮我(提|报|开)|麻烦(提|报|开)"
)
_HOW_TO = re.compile(r"怎么|如何|怎样|流程|步骤|需要什么|要什么材料|规定|标准|哪些")
_INCIDENT = re.compile(
    r"坏了|坏掉|故障|断了|断网|中断|丢了|丢失|遗失|不见了|登录不了|登不上|进不去|打不开|无法(开机|登录|使用|连接|上网|访问|启动)|开不了机|蓝屏|死机|连不上|上不了网|不能用|用不了|"
    r"泄漏|泄露|洒了|洒出|打翻|中毒|起火|着火|被盗|被偷|宕机|崩溃|瘫痪|中招|黑屏|冒烟"
)
_ACTION_REQUEST = re.compile(
    r"申请(开通|办理|更换|维修|补办|开放|权限)|帮我(申请|开通|更换|修|处理|查|看看|联系)|"
    r"我要(申请|开通|报修|更换)|需要(报修|维修|更换|紧急处理|处理|开通|补办)|请(尽快)?(处理|派人|安排)|"
    r"紧急处理|报修|维修一下|更换一下"
)


def classify_intent(message: str) -> str:
    """返回 'ticket' 或 'kb'。"""
    msg = message.strip()
    how_to = bool(_HOW_TO.search(msg))
    if _EXPLICIT_TICKET.search(msg) and not (how_to and not re.search(r"帮我|我要|请", msg)):
        return "ticket"
    if how_to or msg.endswith(("吗", "吗？", "吗?", "呢", "呢？", "？", "?")) or re.search(r"几|多长|多久", msg):
        return "kb"
    if _INCIDENT.search(msg) or _ACTION_REQUEST.search(msg):
        return "ticket"
    return "kb"


# ---------------- 工单字段抽取 ----------------
_CATEGORY_RULES = [
    ("实验室合规", ["试剂", "危化", "废液", "实验室", "洗眼", "化学品", "通风橱", "泄漏", "洒", "废弃物", "实验"]),
    ("信息安全", ["钓鱼", "病毒", "木马", "勒索", "黑客", "信息安全", "数据泄露", "数据泄漏", "u盘", "u 盘", "usb",
                "账号被盗", "账户被盗", "异常登录", "密码泄露", "外发", "误发", "泄密"]),
    ("IT支持", ["电脑", "笔记本", "vpn", "邮箱", "密码", "网络", "打印机", "系统", "软件", "账号", "账户", "权限",
              "显示器", "键盘", "鼠标", "wifi", "wi-fi", "服务器", "蓝屏", "死机", "开机", "登录", "投屏", "会议系统"]),
    ("行政人事", ["请假", "事假", "病假", "年假", "报销", "发票", "门禁", "工牌", "入职", "离职", "考勤", "工位", "会议室", "名片", "办公用品",
               "差旅", "出差", "转正", "合同", "证明", "空调", "桌椅", "椅子"]),
]

_P1 = re.compile(
    r"紧急|立刻|马上|泄漏|泄露|洒|中毒|起火|着火|冒烟|爆炸|宕机|崩溃|瘫痪|中断|全公司|整个部门|所有人都|"
    r"被盗|被偷|丢失|遗失|丢了|不见了|勒索|病毒|黑客|入侵|异常登录|钓鱼.*中招|中招|溅入|受伤"
)
_P2 = re.compile(r"坏|故障|无法|不能|没法|失败|不了|不上|报错|错误|蓝屏|死机|开不了|连不上|用不了|上不了|影响工作|卡住|很慢")
_P3 = re.compile(r"咨询|了解|问一下|想问|申请|开通|补办|更换|办理")

_FILLER = re.compile(
    r"^(请|麻烦|帮忙|帮我|我想|我要|能不能|可以)?(帮我|帮忙)?(提|提交|创建|新建|开|发起)(一个|个|一张|张)?工单[，,:：\s]*"
)


def extract_category(text: str) -> str:
    low = text.lower()
    # 「数据泄露」优先判为信息安全，而不是实验室「泄漏」
    if re.search(r"数据(泄露|泄漏)|信息泄露|泄密", low):
        return "信息安全"
    scores = {}
    for cat, kws in _CATEGORY_RULES:
        s = sum(1 for k in kws if k in low)
        if s:
            scores[cat] = s
    if not scores:
        return "其他"
    # 同分时按规则顺序（实验室 > 信息安全 > IT > 行政）
    order = [c for c, _ in _CATEGORY_RULES]
    return sorted(scores.items(), key=lambda kv: (-kv[1], order.index(kv[0])))[0][0]


def extract_priority(text: str, category: str) -> str:
    if _P1.search(text):
        return "P1"
    if _P2.search(text):
        return "P2"
    if _P3.search(text):
        return "P3"
    return "P3"


def make_title(text: str, category: str) -> str:
    t = _FILLER.sub("", text.strip())
    t = re.sub(r"^(请|麻烦|帮忙)?(帮我|帮忙)", "", t).strip()
    t = t.strip("，。,.！!？? ")
    if not t:
        t = text.strip()
    if len(t) > 30:
        t = t[:30] + "…"
    return f"[{category}] {t}"


def extract_ticket_fields(text: str) -> Dict[str, str]:
    category = extract_category(text)
    priority = extract_priority(text, category)
    team = TEAM_BY_CATEGORY[category]
    if category == "行政人事" and re.search(r"门禁|工牌|工位|会议室|办公用品|空调|桌椅|椅子", text):
        team = "行政部"
    elif category == "行政人事" and re.search(r"请假|事假|病假|年假|入职|离职|考勤|转正|合同|证明", text):
        team = "人力资源部"
    return {
        "title": make_title(text, category),
        "category": category,
        "priority": priority,
        "assignee_team": team,
    }


# ---------------- 引擎 ----------------
def _clean_snippet(text: str) -> str:
    return text.replace("**", "").strip()


class OpsDeskEngine:
    def __init__(
        self,
        kb: Optional[KnowledgeBase] = None,
        store: Optional[TicketStore] = None,
        threshold: Optional[float] = None,
        llm_provider: Callable[[], Optional[LLMConfig]] = LLMConfig.from_env,
    ):
        self.kb = kb or KnowledgeBase()
        self.store = store or TicketStore()
        self.threshold = REFUSAL_THRESHOLD if threshold is None else threshold
        self.llm_provider = llm_provider
        self.sessions = SessionStore(self.store)

    # 生成抽取式回答：取最相关章节，若第 2 名与第 1 名同一文档且分数接近，则一并给出
    def _select_answer_chunks(self, resp: RetrievalResponse):
        if not resp.results:
            return []
        top = resp.results[0]
        chosen = [top]
        for r in resp.results[1:2]:
            if r.chunk.doc_name == top.chunk.doc_name and r.score >= 0.6 * top.score:
                chosen.append(r)
        return chosen

    def _citations(self, resp: RetrievalResponse) -> List[Dict[str, Any]]:
        out = []
        top_score = resp.results[0].score if resp.results else 0.0
        for r in resp.results[:3]:
            # 相关度过低的候选不作为出处展示，避免误导
            if r.score < 0.25 * top_score:
                continue
            c = r.chunk
            out.append(
                {
                    "chunk_id": c.chunk_id,
                    "doc_name": c.doc_name,
                    "section_title": c.heading_path or c.section_title,
                    "line_start": c.line_start,
                    "line_end": c.line_end,
                    "snippet": _clean_snippet(c.content),
                    "score": r.score,
                    "page": c.page,
                }
            )
        return out

    def _draft_ticket(self, message: str, requester: str, reason: str, note: str = "") -> Dict[str, Any]:
        fields = extract_ticket_fields(message)
        if reason == "refusal_escalation":
            fields["priority"] = "P3" if fields["priority"] != "P1" else "P1"
        desc = (
            f"来源：{'用户主动提单' if reason == 'direct_request' else '知识库未命中，建议转人工'}\n"
            f"用户原话：{message}"
        )
        if note:
            desc += f"\n补充说明：{note}"
        draft = self.store.create_draft(
            title=fields["title"],
            category=fields["category"],
            priority=fields["priority"],
            assignee_team=fields["assignee_team"],
            description=desc,
            source_question=message,
            requester=requester,
            reason=reason,
        )
        self.store.add_audit(
            requester,
            "ticket_drafted",
            draft["draft_id"],
            {"reason": reason, "title": draft["title"], "category": draft["category"],
             "priority": draft["priority"], "assignee_team": draft["assignee_team"]},
        )
        return draft

    # ---------------- 主流程 ----------------
    def chat(self, message: str, requester: str = "匿名用户", session_id: Optional[str] = None) -> Dict[str, Any]:
        for event, data in self.run(message, requester, session_id):
            if event == "final":
                return data
        raise RuntimeError("引擎没有产出结果")

    def run(
        self, message: str, requester: str = "匿名用户", session_id: Optional[str] = None
    ) -> Iterator[Tuple[str, Dict[str, Any]]]:
        """依次产出 ("trace", 步骤) …… 最后产出 ("final", 完整结果)。"""
        started = time.perf_counter()
        message = (message or "").strip()
        requester = (requester or "匿名用户").strip() or "匿名用户"
        trace: List[Dict[str, Any]] = []

        def step(key: str, title: str, summary: str, since: float, detail: Dict[str, Any], status: str = "done"):
            s = {
                "step": len(trace) + 1, "key": key, "title": title, "status": status, "summary": summary,
                "ms": round((time.perf_counter() - since) * 1000, 2), "detail": detail,
            }
            trace.append(s)
            return "trace", s

        if not message:
            yield "final", self._finish(
                {"status": "refused", "intent": "empty", "answer": "请输入您的问题。", "citations": [], "draft": None,
                 "confidence": 0.0}, started, trace, None, None)
            return

        # 1. 意图识别 & 上下文消解
        t0 = time.perf_counter()
        previous = self.sessions.last_payload(session_id) if session_id else None
        ctx = resolve(self.kb, message, previous)
        intent = ctx.intent_override or classify_intent(message)
        if _SMALLTALK.fullmatch(message):
            # 寒暄不检索也不建草稿，并保留上一轮主题，之后仍可继续追问
            prev_topic = ((previous or {}).get("context") or {}).get("topic", "")
            ctx = ContextResult(message=message, topic=prev_topic, display_query=message, reason="寒暄，无需检索")
            yield step("intent", "意图识别与上下文消解", "寒暄", t0, {"intent": "smalltalk", **ctx.public()})
            yield self._timing(trace, started)
            yield "final", self._finish(
                {"status": "smalltalk", "intent": "smalltalk", "answer": SMALLTALK_TEXT, "citations": [], "draft": None,
                 "confidence": None}, started, trace, ctx, session_id)
            return
        yield step(
            "intent", "意图识别与上下文消解",
            ("办事 / 报修" if intent == "ticket" else "制度问答") + (" · 已结合上文" if ctx.used else " · 独立问题"),
            t0, {"intent": intent, **ctx.public()},
        )

        if intent == "ticket":
            yield step("retrieval", "知识库检索", "办事类请求，跳过检索", time.perf_counter(), {}, "skipped")
            t0 = time.perf_counter()
            draft, reused = self._ticket_for(ctx, previous, requester)
            lead = "这件事已有一张待确认的工单草稿" if reused else "已为您生成工单草稿"
            answer = (
                f"{lead}（{draft['category']} / {draft['priority']}，拟派给 {draft['assignee_team']}）。"
                "请核对内容，点击「确认提交工单」后才会正式创建；在您确认之前不会产生任何工单。"
            )
            yield step(
                "decision", "策略决策", f"{'沿用' if reused else '生成'}待确认工单草案 · {draft['category']} / {draft['priority']}", t0,
                {"decision": "ticket_draft", "rule": "涉及变更，必须人工确认后才写入工单表", "draft_id": draft["draft_id"],
                 "reused": reused},
            )
            result = {"status": "ticket_draft", "intent": intent, "answer": answer, "citations": [], "draft": draft,
                      "confidence": None}
            yield self._timing(trace, started)
            yield "final", self._finish(result, started, trace, ctx, session_id)
            return

        # 2. 知识库检索
        t0 = time.perf_counter()
        resp = self.kb.search(ctx.retrieval_query, top_k=3)
        confidence, oov = resp.confidence, list(resp.oov_terms)
        if ctx.novel_terms:
            # 追问里出现了知识库没有的概念：不能靠上一轮主题把置信度「抬」过阈值
            alone = self.kb.search(ctx.message, top_k=3)
            confidence = min(confidence, alone.confidence)
            oov = list(dict.fromkeys([*oov, *ctx.novel_terms]))
        citations = self._citations(resp)
        hit = confidence >= self.threshold and bool(resp.results)
        cited = {c["chunk_id"] for c in citations} if hit else set()
        debug = {"coverage": resp.coverage, "oov_terms": oov, "threshold": self.threshold}
        top_score = resp.results[0].score if resp.results else 0.0
        yield step(
            "retrieval", "知识库检索", f"Top-{len(resp.results)} 候选 · 置信度 {confidence:.3f} {'≥' if hit else '<'} 阈值 {self.threshold:g}",
            t0,
            {
                "method": "BM25 + 中文 Bigram + 标题加权", "query": ctx.retrieval_query, "top_k": 3,
                "chunks_total": len(self.kb.chunks), "confidence": confidence, "top_score": top_score, **debug,
                "candidates": [
                    {
                        "chunk_id": r.chunk.chunk_id, "doc_name": r.chunk.doc_name,
                        "section_title": r.chunk.heading_path or r.chunk.section_title,
                        "line_start": r.chunk.line_start, "line_end": r.chunk.line_end, "score": r.score,
                        "matched_terms": r.matched_terms[:8], "snippet": _clean_snippet(r.chunk.content)[:160],
                        "cited": r.chunk.chunk_id in cited,
                    }
                    for r in resp.results
                ],
            },
        )

        # 3. 策略决策
        t0 = time.perf_counter()
        if hit:
            parts = [
                f"根据《{r.chunk.doc_name}》§ {r.chunk.heading_path}：\n{_clean_snippet(r.chunk.content)}"
                for r in self._select_answer_chunks(resp)
            ]
            answer = "\n\n".join(parts)
            mode = "extractive"
            llm_cfg = self.llm_provider()
            if llm_cfg:
                llm_answer = call_llm(llm_cfg, ctx.display_query, citations)
                # 先通过引用校验，再展示给用户
                if llm_answer and validate_llm_answer(llm_answer, len(citations)):
                    answer, mode = llm_answer, "llm"
                else:
                    mode = "extractive_fallback"
            label = {"extractive": "摘录原文作答", "llm": "大模型依据原文作答，引用校验通过",
                     "extractive_fallback": "大模型未通过校验或不可用，已改为摘录原文"}[mode]
            yield step(
                "decision", "策略决策", f"命中依据 · {label}", t0,
                {"decision": "answer", "rule": "置信度达到阈值，只依据命中的原文作答", "mode": mode, "citations": len(citations)},
            )
            audit = ("kb_query", resp.results[0].chunk.chunk_id,
                     {"question": message, "confidence": confidence, "mode": mode,
                      "citations": [c["chunk_id"] for c in citations]})
            result = {"status": "answered", "intent": "kb", "answer": answer, "citations": citations, "draft": None,
                      "confidence": confidence, "answer_mode": mode, "retrieval": debug}
        else:
            pending = (previous or {}).get("draft") if ctx.used and not ctx.novel_terms else None
            if pending and pending["status"] == "pending":
                draft = pending  # 「那怎么办？」没有带来新信息，沿用上一轮的转人工草稿
            else:
                draft = self._draft_ticket(
                    f"{ctx.topic} 追问：{message}" if ctx.used else message, requester, "refusal_escalation"
                )
            answer = (
                REFUSAL_TEXT
                + "\n\n如果这是工作中需要解决的问题，我已为您准备了一张转人工的工单草稿，确认后才会提交给 "
                + draft["assignee_team"]
                + "。"
            )
            yield step(
                "decision", "策略决策", "依据不足 · 拒答并准备转人工草稿", t0,
                {"decision": "refuse", "rule": "置信度低于阈值，不猜测", "draft_id": draft["draft_id"], "oov_terms": oov},
            )
            audit = ("kb_refusal", None,
                     {"question": message, "confidence": confidence, "threshold": self.threshold,
                      "oov_terms": oov, "draft_id": draft["draft_id"]})
            result = {"status": "refused", "intent": "kb", "answer": answer, "citations": [], "draft": draft,
                      "confidence": confidence, "retrieval": debug,
                      "closest_sections": [{"doc_name": c["doc_name"], "section_title": c["section_title"]}
                                           for c in citations[:2]]}

        yield self._timing(trace, started)
        action, target, detail = audit
        detail["trace"] = [{"title": s["title"], "summary": s["summary"], "ms": s["ms"]} for s in trace]
        if ctx.used:
            detail["resolved_query"] = ctx.display_query
        if session_id:
            detail["session_id"] = session_id
        self.store.add_audit(requester, action, target, detail)
        yield "final", self._finish(result, started, trace, ctx, session_id)

    def _ticket_for(self, ctx: ContextResult, previous: Optional[Dict[str, Any]], requester: str):
        """返回 (草稿, 是否沿用)。上一轮已有同一事项的待确认草稿时直接沿用，避免重复建单。"""
        if not ctx.used:
            return self._draft_ticket(ctx.message, requester, "direct_request"), False
        pending = (previous or {}).get("draft")
        if pending and pending["status"] == "pending":
            self.store.add_audit(requester, "ticket_draft_reused", pending["draft_id"], {"question": ctx.message})
            return pending, True
        return self._draft_ticket(ctx.topic, requester, "direct_request", ctx.message), False

    @staticmethod
    def _timing(trace: List[Dict[str, Any]], started: float):
        total = round((time.perf_counter() - started) * 1000, 2)
        s = {
            "step": len(trace) + 1, "key": "timing", "title": "耗时", "status": "done", "summary": f"总计 {total} ms", "ms": total,
            "detail": {"breakdown": [{"title": t["title"], "ms": t["ms"]} for t in trace]},
        }
        trace.append(s)
        return "trace", s

    def _finish(
        self, payload: Dict[str, Any], started: float, trace: List[Dict[str, Any]],
        ctx: Optional[ContextResult], session_id: Optional[str],
    ) -> Dict[str, Any]:
        payload["ticket_draft"] = payload["draft"]
        payload["trace"] = trace
        payload["context"] = ctx.public() if ctx else None
        payload["session_id"] = session_id
        payload["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
        payload["message_id"] = (
            self.sessions.add_turn(session_id, ctx.message, payload) if session_id and ctx else None
        )
        return payload
