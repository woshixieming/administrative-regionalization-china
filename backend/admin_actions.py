"""维护业务操作；所有目标与权限由服务器校验，修改与审计同事务提交。"""
import re
import uuid
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from .admin_auth import audit, current_user, user_record
from .admin_security import ROLES, password_hash, text, username
from .operations import FileLock, private_write, read_json
from .config import database_key
from .repository import ApiError, Repository
from scripts.patch_rules import validate as validate_patch


def fields(body, allowed, required=()):
    if set(body) - set(allowed) or set(required) - set(body):
        raise ApiError(400, "请求字段缺失或包含不支持的字段")


def version_lock(db, expected):
    if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{24}", expected):
        raise ApiError(400, "当前数据版本无效，请刷新后重试")
    row = db.execute("SELECT version FROM divisions.current_dataset FOR SHARE").fetchone()
    if not row or row[0] != expected:
        raise ApiError(409, "数据版本已经变化，请刷新后重试")


def create_user(db, actor, body):
    fields(body, {"username", "displayName", "role", "password"}, {"username", "role", "password"})
    db.execute("SELECT pg_advisory_xact_lock(734219865)")
    current_user(db, actor["id"], "users.manage")
    name = username(body["username"])
    display = text(body.get("displayName", name), "显示名称", 40)
    role = body["role"]
    if not isinstance(role, str) or role not in ROLES:
        raise ApiError(400, "角色无效")
    digest = password_hash(body["password"])
    if db.execute("SELECT 1 FROM divisions_admin.users WHERE username=%s", (name,)).fetchone():
        raise ApiError(409, "用户名已存在")
    row = db.execute("INSERT INTO divisions_admin.users(username,display_name,password_hash,role) VALUES(%s,%s,%s,%s) RETURNING id,username,display_name,role,active", (name, display, digest, role)).fetchone()
    audit(db, actor, "user.create", row[0], details={"role": role})
    return {"user": user_record(row)}


def update_user(db, actor, user_id, body):
    fields(body, {"displayName", "role", "active"}, {"displayName", "role", "active"})
    db.execute("SELECT pg_advisory_xact_lock(734219865)")
    current_user(db, actor["id"], "users.manage")
    if not isinstance(body["role"], str) or body["role"] not in ROLES or not isinstance(body["active"], bool):
        raise ApiError(400, "角色或账号状态无效")
    display = text(body["displayName"], "显示名称", 40)
    target = db.execute("SELECT role,active FROM divisions_admin.users WHERE id=%s FOR UPDATE", (user_id,)).fetchone()
    if not target:
        raise ApiError(404, "账号不存在")
    if target == ("admin", True) and (body["role"] != "admin" or not body["active"]):
        if db.execute("SELECT count(*) FROM divisions_admin.users WHERE active AND role='admin'").fetchone()[0] <= 1:
            raise ApiError(409, "必须至少保留一个启用的系统管理员")
    row = db.execute("UPDATE divisions_admin.users SET display_name=%s,role=%s,active=%s WHERE id=%s RETURNING id,username,display_name,role,active", (display, body["role"], body["active"], user_id)).fetchone()
    if target != (body["role"], body["active"]):
        db.execute("DELETE FROM divisions_admin.sessions WHERE user_id=%s", (user_id,))
    audit(db, actor, "user.update", user_id, details={"role": body["role"], "active": body["active"]})
    return {"user": user_record(row)}


def reset_password(db, actor, user_id, password):
    db.execute("SELECT pg_advisory_xact_lock(734219865)")
    current_user(db, actor["id"], "users.manage")
    digest = password_hash(password)
    row = db.execute("UPDATE divisions_admin.users SET password_hash=%s WHERE id=%s RETURNING id", (digest, user_id)).fetchone()
    if not row:
        raise ApiError(404, "账号不存在")
    db.execute("DELETE FROM divisions_admin.sessions WHERE user_id=%s", (user_id,))
    audit(db, actor, "user.password_reset", user_id)
    return {"updated": True}


def activate_version(db, actor, body, root):
    fields(body, {"version", "expectedVersion"}, {"version", "expectedVersion"})
    version = body["version"]
    if not isinstance(version, str) or not re.fullmatch(r"[a-f0-9]{24}", version):
        raise ApiError(400, "目标版本无效")
    if not isinstance(body["expectedVersion"], str) or not re.fullmatch(r"[a-f0-9]{24}", body["expectedVersion"]):
        raise ApiError(400, "当前版本无效")
    # 与命令行维护使用同一主机锁及数据库锁，避免导入期间反向切换指针。
    with FileLock(root / "data/runtime/maintenance.lock"):
        if not db.execute("SELECT pg_try_advisory_xact_lock(734219862)").fetchone()[0]:
            raise ApiError(409, "已有维护任务运行，请稍后切换版本")
        current_user(db, actor["id"], "versions.activate")
        current = db.execute("SELECT version FROM divisions.current_dataset FOR UPDATE").fetchone()
        if not current or current[0] != body["expectedVersion"]:
            raise ApiError(409, "当前版本已经变化，请刷新后重试")
        target = db.execute("SELECT meta FROM divisions.datasets WHERE version=%s", (version,)).fetchone()
        if not target:
            raise ApiError(404, "目标版本不存在")
        counts = dict(db.execute("SELECT level,count(*) FROM divisions.regions WHERE version=%s GROUP BY level", (version,)).fetchall())
        levels = target[0].get("levels", {}) if isinstance(target[0], dict) else {}
        if not isinstance(levels, dict) or set(levels) != {"1", "2", "3", "4", "5"} or any(not isinstance(levels[str(n)], dict) or counts.get(n, 0) <= 0 or counts.get(n, 0) != levels[str(n)].get("displayCount", levels[str(n)].get("count")) for n in range(1, 6)):
            raise ApiError(409, "目标版本记录数量不完整，不能切换")
        required = {"meta.json", "search/manifest.json", "patches.json", "changes/summary.json"}
        docs = dict(db.execute("SELECT path,body FROM divisions.documents WHERE version=%s AND path=ANY(%s::text[])", (version, list(required))))
        if set(docs) != required or any(not isinstance(body, dict) for body in docs.values()):
            raise ApiError(409, "目标版本报告不完整，不能切换")
        if docs["meta.json"] != target[0] or docs["search/manifest.json"].get("datasetVersion") != version or docs["changes/summary.json"].get("datasetVersion") != version or docs["search/manifest.json"].get("total") != sum(counts.values()):
            raise ApiError(409, "目标版本元数据与报告不一致，不能切换")
        db.execute("UPDATE divisions.current_dataset SET version=%s", (version,))
        audit(db, actor, "version.activate", version, details={"from": current[0], "to": version})
        return {"datasetVersion": version, "changed": current[0] != version}


