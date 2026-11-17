"""显式迁移和账号初始化；密码只从无回显输入或标准输入读取。"""
import getpass
import sys

from .admin_auth import audit
from .admin_security import ROLES, password_hash, text, username
from .config import ROOT, connection_options
from .repository import ApiError


def migrate(config):
    import psycopg
    with psycopg.connect(**connection_options(config)) as db:
        db.execute("SELECT pg_advisory_xact_lock(734219867)")
        db.execute((ROOT / "database/admin.sql").read_text(encoding="utf-8"))


def configure_user(config, action, name, password, display_name=None, role="admin"):
    import psycopg
    name = username(name)
    digest = password_hash(password)
    if not isinstance(role, str) or role not in ROLES:
        raise ApiError(400, "角色无效")
    with psycopg.connect(**connection_options(config)) as db:
        db.execute("SELECT pg_advisory_xact_lock(734219865)")
        if action == "create-user":
            if role != "admin" and not db.execute("SELECT 1 FROM divisions_admin.users WHERE active AND role='admin' LIMIT 1").fetchone():
                raise ApiError(409, "首个账号必须为系统管理员")
            if db.execute("SELECT 1 FROM divisions_admin.users WHERE username=%s", (name,)).fetchone():
                raise ApiError(409, "用户名已存在")
            user_id = db.execute("INSERT INTO divisions_admin.users(username,display_name,password_hash,role) VALUES(%s,%s,%s,%s) RETURNING id", (name, text(display_name or name, "显示名称", 40), digest, role)).fetchone()[0]
            audit(db, None, "bootstrap.user_create", user_id, details={"role": role})
        else:
            row = db.execute("UPDATE divisions_admin.users SET password_hash=%s WHERE username=%s RETURNING id", (digest, name)).fetchone()
            if not row:
                raise ApiError(404, "账号不存在")
            db.execute("DELETE FROM divisions_admin.sessions WHERE user_id=%s", (row[0],))
            audit(db, None, "bootstrap.password_reset", row[0])


def run(config, args):
    if args.action == "migrate":
        migrate(config)
        print("维护后台迁移完成；区划数据未修改。")
        return
    if args.password_stdin:
        password = sys.stdin.readline(1024).rstrip("\r\n")
    else:
        if not sys.stdin.isatty():
            raise ApiError(400, "非交互终端请显式使用 --password-stdin，并通过安全输入源提供密码")
        password = getpass.getpass("密码（12 至 128 个字符，不回显）：")
        if password != getpass.getpass("再次输入密码："):
            raise ApiError(400, "两次密码不一致")
    configure_user(config, args.action, args.username, password, getattr(args, "display_name", None), getattr(args, "role", "admin"))
    print("维护账号已更新；密码未输出。")
