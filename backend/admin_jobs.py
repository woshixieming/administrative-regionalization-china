"""受控维护请求和独立 worker，不接受客户端文件路径或命令。"""
import hashlib
import os
import re
import socket
import subprocess
import sys
import threading

from .admin_actions import fields
from .admin_auth import AdminResponse, audit, current_user
from .config import ROOT
from .operations import FileLock, task_status
from .repository import ApiError


def instance(root):
    return hashlib.sha256((socket.gethostname() + str(root.resolve())).encode()).hexdigest()[:24]


def worker_alive(pid, request_id):
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=2)
        return "-m backend.admin_worker" in result.stdout and request_id in result.stdout
    except (OSError, subprocess.TimeoutExpired):
        return True  # 无法确认时不把可能仍运行的操作标记为完成。


def reconcile(db, root):
    rows = db.execute("SELECT id,status,task_id,worker_pid,worker_instance,created_at<now()-interval '2 minutes' FROM divisions_admin.task_requests WHERE status IN ('queued','running') FOR UPDATE").fetchall()
    for request_id, status, task_id, pid, owner, old in rows:
        if owner and owner != instance(root):
            continue
        final = None
        if task_id:
            value = task_status(root, job_id=task_id)
            if value.get("status") in ("succeeded", "failed", "skipped", "cancelled", "interrupted"):
                final = value["status"]
        if final is None and old and not worker_alive(pid, request_id):
            final = "interrupted"
        if final:
            db.execute("UPDATE divisions_admin.task_requests SET status=%s,finished_at=now(),reason='维护进程已结束，状态已核对' WHERE id=%s", (final, request_id))
            audit(db, None, "task.reconciled", request_id, details={"status": final})


def request_task(db, actor, body, root):
    fields(body, {"action", "skipFetch", "requestId"}, {"action", "requestId"})
    action, request_id = body["action"], body["requestId"]
    if action not in ("refresh", "import-sql", "backup") or not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        raise ApiError(400, "维护动作或请求标识无效")
    skip = body.get("skipFetch", False)
    if not isinstance(skip, bool) or "skipFetch" in body and action != "refresh":
        raise ApiError(400, "skipFetch 仅能用于刷新任务，且必须为布尔值")
    db.execute("SELECT pg_advisory_xact_lock(734219866)")
    current_user(db, actor["id"], "tasks.run")
    existing = db.execute("SELECT requested_by,action,skip_fetch,status FROM divisions_admin.task_requests WHERE id=%s", (request_id,)).fetchone()
    if existing:
        if existing[:3] != (actor["id"], action, skip):
            raise ApiError(409, "请求标识已经使用，请重新发起操作")
        return AdminResponse({"requestId": request_id, "status": existing[3], "reused": True}, 202)
    reconcile(db, root)
    if db.execute("SELECT 1 FROM divisions_admin.task_requests WHERE status IN ('queued','running') LIMIT 1").fetchone():
        raise ApiError(409, "已有后台维护任务，请等待完成")
    with FileLock(root / "data/runtime/maintenance.lock"):
        pass
    if action == "import-sql" and not (root / "database/data.sql").is_file():
        raise ApiError(409, "服务器尚未准备可导入的数据 SQL")
    db.execute("INSERT INTO divisions_admin.task_requests(id,action,skip_fetch,requested_by) VALUES(%s,%s,%s,%s)", (request_id, action, skip, actor["id"]))
    audit(db, actor, "task.requested", request_id, details={"action": action, "skipFetch": skip})
    return AdminResponse({"requestId": request_id, "status": "queued", "launchRequest": request_id}, 202)


def launch(settings, request_id, root):
    from .admin_auth import AdminAuth
    log_path = root / "data/runtime/admin-workers" / f"{request_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as log:
        process = subprocess.Popen([sys.executable, "-u", "-m", "backend.admin_worker", "--config", str(settings.public_config), "--request", request_id, "--root", str(root)],
                                   cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    # watcher 只接管本次创建的进程；worker 自己写入最终结果，服务重启不取消任务。
    def watch():
        try:
            process.wait(timeout=7200)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        auth = AdminAuth(settings, root)
        try:
            with auth.connection() as db:
                row = db.execute("SELECT status FROM divisions_admin.task_requests WHERE id=%s FOR UPDATE", (request_id,)).fetchone()
                if row and row[0] in ("queued", "running"):
                    db.execute("UPDATE divisions_admin.task_requests SET status='interrupted',finished_at=now(),reason='维护进程中断' WHERE id=%s", (request_id,))
                    audit(db, None, "task.interrupted", request_id, result="failed")
        except Exception:
            pass
        finally:
            auth.close()
    threading.Thread(target=watch, daemon=True).start()
