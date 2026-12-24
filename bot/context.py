"""多轮上下文消解：判断一句话是不是对上一轮的追问，并补全检索所需的主题。

只在同一会话已有上一轮时才会生效；没有会话、或当前问题自带主题时，原样返回，行为与单轮完全一致。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from kb.retriever import KnowledgeBase, normalize_query

_LEAD = re.compile(r"^(那么|那|然后|还有|另外|如果|要是|假如|具体|这个|这种|这些|它|上面|上述|刚才|刚刚|换成|超过)")
_TICKET_WORDS = re.compile(r"(提|提交|创建|新建|建|开|发起|生成|报)(一个|一张|个|张)?(工单|单子|单)|工单|转人工|人工处理|报修")

# 只表达「问法」、不表达「问什么」的词：去掉之后什么都不剩，就说明这句话离不开上文
_GENERIC = sorted(
    """那么 那 然后 还有 另外 如果 要是 假如 具体 详细 这个 这种 这些 这 它 上面 上述 刚才 刚刚 换成 直接 帮我 帮忙 麻烦 请问 请
    一下 一个 一张 需要 什么 哪些 哪个 怎么 如何 怎样 怎么办 多久 多少 几天 多长时间 多少钱 材料 资料 手续 流程 步骤 找谁 由谁 谁 审批 审核
    批准 申请 办理 处理 提交 工单 单子 我 你 的 是 有 给 可以 能 该 去 在哪 哪里 联系 时间 费用 规定 要求 说说 再 也 和 了 还 应该 要 为 好的
    好 行 嗯 吧 呢 吗 啊 呀 就 都 不 会 提 个 张 开 建""".split(),
    key=len, reverse=True,
)
# 章节标题里过于笼统、不足以代表独立主题的词
_WEAK_TOPICS = {"审批", "申请", "流程", "规定", "管理", "标准", "时限", "联系", "方式", "部门", "更换", "时间", "层级", "分级", "上报"}
# 只问属性、不说是什么东西的属性
_ATTRIBUTE_ONLY = re.compile(r"(有效期|到期|过期|期限|额度|上限|金额|最长|最短|最多|最少|几次|截止)+")
_MAX_FOLLOWUP_CHARS = 24


@dataclass
class ContextResult:
    message: str
    used: bool = False
    topic: str = ""  # 本轮结束后留给下一轮的主题
    retrieval_query: str = ""
    display_query: str = ""
    intent_override: Optional[str] = None
    novel_terms: Optional[List[str]] = None  # 追问中知识库从未出现的概念
    reason: str = "独立问题，无需上文"

    def public(self) -> Dict[str, Any]:
        return {
            "used": self.used, "topic": self.topic, "resolved_query": self.display_query,
            "original": self.message, "reason": self.reason,
        }


def residual(message: str) -> str:
    """去掉标点和通用问法后剩下的实义内容。"""
    s = re.sub(r"[\s，。,.！!？?、；;：:~～…]+", " ", message.lower())
    for w in _GENERIC:
        s = s.replace(w, " ")
    return " ".join(s.split())


def has_own_topic(kb: KnowledgeBase, rest: str) -> bool:
    terms = [t for t, cls in kb.classify_query_terms(normalize_query(rest)) if cls == "in"]
    return any(t in kb.heading_vocab and t not in _WEAK_TOPICS and not t.isdigit() for t in terms)


def resolve(kb: KnowledgeBase, message: str, previous: Optional[Dict[str, Any]]) -> ContextResult:
    alone = ContextResult(message=message, topic=message, retrieval_query=message, display_query=message)
    topic = ((previous or {}).get("context") or {}).get("topic", "")
    if not previous:
        alone.reason = "本会话首个问题"
        return alone
    if not topic or len(message) > _MAX_FOLLOWUP_CHARS:
        return alone

    # 1) 「帮我直接提个工单吧」「转人工」：没有说明要办什么 → 沿用上一轮主题
    if _TICKET_WORDS.search(message):
        if residual(_TICKET_WORDS.sub(" ", message)):
            return alone
        return ContextResult(
            message=message, used=True, topic=topic, retrieval_query=topic, display_query=f"{topic}（{message}）",
            intent_override="ticket", reason="提单请求未说明事项，沿用上一轮主题",
        )

    # 2) 省略主题的追问
    rest = residual(message)
    lead, tail = bool(_LEAD.match(message)), re.search(r"呢[？?]?$", message)
    attribute = bool(_ATTRIBUTE_ONLY.search(message)) and not residual(_ATTRIBUTE_ONLY.sub(" ", message))
    if (rest and not (lead or tail or attribute)) or has_own_topic(kb, rest):
        return alone
    classified = kb.classify_query_terms(normalize_query(rest)) if rest else []
    known = [t for t, cls in classified if cls == "in"]
    novel = [t for t, cls in classified if cls in ("oov", "weak") and not t.isdigit()]
    # 通用问法里只保留知识库出现过的词，避免「材料」这类词拉低置信度
    generic = [t for t, cls in kb.classify_query_terms(normalize_query(message)) if cls == "in" and t not in known]
    return ContextResult(
        message=message, used=True, topic=topic,
        retrieval_query=" ".join([topic, *known, *generic]), display_query=f"{topic} → {message}",
        intent_override="kb", novel_terms=novel, reason="追问省略了主题，已与上一轮合并检索",
    )
