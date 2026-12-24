"""按章节切分的 Markdown 知识库加载器 + 中文友好的混合检索器。

- 切分：按 Markdown 的 #/##/### 标题把每份制度文档切成章节级 Chunk，并记录原文行号，便于给出可核对的出处。
- 分词：中文字符 unigram + bigram + 英文/数字 token，不依赖任何外部分词模型下载。
- 打分：BM25（正文 + 章节标题加权 + 文档标题加权）+ 章节标题精确/部分命中加分。
- 置信度：把查询拆成内容 bigram，并分成
    in     —— 知识库中原样出现过；
    func   —— 含虚词/疑问字（如「怎么」「可以」残留），忽略；
    bridge —— 两个已知词之间的跨词 bigram（如「差旅|住宿」中间的「旅住」），只给很小权重；
    weak   —— 未出现过，但两个字都在知识库中出现过（可能是口语改写），按部分权重计；
    oov    —— 含知识库从未出现过的字，或 bigram 与相邻 bigram 都未知，视为「知识库外概念」，重罚。
  置信度 = 加权覆盖率 × 相关度强度系数，低于 REFUSAL_THRESHOLD 时由 Bot 拒答。
- 多来源：docs/（内置）+ uploads/（用户上传的 .md / .txt / .pdf），解析逻辑见 kb/ingest.py。
- 热加载：每次检索前检查 docs/ 目录的文件签名（文件名 + 修改时间 + 大小），有变化就自动重建索引。
"""
from __future__ import annotations

import math
import os
import re
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DEFAULT_DOCS_DIR = Path(__file__).resolve().parent.parent / "docs"

# 低于该置信度的检索结果视为「知识库中没有依据」，由 Bot 拒答。
REFUSAL_THRESHOLD = float(os.environ.get("OPSDESK_REFUSAL_THRESHOLD", "0.46"))

_CJK_CLASS = "\u4e00-\u9fff"
_TOKEN_RE = re.compile(rf"[a-z0-9]+(?:[._\-][a-z0-9]+)*|[{_CJK_CLASS}]+")

# 虚词 / 疑问字：含这些字的未知 bigram 不计入覆盖率。注意不要放「会」「上」这类可能构成实词的字。
_FUNC_CHARS = set("的了吗呢吧啊呀么嘛是在有和与或及就都也还把被对给让要到之其着过得地能可很最这那些哪怎谁我你他她它")
_STOP_WORDS = {"什么", "怎么", "怎样", "如何", "多少", "可以", "需要", "应该", "请问", "公司", "是否", "我们"}
_NUMERAL_CHARS = set("一二两三四五六七八九十半第")
_STOP_ALNUM = {"the", "a", "an", "is", "of", "to", "what", "how", "please"}

# 疑问短语：先从查询中剔除，避免「怎么」「多少」等与前后字组成噪声 bigram。
_QUESTION_PHRASES = [
    "会怎么样", "什么时候", "怎么样", "怎么办", "咋办", "多少钱", "多久", "多少", "什么", "怎么", "怎样", "如何",
    "哪些", "哪个", "哪位", "为什么", "多长时间", "几个", "几年", "几天", "几点", "哪家", "是否", "请问", "找谁", "是谁",
]

# 通用口语 → 制度用语 的轻量同义归一（只做常见说法映射，不针对具体测试句）。
_SYNONYMS = {
    "丢掉": "遗失", "丢了": "遗失", "丢失": "遗失", "掉了": "遗失",
    "忘了": "忘记", "忘了密码": "忘记密码",
    "坏了": "故障", "坏掉": "故障", "修好": "维修",
    "第一周": "首周", "头一周": "首周",
    "没休完": "未休完", "没有休完": "未休完",
    "随便": "",
    "倒进": "倒入",
    "倒到": "倒入",
    "插入": "接入",
    "插": "接入",
}


def _is_cjk(s: str) -> bool:
    return bool(s) and all("\u4e00" <= ch <= "\u9fff" for ch in s)


