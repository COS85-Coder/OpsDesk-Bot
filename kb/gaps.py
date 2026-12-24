"""知识缺口报告：把「知识库答不上来」的问题聚类成可运营的主题清单。

数据来源是审计日志里的 kb_refusal 记录（只读）。聚类分两步，都很容易解释：

1. **主题锚点**：在所有拒答问题里出现于 ≥2 个不同问法的内容词（2 字词），
   视为同一件事的不同问法都围绕的主题。同一批问题里总是成对出现的锚点
   （如「健身」和「身房」）合并成一个主题，取最靠左的那个当名字。
2. **无锚点问题**：只被问过一次的，按词面重叠（重叠系数 ≥0.5）就近合并，
   仍合并不上的单独成条——这通常就是只出现过一次的偶发提问。

每个主题再回查一次检索，给出「最接近的现有章节 + 置信度」，
让管理员能判断是「缺文档」还是「阈值偏严」，而不是拍脑袋。

不写入任何数据，也不改变检索行为，纯读侧统计。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

from kb.retriever import KnowledgeBase, _STOP_WORDS, content_terms, normalize_query
from tickets.store import _TZ

MAX_SAMPLES = 3
MAX_REPORT_DAYS = 180
SINGLE_MERGE = 0.5  # 无锚点问题的就近合并阈值
MIN_CLOSEST_CONF = 0.15  # 低于这个置信度就不说「最接近的章节」，免得把噪声当成线索

# 功能词 bigram：不构成主题，参与聚类只会把无关问题粘在一起
_FUNCTION_BIGRAMS = {
    "有没", "没有", "能不", "不能", "需不", "是否", "哪些", "哪个", "多久", "多少", "什么", "怎么",
    "怎样", "如何", "可以", "需要", "应该", "请问", "我们", "你们", "他们", "这个", "那个", "一下",
    "的话", "或者", "还是", "以及", "如果", "因为", "所以", "但是", "然后", "现在", "时候", "多少",
}
_PARTICLE_CHARS = set("的了吗呢吧啊呀嘛着过地得")


def _terms(question: str) -> List[str]:
    """问题里的内容词，复用检索器的分词与同义归一，避免另造一套。"""
    return [t for t in content_terms(normalize_query(question)) if len(t) >= 2]


def _is_anchor(term: str) -> bool:
    if len(term) != 2 or term in _FUNCTION_BIGRAMS or term in _STOP_WORDS:
        return False
    return not any(ch in _PARTICLE_CHARS for ch in term)


def _overlap(a: Iterable[str], b: Iterable[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / min(len(sa), len(sb))


def _first_pos(items: List[Dict[str, Any]], idxs: Iterable[int], term: str) -> int:
    """主题名优先取在这些问题里出现得最靠前的写法（「健身」优于「身房」）。"""
    positions = []
    for i in idxs:
        q = items[i]["question"]
        p = q.find(term)
        if p >= 0:
            positions.append(p)
    return min(positions) if positions else 999


def _group(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """返回 [{topic, items}]。锚点优先，剩下的按词面就近合并。"""
    df: Counter = Counter()
    for it in items:
        df.update(set(it["terms"]))
    anchors = {t for t, n in df.items() if n >= 2 and _is_anchor(t)}

    # 同一批提问里共现的锚点 = 同一件事的不同写法，合并成一个主题
    alias: Dict[str, str] = {}
    owners: Dict[str, List[int]] = defaultdict(list)
    for t in anchors:
        qs = [i for i, it in enumerate(items) if t in it["terms"]]
        owners[t] = qs
    same_set: Dict[tuple, List[str]] = defaultdict(list)
    for t, qs in owners.items():
        same_set[tuple(qs)].append(t)
    for qs, terms in same_set.items():
        rep = min(terms, key=lambda t: (_first_pos(items, qs, t), t))
        for t in terms:
            alias[t] = rep

    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    singles: List[Dict[str, Any]] = []
    for it in items:
        hits = [alias[t] for t in it["terms"] if t in alias]
        if hits:
            groups[Counter(hits).most_common(1)[0][0]].append(it)
        else:
            singles.append(it)

    # 无锚点的问题：先并入最像的已有主题，否则和相邻的偶发问题抱团，再不行就单独成条
    loose: List[Dict[str, Any]] = []
    for it in singles:
        best, best_score = None, 0.0
        for rep, its in groups.items():
            score = max(_overlap(it["terms"], o["terms"]) for o in its)
            if score > best_score:
                best, best_score = rep, score
        if best and best_score >= SINGLE_MERGE:
            groups[best].append(it)
        else:
            loose.append(it)

    leftover: List[List[Dict[str, Any]]] = []
    for it in loose:  # loose 保持审计时间倒序，越靠前越近
        for bucket in leftover:
            if _overlap(it["terms"], bucket[0]["terms"]) >= SINGLE_MERGE:
                bucket.append(it)
                break
        else:
            leftover.append([it])

    out = [{"topic": rep, "items": its} for rep, its in groups.items()]
    for bucket in leftover:
        out.append({"topic": _pick_topic(bucket), "items": bucket})
    return out


def _pick_topic(items: List[Dict[str, Any]]) -> str:
    """没有锚点时：优先用「知识库里没有的概念」，再退到最短问法。"""
    oov: Counter = Counter()
    for it in items:
        for t in it["detail"].get("oov_terms") or []:
            t = str(t)
            if 2 <= len(t) <= 6:
                oov[t] += 1
    if oov:
        return oov.most_common(1)[0][0]
    return min((it["question"] for it in items), key=len)[:30]


def build_report(store, kb: KnowledgeBase, days: int = 30, limit: int = 8) -> Dict[str, Any]:
    days = max(1, min(int(days), MAX_REPORT_DAYS))
    limit = max(1, min(int(limit), 30))
    since = (datetime.now(_TZ) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = store.list_audit_since("kb_refusal", since, limit=20000)

    items: List[Dict[str, Any]] = []
    for r in rows:
        question = str((r.get("detail") or {}).get("question") or "").strip()
        if not question:
            continue
        items.append({"question": question, "detail": r["detail"], "ts": str(r.get("timestamp") or ""),
                      "terms": _terms(question)})

    report: List[Dict[str, Any]] = []
    for g in _group(items):
        questions = [it["question"] for it in g["items"]]
        stamps = [it["ts"] for it in g["items"] if it["ts"]]
        report.append(
            {
                "topic": g["topic"],
                "count": len(g["items"]),
                "variants": len(set(questions)),
                "samples": list(dict.fromkeys(questions))[:MAX_SAMPLES],
                "oov_terms": sorted({str(t) for it in g["items"] for t in (it["detail"].get("oov_terms") or [])})[:6],
                "first_seen": min(stamps) if stamps else "",
                "last_seen": max(stamps) if stamps else "",
            }
        )
    report.sort(key=lambda c: (-c["count"], len(c["samples"][0])))

    for c in report[:limit]:
        c["closest"] = _closest(kb, c["samples"][0])

    buckets: Counter = Counter(it["ts"][:10] for it in items if len(it["ts"]) >= 10)
    today = datetime.now(_TZ).date()
    series = [
        {"date": (today - timedelta(days=i)).isoformat(),
         "count": buckets.get((today - timedelta(days=i)).isoformat(), 0)}
        for i in range(min(days, 14) - 1, -1, -1)
    ]

    return {
        "window_days": days,
        "total": len(items),
        "unique_questions": len({normalize_query(it["question"]) for it in items}),
        "clusters": report[:limit],
        "series": series,
        "generated_at": datetime.now(_TZ).isoformat(timespec="seconds"),
        "advice": (
            "出现次数多、且最快命中的章节置信度明显低于阈值的主题，优先补一份制度文档；"
            "置信度已经接近阈值的，多半只是口语说法有差异，补同义词比新写文档更省事。"
        ),
    }


def _closest(kb: KnowledgeBase, question: str) -> Optional[Dict[str, Any]]:
    """这个主题如果硬答，会命中哪一节、置信度多少。知识库异常不应让整份报告失败。"""
    try:
        resp = kb.search(question, top_k=1)
    except Exception:  # noqa: BLE001 - 读侧统计，宁可少一条也不报错
        return None
    if not resp.results:
        return None
    top = resp.results[0]
    if resp.confidence < MIN_CLOSEST_CONF:
        return None  # 命中的章节和问题基本无关，说「最接近」反而误导
    return {
        "doc_name": top.chunk.doc_name,
        "section_title": top.chunk.heading_path or top.chunk.section_title,
        "confidence": resp.confidence,
        "threshold": resp.threshold,
        "would_refuse": resp.should_refuse,
    }
