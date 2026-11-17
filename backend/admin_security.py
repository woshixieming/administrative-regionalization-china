"""密码和会话原语；权限由数据库角色与服务端配置决定。"""
import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .config import ROOT, database_key, load_config
from .repository import ApiError

READ = {"versions.read", "tasks.read", "patches.read"}
ROLES = {
    "viewer": {"label": "只读查看", "permissions": READ},
    "editor": {"label": "修订编辑", "permissions": READ | {"patches.create"}},
    "operator": {"label": "维护操作", "permissions": READ | {"tasks.run", "tasks.logs", "versions.activate", "patches.review"}},
    "admin": {"label": "系统管理员", "permissions": READ | {"tasks.run", "tasks.logs", "versions.activate", "patches.create", "patches.review", "users.manage", "audit.read"}},
}
COOKIE = "divisions_admin_session"
ITERATIONS = 600000


def password_hash(password):
    if not isinstance(password, str) or not 12 <= len(password) <= 128 or not password.strip():
        raise ApiError(400, "密码需为 12 至 128 个字符")
    try:
        password.encode("utf-8")
    except UnicodeError:
        raise ApiError(400, "密码包含无效字符") from None
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ITERATIONS).hex()
    return f"pbkdf2_sha256${ITERATIONS}${salt}${digest}"


def password_matches(password, stored):
    if not isinstance(password, str) or len(password) > 128:
        return False
    try:
        scheme, count, salt, expected = stored.split("$")
        count = int(count)
        if scheme != "pbkdf2_sha256" or not 600000 <= count <= 1500000 or not re.fullmatch(r"[a-f0-9]{32}", salt):
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), count).hex()
        return hmac.compare_digest(actual, expected)
    except (AttributeError, ValueError, TypeError):
        return False


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def csrf_token(value):
    return base64.urlsafe_b64encode(hmac.new(value.encode(), b"csrf-v1", hashlib.sha256).digest()).rstrip(b"=").decode()


def permission(user, required):
    if required not in ROLES.get(user["role"], {}).get("permissions", set()):
        raise ApiError(403, "当前角色没有此操作权限")


def username(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{2,31}", value):
        raise ApiError(400, "用户名需为 3 至 32 位小写字母、数字、点、下划线或短横线，并以字母开头")
    return value


def text(value, name, maximum, allow_empty=False):
    if not isinstance(value, str) or len(value) > maximum or any(ord(c) < 32 and c not in "\n\r\t" for c in value):
        raise ApiError(400, f"{name}格式无效")
    if not allow_empty and not value.strip():
        raise ApiError(400, f"{name}不能为空")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ApiError(400, f"{name}包含无效字符") from None
    return value.strip()


@dataclass
class AdminSettings:
    public_config: Path
    maintenance_config: Path
    origin: str
    secure: bool
    minutes: int
    config: object
    trusted_proxies: tuple = ()


def settings(config, path, root=ROOT):
    if not config.has_section("admin") or not config["admin"].getboolean("enabled", False):
        return None
    section = config["admin"]
    origin = section.get("public_origin", "").rstrip("/")
    parsed = urlsplit(origin)
    local = parsed.hostname in ("127.0.0.1", "localhost", "::1")
    secure = section.getboolean("secure_cookie", True)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("维护后台 public_origin 必须为完整的站点来源")
    if not local and (parsed.scheme != "https" or not secure):
        raise ValueError("非本机维护后台需要 HTTPS 和 Secure Cookie")
    if parsed.scheme == "http" and secure:
        raise ValueError("本机 HTTP 调试需要显式设置 secure_cookie=false")
    parsed.port  # 验证端口范围和格式，不从请求 Host 推断可信来源。
    maintenance = Path(section.get("maintenance_config", ""))
    if not section.get("maintenance_config"):
        raise ValueError("维护后台缺少 maintenance_config")
    maintenance = (Path(root) / maintenance).resolve()
    write_config = load_config(maintenance)
    if database_key(write_config) != database_key(config):
        raise ValueError("维护连接必须指向同一个区划数据库")
    minutes = section.getint("session_minutes", 120)
    if not 5 <= minutes <= 1440:
        raise ValueError("session_minutes 超出范围")
    networks = tuple(ipaddress.ip_network(value.strip(), strict=False) for value in section.get("trusted_proxies", "").split(",") if value.strip())
    if any(network.prefixlen == 0 for network in networks):
        raise ValueError("可信代理不能包含全部地址")
    return AdminSettings(Path(path).resolve(), maintenance, origin, secure, minutes, write_config, networks)