def validate_patch_target(db, record):
    try:
        validate_patch(record)
    except (ValueError, KeyError, TypeError):
        raise ApiError(400, "修订字段无效，请检查村码、名称、同省父乡级、依据链接和生效日期") from None
    repo = Repository(db)
    if not db.execute("SELECT 1 FROM divisions.regions WHERE version=%s AND level=5 AND code=%s", (repo.version, record["code"])).fetchone():
        raise ApiError(404, "村级记录不存在")
    if record["streetCode"]:
        if not db.execute("SELECT 1 FROM divisions.regions WHERE version=%s AND level=4 AND code=%s AND NOT payload @> '{\"legacy\":true}'", (repo.version, record["streetCode"])).fetchone():
            raise ApiError(400, "目标乡级不存在或属于历史补层")


def create_patch(db, actor, body):
    fields(body, {"code", "name", "streetCode", "source", "reason", "effectiveDate", "expectedVersion"}, {"code", "source", "reason", "effectiveDate", "expectedVersion"})
    current_user(db, actor["id"], "patches.create")
    version_lock(db, body["expectedVersion"])
    record = {"id": uuid.uuid4().hex[:24], "code": text(body["code"], "村码", 12),
              "name": text(body.get("name", ""), "新名称", 200, True), "streetCode": text(body.get("streetCode", ""), "父乡级代码", 12, True),
              "source": text(body["source"], "依据链接", 2000), "reason": text(body["reason"], "修订原因", 1000),
              "effectiveDate": text(body["effectiveDate"], "生效日期", 10), "createdBy": actor["username"],
              "createdAt": datetime.now(timezone.utc).isoformat(), "status": "draft", "history": []}
    validate_patch_target(db, record)
    db.execute("INSERT INTO divisions_admin.patches(id,record,status,created_by) VALUES(%s,%s,'draft',%s)", (record["id"], Jsonb(record), actor["id"]))
    audit(db, actor, "patch.create", record["id"], details={"code": record["code"]})
    return {"record": record}


def review_patch(db, actor, patch_id, body):
    fields(body, {"decision", "reason", "expectedVersion"}, {"decision", "reason", "expectedVersion"})
    if body["decision"] not in ("approved", "rejected"):
        raise ApiError(400, "审核决定无效")
    reason = text(body["reason"], "审核说明", 1000)
    current_user(db, actor["id"], "patches.review")
    version_lock(db, body["expectedVersion"])
    row = db.execute("SELECT record,status,created_by FROM divisions_admin.patches WHERE id=%s FOR UPDATE", (patch_id,)).fetchone()
    if not row:
        raise ApiError(404, "修订不存在")
    if row[1] != "draft":
        raise ApiError(409, "该修订已经审核，纠错请新增修订")
    if row[2] == actor["id"]:
        raise ApiError(409, "不能审核自己创建的修订，请由其他审核人员处理")
    record = row[0]
    if body["decision"] == "approved":
        validate_patch_target(db, record)
    record["status"] = body["decision"]
    record["history"].append({"at": datetime.now(timezone.utc).isoformat(), "by": actor["username"], "decision": body["decision"], "reason": reason})
    db.execute("UPDATE divisions_admin.patches SET record=%s,status=%s,reviewed_by=%s,reviewed_at=now() WHERE id=%s", (Jsonb(record), record["status"], actor["id"], patch_id))
    audit(db, actor, "patch.review", patch_id, details={"decision": record["status"]})
    return {"record": record}


def publish_approved_patches(db, root):
    # 仅由持有维护锁的刷新 worker 调用；原始基线不变，沿用现有构建校验。
    for (record,) in db.execute("SELECT record FROM divisions_admin.patches WHERE status='approved' ORDER BY record->>'effectiveDate',id"):
        validate_patch_target(db, record)
        path = root / "data/patches" / f"{record['id']}.json"
        if path.exists():
            if read_json(path) != record:
                raise RuntimeError("同名本地修订与审核记录不一致")
        else:
            private_write(path, record)
