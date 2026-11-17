"""项目 schema 的一致性逻辑备份；恢复仅允许空的项目 schema。"""
import hashlib
import json
import os
import re
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from .config import ROOT, connection_options, database_key

TABLES = {
    "datasets": "version,checksum,meta,imported_at",
    "regions": "version,level,code,name,parent_level,parent_code,province_code,lineage,legacy_path,payload",
    "documents": "version,path,body",
    "current_dataset": "singleton,version",
}
FORMAT = "china-divisions-backup-v1"


def backup_database(config, output=None, root=ROOT):
    import psycopg
    now = datetime.now(timezone.utc)
    output = Path(output) if output else Path(root) / "data/backups" / f"divisions-{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.zip"
    if output.exists():
        raise ValueError("备份文件已经存在，不覆盖已有备份")
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pending = output.with_name(output.name + ".tmp")
    created = False
    manifest = {"format": FORMAT, "createdAt": now.isoformat(), "databaseKey": database_key(config), "tables": {}}
    try:
        options = connection_options(config)
        # 完整数据 COPY 是批处理，不沿用交互查询的 30 秒超时。
        options["options"] = "-c statement_timeout=0 -c lock_timeout=10000"
        with psycopg.connect(**options) as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            manifest["postgresVersion"] = db.info.server_version
            manifest["versions"] = [row[0] for row in db.execute("SELECT version FROM divisions.datasets ORDER BY version")]
            manifest["currentVersion"] = db.execute("SELECT version FROM divisions.current_dataset").fetchone()[0]
            with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                created = True
                with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                    for table, columns in TABLES.items():
                        digest = hashlib.sha256()
                        count = db.execute(f"SELECT count(*) FROM divisions.{table}").fetchone()[0]
                        with archive.open(table + ".csv", "w", force_zip64=True) as destination:
                            with db.cursor().copy(f"COPY (SELECT {columns} FROM divisions.{table}) TO STDOUT WITH (FORMAT CSV, NULL '\\N')") as copy:
                                for block in copy:
                                    data = bytes(block)
                                    digest.update(data)
                                    destination.write(data)
                        manifest["tables"][table] = {"count": count, "sha256": digest.hexdigest()}
                    archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        # 不替换同名文件：发布时仍检查，避免并发写入覆盖另一个备份。
        os.link(pending, output)
        return output, manifest
    finally:
        if created:
            pending.unlink(missing_ok=True)


def validate_archive(path):
    with zipfile.ZipFile(path) as archive:
        expected = {"manifest.json", *(table + ".csv" for table in TABLES)}
        if set(archive.namelist()) != expected or len(archive.namelist()) != len(expected):
            raise ValueError("备份文件列表无效")
        if archive.getinfo("manifest.json").file_size > 1024 * 1024:
            raise ValueError("备份清单过大")
        manifest = json.loads(archive.read("manifest.json"))
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT or not isinstance(manifest.get("tables"), dict) or set(manifest["tables"]) != set(TABLES):
            raise ValueError("不支持的备份格式")
        if not isinstance(manifest.get("createdAt"), str) or datetime.fromisoformat(manifest["createdAt"]).tzinfo is None:
            raise ValueError("备份创建时间无效")
        if not isinstance(manifest.get("currentVersion"), str) or not re.fullmatch(r"[a-f0-9]{24}", manifest["currentVersion"]):
            raise ValueError("备份数据版本无效")
        for table in TABLES:
            info = manifest["tables"][table]
            if not isinstance(info, dict) or type(info.get("count")) is not int or info["count"] < 0:
                raise ValueError("备份数量无效")
            digest = hashlib.sha256()
            with archive.open(table + ".csv") as stream:
                while block := stream.read(1024 * 1024):
                    digest.update(block)
            if digest.hexdigest() != info.get("sha256"):
                raise ValueError("备份校验和不一致")
        return manifest


def restore_database(config, path):
    import psycopg
    manifest = validate_archive(path)
    options = connection_options(config)
    options["options"] = "-c statement_timeout=0 -c lock_timeout=10000"
    with psycopg.connect(**options) as db:
        if not db.execute("SELECT pg_try_advisory_xact_lock(734219861)").fetchone()[0]:
            raise RuntimeError("另一个数据库导入正在运行")
        # 从不删除或覆盖目标已有数据，也不触及其他 schema。
        for table in TABLES:
            if db.execute("SELECT to_regclass(%s)", (f"divisions.{table}",)).fetchone()[0]:
                if db.execute(f"SELECT EXISTS(SELECT 1 FROM divisions.{table})").fetchone()[0]:
                    raise ValueError("目标项目 schema 非空，请恢复到独立空数据库")
        db.execute((ROOT / "database/schema.sql").read_text(encoding="utf-8"))
        with zipfile.ZipFile(path) as archive:
            for table, columns in TABLES.items():
                with archive.open(table + ".csv") as source:
                    with db.cursor().copy(f"COPY divisions.{table} ({columns}) FROM STDIN WITH (FORMAT CSV, NULL '\\N')") as copy:
                        while block := source.read(1024 * 1024):
                            copy.write(block)
                count = db.execute(f"SELECT count(*) FROM divisions.{table}").fetchone()[0]
                if count != manifest["tables"][table]["count"]:
                    raise ValueError("恢复后的记录数量不一致")
        version = db.execute("SELECT version FROM divisions.current_dataset").fetchone()
        if not version or version[0] != manifest["currentVersion"]:
            raise ValueError("恢复后的当前版本不一致")
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")
    return manifest


def prune_backups(folder, keep, target_key=None):
    if keep < 1:
        raise ValueError("至少保留一份备份")
    owned = []
    for path in Path(folder).glob("divisions-*.zip"):
        if path.is_symlink() or not re.fullmatch(r"divisions-\d{8}-\d{6}-[a-f0-9]{8}\.zip", path.name):
            continue
        try:
            manifest = validate_archive(path)
            if target_key is not None and manifest.get("databaseKey") != target_key:
                continue
            owned.append((datetime.fromisoformat(manifest["createdAt"]), path))
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            continue
    removed = []
    for _, path in sorted(owned, reverse=True)[keep:]:
        path.unlink()
        removed.append(path.name)
    return removed
