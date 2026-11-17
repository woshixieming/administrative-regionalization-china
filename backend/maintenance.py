"""维护命令的统一入口；跨进程和跨主机防重入。"""
import hashlib
import subprocess
from contextlib import contextmanager
from pathlib import Path

from .config import ROOT, connection_options, database_key
from .operations import BusyError, FileLock, Task, private_write


@contextmanager
def database_lock(config):
    import psycopg
    options = connection_options(config)
    options["application_name"] = "china-divisions-maintenance"
    with psycopg.connect(**options, autocommit=True) as db:
        if not db.execute("SELECT pg_try_advisory_lock(734219862)").fetchone()[0]:
            raise BusyError("另一个数据库维护任务正在运行")
        try:
            yield
        finally:
            db.execute("SELECT pg_advisory_unlock(734219862)")


def export_manifest(path, count, source):
    from .dataset import read_json
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    meta = read_json(Path(source) / "meta.json")
    manifest = {"format": "china-divisions-sql-v1", "datasetVersion": meta["datasetVersion"], "records": count, "sqlSha256": digest.hexdigest()}
    try:
        revision = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
        dirty = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain"], capture_output=True, text=True, timeout=5)
        manifest.update(codeRevision=revision.stdout.strip() if revision.returncode == 0 else None,
                        workingTreeDirty=bool(dirty.stdout.strip()) if dirty.returncode == 0 else None)
    except (OSError, subprocess.TimeoutExpired):
        manifest.update(codeRevision=None, workingTreeDirty=None)
    manifest["schemaSha256"] = hashlib.sha256((ROOT / "database/schema.sql").read_bytes()).hexdigest()
    private_write(Path(path).with_suffix(".manifest.json"), manifest)
    return manifest


def execute(args, config=None, root=ROOT, on_start=None, prepare=None):
    from .manage import generate_sql, import_sql
    from .backup import backup_database, restore_database, prune_backups
    root = Path(root)
    with Task(args.command, root, database_key(config) if config else None) as task, FileLock(root / "data/.refresh.lock") as data_lock:
        if on_start:
            on_start(task.value["id"])
        if args.command == "export-sql":
            task.update("export")
            count = generate_sql(args.source, args.output)
            manifest = export_manifest(args.output, count, args.source)
            task.update(records=count, datasetVersion=manifest["datasetVersion"])
        else:
            with database_lock(config):
                if prepare:
                    prepare()
                if args.command == "refresh":
                    if not task.run_refresh(args.skip_fetch, secrets=(config["postgres"].get("password", ""),), lock_fd=data_lock.stream.fileno()):
                        return task.value
                    task.update("export")
                    source, output = root / "web/public/data", root / "database/data.sql"
                    count = generate_sql(source, output)
                    manifest = export_manifest(output, count, source)
                    task.update(records=count, datasetVersion=manifest["datasetVersion"])
                    import_sql(config, output, progress=task.update)
                elif args.command == "import-sql":
                    task.update("import")
                    import_sql(config, args.file, progress=task.update)
                elif args.command == "backup":
                    task.update("backup")
                    output, manifest = backup_database(config, args.output, root)
                    removed = prune_backups(output.parent, args.keep, database_key(config))
                    task.update(backupFile=output.name, datasetVersion=manifest["currentVersion"], removedBackups=removed)
                elif args.command == "restore":
                    task.update("restore")
                    manifest = restore_database(config, args.file)
                    task.update(datasetVersion=manifest["currentVersion"])
        return task.value