_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_NUM_RE = re.compile(r"[零一二两三四五六七八九十百千万]+")


def _cn_to_int(s: str):
    """把「一万」「三千」「二十五」这类中文数字转成整数；无法解析时返回 None。"""
    total, section, num, seen = 0, 0, None, False
    for ch in s:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
            seen = True
        elif ch in _CN_UNITS:
            section += (num if num is not None else 1) * _CN_UNITS[ch]
            num = None
            seen = True
        elif ch == "万":
            section += num or 0
            total += (section or 1) * 10000
            section, num = 0, None
            seen = True
        else:
            return None
    if not seen:
        return None
    return total + section + (num or 0)


def normalize_cn_numbers(text: str) -> str:
    def repl(m):
        s = m.group(0)
        # 单个「一」「十」等常作为普通用字（一起、十分），不转换
        if len(s) == 1 and s not in ("万", "千", "百") and m.end() < len(m.string) and m.string[m.end()] in "年月日天":
            return str(_CN_DIGITS.get(s, s)) if s in _CN_DIGITS else s
        if len(s) == 1 and s not in ("万", "千", "百"):
            return s
        if not any(u in s for u in "十百千万"):
            return s
        v = _cn_to_int(s)
        return str(v) if v is not None else s
    return _CN_NUM_RE.sub(repl, text)


def normalize_query(query: str) -> str:
    q = normalize_cn_numbers(query.strip().lower())
    for k, v in _SYNONYMS.items():
        if k in q:
            q = q.replace(k, v)
    return q


def tokenize(text: str, with_unigrams: bool = True) -> List[str]:
    """中文 unigram + bigram + 英文数字 token。"""
    tokens: List[str] = []
    for m in _TOKEN_RE.finditer(text.lower()):
        seg = m.group(0)
        if _is_cjk(seg):
            if with_unigrams:
                tokens.extend(seg)
            if len(seg) >= 2:
                tokens.extend(seg[i : i + 2] for i in range(len(seg) - 1))
            elif not with_unigrams:
                tokens.append(seg)
        else:
            tokens.append(seg)
    return tokens


def content_terms(query: str) -> List[str]:
    """查询内容词（用于展示 matched_terms）：中文 bigram + 英文数字 token。"""
    out: List[str] = []
    for m in _TOKEN_RE.finditer(query.lower()):
        seg = m.group(0)
        if _is_cjk(seg):
            if len(seg) == 1:
                out.append(seg)
            out.extend(seg[i : i + 2] for i in range(len(seg) - 1))
        elif seg not in _STOP_ALNUM:
            out.append(seg)
    return list(dict.fromkeys(out))


@dataclass
class Chunk:
    chunk_id: str
    doc_name: str
    section_title: str
    line_start: int
    line_end: int
    content: str
    doc_title: str = ""
    heading_path: str = ""
    page: Optional[int] = None  # 仅 PDF：章节起始页码


@dataclass
class DocInfo:
    """一份已索引文档的完整内容与元信息（供管理页与原文预览使用）。"""

    doc_name: str
    title: str
    source: str  # builtin / uploaded
    type: str  # md / txt / pdf
    lines: List[str]
    chunks: List[Chunk]
    size_bytes: int
    mtime: float


@dataclass
class RetrievalResult:
    chunk: Chunk
    score: float
    matched_terms: List[str] = field(default_factory=list)


@dataclass
class RetrievalResponse:
    results: List[RetrievalResult]
    confidence: float
    coverage: float
    oov_terms: List[str]
    query_terms: List[str]
    threshold: float = REFUSAL_THRESHOLD
    guard_reasons: List[str] = field(default_factory=list)  # v0.3.1：触发实体 / 问句类型核对而拒答的原因

    @property
    def should_refuse(self) -> bool:
        return self.confidence < self.threshold


