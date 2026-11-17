"""维护后台的隔离数据库测试，不使用实际管理员或输出凭据。"""
import configparser
import http.cookiejar
import json
import os
import secrets
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from functools import partial
from pathlib import Path
from unittest.mock import patch

from backend.admin_security import password_hash, password_matches, ROLES, settings
from backend.config import ROOT, connection_options, load_config
from backend.repository import ApiError


class AdminSecurityTests(unittest.TestCase):
    def test_password_hashes_are_salted_and_checked(self):
        value = secrets.token_urlsafe(24)
        first, second = password_hash(value), password_hash(value)
        self.assertTrue(first != second)
        self.assertTrue(password_matches(value, first))
        self.assertFalse(password_matches(value + "x", first))
        self.assertFalse(password_matches(value, "invalid"))
        self.assertFalse(value in first)
        with self.assertRaises(ApiError):
            password_hash("short")

    def test_role_permissions_are_server_defined(self):
        self.assertFalse("users.manage" in ROLES["viewer"]["permissions"])
        self.assertFalse("patches.review" in ROLES["editor"]["permissions"])
        self.assertTrue("patches.review" in ROLES["operator"]["permissions"])


@unittest.skipUnless(os.environ.get("DIVISIONS_TEST_CONFIG"), "未指定隔离 PostgreSQL 测试库")
class AdminIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg_pool import ConnectionPool
        from backend.admin_api import AdminAPI
        from backend.admin_cli import migrate
        from backend.server import Handler, Server
        from backend.manage import generate_sql, import_sql
        from backend_fixture import build_fixture
        cls.config = load_config(os.environ["DIVISIONS_TEST_CONFIG"])
        if not cls.config["postgres"]["dbname"].endswith("_test"):
            raise ValueError("只能在隔离测试库运行")
        cls.connect = staticmethod(lambda: psycopg.connect(**connection_options(cls.config)))
        migrate(cls.config)
        cls.temp = tempfile.TemporaryDirectory(prefix="divisions-admin-tests-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        build_fixture(cls.root / "web/public/data")
        seed = cls.root / "database/data.sql"
        generate_sql(cls.root / "web/public/data", seed)
        import_sql(cls.config, seed)
        cls.passwords = {role: secrets.token_urlsafe(24) for role in ROLES}
        cls.hashes = {role: password_hash(value) for role, value in cls.passwords.items()}
        cls.pool = ConnectionPool(kwargs=connection_options(cls.config), min_size=1, max_size=4, open=True)
        cls.addClassCleanup(cls.pool.close)
        cls.server = Server(("127.0.0.1", 0), partial(Handler, directory=str(ROOT / "web/out")), cls.pool, 8)
        cls.server.static_root = (ROOT / "web/out").resolve()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        public = configparser.ConfigParser(interpolation=None)
        for section in cls.config.sections():
            public[section] = dict(cls.config[section])
        cls.write_path = cls.root / "maintenance.ini"
        with cls.write_path.open("w") as stream:
            cls.config.write(stream)
        public["admin"] = {"enabled": "true", "maintenance_config": str(cls.write_path), "public_origin": cls.base, "secure_cookie": "false", "session_minutes": "120"}
        cls.public_path = cls.root / "public.ini"
        with cls.public_path.open("w") as stream:
            public.write(stream)
        cls.options = settings(public, cls.public_path, cls.root)
        cls.admin = AdminAPI(cls.options, cls.root)
        cls.addClassCleanup(cls.admin.close)
        cls.server.admin = cls.admin
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.start()
        cls.addClassCleanup(cls.shutdown)

    @classmethod
    def shutdown(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)
        cls.server.server_close()

    def setUp(self):
        with self.connect() as db:
            db.execute("TRUNCATE divisions_admin.audit,divisions_admin.task_requests,divisions_admin.patches,divisions_admin.sessions,divisions_admin.login_limits,divisions_admin.users RESTART IDENTITY CASCADE")
            for role in ROLES:
                db.execute("INSERT INTO divisions_admin.users(username,display_name,password_hash,role) VALUES(%s,%s,%s,%s)", (role + "_user", ROLES[role]["label"], self.hashes[role], role))
        self.clients = {}
        self.csrf = {}

    def client(self, name):
        if name not in self.clients:
            jar = http.cookiejar.CookieJar()
            self.clients[name] = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
        return self.clients[name]

    def request(self, path, body=None, client="anonymous", expected=200, origin=True, csrf=True, raw=None):
        headers = {}
        data = None
        if body is not None or raw is not None:
            data = raw if raw is not None else json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
            if origin:
                headers["Origin"] = self.base if origin is True else origin
            if csrf and client in self.csrf:
                headers["X-CSRF-Token"] = self.csrf[client]
        request = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            response = self.client(client).open(request, timeout=15)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            self.assertEqual(response.status, expected)
            result = json.load(response)
            if expected >= 400:
                self.assertTrue("error" in result)
            return result, response.headers

    def login(self, role="admin"):
        result, headers = self.request("/api/admin/login", {"username": role + "_user", "password": self.passwords[role]}, client=role)
        self.csrf[role] = result["csrfToken"]
        return result, headers

    def test_login_cookie_session_logout_and_public_queries(self):
        self.request("/api/admin/session", expected=401)
        result, headers = self.login()
        cookie = headers.get("Set-Cookie", "")
        self.assertTrue("HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/api/admin" in cookie)
        session, _ = self.request("/api/admin/session", client="admin")
        self.assertTrue(session["user"]["role"] == "admin")
        self.assertFalse("password_hash" in json.dumps(session))
        self.request("/api/admin/logout", {}, client="admin")
        self.request("/api/admin/session", client="admin", expected=401)
        self.request("/api/regions")

    def test_https_cookie_uses_host_prefix(self):
        from dataclasses import replace
        previous = self.admin.settings
        try:
            self.admin.settings = replace(previous, secure=True)
            header = self.admin.cookie(secrets.token_urlsafe(32))
            self.assertTrue(header.startswith("__Host-divisions_admin="))
            self.assertTrue("Path=/;" in header and "Secure" in header and "HttpOnly" in header)
        finally:
            self.admin.settings = previous

    def test_forwarded_address_requires_explicit_proxy_trust(self):
        import ipaddress
        from dataclasses import replace
        headers = {"X-Forwarded-For": "203.0.113.10, 198.51.100.20"}
        self.assertEqual(self.admin.peer_address(headers, "127.0.0.1"), "127.0.0.1")
        previous = self.admin.settings
        try:
            self.admin.settings = replace(previous, trusted_proxies=(ipaddress.ip_network("127.0.0.1/32"),))
            self.assertEqual(self.admin.peer_address(headers, "127.0.0.1"), "198.51.100.20")
        finally:
            self.admin.settings = previous

    def test_user_creation_and_password_reset_do_not_return_credentials(self):
        self.login()
        fresh = secrets.token_urlsafe(24)
        result, _ = self.request("/api/admin/users", {"username": "additional_user", "displayName": "维护人员", "role": "viewer", "password": fresh}, client="admin", expected=201)
        self.assertFalse(fresh in json.dumps(result) or "password_hash" in json.dumps(result))
        user_id = result["user"]["id"]
        self.request(f"/api/admin/users/{user_id}/password", {"newPassword": secrets.token_urlsafe(24)}, client="admin")
        self.request("/api/admin/users", {"username": "additional_user", "displayName": "重复账号", "role": "viewer", "password": fresh}, client="admin", expected=409)

    def test_wrong_origin_missing_csrf_and_invalid_json(self):
        self.request("/api/admin/login", {"username": "admin_user", "password": self.passwords["admin"]}, origin=False, expected=403)
        self.request("/api/admin/login", {"username": "admin_user", "password": self.passwords["admin"]}, origin="http://untrusted.example", expected=403)
        self.login()
        self.request("/api/admin/logout", {}, client="admin", csrf=False, expected=403)
        self.request("/api/admin/logout", client="admin", raw=b'{"duplicate":1,"duplicate":2}', expected=400)
        self.request("/api/admin/logout", client="admin", raw=b'[]', expected=400)
        self.request("/api/regions", {}, client="admin", expected=405)

    def test_permissions_reject_direct_calls(self):
        self.login("viewer")
        self.request("/api/admin/overview", client="viewer")
        self.request("/api/admin/users", client="viewer", expected=403)
        self.request("/api/admin/audit", client="viewer", expected=403)
        self.request("/api/admin/versions/activate", {"version": "a" * 24, "expectedVersion": "a" * 24}, client="viewer", expected=403)
        self.request("/api/admin/tasks", {"action": "backup", "requestId": uuid.uuid4().hex}, client="viewer", expected=403)
        self.request("/api/admin/patches", {}, client="viewer", expected=403)

    def test_expired_disabled_and_role_changed_sessions(self):
        self.login("viewer")
        with self.connect() as db:
            db.execute("UPDATE divisions_admin.sessions SET expires_at=now()-interval '1 minute'")
        self.request("/api/admin/session", client="viewer", expected=401)
        self.login("viewer")
        with self.connect() as db:
            db.execute("UPDATE divisions_admin.users SET active=false WHERE username='viewer_user'")
        self.request("/api/admin/session", client="viewer", expected=401)
        self.login("operator")
        self.login("admin")
        result, _ = self.request("/api/admin/users", client="admin")
        user = next(value for value in result["items"] if value["role"] == "operator")
        self.request(f"/api/admin/users/{user['id']}", {"displayName": user["displayName"], "role": "viewer", "active": True}, client="admin")
        self.request("/api/admin/session", client="operator", expected=401)

    def test_cannot_disable_last_administrator(self):
        result, _ = self.login()
        user = result["user"]
        self.request(f"/api/admin/users/{user['id']}", {"displayName": "管理员", "role": "viewer", "active": False}, client="admin", expected=409)
        self.request("/api/admin/session", client="admin")

    def test_login_limits_are_committed_and_do_not_grow_unbounded(self):
        for _ in range(10):
            self.request("/api/admin/login", {"username": "admin_user", "password": secrets.token_urlsafe(24)}, expected=401)
        _, headers = self.request("/api/admin/login", {"username": "another_user", "password": secrets.token_urlsafe(24)}, expected=429)
        self.assertEqual(headers["Retry-After"], "900")
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM divisions_admin.login_limits").fetchone()[0], 2)

    def test_password_change_revokes_all_sessions_and_secrets_are_not_audited(self):
        self.login()
        changed = secrets.token_urlsafe(24)
        self.request("/api/admin/account/password", {"currentPassword": self.passwords["admin"], "newPassword": changed}, client="admin")
        self.request("/api/admin/session", client="admin", expected=401)
        with self.connect() as db:
            content = str(db.execute("SELECT details FROM divisions_admin.audit").fetchall())
            self.assertFalse(changed in content or any(value in content for value in self.passwords.values()))

    def test_patch_creation_review_self_review_and_publication(self):
        from backend.admin_actions import publish_approved_patches
        self.login("admin")
        self.login("operator")
        body = {"code": "110101001001", "name": "已核实社区", "source": "https://example.com/notice", "reason": "公开材料更名", "effectiveDate": "2026-01-01", "expectedVersion": "a" * 24}
        created, _ = self.request("/api/admin/patches", body, client="admin", expected=201)
        patch_id = created["record"]["id"]
        decision = {"decision": "approved", "reason": "核实依据", "expectedVersion": "a" * 24}
        self.request(f"/api/admin/patches/{patch_id}/review", decision, client="admin", expected=409)
        self.request(f"/api/admin/patches/{patch_id}/review", decision, client="operator")
        self.request(f"/api/admin/patches/{patch_id}/review", decision, client="operator", expected=409)
        with self.connect() as db:
            publish_approved_patches(db, self.root)
        file = self.root / "data/patches" / f"{patch_id}.json"
        self.assertTrue(file.is_file())
        record = json.loads(file.read_text())
        self.assertEqual(record["status"], "approved")
        file.unlink()

    def test_patch_validation_and_stale_versions(self):
        self.login("editor")
        body = {"code": "110101001001", "name": "核实名称", "source": "https://example.com/notice?token=not-public", "reason": "依据", "effectiveDate": "2026-01-01", "expectedVersion": "a" * 24}
        self.request("/api/admin/patches", body, client="editor", expected=400)

        body.update(source="https://example.com/notice", expectedVersion="b" * 24)
        self.request("/api/admin/patches", body, client="editor", expected=409)
        body.update(expectedVersion="a" * 24, streetCode="419001001000")
        self.request("/api/admin/patches", body, client="editor", expected=400)

    def test_viewer_cannot_read_task_logs(self):
        self.login("viewer")
        self.request(f"/api/admin/tasks/{'a' * 32}/logs", client="viewer", expected=403)

    def test_task_idempotency_and_worker_permission_recheck(self):
        from backend.admin_worker import perform
        self.login("operator")
        request_id = uuid.uuid4().hex
        with patch("backend.admin_jobs.launch") as launch:
            body = {"action": "backup", "requestId": request_id}
            self.request("/api/admin/tasks", body, client="operator", expected=202)
            result, _ = self.request("/api/admin/tasks", body, client="operator", expected=202)
            self.assertTrue(result["reused"])
            self.assertEqual(launch.call_count, 1)
        with self.connect() as db:
            db.execute("UPDATE divisions_admin.users SET role='viewer' WHERE username='operator_user'")
        called = []
        perform(self.admin, request_id, executor=lambda *args, **kwargs: called.append(True))
        self.assertFalse(called)
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM divisions_admin.task_requests WHERE id=%s", (request_id,)).fetchone()[0], "cancelled")

    def test_worker_links_job_and_records_result(self):
        from backend.admin_worker import perform
        self.login("operator")
        request_id = uuid.uuid4().hex
        with patch("backend.admin_jobs.launch"):
            self.request("/api/admin/tasks", {"action": "backup", "requestId": request_id}, client="operator", expected=202)
        def execute(args, config, **kwargs):
            self.assertEqual(args.command, "backup")
            kwargs["on_start"]("c" * 32)
            kwargs["prepare"]()
            return {"status": "succeeded"}
        perform(self.admin, request_id, executor=execute)
        result, _ = self.request("/api/admin/tasks", client="operator")
        self.assertEqual(result["items"][0]["status"], "succeeded")
        self.assertEqual(result["items"][0]["taskId"], "c" * 32)

    def test_current_version_switch_guard_and_atomic_audit(self):
        self.login("operator")
        self.request("/api/admin/versions/activate", {"version": "a" * 24, "expectedVersion": "b" * 24}, client="operator", expected=409)
        result, _ = self.request("/api/admin/versions/activate", {"version": "a" * 24, "expectedVersion": "a" * 24}, client="operator")
        self.assertFalse(result["changed"])
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM divisions_admin.audit WHERE action='version.activate'").fetchone()[0], 1)

    def test_disabled_admin_feature_does_not_change_public_api(self):
        with patch.object(self.server, "admin", None):
            self.request("/api/admin/session", expected=503)
            self.request("/api/regions")

    def test_version_activation_and_audit_are_atomic(self):
        from psycopg.types.json import Jsonb
        from backend.maintenance import database_lock
        self.login("operator")
        beta = uuid.uuid4().hex[:24]
        with self.connect() as db:
            original = db.execute("SELECT meta FROM divisions.datasets WHERE version=%s", ("a" * 24,)).fetchone()[0]
            metadata = {**original, "datasetVersion": beta}
            db.execute("INSERT INTO divisions.datasets(version,checksum,meta) VALUES(%s,%s,%s)", (beta, "test", Jsonb(metadata)))
            db.execute("INSERT INTO divisions.regions SELECT %s,level,code,name,parent_level,parent_code,province_code,lineage,legacy_path,payload FROM divisions.regions WHERE version=%s", (beta, "a" * 24))
            for path, body in db.execute("SELECT path,body FROM divisions.documents WHERE version=%s", ("a" * 24,)).fetchall():
                if path == "meta.json":
                    body = metadata
                elif isinstance(body, dict) and "datasetVersion" in body:
                    body = {**body, "datasetVersion": beta}
                db.execute("INSERT INTO divisions.documents VALUES(%s,%s,%s)", (beta, path, Jsonb(body)))
        try:
            body = {"version": beta, "expectedVersion": "a" * 24}
            with database_lock(self.config):
                self.request("/api/admin/versions/activate", body, client="operator", expected=409)
            with patch("backend.admin_actions.audit", side_effect=RuntimeError("audit unavailable")):
                self.request("/api/admin/versions/activate", body, client="operator", expected=503)
            with self.connect() as db:
                self.assertEqual(db.execute("SELECT version FROM divisions.current_dataset").fetchone()[0], "a" * 24)
            self.request("/api/admin/versions/activate", body, client="operator")
            self.request("/api/admin/versions/activate", {"version": "a" * 24, "expectedVersion": "a" * 24}, client="operator", expected=409)
            self.request("/api/admin/versions/activate", {"version": "a" * 24, "expectedVersion": beta}, client="operator")
        finally:
            with self.connect() as db:
                db.execute("UPDATE divisions.current_dataset SET version=%s", ("a" * 24,))
                db.execute("DELETE FROM divisions.documents WHERE version=%s", (beta,))
                db.execute("DELETE FROM divisions.regions WHERE version=%s", (beta,))
                db.execute("DELETE FROM divisions.datasets WHERE version=%s", (beta,))
