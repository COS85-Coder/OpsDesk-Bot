"""OpsDesk-Bot 编排引擎：意图识别 → 知识库检索 / 拒答 / 工单草稿（人工确认）。

核心原则：
1. 回答只能来自知识库原文（抽取式），或在配置了 LLM 时由大模型基于检索片段生成并通过引用校验；
2. 检索置信度低于阈值时明确拒答；只有用户确实在求助、报修或反复追问时才起草「转人工」工单，其余只给出转人工入口；
3. 任何工单都必须经过用户点击确认才会写入 tickets 表，Bot 绝不自动提交。

run() 是唯一的处理流程，边执行边产出轨迹事件；chat() 与 SSE 接口都只是它的消费者，因此两者结果一致。
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from bot import gameops
from bot.context import ContextResult, resolve
from bot.profiles import profile_id
from bot.llm import LLMConfig, call_llm, check_llm_answer, validate_llm_answer  # noqa: F401  （测试与外部从这里导入）
from bot.netguard import BlockedURL
from kb.retriever import KnowledgeBase, REFUSAL_THRESHOLD, RetrievalResponse
from tickets.sessions import SessionStore
from tickets.store import TEAM_BY_CATEGORY, TicketStore, normalize_question, with_name

REFUSAL_TEXT = "知识库中未检索到与此问题相关的正式制度或操作规范，为避免误导，我不进行猜测。"
DRAFT_REUSE_MINUTES = 10  # 同一人在这段时间内重复提同一个问题，沿用已有的待确认草稿

# ---------------- 意图识别 ----------------
_SMALLTALK = re.compile(
    r"(你好|您好|hi|hello|嗨|在吗|谢谢你?|多谢|感谢|好的?|嗯+|ok|收到|明白了?|知道了|再见|你是谁|你能做什么|你会什么)[\s！!。.~～？?]*",
    re.IGNORECASE,
)
SMALLTALK_TEXT = "我是 OpsDesk-Bot，可以依据公司制度回答问题并标明出处，也可以帮您起草工单。请直接说您想问的事或要办的事。"
_EXPLICIT_TICKET = re.compile(
    r"(提|提交|创建|新建|开|发起|生成|报|下|建)(一个|个|一张|张)?工单|工单(报修|申请)|帮我(提|报|开)|麻烦(提|报|开)|"
    r"^(请|帮我|直接|我要)*转人工"
)
_HOW_TO = re.compile(r"怎么|如何|怎样|流程|步骤|需要什么|要什么材料|规定|标准|哪些")
_INCIDENT = re.compile(
    r"坏了|坏掉|故障|断了|断网|中断|丢了|丢失|遗失|不见了|登录不了|登不上|进不去|打不开|无法(开机|登录|使用|连接|上网|访问|启动)|开不了机|蓝屏|死机|连不上|上不了网|不能用|用不了|"
    r"泄漏|泄露|洒了|洒出|打翻|中毒|起火|着火|被盗|被偷|宕机|崩溃|瘫痪|中招|黑屏|冒烟|"
    r"中了.{0,4}(木马|病毒)|(被|遭).{0,6}(钓鱼|入侵|勒索|骗|黑客|黑了)|(发现|出现|收到|有).{0,6}(异常登[录陆]|入侵|木马|病毒|钓鱼|勒索)"
)
_ACTION_REQUEST = re.compile(
    r"申请(开通|办理|更换|维修|补办|开放|权限)|帮我(申请|开通|更换|修|处理|查|看看|联系)|"
    r"我要(申请|开通|报修|更换)|需要(报修|维修|更换|紧急处理|处理|开通|补办)|请(尽快)?(处理|派人|安排)|"
    r"紧急处理|报修|维修一下|更换一下"
)


# 拒答时，只有出现这些求助信号才自动起草工单；闲聊和随口一问不进草稿池
_WANTS_HUMAN = re.compile(r"转人工|人工处理|提工单|报修|申请")


def needs_human(message: str) -> bool:
    return any(rx.search(message) for rx in (_WANTS_HUMAN, _EXPLICIT_TICKET, _INCIDENT, _ACTION_REQUEST))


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
# 安全事件优先级最高：不参与打分，直接归信息安全并定为 P1
_SECURITY_INCIDENT = re.compile(
    r"钓鱼|木马|勒索|(?<![防杀])病毒(?!样|检|采|培|株)|黑客|入侵|账[号户](被盗|被黑)|异常登[录陆]|"
    r"(数据|信息|密码)(泄露|泄漏)|泄密|中招|提权(?!限)|(电脑|手机|系统|服务器).{0,4}中毒"
)
# 「洒 / 倒 / 泄漏」只有和危险品一起出现才算实验室事故，咖啡洒了不算
_HAZARD = r"试剂|危化|化学品|废液|气体|溶剂|酸(?!奶|菜|辣|梅|汤|甜|痛|疼)|碱(?!性电池)"
_SPILL = r"洒|打翻|倒了|倒翻|翻了|泄漏|泄露|渗漏|漏液|漏出|漏气|溅"
_HAZARD_SPILL = re.compile(rf"({_HAZARD}).*({_SPILL})|({_SPILL}).*({_HAZARD})")

# 强特征 3 分：明确说出了东西或事项；弱特征 1 分：只是场所或泛称。
# 「申请」「坏了」哪一类都会用到，不能帮助区分，因此不计分。
_STRONG, _WEAK = 3, 1
_CATEGORY_RULES = {
    "实验室合规": (
        ["试剂", "危化", "废液", "通风橱", "洗眼", "化学品", "废弃物"],
        ["实验"],
    ),
    "信息安全": (
        ["信息安全", r"u\s*盘", r"usb(?!鼠标|键盘|线|耳机)", "外发", "误发"],
        [],
    ),
    "IT支持": (
        ["电脑", "笔记本(?!子)", "vpn", "邮箱", "密码", "网络", "打印机", "软件", "显示器", "键盘", "鼠标", "wi-?fi", "服务器",
         "蓝屏", "死机", "开机|开不了机", "投屏", "会议系统", "共享盘", "手机(?!号)", "硬盘",
         "(连不上|上不了|断)网", "登录不了|登不上|(无法|不能)登录|登录失败"],
        ["系统", "账[号户]", "权限", "登录"],
    ),
    "行政人事": (
        ["请假|事假|病假|年假", "报销", "发票", "门禁", "工牌", "入职", "离职", "考勤", "工位", "会议室", "名片", "办公用品",
         "差旅|出差", "转正", "合同", "证明", "空调", "桌椅|椅子", "薪资|工资"],
        [],
    ),
}

_P1 = re.compile(
    r"紧急|立刻|马上|中毒|起火|着火|冒烟|爆炸|宕机|崩溃|瘫痪|中断|全公司|整个部门|所有人都|被盗|被偷|溅入|受伤"
)
# 丢东西只有涉及存有数据的设备或门禁权限才算紧急，工牌、杯子不算
_LOST = re.compile(r"丢了|丢失|遗失|不见了")
_SENSITIVE_ITEM = re.compile(r"电脑|笔记本(?!子)|手机(?!号)|硬盘|u\s*盘|门禁卡", re.IGNORECASE)
_P2 = re.compile(r"坏|故障|洒|打翻|进水|漏水|无法|不能|没法|失败|不了|不上|报错|错误|蓝屏|死机|开不了|连不上|用不了|上不了|影响工作|卡住|很慢")
_P3 = re.compile(r"咨询|了解|问一下|想问|申请|开通|补办|更换|办理")

_FILLER = re.compile(
    r"^(请|麻烦|帮忙|帮我|我想|我要|能不能|可以)?(帮我|帮忙)?(提|提交|创建|新建|开|发起)(一个|个|一张|张)?工单[，,:：\s]*|"
    r"^(请|帮我|直接|我要)*转人工(处理)?[，,:：\s]*"
)


def extract_category(text: str) -> str:
    low = text.lower()
    if _SECURITY_INCIDENT.search(low):
        return "信息安全"
    if _HAZARD_SPILL.search(low):
        return "实验室合规"
    scores = {
        cat: _STRONG * sum(bool(re.search(k, low)) for k in strong) + _WEAK * sum(bool(re.search(k, low)) for k in weak)
        for cat, (strong, weak) in _CATEGORY_RULES.items()
    }
    # 「会议室的电脑坏了」：已经说清是哪台设备时，会议室只是地点
    if scores["IT支持"] >= _STRONG and "会议室" in low:
        scores["行政人事"] -= _STRONG - _WEAK
    best = max(scores.values())
    top = [cat for cat, s in scores.items() if s == best]
    # 分不出高下就交给综合服务台分派，不偏向任何一类
    return top[0] if best and len(top) == 1 else "其他"


def extract_priority(text: str, category: str) -> str:
    if _SECURITY_INCIDENT.search(text.lower()) or _HAZARD_SPILL.search(text) or _P1.search(text):
        return "P1"
    if _LOST.search(text) and _SENSITIVE_ITEM.search(text):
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
    # 只去掉加粗标记；连续 3 个以上的星号是脱敏号码（138****5678），必须保留
    return re.sub(r"(?<!\*)\*\*(?!\*)", "", text).strip()


class OpsDeskEngine:
    def __init__(
        self,
        kb: Optional[KnowledgeBase] = None,
        store: Optional[TicketStore] = None,
        threshold: Optional[float] = None,
        llm_provider: Callable[[], Optional[LLMConfig]] = LLMConfig.from_env,
        profile: Optional[str] = None,
    ):
        self.profile = profile_id(profile)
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

    @staticmethod
    def _fact_source(citation: Dict[str, Any]) -> str:
        """核对数字用的原文：正文加章节标题。去掉标题里的章节编号，避免「3. 年假」让编造的「3 天」蒙混过关。"""
        title = re.sub(r"(^|/\s*)\d+(\.\d+)*[.、\s]\s*", r"\1", citation["section_title"])
        return f"{title}\n{citation['snippet']}"

    def _audit(self, requester: str, requester_id: str, action: str, target: Optional[str], detail: Dict[str, Any]) -> None:
        """有账号时操作人记用户 ID，显示名另存一份；没有登录时沿用提交人名字。"""
        self.store.add_audit(requester_id or requester, action, target, with_name(detail, requester if requester_id else ""))

    def _draft_ticket(
        self, message: str, requester: str, reason: str, note: str = "", requester_id: str = "", session_id: str = ""
    ) -> Tuple[Dict[str, Any], bool]:
        """返回 (草稿, 是否沿用)。查重和写入在同一把锁里完成，连点两次也只会有一张。"""
        with self.store._lock:
            existing = self.store.find_recent_pending(
                requester, message, DRAFT_REUSE_MINUTES, requester_id, session_id=session_id or ""
            )
            if existing:
                self._attach_meta(existing)
                self._audit(requester, requester_id, "ticket_draft_reused", existing["draft_id"],
                            {"question": message, "title": existing["title"]})
                return existing, True
            return self._create_draft(message, requester, reason, note, requester_id, session_id), False

    def _create_draft(
        self, message: str, requester: str, reason: str, note: str, requester_id: str, session_id: str = ""
    ) -> Dict[str, Any]:
        game = self.profile == "game"
        fields = gameops.extract_ticket_fields(message) if game else extract_ticket_fields(message)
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
            requester_id=requester_id,
            reason=reason,
            session_id=session_id or "",
        )
        if game:
            meta = {"profile": "game", "game_meta": fields["game_meta"], "missing_fields": fields["missing_fields"]}
            self.store.set_meta("draft", draft["draft_id"], meta)
            draft.update(meta)
        self._audit(
            requester,
            requester_id,
            "ticket_drafted",
            draft["draft_id"],
            {"reason": reason, "title": draft["title"], "category": draft["category"],
             "priority": draft["priority"], "assignee_team": draft["assignee_team"]},
        )
        return draft

    def _attach_meta(self, draft: Optional[Dict[str, Any]]) -> None:
        if self.profile != "game" or not draft or not draft.get("draft_id"):
            return
        meta = self.store.get_meta("draft", draft["draft_id"]) or {"profile": "game", "game_meta": {}, "missing_fields": []}
        draft.update(meta)

    # ---------------- 主流程 ----------------
    def chat(
        self, message: str, requester: str = "匿名用户", session_id: Optional[str] = None, requester_id: str = ""
    ) -> Dict[str, Any]:
        for event, data in self.run(message, requester, session_id, requester_id):
            if event == "final":
                return data
        raise RuntimeError("引擎没有产出结果")

    def run(
        self, message: str, requester: str = "匿名用户", session_id: Optional[str] = None, requester_id: str = ""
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
        game = self.profile == "game"
        intent = ctx.intent_override or (gameops.classify_intent(message) if game else classify_intent(message))
        if _SMALLTALK.fullmatch(message):
            # 寒暄不检索也不建草稿，并保留上一轮主题，之后仍可继续追问
            prev_topic = ((previous or {}).get("context") or {}).get("topic", "")
            ctx = ContextResult(message=message, topic=prev_topic, display_query=message, reason="寒暄，无需检索")
            yield step("intent", "意图识别与上下文消解", "寒暄", t0, {"intent": "smalltalk", **ctx.public()})
            yield self._timing(trace, started)
            smalltalk = SMALLTALK_TEXT
            if game:
                from bot.profiles import PROFILES

                smalltalk = PROFILES["game"]["smalltalk"]
            yield "final", self._finish(
                {"status": "smalltalk", "intent": "smalltalk", "answer": smalltalk, "citations": [], "draft": None,
                 "confidence": None}, started, trace, ctx, session_id)
            return
        yield step(
            "intent", "意图识别与上下文消解",
            (("提单 / 反馈" if intent == "ticket" else "规则问答") if game else ("办事 / 报修" if intent == "ticket" else "制度问答"))
            + (" · 已结合上文" if ctx.used else " · 独立问题"),
            t0, {"intent": intent, **ctx.public()},
        )

        # 1b. 游戏客服红线：未公开内容、概率质疑、逼迫承诺、客服范围外话题，先于检索直接拒答
        red = gameops.red_line(ctx.message if not ctx.used else f"{ctx.topic} {ctx.message}") if game else None
        if red:
            t0 = time.perf_counter()
            yield step("retrieval", "知识库检索", "触发游戏客服红线，跳过检索", t0, {"red_line": red}, "skipped")
            t0 = time.perf_counter()
            draft = None
            if red == "promise" and re.search(r"工单|转人工|人工", message):
                draft, _ = self._draft_ticket(message, requester, "refusal_escalation", requester_id=requester_id,
                                              session_id=session_id or "")
            # v0.5.1：红线拒答只给对应的红线说明，不再叠加通用拒答语；范围外与未公开内容不引导转人工，避免产生无效工单
            escalate = red not in ("out_of_scope", "unreleased")
            answer = gameops.RED_LINE_TEXT[red]
            if escalate and red != "promise":  # v0.5.2：promise 的红线说明已提示可按流程起草工单，不再重复

                offer = (f"已为您准备了一张转人工的工单草稿，确认后才会提交给 {draft['assignee_team']}。" if draft
                         else "如果需要跟进具体问题，可以点击「转人工」生成工单草稿，由对应团队按规则处理。")
                answer = f"{answer}\n\n{offer}"
            yield step(
                "decision", "策略决策", "游戏客服红线 · 拒答" + ("并准备转人工草稿" if draft else "，未生成草稿"), t0,
                {"decision": "refuse", "rule": "游戏客服红线：" + red, "red_line": red,
                 "draft_id": draft["draft_id"] if draft else None},
            )
            yield self._timing(trace, started)
            detail = {"question": message, "confidence": 0.0, "threshold": self.threshold, "oov_terms": [],
                      "draft_id": draft["draft_id"] if draft else None, "red_line": red, "profile": "game"}
            detail["trace"] = [{"title": s["title"], "summary": s["summary"], "ms": s["ms"]} for s in trace]
            if session_id:
                detail["session_id"] = session_id
            self._audit(requester, requester_id, "kb_refusal", None, detail)
            yield "final", self._finish(
                {"status": "refused", "intent": "kb", "answer": answer, "citations": [], "draft": draft,
                 "confidence": 0.0, "red_line": red, "retrieval": {"red_line": red},
                 "escalation_message": None if draft or not escalate else f"请转人工处理：{message}"[:2000],
                 "closest_sections": []},
                started, trace, ctx, session_id)
            return

        if intent == "ticket":
            yield step("retrieval", "知识库检索", "办事类请求，跳过检索", time.perf_counter(), {}, "skipped")
            t0 = time.perf_counter()
            draft, reused = self._ticket_for(ctx, previous, requester, requester_id, session_id or "")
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
        query = ctx.retrieval_query
        if game:
            # 文档写作「B 服」，玩家常写作「B服」；统一空格，避免被实体核对误判为知识库外主题
            query = re.sub(r"(?i)b\s*服", "B 服", query)
            # 玩家用自己的抽卡经历提问（「抽了80次还没出」）：改用保底机制的规范说法检索
            if gameops.is_personal_pity_query(ctx.message):
                query = gameops.PITY_QUERY
        resp = self.kb.search(query, top_k=3)
        confidence, oov = resp.confidence, list(resp.oov_terms)
        if ctx.novel_terms:
            # 追问里出现了知识库没有的概念：不能靠上一轮主题把置信度「抬」过阈值
            alone = self.kb.search(re.sub(r"(?i)b\s*服", "B 服", ctx.message) if game else ctx.message, top_k=3)
            confidence = min(confidence, alone.confidence)
            oov = list(dict.fromkeys([*oov, *ctx.novel_terms]))
        citations = self._citations(resp)
        hit = confidence >= self.threshold and bool(resp.results)
        cited = {c["chunk_id"] for c in citations} if hit else set()
        debug = {"coverage": resp.coverage, "oov_terms": oov, "threshold": self.threshold}
        if resp.guard_reasons:
            debug["guard_reasons"] = list(resp.guard_reasons)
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
            mode, fallback = "extractive", None
            llm_cfg = self.llm_provider()
            if llm_cfg:
                try:
                    llm_answer = call_llm(llm_cfg, ctx.display_query, citations)
                    fallback = (
                        check_llm_answer(llm_answer, len(citations), [self._fact_source(c) for c in citations])
                        if llm_answer else "大模型没有返回有效内容（连接失败、超时或返回异常）"
                    )
                except BlockedURL as e:
                    fallback = str(e)
                # 先通过引用和数字校验，再展示给用户
                if fallback is None:
                    answer, mode = llm_answer, "llm"
                else:
                    mode = "extractive_fallback"
            label = {"extractive": "摘录原文作答", "llm": "大模型依据原文作答，引用与数字校验通过",
                     "extractive_fallback": "大模型未通过校验或不可用，已改为摘录原文"}[mode]
            yield step(
                "decision", "策略决策", f"命中依据 · {label}", t0,
                {"decision": "answer", "rule": "置信度达到阈值，只依据命中的原文作答", "mode": mode, "citations": len(citations),
                 "fallback_reason": fallback},
            )
            audit = ("kb_query", resp.results[0].chunk.chunk_id,
                     {"question": message, "confidence": confidence, "mode": mode,
                      "citations": [c["chunk_id"] for c in citations]})
            if fallback:
                audit[2]["fallback_reason"] = fallback
            result = {"status": "answered", "intent": "kb", "answer": answer, "citations": citations, "draft": None,
                      "confidence": confidence, "answer_mode": mode, "retrieval": debug}
        else:
            pending = (previous or {}).get("draft") if ctx.used and not ctx.novel_terms else None
            question = f"{ctx.topic} 追问：{message}" if ctx.used else message
            repeated = (previous or {}).get("status") == "refused" and (
                ctx.used or normalize_question(message) == normalize_question((previous.get("context") or {}).get("original", ""))
            )
            draft = None
            if pending and pending["status"] == "pending":
                draft = pending  # 「那怎么办？」没有带来新信息，沿用上一轮的转人工草稿
            elif repeated or (gameops.needs_human(message) if game else needs_human(message)):
                draft, _ = self._draft_ticket(
                    question, requester, "refusal_escalation", requester_id=requester_id, session_id=session_id or ""
                )
            if draft:
                offer = f"已为您准备了一张转人工的工单草稿，确认后才会提交给 {draft['assignee_team']}。"
            else:
                offer = ("如果这是需要客服跟进的问题，可以点击「转人工」生成工单草稿。" if game
                         else "如果这是工作中需要解决的问题，可以点击「转人工」生成工单草稿。")
            answer = f"{REFUSAL_TEXT}\n\n{offer}"
            yield step(
                "decision", "策略决策", "依据不足 · 拒答" + ("并准备转人工草稿" if draft else "，未生成草稿"), t0,
                {"decision": "refuse", "rule": "置信度低于阈值，不猜测", "draft_id": draft["draft_id"] if draft else None, "oov_terms": oov,
                 **({"guard_reasons": list(resp.guard_reasons)} if resp.guard_reasons else {})},
            )
            audit = ("kb_refusal", None,
                     {"question": message, "confidence": confidence, "threshold": self.threshold,
                      "oov_terms": oov, "draft_id": draft["draft_id"] if draft else None})
            result = {"status": "refused", "intent": "kb", "answer": answer, "citations": [], "draft": draft,
                      "confidence": confidence, "retrieval": debug,
                      "escalation_message": None if draft else f"请转人工处理：{question}"[:2000],
                      "closest_sections": [{"doc_name": c["doc_name"], "section_title": c["section_title"]}
                                           for c in citations[:2]]}

        yield self._timing(trace, started)
        action, target, detail = audit
        detail["trace"] = [{"title": s["title"], "summary": s["summary"], "ms": s["ms"]} for s in trace]
        if ctx.used:
            detail["resolved_query"] = ctx.display_query
        if session_id:
            detail["session_id"] = session_id
        self._audit(requester, requester_id, action, target, detail)
        yield "final", self._finish(result, started, trace, ctx, session_id)

    def _ticket_for(
        self, ctx: ContextResult, previous: Optional[Dict[str, Any]], requester: str, requester_id: str, session_id: str = ""
    ):
        """返回 (草稿, 是否沿用)。上一轮已有同一事项的待确认草稿时直接沿用，避免重复建单。"""
        if not ctx.used:
            return self._draft_ticket(ctx.message, requester, "direct_request", requester_id=requester_id, session_id=session_id)
        pending = (previous or {}).get("draft")
        if pending and pending["status"] == "pending":
            self._audit(requester, requester_id, "ticket_draft_reused", pending["draft_id"], {"question": ctx.message})
            self._attach_meta(pending)
            return pending, True
        return self._draft_ticket(ctx.topic, requester, "direct_request", ctx.message, requester_id, session_id)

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