# ---------------- v0.3.1：核心实体与问句类型核对 ----------------
# 去掉问法、虚词和通用动词后，剩下的才是「问的是什么」。只放多字词和不会拆坏实体的单字，
# 例如不放「年」「假」「请」，否则「年假」「请假」会被拆掉。
_ENTITY_STRIP = sorted(
    set(_QUESTION_PHRASES)
    | set(
        """
        多久 几天 多少 怎么 什么 可以 能够 需要 规定 请问 一下 哪里 谁 是否 怎么办 标准 流程 条件 时间 要求 怎么算 有哪些 如何 为什么
        多长时间 几年 几个月 几点 怎样 咋办 多少钱 找谁 是谁 由谁 哪些 哪个 哪位 什么时候 具体 详细 一般 最长 最短 最多 最少
        的 了 吗 呢 吧 啊 呀 嘛 在 有 和 与 或 及 就 都 也 还 把 被 对 给 让 要 是 能 会 应 该 需 请 我 你 他 她 它 这 那
        公司 员工 申请 提交 提供 提前 超过 不超过 不能 才能 还能 必须 应该 由 本人 通过 每年 工作
        """.split()
    ),
    key=len,
    reverse=True,
)
_SEG_SPLIT = re.compile(r"[\s，。,.！!？?、；;：:~～…（）()《》「」【】\"'“”‘’/\\-]+")

_NUM = r"(?:\d+(?:\.\d+)?|[零一二两三四五六七八九十百千万]+)"
_QUESTION_TYPES = {
    "duration": re.compile(r"多久|几天|几年|几个月|多长时间|多长|什么时候|几点|何时"),
    "money": re.compile(r"多少钱|金额|额度|价格|花多少|多少元"),
    "approver": re.compile(r"谁审批|找谁|由谁|谁来|哪些人审批|谁批准|谁审核|要谁|哪位"),
    "procedure": re.compile(r"怎么办|流程|步骤|咋办|如何处理|怎么处理|怎么办理|怎么申请|怎么重置"),
}
_TYPE_NAMES = {"duration": "时长", "money": "金额", "approver": "审批人", "procedure": "流程"}
_ANSWER_SIGNALS = {
    "duration": re.compile(
        _NUM + r"\s*(?:个)?\s*(?:工作日|自然日|小时|分钟|天|日|周|个月|月|年|秒)|\d{1,2}:\d{2}"
        r"|每(?:天|日|周|月|季度|年)|当[天日]|次[日天]|立即|长期|永久"
    ),
    "money": re.compile(_NUM + r"\s*(?:元|万元|块|%|％)|金额|费用|免费|扣除|自理"),
    "approver": re.compile(r"审批|审核|批准|主管|负责人|总监|经理|人力资源|部门|管理员|EHS|财务|前台|服务台"),
    "procedure": re.compile(r"→|提交|填写|申请|拨打|报告|联系|流程|步骤|先|然后|重置|办理|携带|领取|处理|冲洗|检查"),
}


def question_types(query: str) -> List[str]:
    return [k for k, rx in _QUESTION_TYPES.items() if rx.search(query)]


def _strip_heading_number(title: str) -> str:
    return re.sub(r"^[\d\.\s、]+", "", title).strip()


def parse_markdown(path: Path) -> List[Chunk]:
    """把一份 Markdown 按标题切成章节块，记录每个章节正文的起止行号（1 开始）。"""
    return parse_markdown_lines(path.read_text(encoding="utf-8").splitlines(), path.name, path.stem)


