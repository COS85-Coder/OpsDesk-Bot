"""应用设置：可选大模型与 Webhook。密钥只存在本机 SQLite，接口永远只返回打码后的值。"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from bot.llm import LLMConfig
from notify.webhook import WEBHOOK_TYPES
from tickets.store import TicketStore, now_iso

DEFAULTS: Dict[str, Any] = {
    "llm": {"enabled": True, "base_url": "https://api.deepseek.com/v1", "api_key": "", "model": "deepseek-chat"},
    "webhook": {"enabled": False, "type": "feishu", "url": ""},
}


def mask_secret(value: str) -> str:
    if not value:
        return ""
    prefix = "sk-" if value.startswith("sk-") else ""
    return prefix + "***" + (value[-4:] if len(value) >= 12 else "")


def mask_url(url: str) -> str:
    """Webhook 地址里带 token，只露出域名和末 4 位。"""
    if not url:
        return ""
    p = urlsplit(url)
    return f"{p.scheme}://{p.hostname}/***{url[-4:] if len(url) >= 24 else ''}"


def _check_url(url: str, label: str) -> str:
    url = url.strip()
    try:
        p = urlsplit(url)
        ok = p.scheme in ("http", "https") and bool(p.hostname) and not p.username
        p.port  # 端口非法时抛 ValueError
    except ValueError:
        ok = False
    if not ok or any(ch.isspace() for ch in url):
        raise ValueError(f"{label} 必须是有效的 http:// 或 https:// 地址")
    return url


def _origin(url: str):
    p = urlsplit(url)
    return p.scheme, p.hostname, p.port


class SettingsStore:
    def __init__(self, base: TicketStore):
        self.base = base
        with base._lock, base._conn() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
        try:
            os.chmod(base.db_path, 0o600)
        except OSError:
            pass

    def _get(self, key: str) -> Dict[str, Any]:
        with self.base._conn() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return {**DEFAULTS[key], **(json.loads(row["value"]) if row else {})}

    def _put(self, key: str, value: Dict[str, Any]) -> None:
        with self.base._lock, self.base._conn() as conn:
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), now_iso()),
            )

    # ---------------- 内部使用（含明文，绝不能直接返回给前端） ----------------
    def llm_config(self) -> Optional[LLMConfig]:
        s = self._get("llm")
        if not s["enabled"]:
            return None
        if s["api_key"]:
            return LLMConfig(api_key=s["api_key"], base_url=s["base_url"].rstrip("/"), model=s["model"])
        return LLMConfig.from_env()

    def webhook(self) -> Dict[str, Any]:
        return self._get("webhook")

    # ---------------- 对外 ----------------
    def public(self) -> Dict[str, Any]:
        llm, hook = self._get("llm"), self._get("webhook")
        env = LLMConfig.from_env()
        active = self.llm_config()
        return {
            "llm": {
                "enabled": llm["enabled"],
                "base_url": llm["base_url"],
                "model": llm["model"],
                "api_key_set": bool(llm["api_key"]),
                "api_key_masked": mask_secret(llm["api_key"]),
                "active": active is not None,
                "source": ("settings" if llm["api_key"] else "env" if env else None) if active else None,
            },
            "webhook": {
                "enabled": hook["enabled"],
                "type": hook["type"],
                "url_set": bool(hook["url"]),
                "url_masked": mask_url(hook["url"]),
            },
        }

    def update(self, llm: Optional[Dict[str, Any]] = None, webhook: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """api_key / url 传 None 表示保留原值，传空字符串表示清除。先全部校验，再统一写入。"""
        new_llm = new_hook = None
        if llm is not None:
            cur = self._get("llm")
            new_llm = dict(cur)
            if llm.get("enabled") is not None:
                new_llm["enabled"] = bool(llm["enabled"])
            if llm.get("base_url") is not None:
                new_llm["base_url"] = _check_url(llm["base_url"], "接口地址").rstrip("/")
            if llm.get("model") is not None:
                if not llm["model"].strip():
                    raise ValueError("模型名称不能为空")
                new_llm["model"] = llm["model"].strip()
            key = llm.get("api_key")
            if key is not None:
                key = key.strip()
                if "***" in key:
                    raise ValueError("请填写完整的 API Key，而不是打码后的值")
                if any(ord(c) < 33 or ord(c) > 126 for c in key):
                    raise ValueError("API Key 含有无效字符")
                new_llm["api_key"] = key
            elif cur["api_key"] and _origin(cur["base_url"]) != _origin(new_llm["base_url"]):
                # 防止已保存的 Key 被悄悄发往另一个服务商
                raise ValueError("更换接口地址后，请重新填写 API Key")
        if webhook is not None:
            new_hook = dict(self._get("webhook"))
            if webhook.get("enabled") is not None:
                new_hook["enabled"] = bool(webhook["enabled"])
            if webhook.get("type") is not None:
                if webhook["type"] not in WEBHOOK_TYPES:
                    raise ValueError(f"无效的 Webhook 类型：{webhook['type']}")
                new_hook["type"] = webhook["type"]
            if webhook.get("url") is not None:
                new_hook["url"] = _check_url(webhook["url"], "Webhook 地址") if webhook["url"].strip() else ""
            if new_hook["enabled"] and not new_hook["url"]:
                raise ValueError("启用 Webhook 前请先填写地址")
        if new_llm is not None:
            self._put("llm", new_llm)
        if new_hook is not None:
            self._put("webhook", new_hook)
        return self.public()
