"""文档摄取：.md / .txt / .pdf → 行 + 章节 Chunk，以及上传文件的安全校验。"""
from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path
from typing import List, Optional, Tuple

SUPPORTED_SUFFIXES = {".md", ".txt", ".pdf"}
MAX_UPLOAD_BYTES = int(os.environ.get("OPSDESK_MAX_UPLOAD_MB", "10")) * 1024 * 1024
PDF_TIMEOUT_SECONDS = 20
MAX_PLAIN_CHUNK_CHARS = 800


class IngestError(Exception):
    """文件内容或文件名不符合要求（对应 HTTP 422）。"""


class TooLarge(IngestError):
    """超过大小上限（对应 HTTP 413）。"""


# ---------------- 文件名 ----------------
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def sanitize_filename(raw: str) -> str:
    """只保留文件名本身，去掉路径、控制字符和特殊符号；扩展名必须在白名单内。"""
    name = unicodedata.normalize("NFC", (raw or "").replace("\\", "/").split("/")[-1])
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C")
    name = re.sub(r'[<>:"|?*#%&\s]+', "_", name).lstrip("._")
    stem, suffix = os.path.splitext(name)
    suffix = suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise IngestError("只支持 .md、.txt、.pdf 文件")
    stem = stem.strip("._ ")[:60]
    if not stem:
        raise IngestError("文件名无效")
    if stem.lower() in _RESERVED:
        stem = "_" + stem
    return stem + suffix


# ---------------- 文本提取 ----------------
def decode_text(data: bytes) -> str:
    """优先 UTF-8（含 BOM），失败再按 GB18030 解码（Windows 记事本常见）。"""
    if b"\x00" in data:
        raise IngestError("文件内容不是纯文本")
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise IngestError("无法识别文本编码，请另存为 UTF-8 后重试")


def _decode_pdftotext(data: bytes) -> str:
    """pdftotext 按 -enc UTF-8 输出。Windows 上若实际是 UTF-16 或 GBK，按字节特征改用对应编码。"""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in data[:400]:
        for enc in ("utf-16", "utf-16-le", "utf-16-be"):
            try:
                return data.decode(enc)
            except UnicodeDecodeError:
                continue
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030", errors="replace")


def _cjk_count(text: str) -> int:
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


def _split_pdf_pages(text: str) -> List[str]:
    pages = text.split("\f")
    return pages[:-1] if pages and not pages[-1].strip() else pages