def parse_markdown_lines(lines: List[str], doc_name: str, stem: str) -> List[Chunk]:
    doc_title = stem
    chunks: List[Chunk] = []
    cur_title = "文档概述"
    parent_h2 = ""
    cur_parent = ""
    cur_lines: List[Tuple[int, str]] = []

    def flush() -> None:
        body = [(n, t) for n, t in cur_lines if t.strip()]
        cur_lines.clear()
        if not body:
            return
        # 仅包含元信息（> 引用行）的概述块跳过
        if not [t for _, t in body if not t.lstrip().startswith(">")]:
            return
        heading_path = f"{cur_parent} / {cur_title}" if cur_parent and cur_parent != cur_title else cur_title
        chunks.append(
            Chunk(
                chunk_id=f"{doc_name}#{len(chunks) + 1}",
                doc_name=doc_name,
                section_title=cur_title,
                line_start=body[0][0],
                line_end=body[-1][0],
                content="\n".join(lines[body[0][0] - 1 : body[-1][0]]).strip(),
                doc_title=doc_title,
                heading_path=heading_path,
            )
        )

    for idx, line in enumerate(lines, start=1):
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            flush()
            level = len(m.group(1))
            title = m.group(2).strip()
            if level == 1:
                doc_title = title
                cur_title, cur_parent, parent_h2 = "文档概述", "", ""
            elif level == 2:
                parent_h2 = title
                cur_title, cur_parent = title, ""
            else:
                cur_parent = parent_h2
                cur_title = title
            continue
        cur_lines.append((idx, line))
    flush()
    for c in chunks:
        c.doc_title = doc_title
    return chunks


# 放在这里导入：ingest 依赖上面的 Chunk / parse_markdown_lines
from kb.ingest import SUPPORTED_SUFFIXES, IngestError, parse_file  # noqa: E402


