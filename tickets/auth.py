"""本地账号、登录会话与防爆破。只用 Python 标准库，不需要额外安装组件。

OPSDESK_AUTH_PROVIDER=none（默认）不启用登录；=local 启用本地账号。
忘记管理员密码时，在本机运行：python -m tickets.auth reset-password admin
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

from tickets.settings import SettingsStore
from tickets.store import TEAMS, Conflict, NotFound, TicketStore, now_iso

PROVIDERS = ("none", "local")
ROLES = ("employee", "agent", "auditor", "admin")
USER_MAX_FAILS, IP_MAX_FAILS, LOCK_SECONDS = 5, 20, 15 * 60
MIN_PASSWORD, MAX_PASSWORD = 8, 128
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 5  # 约 16 MB 内存；OWASP 推荐的参数组合之一
_USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,31}")


def auth_provider() -> str:
    """写错或填了不支持的值时直接报错，绝不悄悄退回到不用登录的模式。"""
    value = os.environ.get("OPSDESK_AUTH_PROVIDER", "").strip().lower() or "none"
    if value not in PROVIDERS:
        raise RuntimeError(f"OPSDESK_AUTH_PROVIDER 只支持 {' / '.join(PROVIDERS)}，当前为 {value!r}")
    return value


def auth_enabled() -> bool:
    return auth_provider() == "local"


def session_seconds() -> int:
    try:
        hours = float(os.environ.get("OPSDESK_SESSION_HOURS", "") or 8)
    except ValueError:
        hours = 8
    return int(hours * 3600) if 0 < hours <= 24 * 30 else 8 * 3600


# ---------------- 密码 ----------------
def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.split("$")
        if kind != "scrypt":
            return False
        return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt), int(n), int(r), int(p)), bytes.fromhex(digest))
    except ValueError:
        return False


def check_password_policy(password: str, username: str = "") -> str:
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise ValueError(f"密码长度需要在 {MIN_PASSWORD} 到 {MAX_PASSWORD} 位之间")
    if username and password.lower() == username.lower():
        raise ValueError("密码不能和用户名相同")
    return password


# ---------------- 账号 ----------------
@dataclass(frozen=True)
class User:
    id: str
    username: str
    display_name: str
    department: str
    role: str
    token_version: int
    is_active: bool
    must_change_password: bool
    created_at: str
    updated_at: str

    def public(self) -> Dict[str, Any]:
        out = asdict(self)
        out.pop("token_version")
        return out


def _user(row: sqlite3.Row) -> User:
    d = {k: row[k] for k in User.__dataclass_fields__}
    return User(**{**d, "is_active": bool(d["is_active"]), "must_change_password": bool(d["must_change_password"])})


def _clean_profile(display_name: str, department: str, role: str) -> Tuple[str, str, str]:
    display_name, department = display_name.strip(), department.strip()
    if not display_name:
        raise ValueError("请填写显示名")
    if role not in ROLES:
        raise ValueError(f"无效的角色：{role}")
    if role == "agent" and department not in TEAMS:
        # 处理人按部门匹配受理团队，写错一个字就什么工单都看不到
        raise ValueError(f"处理人的部门必须是受理团队之一：{'、'.join(TEAMS)}")
    return display_name, department, role


class UserStore:
    def __init__(self, base: TicketStore):
        self.base = base
        with base._lock, base._conn() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    display_name TEXT NOT NULL,
                    department TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL CHECK (role IN ('employee', 'agent', 'auditor', 'admin')),
                    password_hash TEXT NOT NULL,
                    token_version INTEGER NOT NULL DEFAULT 1,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    must_change_password INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )

    def count(self) -> int:
        with self.base._conn() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def list(self) -> List[User]:
        with self.base._conn() as conn:
            return [_user(r) for r in conn.execute("SELECT * FROM users ORDER BY created_at, rowid").fetchall()]

    def find(self, user_id: str) -> Optional[User]:
        with self.base._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _user(row) if row else None

    def get(self, user_id: str) -> User:
        user = self.find(user_id)
        if user is None:
            raise NotFound(f"用户 {user_id} 不存在")
        return user

    def credentials(self, username: str) -> Tuple[Optional[User], str]:
        with self.base._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        return (_user(row), row["password_hash"]) if row else (None, "")

    def create(self, *, username: str, display_name: str, department: str, role: str, password: str,
               user_id: Optional[str] = None) -> User:
        username = username.strip()
        if not _USERNAME.fullmatch(username):
            raise ValueError("用户名为 2 到 32 位字母、数字、点、横线或下划线，并以字母或数字开头")
        display_name, department, role = _clean_profile(display_name, department, role)
        password_hash = hash_password(check_password_policy(password, username))
        user_id, ts = user_id or "u_" + uuid.uuid4().hex[:12], now_iso()
        try:
            with self.base._lock, self.base._conn(write=True) as conn:
                conn.execute(
                    """INSERT INTO users (id, username, display_name, department, role, password_hash,
                       must_change_password, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                    (user_id, username, display_name, department, role, password_hash, ts, ts),
                )
        except sqlite3.IntegrityError:
            raise Conflict(f"用户名 {username} 已存在")
        return self.get(user_id)

    def update(self, user_id: str, *, display_name: Optional[str] = None, department: Optional[str] = None,
               role: Optional[str] = None, is_active: Optional[bool] = None, password: Optional[str] = None) -> Tuple[User, User]:
        """返回 (修改前, 修改后)。改角色、停用或重置密码会让该用户已有的登录立即失效。"""
        old = self.get(user_id)
        password_hash = hash_password(check_password_policy(password, old.username)) if password is not None else None
        with self.base._lock, self.base._conn(write=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            old = _user(row)
            name, dept, new_role = _clean_profile(
                old.display_name if display_name is None else display_name,
                old.department if department is None else department,
                old.role if role is None else role,
            )
            active = old.is_active if is_active is None else is_active
            if old.role == "admin" and old.is_active and not (new_role == "admin" and active):
                others = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1 AND id != ?", (user_id,)
                ).fetchone()[0]
                if not others:
                    raise Conflict("这是最后一个可用的管理员，不能停用或改为其他角色")
            revoke = new_role != old.role or active != old.is_active or password_hash is not None
            conn.execute(
                """UPDATE users SET display_name = ?, department = ?, role = ?, is_active = ?, password_hash = ?,
                   must_change_password = ?, token_version = token_version + ?, updated_at = ? WHERE id = ?""",
                (name, dept, new_role, int(active), password_hash or row["password_hash"],
                 1 if password_hash else row["must_change_password"], int(revoke), now_iso(), user_id),
            )
        return old, self.get(user_id)

    def set_own_password(self, user_id: str, password: str) -> User:
        password_hash = hash_password(password)
        with self.base._lock, self.base._conn(write=True) as conn:
            conn.execute(
                """UPDATE users SET password_hash = ?, must_change_password = 0, token_version = token_version + 1,
                   updated_at = ? WHERE id = ?""", (password_hash, now_iso(), user_id),
            )
        return self.get(user_id)


