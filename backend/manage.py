"""生成独立 SQL、导入 PostgreSQL，或刷新后发布数据库版本。"""
import argparse
import json
import csv
import hashlib
import sys
from pathlib import Path

from .config import DEFAULT_CONFIG, ROOT, load_config
from .dataset import checksum, documents, json_text, read_json, records

COLUMNS = "version,level,code,name,parent_level,parent_code,province_code,lineage,legacy_path,payload"


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def generate_sql(source, output):
    source, output = Path(source), Path(output)
    meta = read_json(source / "meta.json")
    digest = checksum(source)  # 写文件前校验完整性，避免留下可导入的残缺版本。
    actual_digest = hashlib.sha256()
    version = literal(meta["datasetVersion"])
    output.parent.mkdir(parents=True, exist_ok=True)
    pending = output.with_name(output.name + ".tmp")
    try:
        with pending.open("w", encoding="utf-8", newline="") as stream:
            stream.write("\\set ON_ERROR_STOP on\nSET client_encoding = 'UTF8';\nSET standard_conforming_strings = on;\nBEGIN;\n")
            stream.write("SELECT pg_advisory_xact_lock(734219861);\n")
            stream.write((ROOT / "database/schema.sql").read_text(encoding="utf-8"))
            stream.write(f"\nDO $$ BEGIN IF EXISTS (SELECT 1 FROM divisions.datasets WHERE version={version} AND checksum <> '{digest}') THEN RAISE EXCEPTION 'Immutable dataset conflict'; END IF; END $$;\n")
            stream.write(f"INSERT INTO divisions.datasets(version,checksum,meta) VALUES ({version},'{digest}',{literal(json_text(meta))}::jsonb) ON CONFLICT DO NOTHING;\n")
            stream.write("CREATE TEMP TABLE import_regions (LIKE divisions.regions) ON COMMIT DROP;\n")
            stream.write(f"COPY import_regions ({COLUMNS}) FROM STDIN WITH (FORMAT csv, NULL '\\N');\n")
            writer = csv.writer(stream, lineterminator="\n")
            count = 0
            for row in records(source):
                actual_digest.update((json_text(row) + "\n").encode())
                values = list(row)
                values[7] = "{" + ",".join(values[7]) + "}"
                values[8] = "true" if values[8] else "false"
                values[9] = json_text(values[9])
                writer.writerow(["\\N" if value is None else value for value in values])
                count += 1
            stream.write("\\.\n")
            # 相同版本可重复导入，但不会覆盖已有不可变记录。
            stream.write(f"INSERT INTO divisions.regions ({COLUMNS}) SELECT {COLUMNS} FROM import_regions ON CONFLICT DO NOTHING;\n")
            for path, body in documents(source):
                if path != "status.json":
                    actual_digest.update((path + "\n" + json_text(body) + "\n").encode())
                conflict = "DO UPDATE SET body=EXCLUDED.body" if path == "status.json" else "DO NOTHING"
                stream.write(f"INSERT INTO divisions.documents VALUES ({version},{literal(path)},{literal(json_text(body))}::jsonb) ON CONFLICT(version,path) {conflict};\n")
            if actual_digest.hexdigest() != digest:
                raise ValueError("生成 SQL 期间源数据发生变化，请等待刷新结束后重试")
            stream.write(f"DO $$ BEGIN IF (SELECT count(*) FROM divisions.regions WHERE version={version}) <> {count} THEN RAISE EXCEPTION 'Dataset count mismatch'; END IF; END $$;\n")
            stream.write("SET CONSTRAINTS ALL IMMEDIATE;\n")
            stream.write(f"INSERT INTO divisions.current_dataset(singleton,version) VALUES(true,{version}) ON CONFLICT(singleton) DO UPDATE SET version=EXCLUDED.version;\n")
            stream.write("COMMIT;\nANALYZE divisions.regions;\n")
        pending.replace(output)
    finally:
        pending.unlink(missing_ok=True)
    return count


def import_sql(config, path, progress=None):
    import psycopg
    from .config import connection_options
    try:
        manifest_path = Path(path).with_suffix(".manifest.json")
        if manifest_path.exists():
            manifest = read_json(manifest_path)
            digest = hashlib.sha256()
            with Path(path).open("rb") as source:
                while block := source.read(1024 * 1024):
                    digest.update(block)
            if manifest.get("format") != "china-divisions-sql-v1" or manifest.get("sqlSha256") != digest.hexdigest():
                raise ValueError("SQL 文件与清单不一致")
        # 读取本项目生成的单一 COPY 文件；不把 200+ MiB SQL 一次性装进内存。
        with Path(path).open(encoding="utf-8", newline="") as stream:
            if stream.readline() != "\\set ON_ERROR_STOP on\n":
                raise ValueError("仅支持 export-sql 生成的 SQL 文件")
            prefix = []
            for line in stream:
                if line.startswith("COPY import_regions ("):
                    copy_command = line
                    break
                prefix.append(line)
            else:
                raise ValueError("SQL 缺少 COPY 数据段")
            options = connection_options(config)
            # 导入包含建索引和全量 COPY，不能沿用查询接口的 30 秒限制。
            options["options"] = "-c statement_timeout=0 -c lock_timeout=10000"
            with psycopg.connect(**options, autocommit=True) as connection:
                connection.execute("".join(prefix))
                processed = 0
                with connection.cursor().copy(copy_command) as copy:
                    for line in stream:
                        if line == "\\.\n":
                            break
                        copy.write(line.encode("utf-8"))
                        processed += 1
                        if progress and processed % 10000 == 0:
                            progress("import", processedRows=processed)
                    else:
                        raise ValueError("SQL 数据段不完整")
                suffix = stream.read()
                if "COMMIT;" not in suffix:
                    raise ValueError("SQL 缺少事务提交")
                if progress:
                    progress("validate", processedRows=processed)
                connection.execute(suffix)
    except Exception as error:
        failure = RuntimeError("SQL 导入失败，请检查连接、权限及文件完整性；未提交的事务自动回滚")
        failure.sqlstate = getattr(error, "sqlstate", None)
        raise failure from None