def _pdf_pages_poppler(path: Path) -> List[str]:
    # path 永远是绝对路径，不会被当作命令行选项；不经过 shell
    try:
        proc = subprocess.run(
            ["pdftotext", "-layout", "-enc", "UTF-8", str(path.resolve()), "-"],
            capture_output=True, timeout=PDF_TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        raise IngestError("PDF 解析超时，请拆分后重试")
    if proc.returncode != 0:
        raise IngestError("PDF 无法解析，文件可能已损坏或加密")
    return _split_pdf_pages(_decode_pdftotext(proc.stdout))


def _pdf_pages_pypdf(path: Path) -> List[str]:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise IngestError("缺少 PDF 解析组件：请安装 poppler（pdftotext）或执行 pip install pypdf")
    try:
        return [(p.extract_text() or "") for p in PdfReader(io.BytesIO(path.read_bytes())).pages]
    except Exception:  # pypdf 对损坏文件会抛出多种异常类型
        raise IngestError("PDF 无法解析，文件可能已损坏或加密")


def _prefer_pypdf_if_poppler_garbled(pages: List[str], path: Path) -> List[str]:
    """Windows 上的 pdftotext 可能把中文抽成乱码或问号，但分页还在。
    这时改用 pypdf；pypdf 抽出的汉字更多才替换，避免误伤本来就没有汉字的 PDF。"""
    joined = "\n".join(pages)
    if "\ufffd" not in joined and _cjk_count(joined) > 0:
        return pages
    try:
        alt = _pdf_pages_pypdf(path)
    except IngestError:
        return pages
    if _cjk_count("\n".join(alt)) > _cjk_count(joined):
        return alt
    return pages


def extract_pdf(path: Path) -> Tuple[List[str], List[int]]:
    """返回 (行, 每行所在页码)。优先 pdftotext，未安装时（如 Windows）改用纯 Python 的 pypdf。
    pdftotext 存在但中文抽取乱码时，同样改用 pypdf。"""
    if shutil.which("pdftotext"):
        try:
            pages = _prefer_pypdf_if_poppler_garbled(_pdf_pages_poppler(path), path)
        except IngestError as exc:
            if "超时" in str(exc):
                raise
            pages = _pdf_pages_pypdf(path)
    else:
        pages = _pdf_pages_pypdf(path)
    lines: List[str] = []
    page_no: List[int] = []
    for i, text in enumerate(pages, start=1):
        for line in text.splitlines():
            lines.append(re.sub(r"\s{3,}", "  ", line.strip()))
            page_no.append(i)
    if not any(lines):
        raise IngestError("PDF 中没有可提取的文字，可能是扫描件，请先做 OCR")
    return lines, page_no


# ---------------- 纯文本 / PDF 切分 ----------------
_PLAIN_HEADINGS = [
    (3, re.compile(r"^\d+\.\d+(?:\.\d+)*[\.、]?\s*\S.{0,34}$")),
    (2, re.compile(r"^第[零一二三四五六七八九十百\d]+[章节条]\s*.{0,34}$")),
    (2, re.compile(r"^[一二三四五六七八九十]{1,3}、\s*\S.{0,34}$")),
    (2, re.compile(r"^\d{1,2}[\.、．]\s*[^\d\s].{0,34}$")),
]
_SENTENCE_END = tuple("。；;，,：:！!？?")


def plain_heading_level(line: str) -> Optional[int]:
    s = line.strip()
    if not s or s.endswith(_SENTENCE_END):
        return None
    for level, rx in _PLAIN_HEADINGS:
        if rx.match(s):
            return level
    return None


def parse_plain_lines(lines: List[str], doc_name: str, stem: str, pages: Optional[List[int]] = None):
    """识别「第一章」「一、」「1.」「1.1」式标题切分；没有标题时按页 / 长度切分。标题行保留在正文里。"""
    from kb.retriever import Chunk

    first = next((i for i, t in enumerate(lines) if t.strip()), None)
    title = stem
    has_title = False
    if first is not None:
        t = lines[first].strip()
        if len(t) <= 40 and not t.endswith(_SENTENCE_END) and plain_heading_level(t) is None:
            title, has_title = t, True
    has_headings = any(plain_heading_level(t) for t in lines)

    chunks: list = []
    buf: List[int] = []  # 0 基行号
    cur_title, parent, last_h2 = "", "", ""
    part = 1
    heading_only = False
    chars = 0

    def flush() -> None:
        nonlocal chars, part
        idx = [i for i in buf if lines[i].strip()]
        buf.clear()
        chars = 0
        if not idx:
            return
        a, b = idx[0], idx[-1]
        page = pages[a] if pages else None
        name = cur_title or (f"第 {page} 页" if page else "正文")
        if part > 1:
            name = f"{name}（续 {part - 1}）"
        chunks.append(
            Chunk(
                chunk_id=f"{doc_name}#{len(chunks) + 1}", doc_name=doc_name, section_title=name,
                line_start=a + 1, line_end=b + 1, content="\n".join(lines[a : b + 1]).strip(), doc_title=title,
                heading_path=f"{parent} / {name}" if parent and parent != name else name, page=page,
            )
        )

    for i, line in enumerate(lines):
        if has_title and i == first:
            continue
        level = plain_heading_level(line)
        if level:
            if not heading_only:  # 连续标题（上级标题后紧跟下级标题）并入同一块
                flush()
            text = line.strip()
            if level == 2:
                last_h2 = text
            parent = last_h2 if level == 3 else ""
            cur_title, part, heading_only = text, 1, True
            buf.append(i)
            chars += len(text)
            continue
        if line.strip():
            heading_only = False
        page_break = bool(pages) and not has_headings and buf and pages[i] != pages[buf[-1]]
        if page_break:
            flush()
            part = 1
        elif chars > MAX_PLAIN_CHUNK_CHARS and line.strip():
            flush()
            part += 1
        buf.append(i)
        chars += len(line.strip())
    flush()
    return chunks


def parse_file(path: Path):
    """按扩展名解析，返回 (行, chunks)。"""
    from kb.retriever import parse_markdown_lines

    suffix = path.suffix.lower()
    if suffix == ".md":
        lines = path.read_text(encoding="utf-8").splitlines()
        return lines, parse_markdown_lines(lines, path.name, path.stem)
    if suffix == ".txt":
        lines = path.read_text(encoding="utf-8").splitlines()
        return lines, parse_plain_lines(lines, path.name, path.stem)
    if suffix == ".pdf":
        lines, pages = extract_pdf(path)
        return lines, parse_plain_lines(lines, path.name, path.stem, pages)
    raise IngestError("只支持 .md、.txt、.pdf 文件")


# ---------------- 保存上传 ----------------
def save_upload(uploads_dir: Path, filename: str, data: bytes) -> Path:
    """校验 → 临时文件试解析 → 原子替换。解析不出内容的文件不会进入知识库。"""
    if len(data) > MAX_UPLOAD_BYTES:
        raise TooLarge(f"文件超过 {MAX_UPLOAD_BYTES // 1024 // 1024} MB 上限")
    if not data.strip():
        raise IngestError("文件是空的")
    name = sanitize_filename(filename)
    suffix = Path(name).suffix
    if suffix == ".pdf":
        if b"%PDF-" not in data[:1024]:
            raise IngestError("文件内容不是有效的 PDF")
    else:
        data = decode_text(data).replace("\r\n", "\n").encode("utf-8")
    uploads_dir.mkdir(parents=True, exist_ok=True)
    tmp = uploads_dir / f".incoming-{os.getpid()}-{os.urandom(4).hex()}{suffix}"
    try:
        tmp.write_bytes(data)
        _, chunks = parse_file(tmp)
        if not chunks:
            raise IngestError("没有识别到可检索的正文内容")
        target = uploads_dir / name
        os.replace(tmp, target)
        return target
    finally:
        tmp.unlink(missing_ok=True)