# ---------------- 防爆破 ----------------
class LoginFailed(Exception):
    pass


class Locked(Exception):
    def __init__(self, seconds: float):
        self.retry_after = max(1, int(seconds) + 1)
        super().__init__(f"连续输错次数过多，请 {(self.retry_after + 59) // 60} 分钟后再试")


class RateLimiter:
    """连续失败计数，保存在内存中，重启后清零。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fails: Dict[str, Tuple[int, float]] = {}  # key -> (连续失败次数, 最后一次失败时间)

    now = staticmethod(time.monotonic)

    def check(self, limits: Dict[str, int]) -> None:
        now = self.now()
        with self._lock:
            for key, limit in limits.items():
                count, last = self._fails.get(key, (0, 0.0))
                if count >= limit and now - last < LOCK_SECONDS:
                    raise Locked(LOCK_SECONDS - (now - last))

    def fail(self, limits: Dict[str, int]) -> None:
        now = self.now()
        with self._lock:
            if len(self._fails) > 10000:
                self._fails = {k: v for k, v in self._fails.items() if now - v[1] < LOCK_SECONDS}
            for key, limit in limits.items():
                count, last = self._fails.get(key, (0, now))
                if count >= limit:  # 上一次锁定已经到期，重新计数
                    count = 0
                self._fails[key] = (count + 1, now)

    def reset(self, limits: Dict[str, int]) -> None:
        with self._lock:
            for key in limits:
                self._fails.pop(key, None)


# ---------------- 登录与会话 ----------------
class AuthService:
    def __init__(self, base: TicketStore, settings: SettingsStore):
        self.base = base
        self.users = UserStore(base)
        self.limiter = RateLimiter()
        self._verify_lock = threading.Lock()
        self._dummy_hash = hash_password(secrets.token_hex(8))
        env = os.environ.get("OPSDESK_AUTH_SECRET", "").strip()
        if env and len(env) < 16:
            raise RuntimeError("OPSDESK_AUTH_SECRET 太短，至少需要 16 个字符；也可以不设，程序会自动生成")
        self._secret = (env or settings.auth_secret()).encode("utf-8")

    def bootstrap(self) -> None:
        if self.users.count():
            return
        preset = os.environ.get("OPSDESK_ADMIN_INIT_PASSWORD", "")
        password = preset or secrets.token_urlsafe(12)  # 16 个字符
        try:
            user = self.users.create(user_id="u_admin", username="admin", display_name="管理员", department="系统管理",
                                     role="admin", password=password)
        except Conflict:  # 另一个进程刚刚创建过
            return
        self.base.add_audit("system", "user_created", user.id, {"username": "admin", "role": "admin", "display_name": "系统"})
        if preset:
            _say("已创建管理员 admin，初始密码为 OPSDESK_ADMIN_INIT_PASSWORD 的值，首次登录后需要修改。", "Admin account created: admin")
        else:
            _show_password("已创建管理员账号，首次登录后需要修改密码", "admin", password)

    # -------- 登录 --------
    def login(self, username: str, password: str, ip: str, user_agent: str) -> User:
        username = username.strip()
        limits = {"user:" + username.lower(): USER_MAX_FAILS, "ip:" + ip: IP_MAX_FAILS}
        info = {"username": username, "provider": "local", "client_ip": ip, "user_agent": user_agent[:300]}

        def failed(reason: str, target: Optional[str]) -> None:
            # 登录没有成功，不能确认是本人，所以操作人记为 anonymous，涉及的账号放在 target
            self.base.add_audit("anonymous", "login_failed", target, {**info, "reason": reason})

        try:
            self.limiter.check(limits)
            # 逐个校验：并发请求不能抢在计数之前多试几次，也避免同时占用大量内存
            with self._verify_lock:
                self.limiter.check(limits)
                user, stored = self.users.credentials(username)
                # 用户不存在时也做一次同样耗时的计算，避免通过响应时间猜出用户名
                ok = verify_password(password, stored or self._dummy_hash) and user is not None
                if not ok or not user.is_active:
                    self.limiter.fail(limits)
                    reason = "unknown_user" if user is None else "bad_password" if not ok else "user_disabled"
                    failed(reason, user.id if user else None)
                    raise LoginFailed("用户名或密码不正确")
                self.limiter.reset(limits)
        except Locked:
            failed("locked", None)
            raise
        self.base.add_audit(user.id, "login_success", user.id, {**info, "display_name": user.display_name})
        return user

    def change_password(self, user: User, old: str, new: str) -> User:
        limits = {"pw:" + user.id: USER_MAX_FAILS}
        with self._verify_lock:
            self.limiter.check(limits)
            if not verify_password(old, self.users.credentials(user.username)[1]):
                self.limiter.fail(limits)
                raise LoginFailed("当前密码不正确")
            self.limiter.reset(limits)
        check_password_policy(new, user.username)
        if new == old:
            raise ValueError("新密码不能和当前密码相同")
        updated = self.users.set_own_password(user.id, new)
        self.base.add_audit(user.id, "password_changed", user.id, {"username": user.username, "method": "self", "display_name": user.display_name})
        return updated

    # -------- 会话令牌 --------
    def _sign(self, purpose: str, text: str) -> str:
        return hmac.new(self._secret, f"{purpose}|{text}".encode("utf-8"), hashlib.sha256).hexdigest()

    def issue_token(self, user: User) -> str:
        now = int(time.time())
        payload = {"user_id": user.id, "role": user.role, "department": user.department,
                   "token_version": user.token_version, "iat": now, "exp": now + session_seconds()}
        body = base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
        return f"{body}.{self._sign('session', body)}"

    def authenticate(self, token: str) -> Optional[User]:
        """角色和部门一律以数据库为准，不采用令牌里的值。"""
        body, _, sig = token.partition(".")
        if not hmac.compare_digest(sig.encode("utf-8"), self._sign("session", body).encode("ascii")):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body))
        if payload["exp"] <= time.time():
            return None
        user = self.users.find(payload["user_id"])
        if user is None or not user.is_active or user.token_version != payload["token_version"]:
            return None
        return user

    def csrf_token(self, session_token: str) -> str:
        """与登录会话绑定，别的会话或自己编的值都不能通过。"""
        return self._sign("csrf", session_token)

    def valid_csrf(self, session_token: str, value: Optional[str]) -> bool:
        return bool(value) and hmac.compare_digest(value.encode("utf-8"), self.csrf_token(session_token).encode("ascii"))


# ---------------- 控制台 ----------------
def _say(text: str, ascii_text: str) -> None:
    """控制台编码不支持中文时改用英文，不能因为打印失败而丢掉密码。"""
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        print(ascii_text, flush=True)


def _show_password(title: str, username: str, password: str) -> None:
    line = "=" * 60
    _say(f"\n{line}\n  {title}\n  用户名：{username}\n  密码：  {password}\n  密码只显示这一次，请立即保存。\n{line}\n",
         f"\n{line}\n  username: {username}\n  password: {password}\n  Shown only once.\n{line}\n")


def main(argv: List[str]) -> int:
    if len(argv) != 2 or argv[0] != "reset-password":
        _say("用法：python -m tickets.auth reset-password <用户名>", "usage: python -m tickets.auth reset-password <username>")
        return 2
    base = TicketStore()
    users = UserStore(base)
    user, _ = users.credentials(argv[1])
    if user is None:
        _say(f"用户 {argv[1]} 不存在", "user not found")
        return 1
    password = secrets.token_urlsafe(12)
    users.update(user.id, password=password, is_active=True)
    base.add_audit("local-console", "password_changed", user.id, {"method": "console_reset", "username": user.username})
    _show_password("密码已重置，登录后需要修改", user.username, password)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
