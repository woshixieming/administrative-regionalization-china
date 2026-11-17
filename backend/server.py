"""同源提供静态前端及只读 PostgreSQL API；不公开源数据目录和配置。"""
import argparse
import json
import logging
import os
import re
import shutil
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from psycopg_pool import ConnectionPool

from .config import DEFAULT_CONFIG, ROOT, connection_options, load_config, database_key
from .repository import ApiError, Repository
from .operations import public_task_status
from .regions import ROUTES, Parameters, dispatch
from .download import Download
from .admin_auth import AdminResponse


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler, pool, max_requests):
        self.pool = pool
        self.slots = threading.BoundedSemaphore(max_requests)
        self.export_slots = threading.BoundedSemaphore(2)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass  # 请求参数和数据库错误不进入访问日志。

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        path = unquote(self.path.split("?", 1)[0])
        if path.startswith(("/admin", "/api/admin")):
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
            if path.startswith("/admin"):
                self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def send_json(self, status, body, headers=None):
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        self.response_started = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(encoded)))
        if status == 429 and not (headers or {}).get("Retry-After"):
            self.send_header("Retry-After", "5")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(encoded)

    def send_download(self, download):
        self.response_started = True
        self.send_response(200)
        self.send_header("Content-Type", download.content_type)
        self.send_header("Content-Length", str(download.size))
        self.send_header("Content-Disposition", f'attachment; filename="{download.filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Dataset-Version", download.version)
        self.send_header("X-Export-Count", str(download.count))
        self.end_headers()
        if self.command != "HEAD":
            shutil.copyfileobj(download.file, self.wfile, length=65536)

    def api(self, path, query):
        params = parse_qs(query, keep_blank_values=True)
        if any(len(v) != 1 for v in params.values()):
            raise ApiError(400, "请求参数重复")
        get = lambda key, default="": params.get(key, [default])[0]
        if path.startswith("/api/admin/"):
            admin = getattr(self.server, "admin", None)
            if not admin:
                raise ApiError(503, "维护后台尚未启用，请联系部署管理员完成初始化")
            return admin.handle("GET", path.removesuffix("/"), params, self.headers, peer=self.client_address[0])
        if path == "/api/live":
            return {"status": "alive", "instanceId": getattr(self.server, "instance_id", None), "pid": os.getpid()}
        if path == "/api/openapi.json":
            if params:
                raise ApiError(400, "接口文档不接受查询参数")
            return json.loads((ROOT / "docs/openapi.json").read_text(encoding="utf-8"))
        version = get("version") or None
        standard = None
        if path == "/api/regions" or path.startswith("/api/regions/"):
            if path not in ROUTES:
                raise ApiError(404, "接口不存在")
            standard = Parameters(params, ROUTES[path])
        match = re.fullmatch(r"/api/data/v/([a-f0-9]{24})/(.+)", path)
        if match:
            version, path = match[1], "/api/data/" + match[2]
        with self.server.pool.connection(timeout=5) as connection:
            with connection.transaction():
                connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                if path == "/api/health":
                    connection.execute("SELECT 1")
                    repo = Repository(connection)
                    return {"status": "ok", "datasetVersion": repo.version, "instanceId": getattr(self.server, "instance_id", None)}
                repo = Repository(connection, version)
                if standard is not None:
                    return dispatch(repo, path, standard)
                if path == "/api/status":
                    task = public_task_status(database_key=getattr(self.server, "database_key", None))
                    return {**repo.document("status.json"), **(task or {}), "datasetVersion": repo.version}
                if path.startswith("/api/data/"):
                    return repo.data(path.removeprefix("/api/data/"))
                if path in ("/api/search", "/api/export"):
                    try:
                        level = int(get("level", "0"))
                    except ValueError:
                        raise ApiError(400, "层级必须为整数") from None
                    if get("history", "1") not in ("0", "1"):
                        raise ApiError(400, "历史筛选无效")
                    history = get("history", "1") == "1"
                    if path == "/api/search":
                        return repo.search(get("q").strip(), get("province"), level, history)
                    return repo.subtree(level, get("code"), history)
                raise ApiError(404, "接口不存在")

    def do_GET(self):
        self.response_started = False
        export_slot = None
        url = urlsplit(self.path)
        path = unquote(url.path)
        if path.startswith("/api/regions"):
            path = path.removesuffix("/")
        try:
            if path.startswith("/api/"):
                if len(self.path) > 4096:
                    raise ApiError(400, "请求过长")
                if path == "/api/regions/export":
                    if not self.server.export_slots.acquire(blocking=False):
                        raise ApiError(429, "导出任务繁忙，请稍后重试")
                    export_slot = self.server.export_slots
                response = self.api(path, url.query)
                if isinstance(response, Download):
                    try:
                        return self.send_download(response)
                    finally:
                        response.file.close()
                if isinstance(response, AdminResponse):
                    return self.send_json(response.status, response.body, response.headers)
                return self.send_json(200, response)
            # 旧 out/data 即使仍存在也不可绕过数据库访问；仅开放页面和构建资源。
            if any(part in (".", "..") for part in path.split("/")):
                raise ApiError(404, "资源不存在")
            if path not in ("/", "/index.html", "/404.html", "/favicon.ico", "/icon.svg", "/admin", "/admin/", "/admin/index.html") and not path.startswith("/_next/"):
                raise ApiError(404, "资源不存在")
            target = (self.server.static_root / path.lstrip("/")).resolve()
            if not target.is_relative_to(self.server.static_root) or target.is_symlink():
                raise ApiError(404, "资源不存在")
            return super().do_HEAD() if self.command == "HEAD" else super().do_GET()
        except ApiError as error:
            if not self.response_started:
                self.send_json(error.status, {"error": error.message})
            else:
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            if not self.response_started:
                self.send_json(503, {"error": "数据库服务暂不可用，请检查后端配置、连接及数据导入状态"})
            else:
                self.close_connection = True
        finally:
            if export_slot:
                export_slot.release()

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        self.response_started = False
        try:
            url = urlsplit(self.path)
            path = unquote(url.path).removesuffix("/")
            if not path.startswith("/api/admin/"):
                raise ApiError(405, "该接口不接受写入请求")
            admin = getattr(self.server, "admin", None)
            if not admin:
                raise ApiError(503, "维护后台尚未启用，请联系部署管理员完成初始化")
            admin.origin(self.headers)
            if url.query:
                raise ApiError(400, "维护写入不接受查询参数")
            if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Type", "").split(";", 1)[0].lower() != "application/json":
                raise ApiError(400, "请使用 JSON 请求正文")
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,5}", length) or not 2 <= int(length) <= 16384:
                raise ApiError(400, "请求正文长度无效")
            self.connection.settimeout(10)
            def unique(pairs):
                value = {}
                for key, entry in pairs:
                    if key in value:
                        raise ValueError("重复字段")
                    value[key] = entry
                return value
            def invalid_constant(_value):
                raise ValueError("JSON 常量无效")
            try:
                body = json.loads(self.rfile.read(int(length)), object_pairs_hook=unique, parse_constant=invalid_constant)
            except (ValueError, UnicodeError, RecursionError):
                raise ApiError(400, "JSON 请求正文无效") from None
            if not isinstance(body, dict):
                raise ApiError(400, "请求正文必须为对象")
            result = admin.handle("POST", path, {}, self.headers, body, self.client_address[0])
            self.send_json(result.status, result.body, result.headers)
        except ApiError as error:
            self.send_json(error.status, {"error": error.message}, {"Retry-After": "900"} if error.status == 429 else None)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            if not self.response_started:
                self.send_json(503, {"error": "维护服务暂不可用，请检查初始化与维护连接权限"})

    def list_directory(self, _path):
        self.send_json(404, {"error": "资源不存在"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    args = parser.parse_args()
    config = load_config(args.config)
    from .admin_security import settings as admin_options
    from .admin_api import AdminAPI
    admin_settings = admin_options(config, args.config)
    admin = AdminAPI(admin_settings) if admin_settings else None
    pg, settings = config["postgres"], config["server"]
    static = (ROOT / settings["static_dir"]).resolve()
    if not (static / "index.html").is_file():
        raise ValueError("前端构建不存在，请先在 web/ 执行 npm run build")
    logging.getLogger("psycopg.pool").setLevel(logging.CRITICAL)
    try:
        with ConnectionPool(kwargs=connection_options(config), min_size=pg.getint("pool_min"),
                            max_size=pg.getint("pool_max"), open=True, timeout=5) as pool:
            pool.wait(timeout=10)
            with Server((settings["host"], settings.getint("port")), partial(Handler, directory=str(static)),
                        pool, settings.getint("max_requests")) as server:
                server.static_root = static
                server.instance_id = os.environ.get("DIVISIONS_SERVICE_ID")
                server.database_key = database_key(config)
                server.admin = admin
                print(f"行政区划服务已启动，端口 {settings.getint('port')}（Ctrl+C 停止）", flush=True)
                server.serve_forever()
    finally:
        if admin:
            admin.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception:
        raise SystemExit("后端启动失败：请检查配置文件、前端构建和 PostgreSQL；未输出连接凭据。") from None
