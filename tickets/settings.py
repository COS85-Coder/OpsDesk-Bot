"""应用设置：可选大模型与 Webhook。密钥只存在本机 SQLite，接口永远只返回打码后的值。

Windows 上密钥用系统自带的 DPAPI 加密后再入库；macOS / Linux 上不加密，靠文件权限 0600 限制为本人可读。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import sys
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from bot.llm import LLMConfig
from bot.netguard import ALLOW_LLM, ALLOW_WEBHOOK, check_url_allowed
from notify.webhook import WEBHOOK_TYPES
from tickets import dpapi
from tickets.store import TicketStore, now_iso

log = logging.getLogger("opsdesk")
SECRET_FIELD = {"llm": "api_key", "webhook": "url"}
SEAL_PREFIX = "dpapi:"

DEFAULTS: Dict[str, Any] = {
    "llm": {"enabled": True, "base_url": "https://api.deepseek.com/v1", "api_key": "", "model": "deepseek-chat"},
    "webhook": {"enabled": False, "type": "feishu", "url": ""},
}


def seal_secret(value: str) -> str:
    """Windows 上加密；加密组件不可用时原样返回，由 secret_storage_mode 如实标明。"""
    if not value or sys.platform != "win32" or not dpapi.available():
        return value
    try:
        return SEAL_PREFIX + base64.b64encode(dpapi.protect(value.encode("utf-8"))).decode("ascii")
    except OSError:
        log.warning("DPAPI 加密失败，密钥未加密保存")
        return value


def open_secret(value: str) -> Optional[str]:
    """解不开（例如数据库是从另一台电脑拷来的）时返回 None。"""
    if not value.startswith(SEAL_PREFIX):
        return value
    try:
        return dpapi.unprotect(base64.b64decode(value[len(SEAL_PREFIX):])).decode("utf-8")
    except Exception:
        return None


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


def _check_url(url: str, label: str, allow_env: str) -> str:
    url = url.strip()
    try:
        p = urlsplit(url)
        ok = p.scheme in ("http", "https") and bool(p.hostname) and not p.username
        p.port  # 端口非法时抛 ValueError
    except ValueError:
        ok = False
    if not ok or any(ch.isspace() for ch in url):
        raise ValueError(f"{label} 必须是有效的 http:// 或 https:// 地址")
    check_url_allowed(url, allow_env)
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
        # 从 v0.2 升级：把以前明文保存的密钥补上加密
        for key, field in SECRET_FIELD.items():
            raw = self._raw(key)[field]
            if raw and seal_secret(raw) != raw and not raw.startswith(SEAL_PREFIX):
                self._put(key, self._get(key))

    def _raw(self, key: str) -> Dict[str, Any]:
        with self.base._conn() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return {**DEFAULTS[key], **(json.loads(row["value"]) if row else {})}

    def _get(self, key: str) -> Dict[str, Any]:
        s, field = self._raw(key), SECRET_FIELD[key]
        return {**s, field: open_secret(s[field]) or ""}

    def secret_storage(self) -> Dict[str, Any]:
        """密钥的实际保存方式：dpapi 已加密；file_0600 未加密但仅本人可读；plaintext 未加密。"""
        raws = [self._raw(k)[f] for k, f in SECRET_FIELD.items()]
        if sys.platform == "win32":
            plain = any(r and not r.startswith(SEAL_PREFIX) for r in raws)
            mode = "dpapi" if dpapi.available() and not plain else "plaintext"
        else:
            try:
                mode = "file_0600" if not os.stat(self.base.db_path).st_mode & 0o077 else "plaintext"
            except OSError:
                mode = "plaintext"
        return {
            "secret_storage_mode": mode,
            "secret_encrypted": mode == "dpapi",
            "secret_unreadable": any(r and open_secret(r) is None for r in raws),
        }

    def _put(self, key: str, value: Dict[str, Any]) -> None:
        field = SECRET_FIELD[key]
        value = {**value, field: seal_secret(value[field])}
        with self.base._lock, self.base._conn() as conn:
            conn.execute("PRAGMA secure_delete=ON")  # 覆盖旧值，不在数据库空闲页里留下明文
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), now_iso()),
            )

    def auth_secret(self) -> str:
        """登录令牌的签名密钥。首次使用时生成并保存；解不开（数据库换了电脑）时重新生成，已有登录随之失效。"""
        with self.base._lock, self.base._conn(write=True) as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = 'auth'").fetchone()
            value = open_secret(json.loads(row["value"])["secret"]) if row else None
            if not value:
                value = secrets.token_hex(32)
                conn.execute(
                    "INSERT INTO app_settings (key, value, updated_at) VALUES ('auth', ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (json.dumps({"secret": seal_secret(value)}), now_iso()),
                )
        return value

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
            **self.secret_storage(),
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
                new_llm["base_url"] = _check_url(llm["base_url"], "接口地址", ALLOW_LLM).rstrip("/")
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
                new_hook["url"] = _check_url(webhook["url"], "Webhook 地址", ALLOW_WEBHOOK) if webhook["url"].strip() else ""
            if new_hook["enabled"] and not new_hook["url"]:
                raise ValueError("启用 Webhook 前请先填写地址")
        if new_llm is not None:
            self._put("llm", new_llm)
        if new_hook is not None:
            self._put("webhook", new_hook)
        return self.public()
