"""只读检查环境、配置、数据库与服务入口，输出不包含连接凭据。"""
import importlib.util
import json
import shutil
import socket
import sys
import urllib.request
from pathlib import Path

from .config import DEFAULT_CONFIG, ROOT, connection_options, load_config


def service_url(config):
    host = config["server"]["host"]
    host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{config['server'].getint('port')}"


def read_endpoint(config, endpoint, timeout=3, base_url=None):
    # 本地健康检查不经过代理，避免把实例标识或状态发送给外部代理。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open((base_url or service_url(config)) + endpoint, timeout=timeout) as response:
        if response.status != 200:
            raise ValueError("健康检查失败")
        return json.load(response)


def diagnose(path=DEFAULT_CONFIG, maintenance=False, root=ROOT):
    checks = []
    def add(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    add("python", sys.version_info >= (3, 10), "需要 Python 3.10+")
    dependencies = all(importlib.util.find_spec(name) for name in ("psycopg", "psycopg_pool"))
    add("dependencies", dependencies, "后端依赖可用" if dependencies else "请安装 backend/requirements.txt")
    try:
        config = load_config(path)
        add("config", True, "配置格式有效")
    except (OSError, ValueError, KeyError):
        add("config", False, "请检查配置文件及参数范围")
        return checks
    static = Path(root) / config["server"]["static_dir"]
    add("frontend", (static / "index.html").is_file(), "前端构建存在" if (static / "index.html").is_file() else "请在 web/ 执行 npm ci 和 npm run build")
    if maintenance:
        for tool in ("bash", "curl", "rsync", "node", "npm"):
            add(tool, shutil.which(tool) is not None, "维护工具可用" if shutil.which(tool) else "维护工具未安装")
        add("raw_data", (Path(root) / "data/raw/mca_level1-4.json").is_file(), "刷新需要原始四级数据或先完成一次抓取")
    if dependencies:
        try:
            import psycopg
            with psycopg.connect(**connection_options(config)) as db:
                db.execute("SET TRANSACTION READ ONLY")
                add("postgres", db.info.server_version >= 140000, "数据库连接成功，要求 PostgreSQL 14+")
                add("encoding", db.execute("SHOW server_encoding").fetchone()[0] == "UTF8", "区划数据要求 UTF-8 数据库编码")
                extension = db.execute("SELECT installed_version,default_version FROM pg_available_extensions WHERE name='pg_trgm'").fetchone()
                add("pg_trgm", bool(extension and (extension[1] if maintenance else extension[0])), "维护需要可安装的 pg_trgm，运行查询需要已安装该扩展")
                ready = bool(db.execute("SELECT to_regclass('divisions.current_dataset')").fetchone()[0])
                if ready:
                    ready = bool(db.execute("SELECT version FROM divisions.current_dataset").fetchone())
                add("dataset", ready, "当前版本可用" if ready else "请先导入数据")
                if maintenance:
                    writable = not db.execute("SELECT pg_is_in_recovery()").fetchone()[0]
                    writable &= db.execute("SELECT has_database_privilege(current_user,current_database(),'TEMP')").fetchone()[0]
                    existing = db.execute("SELECT to_regclass('divisions.datasets')").fetchone()[0]
                    if existing:
                        writable &= db.execute("SELECT has_table_privilege(current_user,'divisions.regions','INSERT') AND has_table_privilege(current_user,'divisions.current_dataset','UPDATE')").fetchone()[0]
                    else:
                        writable &= db.execute("SELECT has_database_privilege(current_user,current_database(),'CREATE')").fetchone()[0]
                    add("write_permissions", writable, "导入权限检查通过" if writable else "请使用有写入权限的导入配置")
        except Exception:
            add("postgres", False, "数据库连接或读取失败，请检查网络、账号权限和数据导入状态")
    try:
        admin_enabled = config.has_section("admin") and config["admin"].getboolean("enabled", False)
    except ValueError:
        add("admin_config", False, "维护后台 enabled 参数必须为布尔值")
        return checks
    if admin_enabled:
        try:
            from .admin_security import settings
            admin = settings(config, path, root)
            add("admin_config", bool(admin), "维护配置有效")
            if dependencies:
                import psycopg
                with psycopg.connect(**connection_options(admin.config)) as db:
                    db.execute("SET TRANSACTION READ ONLY")
                    ready = bool(db.execute("SELECT to_regclass('divisions_admin.migrations')").fetchone()[0])
                    if ready:
                        ready = bool(db.execute("SELECT 1 FROM divisions_admin.migrations WHERE version=1").fetchone())
                    add("admin_schema", ready, "维护表可用" if ready else "请执行维护后台迁移")
                    if ready:
                        active = bool(db.execute("SELECT 1 FROM divisions_admin.users WHERE active AND role='admin' LIMIT 1").fetchone())
                        add("admin_account", active, "启用的管理员可用" if active else "请创建首个系统管理员")
        except Exception:
            add("admin_config", False, "维护配置、表结构或连接权限检查失败")
    try:
        with socket.create_connection(("127.0.0.1" if config["server"]["host"] in ("0.0.0.0", "::") else config["server"]["host"], config["server"].getint("port")), timeout=2):
            try:
                health = read_endpoint(config, "/api/health")
                add("port", health.get("status") == "ok", "已有健康的项目服务监听该端口")
            except Exception:
                add("port", False, "端口已占用且健康检查未通过")
    except OSError:
        add("port", True, "端口可用于启动")
    return checks
