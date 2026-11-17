"""维护工具的隔离回归；不修改实际服务、crontab 或业务数据库。"""
import configparser
import json
import os
import tempfile
import unittest
import uuid
import zipfile
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from backend.config import ROOT, connection_options, load_config
from backend.operations import BusyError, FileLock, Task, public_task_status, task_status
from backend.backup import backup_database, restore_database, validate_archive, prune_backups
from backend.maintenance import database_lock, execute


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="divisions-ops-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_lock_and_task_state_transitions_and_no_private_details(self):
        with Task("refresh", self.root) as task:
            task.update("validate", processedRows=20)
            self.assertEqual(task_status(self.root)["status"], "running")
            with self.assertRaises(BusyError):
                with Task("backup", self.root):
                    pass
            public = public_task_status(self.root)
            self.assertEqual(public["stage"], "validate")
            self.assertNotIn("reason", public)
        final = task_status(self.root)
        self.assertEqual(final["status"], "succeeded")
        self.assertTrue(final["lastSuccessAt"])
        with self.assertRaises(RuntimeError):
            with Task("import-sql", self.root):
                raise RuntimeError("sensitive connection value")
        final = task_status(self.root)
        self.assertEqual(final["status"], "failed")
        self.assertNotIn("sensitive", json.dumps(final))
        self.assertEqual(final["lastSuccessAt"], task.value["lastSuccessAt"])

    def test_interrupted_job_and_invalid_task_id(self):
        with Task("refresh", self.root) as task:
            value = task.value.copy()
        from backend.operations import private_write
        private_write(self.root / "data/runtime/latest-task.json", value)
        self.assertEqual(task_status(self.root)["status"], "interrupted")
        with self.assertRaises(ValueError):
            task_status(self.root, "../../config/backend.ini")

    def test_public_tasks_do_not_mix_source_and_restore_databases(self):
        with Task("backup", self.root, database_key="a" * 24):
            pass
        with Task("restore", self.root, database_key="b" * 24):
            pass
        self.assertEqual(public_task_status(self.root, "a" * 24)["action"], "backup")
        self.assertEqual(public_task_status(self.root, "b" * 24)["action"], "restore")
        self.assertIsNone(public_task_status(self.root, "c" * 24))

    def test_refresh_skip_never_claims_success_or_launches_import(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        raw = self.root / "data/raw"
        raw.mkdir(parents=True)
        (raw / "last_refresh.json").write_text('{"status":"skipped"}')
        (scripts / "refresh.sh").write_text("#!/bin/bash\necho 'not ready'\n")
        with Task("refresh", self.root) as task:
            self.assertFalse(task.run_refresh())
        self.assertEqual(task_status(self.root)["status"], "skipped")

    def test_log_redacts_password_and_failure_releases_lock(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        (scripts / "refresh.sh").write_text("#!/bin/bash\necho 'example-secret-value'\nexit 1\n")
        with self.assertRaises(RuntimeError):
            with Task("refresh", self.root) as task:
                task.run_refresh(secrets=("example-secret-value",))
        log = next((self.root / "data/runtime/jobs").glob("*.log")).read_text()
        self.assertNotIn("example-secret-value", log)
        self.assertIn("[redacted]", log)
        with FileLock(self.root / "data/runtime/maintenance.lock"):
            pass

    def test_offline_export_creates_matching_manifest(self):
        from backend_fixture import build_fixture
        source, output = self.root / "source", self.root / "data.sql"
        count = build_fixture(source)
        execute(Namespace(command="export-sql", source=source, output=output), root=self.root)
        manifest = json.loads(output.with_suffix(".manifest.json").read_text())
        import hashlib
        self.assertEqual(manifest["records"], count)
        self.assertEqual(manifest["sqlSha256"], hashlib.sha256(output.read_bytes()).hexdigest())
        self.assertEqual(task_status(self.root)["status"], "succeeded")

    def test_schedule_quotes_paths_and_preserves_other_jobs(self):
        from backend.schedule import block, update
        cfg = self.root / "configuration's %.ini"
        cfg.write_text((ROOT / "config/backend.example.ini").read_text())
        tools = {name: "/usr/bin/" + name for name in ("bash", "curl", "rsync", "node", "npm")}
        with patch("backend.schedule.shutil.which", side_effect=lambda name: tools.get(name)):
            text = block(cfg, root=self.root)
        self.assertIn("-m backend.manage --config", text)
        self.assertIn("\\%", text)
        self.assertNotIn("scripts/refresh.sh", text)
        from scripts.schedule import BEGIN, END
        existing = f"# unrelated\n1 1 * * * other\n{BEGIN}\nold\n{END}\n"
        with patch("backend.schedule.read_crontab", return_value=existing), patch("backend.schedule.block", return_value=text), patch("backend.schedule.subprocess.run") as run:
            preview = update("install", cfg, dry_run=True, root=self.root)
            run.assert_not_called()
            self.assertIn("1 1 * * * other", preview)
            self.assertNotIn("\nold\n", preview)
            self.assertEqual(preview.count(BEGIN), 1)

    def test_service_refuses_to_stop_foreign_instance(self):
        from backend.service import stop
        cfg = self.root / "config.ini"
        cfg.write_text((ROOT / "config/backend.example.ini").read_text())
        with patch("backend.service.status", return_value={"status": "external"}), patch("backend.service.os.kill") as kill:
            with self.assertRaises(RuntimeError):
                stop(cfg, self.root)
            kill.assert_not_called()

    def test_doctor_reports_configuration_errors_without_values(self):
        from backend.doctor import diagnose
        cfg = self.root / "bad.ini"
        cfg.write_text("[postgres]\npassword=example-secret-value\n")
        checks = diagnose(cfg, root=self.root)
        self.assertTrue(any(not row["ok"] for row in checks))
        self.assertNotIn("example-secret-value", json.dumps(checks))

    def test_runtime_and_import_users_share_database_scope(self):
        from backend.config import database_key
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(ROOT / "config/backend.example.ini")
        first = database_key(cfg)
        cfg["postgres"]["user"] = "different_import_user"
        self.assertEqual(database_key(cfg), first)
        cfg["postgres"]["dbname"] = "another_database"
        self.assertNotEqual(database_key(cfg), first)


@unittest.skipUnless(os.environ.get("DIVISIONS_TEST_CONFIG"), "未指定隔离 PostgreSQL 测试库")
class BackupIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from backend_fixture import build_fixture
        from backend.manage import generate_sql, import_sql
        cls.config = load_config(os.environ["DIVISIONS_TEST_CONFIG"])
        if not cls.config["postgres"]["dbname"].endswith("_test"):
            raise ValueError("仅允许隔离测试数据库")
        cls.temp = tempfile.TemporaryDirectory(prefix="divisions-backup-test-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        build_fixture(cls.root / "source")
        generate_sql(cls.root / "source", cls.root / "data.sql")
        import_sql(cls.config, cls.root / "data.sql")

    def test_backup_manifest_and_tamper_detection(self):
        output, manifest = backup_database(self.config, root=self.root)
        self.assertEqual(validate_archive(output), manifest)
        self.assertEqual(manifest["tables"]["regions"]["count"], 272)
        with self.assertRaises(ValueError):
            backup_database(self.config, output)
        bad = self.root / "bad.zip"
        with zipfile.ZipFile(output) as source, zipfile.ZipFile(bad, "w") as target:
            for name in source.namelist():
                target.writestr(name, source.read(name) + (b"tampered" if name == "regions.csv" else b""))
        with self.assertRaises(ValueError):
            validate_archive(bad)

    def test_restore_refuses_populated_database(self):
        output, _ = backup_database(self.config, root=self.root)
        with self.assertRaises(ValueError):
            restore_database(self.config, output)

    def test_existing_pending_backup_is_not_removed(self):
        output = self.root / "pending-protected.zip"
        pending = output.with_name(output.name + ".tmp")
        pending.write_text("existing unrelated contents")
        with self.assertRaises(FileExistsError):
            backup_database(self.config, output)
        self.assertEqual(pending.read_text(), "existing unrelated contents")

    def test_restore_to_empty_database_and_foreign_keys(self):
        import psycopg
        from psycopg import sql
        options = connection_options(self.config)
        with psycopg.connect(**options, autocommit=True) as admin:
            allowed = admin.execute("SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname=current_user").fetchone()[0]
            if not allowed:
                self.skipTest("隔离测试账号没有 CREATEDB 权限")
            name = "divisions_restore_" + uuid.uuid4().hex[:12] + "_test"
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            try:
                target = configparser.ConfigParser(interpolation=None)
                for section in self.config.sections():
                    target[section] = dict(self.config[section])
                target["postgres"]["dbname"] = name
                output, manifest = backup_database(self.config, root=self.root)
                bad = self.root / "wrong-count.zip"
                with zipfile.ZipFile(output) as source, zipfile.ZipFile(bad, "w") as archive:
                    for entry in source.namelist():
                        body = source.read(entry)
                        if entry == "manifest.json":
                            changed = json.loads(body)
                            changed["tables"]["regions"]["count"] += 1
                            body = json.dumps(changed).encode()
                        archive.writestr(entry, body)
                with self.assertRaises(ValueError):
                    restore_database(target, bad)
                with psycopg.connect(**connection_options(target)) as db:
                    self.assertIsNone(db.execute("SELECT to_regclass('divisions.regions')").fetchone()[0])
                restore_database(target, output)
                with psycopg.connect(**connection_options(target)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM divisions.regions").fetchone()[0], manifest["tables"]["regions"]["count"])
                    self.assertEqual(db.execute("SELECT version FROM divisions.current_dataset").fetchone()[0], manifest["currentVersion"])
                    self.assertTrue(db.execute("SELECT bool_and(convalidated) FROM pg_constraint WHERE conrelid='divisions.regions'::regclass").fetchone()[0])
            finally:
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))

    def test_database_lock_prevents_concurrent_hosts(self):
        with database_lock(self.config):
            with self.assertRaises(BusyError):
                with database_lock(self.config):
                    pass

    def test_retention_preserves_unrelated_files(self):
        folder = self.root / "retention"
        for _ in range(3):
            backup_database(self.config, root=folder)
        backups = folder / "data/backups"
        unrelated = backups / "notes.zip"
        unrelated.write_text("unrelated")
        malformed = backups / "divisions-20000101-000000-00000000.zip"
        with zipfile.ZipFile(malformed, "w") as archive:
            archive.writestr("manifest.json", "null")
            for table in ("datasets", "regions", "documents", "current_dataset"):
                archive.writestr(table + ".csv", "")
        removed = prune_backups(backups, 1)
        self.assertEqual(len(removed), 2)
        self.assertTrue(unrelated.exists())
        self.assertTrue(malformed.exists())

    def test_managed_service_start_idempotent_stop_and_health(self):
        import socket
        from backend import service
        from backend.doctor import read_endpoint
        with tempfile.TemporaryDirectory(prefix="divisions-service-test-") as task_dir:
            root = Path(task_dir)
            config = configparser.ConfigParser(interpolation=None)
            for section in self.config.sections():
                config[section] = dict(self.config[section])
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            static = root / "static"
            static.mkdir()
            (static / "index.html").write_text("isolated test")
            config["server"].update(host="127.0.0.1", port=str(port), static_dir=str(static))
            path = root / "config.ini"
            with path.open("w") as stream:
                config.write(stream)
            # 子进程从仓库根目录加载模块；运行时记录使用临时配置的独立标识。
            result = service.start(path)
            try:
                self.assertEqual(result["status"], "running")
                self.assertEqual(service.start(path)["pid"], result["pid"])
                self.assertEqual(read_endpoint(config, "/api/health")["status"], "ok")
                self.assertEqual(read_endpoint(config, "/api/live")["status"], "alive")
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    config["server"]["port"] = str(sock.getsockname()[1])
                with path.open("w") as stream:
                    config.write(stream)
                self.assertTrue(service.status(path)["configurationChanged"])
                with self.assertRaises(RuntimeError):
                    service.start(path)
                # 即使配置端口已变，也必须停止原监听地址的实例。
                self.assertEqual(service.stop(path)["status"], "stopped")
                self.assertEqual(service.start(path)["status"], "running")
                self.assertEqual(read_endpoint(config, "/api/health")["status"], "ok")
            finally:
                service.stop(path)
                service.identity(path).unlink(missing_ok=True)
                service.identity(path).with_suffix(".lock").unlink(missing_ok=True)
                service.identity(path).with_suffix(".log").unlink(missing_ok=True)

    def test_backup_retention_is_scoped_to_target_database(self):
        from backend.config import database_key
        folder = self.root / "scoped-backups"
        original, _ = backup_database(self.config, root=folder)
        backup_database(self.config, root=folder)
        def copy_manifest(name, key):
            path = original.parent / name
            with zipfile.ZipFile(original) as source, zipfile.ZipFile(path, "w") as destination:
                for entry in source.namelist():
                    data = source.read(entry)
                    if entry == "manifest.json":
                        manifest = json.loads(data)
                        if key is None:
                            manifest.pop("databaseKey", None)
                        else:
                            manifest["databaseKey"] = key
                        data = json.dumps(manifest).encode()
                    destination.writestr(entry, data)
            return path
        legacy = copy_manifest("divisions-20000101-000000-11111111.zip", None)
        other = copy_manifest("divisions-20000101-000000-22222222.zip", "f" * 24)
        removed = prune_backups(original.parent, 1, database_key(self.config))
        self.assertEqual(len(removed), 1)
        self.assertTrue(legacy.exists() and other.exists())
