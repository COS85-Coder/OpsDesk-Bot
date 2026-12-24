"""可选大模型（OpenAI 兼容接口）。未配置 Key 时整个系统离线运行。"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import unicodedata
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from bot.netguard import ALLOW_LLM, check_url_allowed, opener


@dataclass
class LLMConfig:
    api_key: str
    base_url: str
    model: str
    timeout: float = 30.0

    @classmethod
    def from_env(cls) -> Optional["LLMConfig"]:
        """标准 OPENAI_* 优先，兼容 v0.1 的 LLM_*。两组变量不混用，避免把 Key 发到另一家的地址。"""
        for prefix, base_url, model in (
            ("OPENAI", "https://api.openai.com/v1", "gpt-4o-mini"),
            ("LLM", "https://api.deepseek.com/v1", "deepseek-chat"),
        ):
            key = os.environ.get(f"{prefix}_API_KEY", "").strip()
            if key:
                return cls(
                    api_key=key,
                    base_url=os.environ.get(f"{prefix}_BASE_URL", base_url).rstrip("/"),
                    model=os.environ.get(f"{prefix}_MODEL", model),
                )
        return None


def call_llm(cfg: LLMConfig, question: str, contexts: List[Dict[str, Any]]) -> Optional[str]:
    """失败返回 None；目标是未放行的本机 / 内网地址时抛 BlockedURL。"""
    check_url_allowed(cfg.base_url, ALLOW_LLM, resolve=True)
    ctx = "\n\n".join(
        f"[{i + 1}] 《{c['doc_name']}》§ {c['section_title']}（第 {c['line_start']}-{c['line_end']} 行）\n{c['snippet']}"
        for i, c in enumerate(contexts)
    )
    system = (
        "你是企业制度问答助手。只能依据给定的制度片段回答，不得使用片段之外的知识。"
        "回答要简洁，使用中文，并在相关句子末尾用 [1] [2] 标注引用的片段编号。"
        "如果片段不足以回答，只输出：INSUFFICIENT"
    )
    payload = {
        "model": cfg.model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": f"制度片段：\n{ctx}\n\n问题：{question}"},
        ],
    }
    req = urllib.request.Request(
        f"{cfg.base_url}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg.api_key}"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=cfg.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"].strip()
    except (urllib.error.URLError, KeyError, IndexError, TimeoutError, ValueError, TypeError, AttributeError, OSError):
        return None


# ---------------- 回答校验 ----------------
_CN_DIGITS = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"〇": 0, "两": 2}
_CN_SCALE = {"十": 10, "百": 100, "千": 1000}
_BIG = {"": 1, "千": 1000, "万": 10_000, "亿": 100_000_000}
_CN_NUM = "[零〇一二两三四五六七八九十百千万亿]+"
# 单位 → 类别。同类单位互认（天 / 日 / 工作日），不同类不互认（180 元 ≠ 180 天）
_UNITS = {
    "个工作日": "天", "工作日": "天", "天": "天", "日": "天", "号": "天", "个小时": "小时", "小时": "小时", "分钟": "分钟",
    "个星期": "周", "星期": "周", "周": "周", "个月": "月", "月": "月", "年": "年", "级": "级", "倍": "倍", "折": "折",
    "元": "元", "块": "元", "%": "%",
}
_UNIT = "|".join(sorted(map(re.escape, _UNITS), key=len, reverse=True))
_CLOCK_CN = re.compile(rf"(\d{{1,2}}|{_CN_NUM})\s*[点时](?:\s*(半|整|钟)|\s*(\d{{1,2}}|{_CN_NUM})\s*分)?")
_CLOCK = re.compile(r"(上午|早上|下午|晚上|傍晚)?\s*(?<![\d:])(\d{1,2}):(\d{2})(?!\d)")
_NUMBER = re.compile(rf"(\d+(?:\.\d+)?)\s*([千万亿]?)\s*({_UNIT})?")
_LIST_MARK = re.compile(r"^\s*(?:#+\s*)?\d+(?:\.\d+)*[.)、](?!\d)", re.M)


def _cn_to_number(s: str) -> int:
    total = section = digit = 0
    for ch in s:
        if ch in _CN_DIGITS:
            digit = _CN_DIGITS[ch]
        elif ch in _CN_SCALE:
            section += (digit or 1) * _CN_SCALE[ch]
            digit = 0
        else:
            total = (total + section + digit) * _BIG[ch]
            section = digit = 0
    return total + section + digit


def _to_number(s: str) -> int:
    return int(s) if s.isdigit() else _cn_to_number(s)


def extract_facts(text: str) -> Set[Tuple[str, str]]:
    """抽取数字类硬事实，返回 {(数值, 单位类别)}。没有单位时类别为空，钟点统一成 24 小时制的 h:mm。"""
    t = unicodedata.normalize("NFKC", text)
    t = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", t)
    t = _LIST_MARK.sub(" ", t)
    t = re.sub(rf"百分之\s*(\d+(?:\.\d+)?|{_CN_NUM})", lambda m: f"{m[1] if m[1][0].isdigit() else _cn_to_number(m[1])}%", t)

    def cn_clock(m: re.Match) -> str:
        raw, tail = m[1], m[2] or m[3]
        before, after = t[: m.start()][-2:], t[m.end():][:2]
        if not tail:  # 「以下两点」「有一点」「3 点要求」不是钟点
            if re.match(r"[要建注说意原内]", after.strip()) or m[0].endswith("时") or (
                not raw.isdigit() and not re.search(r"[午上晚早至到]$", before) and not re.match(r"[前后至到~\-]", after)
            ):
                return m[0]
        minute = 30 if m[2] == "半" else _to_number(m[3]) if m[3] else 0
        return f"{_to_number(raw)}:{minute:02d}"

    t = _CLOCK_CN.sub(cn_clock, t)
    # 「上一级」「每一天」里的「一」不是数量
    t = re.sub(
        rf"(?<![零〇一二两三四五六七八九十百千万亿\d])(?<!\d\s)(?<![上下同每任某这那统唯几数])({_CN_NUM})(?=\s*(?:{_UNIT}))",
        lambda m: str(_cn_to_number(m[1])) if re.search("[^千万亿]", m[1]) else m[0], t,
    )
    facts: Set[Tuple[str, str]] = set()

    def clock(m: re.Match) -> str:
        hour = int(m[2])
        if m[1] in ("下午", "晚上", "傍晚") and hour < 12:
            hour += 12
        facts.add((f"{hour}:{m[3]}", "钟点"))
        return " "

    t = _CLOCK.sub(clock, t)
    for num, scale, unit in _NUMBER.findall(t):
        facts.add((f"{round(float(num) * _BIG[scale], 6):.6f}".rstrip("0").rstrip("."), _UNITS.get(unit, "")))
    return facts


def unsupported_facts(answer: str, sources: Sequence[str]) -> List[str]:
    """回答里有、但引用原文里找不到的数字。原文数字不带单位时（例如表格单元格）只比对数值。"""
    body = re.sub(r"\[\d+\]|《[^》]*》|§[^\n：:，。]*|第\s*[\d.]+\s*[条章节]", " ", unicodedata.normalize("NFKC", answer))
    known: Set[Tuple[str, str]] = set()
    for s in sources:
        known |= extract_facts(s)
    values = {n for n, _ in known}
    return sorted(
        n + ("" if unit == "钟点" else unit) for n, unit in extract_facts(body)
        if (n, unit) not in known and (n, "") not in known and (unit or n not in values)
    )


def check_llm_answer(answer: str, n_contexts: int, sources: Optional[Sequence[str]] = None) -> Optional[str]:
    """校验通过返回 None，否则返回原因。

    1. 至少引用一个存在的片段编号，且不能引用不存在的编号；
    2. 传入 sources（与编号一一对应的原文）时，数字、金额、天数、钟点必须出现在被引用的片段里。
    只核对数字类硬事实，不比较整句相似度，正常换一种说法不会被误拒；文字性的曲解需要人对照原文。
    """
    if not answer or "INSUFFICIENT" in answer:
        return "大模型认为依据不足"
    refs = [int(x) for x in re.findall(r"\[(\d+)\]", answer)]
    if not refs:
        return "回答没有标注引用编号"
    if not all(1 <= r <= n_contexts for r in refs):
        return "回答引用了不存在的编号"
    if sources is not None:
        missing = unsupported_facts(answer, [sources[r - 1] for r in sorted(set(refs))])
        if missing:
            return "引用原文中找不到这些数字：" + "、".join(missing[:5])
    return None


def validate_llm_answer(answer: str, n_contexts: int, sources: Optional[Sequence[str]] = None) -> bool:
    return check_llm_answer(answer, n_contexts, sources) is None