def main():
    from .operations import task_status
    from .maintenance import execute
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export-sql", help="生成含建表及全量数据的 psql 导入文件")
    export.add_argument("--source", type=Path, default=ROOT / "web/public/data")
    export.add_argument("--output", type=Path, default=ROOT / "database/data.sql")
    restore = commands.add_parser("import-sql", help="使用 INI 配置流式导入本项目生成的 SQL")
    restore.add_argument("--file", type=Path, default=ROOT / "database/data.sql")
    refresh = commands.add_parser("refresh", help="刷新文件数据，校验后导入 PostgreSQL")
    refresh.add_argument("--skip-fetch", action="store_true")
    doctor = commands.add_parser("doctor", help="只读检查环境、配置、数据库和端口")
    doctor.add_argument("--maintenance", action="store_true", help="同时检查刷新工具和写入权限")
    service = commands.add_parser("service", help="管理本地后台服务")
    service.add_argument("action", choices=("start", "stop", "restart", "status"))
    status = commands.add_parser("task-status", help="查看维护任务结果，不显示凭据")
    status.add_argument("--id")
    backup = commands.add_parser("backup", help="一致性备份本项目 schema")
    backup.add_argument("--output", type=Path, help="指定不覆盖的 ZIP 文件路径")
    backup.add_argument("--keep", type=int, default=3, help="保留最近几份有效的自动命名备份")
    restore = commands.add_parser("restore", help="恢复到空的项目 schema，不覆盖已有数据")
    restore.add_argument("--file", type=Path, required=True)
    schedule = commands.add_parser("schedule", help="管理数据库版定时刷新")
    schedule.add_argument("action", choices=("install", "status", "remove"))
    schedule.add_argument("--schedule", default="0 3 15 * *")
    schedule.add_argument("--dry-run", action="store_true")
    admin = commands.add_parser("admin", help="维护后台迁移和账号初始化")
    admin_commands = admin.add_subparsers(dest="action", required=True)
    admin_commands.add_parser("migrate")
    create = admin_commands.add_parser("create-user")
    create.add_argument("--username", required=True)
    create.add_argument("--display-name")
    create.add_argument("--role", choices=("viewer", "editor", "operator", "admin"), default="admin")
    create.add_argument("--password-stdin", action="store_true")
    reset = admin_commands.add_parser("reset-password")
    reset.add_argument("--username", required=True)
    reset.add_argument("--password-stdin", action="store_true")
    args = parser.parse_args()
    if args.command == "admin":
        from .admin_cli import run
        run(load_config(args.config), args)
    elif args.command == "doctor":
        from .doctor import diagnose
        checks = diagnose(args.config, args.maintenance)
        print(json.dumps(checks, ensure_ascii=False, indent=2))
        if not all(check["ok"] for check in checks):
            raise SystemExit(1)
    elif args.command == "task-status":
        print(json.dumps(task_status(job_id=args.id), ensure_ascii=False, indent=2))
    elif args.command == "service":
        from . import service
        if args.action == "restart":
            service.stop(args.config)
            result = service.start(args.config)
        else:
            result = getattr(service, args.action)(args.config)
        print(json.dumps(result, ensure_ascii=False))
    elif args.command == "schedule":
        from .schedule import update
        print(update(args.action, args.config, args.schedule, args.dry_run))
    else:
        if args.command == "backup" and args.keep < 1:
            parser.error("--keep 必须至少为 1")
        result = execute(args, None if args.command == "export-sql" else load_config(args.config))
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    import signal
    from .operations import BusyError
    from .repository import ApiError
    def cancel(_signal, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, cancel)
    try:
        main()
    except BusyError:
        print("已有维护或服务管理操作运行，本次未执行。", file=sys.stderr)
        sys.exit(3)
    except KeyboardInterrupt:
        print("操作已取消。", file=sys.stderr)
        sys.exit(130)
    except ApiError as error:
        print(error.message, file=sys.stderr)
        sys.exit(1)
    except Exception:
        print("操作失败：请检查配置、源数据完整性、后端依赖及数据库权限；未输出连接凭据。", file=sys.stderr)
        sys.exit(1)
