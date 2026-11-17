"""维护接口入口。所有写入要求登录、服务端权限、同源和 CSRF。"""
import re

from .admin_auth import AdminAuth, AdminResponse, audit, current_user
from .admin_security import ROLES, password_hash, password_matches, permission, token_hash
from .admin_actions import fields, create_user, update_user, reset_password, activate_version, create_patch, review_patch
from . import admin_read
from .repository import ApiError
from .operations import BusyError


class AdminAPI(AdminAuth):
    @staticmethod
    def operation_name(path):
        for prefix, name in (("/api/admin/versions", "version.activate"), ("/api/admin/patches", "patch.maintenance"),
                             ("/api/admin/users", "user.maintenance"), ("/api/admin/tasks", "task.maintenance"),
                             ("/api/admin/account/password", "auth.password_change"), ("/api/admin/audit", "audit.read")):
            if path.startswith(prefix):
                return name
        return "admin.request"

    def handle(self, method, path, params, headers, body=None, peer="unknown"):
        if method not in ("GET", "POST"):
            raise ApiError(405, "维护接口方法不支持")
        if method == "POST":
            self.origin(headers)
            if params:
                raise ApiError(400, "维护写入不接受查询参数")
        if path == "/api/admin/login" and method == "POST":
            fields(body, {"username", "password"}, {"username", "password"})
            return self.login(body, self.peer_address(headers, peer))
        actor = None
        try:
            with self.connection(read_only=method == "GET") as db:
                actor, token = self.authenticate(db, headers)
                if method == "POST":
                    self.check_csrf(token, headers)
                if method == "GET":
                    return AdminResponse(self.read(db, actor, token, path, params))
                result = self.write(db, actor, token, path, body)
            # 调度进程只能在请求事务提交后启动，防止 worker 读不到任务记录。
            if result.body.get("launchRequest"):
                from .admin_jobs import launch
                request_id = result.body.pop("launchRequest")
                try:
                    launch(self.settings, request_id, self.root)
                except Exception:
                    with self.connection() as db:
                        db.execute("UPDATE divisions_admin.task_requests SET status='failed',reason='维护进程启动失败',finished_at=now() WHERE id=%s", (request_id,))
                        audit(db, actor, "task.launch_failed", request_id, result="failed")
                    raise ApiError(503, "维护进程启动失败，请查看任务记录") from None
            return result
        except (ApiError, BusyError) as error:
            if actor:
                with self.connection() as db:
                    audit(db, actor, "operation.denied" if getattr(error, "status", 409) in (401, 403) else "operation.failed",
                          target=self.operation_name(path), result="denied" if getattr(error, "status", 409) in (401, 403) else "failed", details={"httpStatus": getattr(error, "status", 409)})
            if isinstance(error, BusyError):
                raise ApiError(409, "已有维护任务运行，请稍后重试") from None
            raise

    def read(self, db, actor, token, path, params):
        if path == "/api/admin/session":
            if params:
                raise ApiError(400, "会话接口不接受查询参数")
            from .admin_security import csrf_token
            return {"user": actor, "csrfToken": csrf_token(token), "roles": [{"code": key, "label": role["label"], "permissions": sorted(role["permissions"])} for key, role in ROLES.items()]}
        routes = {
            "/api/admin/overview": ("versions.read", lambda: admin_read.overview(db)),
            "/api/admin/versions": ("versions.read", lambda: admin_read.versions(db, params)),
            "/api/admin/users": ("users.manage", lambda: admin_read.users(db, params)),
            "/api/admin/patches": ("patches.read", lambda: admin_read.patches(db, params)),
            "/api/admin/audit": ("audit.read", lambda: admin_read.audits(db, params)),
            "/api/admin/tasks": ("tasks.read", lambda: admin_read.tasks(db, params, self.root, self.settings.config)),
        }
        match = re.fullmatch(r"/api/admin/tasks/([a-f0-9]{32})/logs", path)
        if match:
            permission(actor, "tasks.logs")
            if params:
                raise ApiError(400, "日志接口不接受查询参数")
            return admin_read.logs(db, match[1], self.root, self.settings.config)
        if path not in routes:
            raise ApiError(404, "维护接口不存在")
        required, operation = routes[path]
        permission(actor, required)
        if path == "/api/admin/overview" and params:
            raise ApiError(400, "总览不接受查询参数")
        return operation()

    def write(self, db, actor, token, path, body):
        if path == "/api/admin/logout":
            fields(body, set())
            db.execute("DELETE FROM divisions_admin.sessions WHERE token_hash=%s", (token_hash(token),))
            audit(db, actor, "auth.logout")
            return AdminResponse({"loggedOut": True}, headers={"Set-Cookie": self.cookie("", clear=True)})
        if path == "/api/admin/account/password":
            fields(body, {"currentPassword", "newPassword"}, {"currentPassword", "newPassword"})
            row = db.execute("SELECT password_hash FROM divisions_admin.users WHERE id=%s FOR UPDATE", (actor["id"],)).fetchone()
            if not password_matches(body["currentPassword"], row[0]):
                raise ApiError(400, "当前密码不正确")
            digest = password_hash(body["newPassword"])
            db.execute("UPDATE divisions_admin.users SET password_hash=%s WHERE id=%s", (digest, actor["id"]))
            db.execute("DELETE FROM divisions_admin.sessions WHERE user_id=%s", (actor["id"],))
            audit(db, actor, "auth.password_changed")
            return AdminResponse({"loginRequired": True}, headers={"Set-Cookie": self.cookie("", clear=True)})
        if path == "/api/admin/users":
            permission(actor, "users.manage")
            return AdminResponse(create_user(db, actor, body), 201)
        match = re.fullmatch(r"/api/admin/users/([1-9][0-9]{0,9})(/password)?", path)
        if match:
            permission(actor, "users.manage")
            if match[2]:
                fields(body, {"newPassword"}, {"newPassword"})
                result = reset_password(db, actor, int(match[1]), body["newPassword"])
                if int(match[1]) == actor["id"]:
                    return AdminResponse({**result, "loginRequired": True}, headers={"Set-Cookie": self.cookie("", clear=True)})
                return AdminResponse(result)
            result = update_user(db, actor, int(match[1]), body)
            if int(match[1]) == actor["id"] and (not result["user"]["active"] or result["user"]["role"] != actor["role"]):
                return AdminResponse({**result, "loginRequired": True}, headers={"Set-Cookie": self.cookie("", clear=True)})
            return AdminResponse(result)
        if path == "/api/admin/versions/activate":
            permission(actor, "versions.activate")
            return AdminResponse(activate_version(db, actor, body, self.root))
        if path == "/api/admin/patches":
            permission(actor, "patches.create")
            return AdminResponse(create_patch(db, actor, body), 201)
        match = re.fullmatch(r"/api/admin/patches/([a-f0-9]{24})/review", path)
        if match:
            permission(actor, "patches.review")
            return AdminResponse(review_patch(db, actor, match[1], body))
        if path == "/api/admin/tasks":
            from .admin_jobs import request_task
            permission(actor, "tasks.run")
            return request_task(db, actor, body, self.root)
        raise ApiError(404, "维护接口不存在")
