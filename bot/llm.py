"""可选大模型（OpenAI 兼容接口）。未配置 Key 时整个系统离线运行。"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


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
        with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"].strip()
    except (urllib.error.URLError, KeyError, IndexError, TimeoutError, ValueError, TypeError, AttributeError, OSError):
        return None


def validate_llm_answer(answer: str, n_contexts: int) -> bool:
    """引用校验：必须至少引用一个存在的片段编号，且不能引用不存在的编号。"""
    if not answer or "INSUFFICIENT" in answer:
        return False
    refs = [int(x) for x in re.findall(r"\[(\d+)\]", answer)]
    if not refs:
        return False
    return all(1 <= r <= n_contexts for r in refs)
