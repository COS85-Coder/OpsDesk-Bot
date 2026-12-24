"""出站请求保护：禁止跟随重定向，默认禁止访问本机与内网地址（防 SSRF）。"""
from __future__ import annotations

import ipaddress
import os
import socket
import urllib.request
from typing import Optional
from urllib.parse import urlsplit

ALLOW_LLM = "OPSDESK_ALLOW_PRIVATE_LLM"
ALLOW_WEBHOOK = "OPSDESK_ALLOW_PRIVATE_WEBHOOK"

# 逐条列出而不用 ipaddress.is_private：后者包含 198.18.0.0/15，会误拦使用 fake-ip 的代理软件（如 Clash）
_BLOCKED = [
    ipaddress.ip_network(n)
    for n in ("0.0.0.0/8", "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
              "::/128", "::1/128", "fc00::/7", "fe80::/10")
]


class BlockedURL(ValueError):
    """目标是本机或内网地址，且没有显式放行。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D102
        return None


# 3xx 直接按错误处理：否则 Authorization 头或工单内容可能被带到另一个地址
opener = urllib.request.build_opener(_NoRedirect)


def _is_blocked(ip_text: str) -> bool:
    ip = ipaddress.ip_address(ip_text.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip.version == net.version and ip in net for net in _BLOCKED)


def _literal_ip(host: str) -> Optional[str]:
    try:
        return str(ipaddress.ip_address(host.split("%")[0]))
    except ValueError:
        pass
    try:  # 127.1、2130706433、0x7f000001 等写法同样指向本机
        return socket.inet_ntoa(socket.inet_aton(host))
    except (OSError, UnicodeError):
        return None


def check_url_allowed(url: str, allow_env: str, *, resolve: bool = False) -> None:
    """保存时只看字面地址；发送前用 resolve=True 再查一次域名实际指向。解析失败交给请求本身去报错。"""
    if os.environ.get(allow_env, "").strip().lower() in ("1", "true", "yes"):
        return
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".").lower()
    literal = _literal_ip(host)
    if host == "localhost" or host.endswith(".localhost"):
        blocked = True
    elif literal:
        blocked = _is_blocked(literal)
    elif resolve:
        try:
            infos = socket.getaddrinfo(host, parts.port or 443, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            return
        blocked = any(_is_blocked(i[4][0]) for i in infos)
    else:
        blocked = False
    if blocked:
        raise BlockedURL(f"默认不允许访问本机或内网地址；确实需要时，请设置环境变量 {allow_env}=1 后重启")
