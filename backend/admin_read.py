"""后台分页读取，不返回密码摘要、会话值或配置路径。"""

from .admin_auth import user_record
from .config import database_key
from .operations import task_status, read_json
from .regions import Parameters
from .repository import ApiError


def page(values):
    return Parameters(values, {"page", "pageSize"}).pagination()


def paginated(db, table, columns, order, values, convert, where="true", params=()):
    number, size = page(values)
    total = db.execute(f"SELECT count(*) FROM divisions_admin.{table} WHERE {where}", params).fetchone()[0]
    rows = db.execute(f"SELECT {columns} FROM divisions_admin.{table} WHERE {where} ORDER BY {order} LIMIT %s OFFSET %s", (*params, size, (number - 1) * size)).fetchall()
    return {"items": [convert(row) for row in rows], "total": total, "page": number, "pageSize": size, "hasMore": number * size < total}


def versions(db, values):
    number, size = page(values)
    if not db.execute("SELECT to_regclass('divisions.datasets')").fetchone()[0]:
        return {"items": [], "total": 0, "page": number, "pageSize": size, "hasMore": False, "currentVersion": None}
    current = db.execute("SELECT version FROM divisions.current_dataset").fetchone()
    rows = db.execute("SELECT version,meta,imported_at FROM divisions.datasets ORDER BY imported_at DESC,version LIMIT %s OFFSET %s", (size, (number - 1) * size)).fetchall()
    total = db.execute("SELECT count(*) FROM divisions.datasets").fetchone()[0]
    return {"items": [{"version": row[0], "generatedAt": row[1].get("generatedAt"), "importedAt": row[2].isoformat(), "levels": row[1].get("levels", {}), "current": bool(current and row[0] == current[0])} for row in rows],
            "currentVersion": current[0] if current else None, "total": total, "page": number, "pageSize": size, "hasMore": number * size < total}


def overview(db):
    version = versions(db, {"pageSize": ["1"]})
    current = None
    if version["currentVersion"]:
        current = db.execute("SELECT meta FROM divisions.datasets WHERE version=%s", (version["currentVersion"],)).fetchone()[0]
    return {"currentVersion": version["currentVersion"], "meta": current, "versions": version["total"],
            "draftPatches": db.execute("SELECT count(*) FROM divisions_admin.patches WHERE status='draft'").fetchone()[0],
            "runningTasks": db.execute("SELECT count(*) FROM divisions_admin.task_requests WHERE status IN ('queued','running')").fetchone()[0]}


def users(db, values):
    return paginated(db, "users", "id,username,display_name,role,active", "id", values, user_record)


def patches(db, values):
    result = paginated(db, "patches", "id,record,status,created_by,reviewed_by,created_at,reviewed_at", "created_at DESC,id", values,
                     lambda row: {"id": row[0], "record": row[1], "status": row[2], "createdById": row[3], "reviewedById": row[4],
                                  "createdAt": row[5].isoformat(), "reviewedAt": row[6].isoformat() if row[6] else None})
    from .repository import Repository
    try:
        ledger = Repository(db).document("patches.json")
        applied = {row["id"] for row in ledger.get("records", []) if row.get("applied")}
    except ApiError:
        applied = set()
    for row in result["items"]:
        row["applied"] = row["id"] in applied
    return result


def audits(db, values):
    return paginated(db, "audit", "id,actor_name,action,target,result,details,created_at", "id DESC", values,
                     lambda row: {"id": row[0], "actor": row[1], "action": row[2], "target": row[3], "result": row[4], "details": row[5], "createdAt": row[6].isoformat()})


def task_record(row, root, key):
    value = {"id": row[0], "action": row[1], "status": row[2], "taskId": row[3], "createdAt": row[4].isoformat(),
             "startedAt": row[5].isoformat() if row[5] else None, "finishedAt": row[6].isoformat() if row[6] else None, "reason": row[7]}
    if row[3]:
        task = task_status(root, job_id=row[3])
        if task.get("databaseKey") == key:
            value.update(stage=task.get("stage"), processedRows=task.get("processedRows"))
            if row[2] == "running" and task.get("status") == "interrupted":
                value.update(status="interrupted", reason="维护进程已经退出")
    return value


def tasks(db, values, root, config):
    key = database_key(config)
    result = paginated(db, "task_requests", "id,action,status,task_id,created_at,started_at,finished_at,reason", "created_at DESC,id", values,
                       lambda row: task_record(row, root, key))
    manual = []
    for path in sorted((root / "data/runtime/jobs").glob("*.json"), reverse=True):
        record = read_json(path)
        if record.get("databaseKey") == key and not record.get("requestId"):
            try:
                manual.append({k: task_status(root, job_id=record["id"]).get(k) for k in ("id", "action", "status", "stage", "startedAt", "finishedAt")})
            except (KeyError, ValueError):
                continue
    result["cliTasks"] = sorted(manual, key=lambda row: row.get("startedAt") or "", reverse=True)[:20]
    return result


def logs(db, task_id, root, config):
    row = db.execute("SELECT task_id FROM divisions_admin.task_requests WHERE id=%s", (task_id,)).fetchone()
    job_id = row[0] if row else task_id
    if not job_id:
        return {"lines": []}
    record = task_status(root, job_id=job_id)
    if record.get("databaseKey") != database_key(config):
        raise ApiError(404, "任务不存在")
    path = root / "data/runtime/jobs" / f"{job_id}.log"
    if not path.is_file():
        return {"lines": [f"{key}: {record[key]}" for key in ("action", "status", "stage", "processedRows", "records", "errorType", "sqlstate", "reason", "backupFile") if record.get(key) is not None]}
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - 65536))
        content = stream.read(65536).decode("utf-8", errors="replace")
    secret = config["postgres"].get("password", "")
    if secret:
        content = content.replace(secret, "[redacted]")
    return {"lines": content.splitlines()[-200:]}