class KnowledgeBase:
    """线程安全、支持热加载的知识库检索器。"""

    K1 = 1.4
    B = 0.72
    HEADING_WEIGHT = 2.2
    DOC_TITLE_WEIGHT = 0.8
    OOV_PENALTY = 1.6
    BRIDGE_WEIGHT = 0.3
    OOV_DISCOUNT = 0.75
    MIN_TOP_SCORE = 4.0

    @staticmethod
    def _heading_overlap(nq: str, top: List[RetrievalResult]) -> float:
        qt = set(content_terms(nq))
        best = 0.0
        for r in top:
            h = [t for t in content_terms(r.chunk.heading_path) if len(t) == 2]
            if h:
                best = max(best, sum(t in qt for t in h) / len(h))
        return best

    def __init__(self, docs_dir: Optional[Path | str] = None, uploads_dir: Optional[Path | str] = None):
        self.docs_dir = Path(docs_dir) if docs_dir else Path(os.environ.get("OPSDESK_DOCS_DIR", DEFAULT_DOCS_DIR))
        # 不传 uploads_dir 时只索引内置文档（评测就是这样运行的，结果不受用户上传内容影响）
        self.uploads_dir = Path(uploads_dir) if uploads_dir else None
        self._parse_cache: Dict[Tuple, Tuple[List[str], List[Chunk]]] = {}
        self.docs: Dict[str, DocInfo] = {}
        self.errors: Dict[str, str] = {}
        self._lock = threading.RLock()
        self._signature: Optional[Tuple] = None
        self.chunks: List[Chunk] = []
        self.reload_count = 0
        self._build()

    # ---------- 加载与索引 ----------
    def _dir_signature(self) -> Tuple:
        sig = []
        for source, p in self._iter_files():
            try:
                st = p.stat()
            except FileNotFoundError:  # 与删除操作并发时跳过
                continue
            sig.append((source, p.name, st.st_mtime_ns, st.st_size))
        return tuple(sig)

    def _iter_files(self) -> List[Tuple[str, Path]]:
        files: List[Tuple[str, Path]] = []
        if self.docs_dir.exists():
            files += [("builtin", p) for p in sorted(self.docs_dir.glob("*.md"))]
        if self.uploads_dir and self.uploads_dir.exists():
            builtin = {p.name for _, p in files}
            files += [
                ("uploaded", p)
                for p in sorted(self.uploads_dir.iterdir())
                if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in SUPPORTED_SUFFIXES
                and p.name not in builtin
            ]
        return files

    def _load_docs(self) -> List[DocInfo]:
        docs: List[DocInfo] = []
        errors: Dict[str, str] = {}
        cache: Dict[Tuple, Tuple[List[str], List[Chunk]]] = {}
        for source, p in self._iter_files():
            try:
                st = p.stat()
                key = (str(p), st.st_mtime_ns, st.st_size)
                lines, chunks = self._parse_cache.get(key) or parse_file(p)
            except (OSError, UnicodeError, IngestError) as e:
                errors[p.name] = str(e)
                continue
            cache[key] = (lines, chunks)
            docs.append(
                DocInfo(
                    doc_name=p.name, title=chunks[0].doc_title if chunks else p.stem, source=source,
                    type=p.suffix.lower().lstrip("."), lines=lines, chunks=chunks,
                    size_bytes=st.st_size, mtime=st.st_mtime,
                )
            )
        self._parse_cache = cache
        self.errors = errors
        return docs

    def maybe_reload(self) -> bool:
        if self._dir_signature() != self._signature:
            with self._lock:
                if self._dir_signature() != self._signature:
                    self._build()
                    return True
        return False

    def reload(self) -> None:
        with self._lock:
            self._build()

    def _build(self) -> None:
        # 先记录签名再读文件：若读取期间文件又变了，下一次检索会再次重建
        self._signature = self._dir_signature()
        docs = self._load_docs()
        self.docs = {d.doc_name: d for d in docs}
        chunks: List[Chunk] = [c for d in docs for c in d.chunks]
        self.chunks = chunks
        self.reload_count += 1

        self.tf: List[Counter] = []
        self.heading_tf: List[Counter] = []
        self.doc_tf: List[Counter] = []
        self.lengths: List[float] = []
        df: Dict[str, int] = defaultdict(int)
        self.vocab_bigrams: set = set()
        self.chars: set = set()
        for c in chunks:
            full = c.content + " " + c.heading_path + " " + c.doc_title
            body = Counter(tokenize(c.content))
            head = Counter(tokenize(c.heading_path))
            doct = Counter(tokenize(_strip_heading_number(c.doc_title)))
            self.tf.append(body)
            self.heading_tf.append(head)
            self.doc_tf.append(doct)
            self.lengths.append(sum(body.values()) + self.HEADING_WEIGHT * sum(head.values()))
            for t in set(body) | set(head) | set(doct):
                df[t] += 1
            self.vocab_bigrams |= {t for t in tokenize(full, with_unigrams=False)}
            self.chars |= set(full.lower())
        self.heading_vocab: set = {t for h in self.heading_tf for t in h if len(t) >= 2}
        # v0.3.1：知识库中出现过的 2–8 字片段，用于判断问题里的主题词是不是知识库里有的说法
        self.kb_substrings: set = set()
        for c in chunks:
            full = (c.content + " " + c.heading_path + " " + c.doc_title).lower()
            for run in re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+(?:[._][a-z0-9]+)*", full):
                for a in range(len(run)):
                    for b in range(a + 2, min(len(run), a + 8) + 1):
                        self.kb_substrings.add(run[a:b])
        n = max(len(chunks), 1)
        self.avg_len = (sum(self.lengths) / n) if chunks else 1.0
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}
        self.max_idf = math.log(1 + (n + 0.5) / 0.5)

    # ---------- 检索 ----------
    def _bm25_term(self, tf: float, idf: float, dl: float) -> float:
        if tf <= 0:
            return 0.0
        return idf * tf * (self.K1 + 1) / (tf + self.K1 * (1 - self.B + self.B * dl / max(self.avg_len, 1e-9)))

    def search(self, query: str, top_k: int = 3) -> RetrievalResponse:
        self.maybe_reload()
        with self._lock:
            return self._search(query, top_k)

    def _search(self, query: str, top_k: int) -> RetrievalResponse:
        nq = normalize_query(query)
        q_unique = list(dict.fromkeys(tokenize(nq)))
        results: List[RetrievalResult] = []
        q_norm = re.sub(r"\s+", "", nq)

        for i, c in enumerate(self.chunks):
            score = 0.0
            matched: List[str] = []
            dl = self.lengths[i]
            for t in q_unique:
                idf = self.idf.get(t)
                if idf is None:
                    continue
                tf = (
                    self.tf[i].get(t, 0)
                    + self.HEADING_WEIGHT * self.heading_tf[i].get(t, 0)
                    + self.DOC_TITLE_WEIGHT * self.doc_tf[i].get(t, 0)
                )
                if tf > 0:
                    s = self._bm25_term(tf, idf, dl)
                    if len(t) == 1 and _is_cjk(t):
                        s *= 0.25
                    elif t in _STOP_WORDS:
                        s *= 0.3
                    score += s
                    if not (len(t) == 1 and _is_cjk(t)):
                        matched.append(t)
            # 章节标题命中加分
            head_clean = re.sub(r"[\s\d\.、/（）()]", "", c.heading_path.lower())
            if head_clean and len(head_clean) >= 2 and head_clean in q_norm:
                score += 4.0
            else:
                head_terms = [t for t in content_terms(c.heading_path) if len(t) == 2 and _is_cjk(t)]
                q_terms = set(content_terms(nq))
                if head_terms:
                    hit = sum(1 for t in head_terms if t in q_terms)
                    if hit:
                        score += 3.0 * hit / len(head_terms)
            if score > 0:
                results.append(RetrievalResult(chunk=c, score=round(score, 4), matched_terms=matched))

        results.sort(key=lambda r: r.score, reverse=True)
        top = results[:top_k]
        confidence, coverage, oov, terms = self._confidence(nq, top)
        guards: List[str] = []
        if top and confidence >= REFUSAL_THRESHOLD:
            # v0.3.1 核心实体核对：问题里有知识库完全没有的主题词（如「产假」）时，不能拿相近章节（年假）作答
            unknown = self.unknown_entities(nq)
            if unknown:
                guards.append("问题中的主题「" + "」「".join(unknown) + "」在知识库中没有出现")
            # v0.3.1 问句类型核对：问时长 / 金额 / 审批人 / 流程，而命中章节没有对应线索时不作答
            chosen = self._answer_chunks(top)
            evidence = "\n".join(r.chunk.content + " " + r.chunk.heading_path + " " + r.chunk.doc_title for r in chosen)
            missing = self.missing_answer_signals(nq, evidence)
            if missing:
                guards.append("命中章节缺少" + "、".join(_TYPE_NAMES[k] for k in missing) + "类答案的线索")
            if guards:
                confidence = 0.0
        return RetrievalResponse(
            results=top, confidence=confidence, coverage=coverage, oov_terms=oov, query_terms=terms, guard_reasons=guards
        )

    def classify_query_terms(self, query: str) -> List[Tuple[str, str]]:
        """把（已归一化的）查询拆成 (term, 类别) 列表，类别见模块说明。"""
        q2 = query
        for w in _QUESTION_PHRASES:
            q2 = q2.replace(w, " ， ")
        items: List[Tuple[str, str]] = []
        for m in _TOKEN_RE.finditer(q2):
            seg = m.group(0)
            if not _is_cjk(seg):
                if seg in _STOP_ALNUM:
                    continue
                items.append((seg, "in" if seg in self.idf else "oov"))
                continue
            if len(seg) == 1:
                if seg not in _FUNC_CHARS:
                    items.append((seg, "in" if seg in self.chars else "oov"))
                continue
            bgs = [seg[i : i + 2] for i in range(len(seg) - 1)]
            known = [b in self.vocab_bigrams or b in _STOP_WORDS for b in bgs]
            for i, b in enumerate(bgs):
                if known[i]:
                    if b not in _STOP_WORDS:
                        items.append((b, "in"))
                    continue
                if b[0] in _FUNC_CHARS or b[1] in _FUNC_CHARS:
                    items.append((b, "func"))
                    continue
                left = i > 0 and known[i - 1]
                right = i + 1 < len(bgs) and known[i + 1]
                both_chars_known = b[0] in self.chars and b[1] in self.chars
                if both_chars_known and (left or right):
                    items.append((b, "bridge"))
                elif both_chars_known:
                    items.append((b, "weak"))
                else:
                    items.append((b, "oov"))
        seen = set()
        out = []
        for t, c in items:
            if t not in seen:
                seen.add(t)
                out.append((t, c))
        return out

    def _confidence(self, nq: str, top: List[RetrievalResult]) -> Tuple[float, float, List[str], List[str]]:
        terms = self.classify_query_terms(nq)
        if not terms or not top:
            return 0.0, 0.0, [t for t, _ in terms], [t for t, _ in terms]
        evidence: set = set()
        ev_chars: set = set()
        for r in top:
            c = r.chunk
            txt = (c.content + " " + c.heading_path + " " + c.doc_title).lower()
            evidence |= set(tokenize(txt))
            ev_chars |= set(txt)
        num = den = 0.0
        oov: List[str] = []
        for t, cls in terms:
            if cls == "func":
                continue
            idf = self.idf.get(t, self.max_idf)
            w = max(idf, 0.3)
            if cls == "bridge":
                den += self.BRIDGE_WEIGHT * w
                if t in evidence or all(ch in ev_chars for ch in t):
                    num += self.BRIDGE_WEIGHT * w
                continue
            if cls == "weak":
                if t in evidence:
                    den += w
                    num += w
                elif t[0] in _NUMERAL_CHARS:
                    den += w
                    if all(ch in ev_chars for ch in t):
                        num += 0.5 * w
                else:
                    # 两个字都见过、但组合从未出现的实词（如「机票」「团建」），按知识库外概念重罚
                    den += self.max_idf * self.OOV_PENALTY
                    oov.append(t)
                continue
            if cls == "oov":
                w = self.max_idf * self.OOV_PENALTY
                oov.append(t)
            den += w
            if t in evidence:
                num += w
        coverage = num / den if den else 0.0
        best = top[0].score
        strength = best / (best + 3.0)
        confidence = coverage * (0.55 + 0.45 * strength)
        # 出现「知识库从未见过的字」构成的概念时，整体再打折，避免靠其他常见词把范围外问题抬过阈值
        if oov:
            confidence *= self.OOV_DISCOUNT
        # 最相关章节的 BM25 得分过低，说明只是零散的常见词（如「员工」「公司」）碰上了，不足以作为依据
        if best < self.MIN_TOP_SCORE:
            confidence *= 0.5
        # 章节标题与查询高度吻合、且没有 OOV 概念时，给予小幅加成（例如「IT 服务台几点下班」）
        elif self._heading_overlap(nq, top) >= 0.5:
            confidence += 0.12
        return (
            round(max(0.0, min(1.0, confidence)), 4),
            round(coverage, 4),
            oov,
            [t for t, _ in terms],
        )

    # ---------- v0.3.1 核对 ----------
    def _segment(self, seg: str) -> List[Tuple[str, bool]]:
        """贪心最长匹配：把一段文字拆成知识库中原样出现过的片段和没出现过的单字。"""
        out: List[Tuple[str, bool]] = []
        i = 0
        while i < len(seg):
            best = ""
            for j in range(min(len(seg), i + 8), i + 1, -1):
                if seg[i:j] in self.kb_substrings:
                    best = seg[i:j]
                    break
            if best:
                out.append((best, True))
                i += len(best)
            else:
                out.append((seg[i], False))
                i += 1
        return out

    def entity_segments(self, nq: str) -> List[Tuple[str, List[Tuple[str, bool]]]]:
        s = _SEG_SPLIT.sub(" ", nq)
        for w in _ENTITY_STRIP:
            s = s.replace(w, " ")
        out = []
        for seg in s.split():
            if len(seg) < 2:
                continue  # 单个字或单个字母不足以代表一个主题
            out.append((seg, self._segment(seg)))
        return out

    def unknown_entities(self, nq: str) -> List[str]:
        """整段都由知识库从未出现过的字组成的主题词，例如「产假」「陪产假」「婚假」。

        只看「整段未知」：像「分类收集」（原文写的是「四类分别收集」）这种一半已知的说法属于换了措辞，不算未知主题。
        """
        unknown = []
        for seg, parts in self.entity_segments(nq):
            if any(k for _, k in parts):
                continue
            run = best = 0
            for p, k in parts:
                run = run + 1 if (not k and not p.isdigit()) else 0
                best = max(best, run)
            if best >= 2:  # 至少两个连续的未知字；数字会打断，例如「满3年」
                unknown.append(seg)
        return unknown

    def missing_answer_signals(self, query: str, evidence: str) -> List[str]:
        """问时长、金额、审批人、流程时，命中章节里应有对应的答案线索（数字+时间单位、金额、角色、动作）。"""
        ev = evidence.lower()
        return [k for k in question_types(query) if not _ANSWER_SIGNALS[k].search(ev)]

    @staticmethod
    def _answer_chunks(top: List[RetrievalResult]) -> List[RetrievalResult]:
        """与引擎摘录回答时选取的章节一致：第 1 名，加上同一文档且分数接近的第 2 名。"""
        if not top:
            return []
        chosen = [top[0]]
        for r in top[1:2]:
            if r.chunk.doc_name == top[0].chunk.doc_name and r.score >= 0.6 * top[0].score:
                chosen.append(r)
        return chosen

    # ---------- 元信息 ----------
    def list_docs(self) -> List[Dict]:
        self.maybe_reload()
        docs: Dict[str, Dict] = {}
        for c in self.chunks:
            d = docs.setdefault(
                c.doc_name, {"doc_name": c.doc_name, "title": c.doc_title, "chunk_count": 0, "sections": []}
            )
            d["chunk_count"] += 1
            d["sections"].append(
                {"chunk_id": c.chunk_id, "section_title": c.heading_path, "line_start": c.line_start, "line_end": c.line_end}
            )
        return list(docs.values())

    def doc_catalog(self) -> List[Dict]:
        """知识库管理页使用的文档清单。"""
        self.maybe_reload()
        with self._lock:
            return [
                {
                    "doc_name": d.doc_name,
                    "title": d.title,
                    "type": d.type,
                    "source": d.source,
                    "deletable": d.source == "uploaded",
                    "section_count": len(d.chunks),
                    "char_count": sum(len("".join(line.split())) for line in d.lines),
                    "size_bytes": d.size_bytes,
                    "updated_at": d.mtime,
                }
                for d in self.docs.values()
            ]

    def get_document(self, doc_name: str) -> Optional[Dict]:
        """返回整份文档：按标题切成区块，每个区块带 section_id，与引用里的 chunk_id 一一对应。"""
        self.maybe_reload()
        with self._lock:
            d = self.docs.get(doc_name)
            if d is None:
                return None
            return {
                "doc_name": d.doc_name,
                "title": d.title,
                "type": d.type,
                "source": d.source,
                "line_count": len(d.lines),
                "sections": build_sections(d.lines, d.chunks),
            }


