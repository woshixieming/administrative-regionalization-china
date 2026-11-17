"""独立维护连接池、服务端会话、权限和审计。"""
import hashlib
import ipaddress
import re
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.cookies import SimpleCookie, CookieError

from psycopg_pool import ConnectionPool
from psycopg.types.json import Jsonb

from .admin_security import COOKIE, ROLES, csrf_token, password_matches, permission, token_hash, username
from .config import ROOT, connection_options
from .repository import ApiError


@dataclass
class AdminResponse:
    body: dict
    status: int = 200
    headers: dict = field(default_factory=dict)


def user_record(row):
    return {"id": row[0], "username": row[1], "displayName": row[2], "role": row[3], "active": row[4],
            "permissions": sorted(ROLES[row[3]]["permissions"])}


def audit(db, actor, action, target="", result="success", details=None):
    db.execute("INSERT INTO divisions_admin.audit(actor_id,actor_name,action,target,result,details) VALUES(%s,%s,%s,%s,%s,%s)",
               (actor["id"] if actor else None, actor["username"] if actor else "system", action, str(target), result, Jsonb(details or {})))


def current_user(db, user_id, required=None):
    row = db.execute("SELECT id,username,display_name,role,active FROM divisions_admin.users WHERE id=%s", (user_id,)).fetchone()
    if not row or not row[4]:
        raise ApiError(401, "会话已失效，请重新登录")
    user = user_record(row)
    if required:
        permission(user, required)
    return user


class AdminAuth:
    def __init__(self, settings, root=ROOT):
        self.settings, self.root = settings, root
        options = connection_options(settings.config)
        options["application_name"] = "china-divisions-admin"
        self.pool = ConnectionPool(kwargs=options, min_size=0, max_size=4, open=True, timeout=5)

    def close(self):
        self.pool.close()

    @contextmanager
    def connection(self, read_only=False):
        with self.pool.connection(timeout=5) as db:
            if read_only:
                db.execute("SET TRANSACTION READ ONLY")
            if not db.execute("SELECT to_regclass('divisions_admin.migrations')").fetchone()[0] or not db.execute("SELECT 1 FROM divisions_admin.migrations WHERE version=1").fetchone():
                raise ApiError(503, "维护后台尚未初始化，请联系部署管理员")
            yield db

    def cookie(self, value, clear=False):
        cookie = SimpleCookie()
        name = "__Host-divisions_admin" if self.settings.secure else COOKIE
        cookie[name] = value
        item = cookie[name]
        item["path"] = "/" if self.settings.secure else "/api/admin"
        item["httponly"] = True
        item["samesite"] = "Strict"
        item["max-age"] = 0 if clear else self.settings.minutes * 60
        if self.settings.secure:
            item["secure"] = True
        return item.OutputString()

    def origin(self, headers):
        if headers.get("Origin") != self.settings.origin:
            raise ApiError(403, "请求来源校验失败，请从本站维护后台操作")

    def peer_address(self, headers, peer):
        try:
            current = ipaddress.ip_address(peer)
            trusted = lambda value: any(value in network for network in self.settings.trusted_proxies)
            forwarded = headers.get("X-Forwarded-For", "")
            if not trusted(current) or len(forwarded) > 1024:
                return str(current)
            chain = [ipaddress.ip_address(value.strip()) for value in forwarded.split(",") if value.strip()]
            if len(chain) > 10:
                return str(current)
            for previous in reversed(chain):
                if not trusted(current):
                    break
                current = previous
            return str(current)
        except ValueError:
            return peer

    def authenticate(self, db, headers, write=False):
        raw = headers.get("Cookie", "")
        if len(raw) > 4096:
            raise ApiError(401, "会话无效，请重新登录")
        try:
            cookie = SimpleCookie(raw)
            token = cookie["__Host-divisions_admin" if self.settings.secure else COOKIE].value
        except (KeyError, ValueError, CookieError):
            raise ApiError(401, "请先登录维护后台") from None
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise ApiError(401, "会话无效，请重新登录")
        row = db.execute("""SELECT u.id,u.username,u.display_name,u.role,u.active FROM divisions_admin.sessions s
            JOIN divisions_admin.users u ON u.id=s.user_id
            WHERE s.token_hash=%s AND s.expires_at>now() AND u.active""", (token_hash(token),)).fetchone()
        if not row:
            raise ApiError(401, "会话已失效，请重新登录")
        if write:
            self.check_csrf(token, headers)
        return user_record(row), token

    @staticmethod
    def check_csrf(token, headers):
        csrf = headers.get("X-CSRF-Token", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", csrf) or not secrets.compare_digest(csrf, csrf_token(token)):
            raise ApiError(403, "操作校验已失效，请刷新页面后重试")

    def login(self, body, peer):
        name = username(body.get("username", "").strip().lower() if isinstance(body.get("username"), str) else "")
        password = body.get("password")
        if not isinstance(password, str) or not 1 <= len(password) <= 128:
            raise ApiError(400, "密码长度无效")
        try:
            password.encode("utf-8")
        except UnicodeError:
            raise ApiError(400, "密码包含无效字符") from None
        outcome = None
        failure = None
        with self.connection() as db:
            db.execute("DELETE FROM divisions_admin.login_limits WHERE window_start<now()-interval '1 day'")
            buckets = ["login-" + hashlib.sha256(value.encode()).hexdigest() for value in ("ip:" + peer, "user:" + name)]
            attempts = []
            for bucket in buckets:
                attempts.append(db.execute("""INSERT INTO divisions_admin.login_limits(bucket,attempts) VALUES(%s,1)
                    ON CONFLICT(bucket) DO UPDATE SET
                    attempts=CASE WHEN login_limits.window_start < now()-interval '15 minutes' THEN 1 ELSE LEAST(login_limits.attempts+1,100) END,
                    window_start=CASE WHEN login_limits.window_start < now()-interval '15 minutes' THEN now() ELSE login_limits.window_start END
                    RETURNING attempts""", (bucket,)).fetchone()[0])
                if max(attempts) > 10:
                    break  # 地址已被限流时不继续为随机用户名创建记录。
            if max(attempts) > 10:
                failure = ApiError(429, "登录尝试过多，请稍后重试")
            else:
                row = db.execute("SELECT id,username,display_name,role,active,password_hash FROM divisions_admin.users WHERE username=%s", (name,)).fetchone()
                if row:
                    valid = password_matches(password, row[5])
                else:
                    # 未知用户名也执行相同成本的派生，避免明显的用户名计时差异。
                    hashlib.pbkdf2_hmac("sha256", password.encode(), b"not-a-user", 600000)
                    valid = False
                if not valid or not row or not row[4]:
                    audit(db, None, "auth.login_failed", result="failed")
                    failure = ApiError(401, "用户名或密码错误")
                else:
                    user = user_record(row)
                    token = secrets.token_urlsafe(32)
                    db.execute("DELETE FROM divisions_admin.sessions WHERE expires_at<=now()")
                    db.execute("INSERT INTO divisions_admin.sessions(token_hash,user_id,expires_at) VALUES(%s,%s,now()+%s*interval '1 minute')", (token_hash(token), user["id"], self.settings.minutes))
                    db.execute("UPDATE divisions_admin.login_limits SET attempts=0 WHERE bucket=ANY(%s::text[])", (buckets,))
                    audit(db, user, "auth.login")
                    outcome = AdminResponse({"user": user, "csrfToken": csrf_token(token)}, headers={"Set-Cookie": self.cookie(token)})
        # 登录失败也必须提交限流和审计，不能随 HTTP 错误回滚。
        if failure:
            raise failure
        return outcome