def build_sections(lines: List[str], chunks: List[Chunk]) -> List[Dict]:
    """区块 = 可检索章节 + 章节之间的标题 / 元信息，拼起来就是完整原文，不丢任何非空行。"""
    out: List[Dict] = []

    def add_gap(start: int, end: int) -> None:
        text = "\n".join(lines[start - 1 : end]).strip()
        if text:
            out.append({"section_id": None, "title": "", "line_start": start, "line_end": end, "content": text, "page": None})

    pos = 1
    for c in chunks:
        # 紧挨着章节正文的那一行 Markdown 标题归入该章节，高亮时标题与正文一起亮
        end = c.line_start - 1
        while end >= pos and not lines[end - 1].strip():
            end -= 1
        m = re.match(r"^(#{1,6})\s+(.*)$", lines[end - 1]) if end >= pos else None
        add_gap(pos, end - 1 if m else end)
        out.append(
            {
                "heading": m.group(2).strip() if m else "", "heading_level": len(m.group(1)) if m else 0,
                "section_id": c.chunk_id, "title": c.heading_path or c.section_title,
                "line_start": c.line_start, "line_end": c.line_end, "content": c.content, "page": c.page,
            }
        )
        pos = c.line_end + 1
    add_gap(pos, len(lines))
    return out
