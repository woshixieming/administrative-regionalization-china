"""执行已授权的维护请求；不读取或记录用户密码和会话。"""
import argparse
import os
import signal
from argparse import Namespace
from pathlib import Path

from .admin_auth import AdminAuth, audit, current_user
from .admin_security import settings
from .admin_actions import publish_approved_patches
from .admin_jobs import instance
from .config import ROOT, load_config
from .maintenance import execute
from .operations import BusyError
from .repository import ApiError


def perform(auth, request_id, executor=execute):
    actor = None
    with auth.connection() as db:
        row = db.execute("SELECT action,skip_fetch,requested_by,status FROM divisions_admin.task_requests WHERE id=%s FOR UPDATE", (request_id,)).fetchone()
        if not row or row[3] != "queued":
            return
        try:
            actor = current_user(db, row[2], "tasks.run")
        except ApiError:
            db.execute("UPDATE divisions_admin.task_requests SET status='cancelled',finished_at=now(),reason='请求人的权限已改变' WHERE id=%s", (request_id,))
            audit(db, None, "task.authorization_changed", request_id, result="denied")
            return
        db.execute("UPDATE divisions_admin.task_requests SET status='running',started_at=now(),worker_pid=%s,worker_instance=%s WHERE id=%s", (os.getpid(), instance(auth.root), request_id))
        audit(db, actor, "task.started", request_id, details={"action": row[0]})
    args = Namespace(command=row[0], skip_fetch=row[1], file=auth.root / "database/data.sql", output=None, keep=3)
    def started(task_id):
        with auth.connection() as db:
            db.execute("UPDATE divisions_admin.task_requests SET task_id=%s WHERE id=%s", (task_id, request_id))
    def prepare():
        if args.command == "refresh":
            with auth.connection() as db:
                publish_approved_patches(db, auth.root)
    previous = os.environ.get("DIVISIONS_ADMIN_REQUEST_ID")
    os.environ["DIVISIONS_ADMIN_REQUEST_ID"] = request_id
    status, reason = "failed", "维护执行失败，请检查任务日志"
    try:
        result = executor(args, auth.settings.config, root=auth.root, on_start=started, prepare=prepare)
        status = result.get("status", "failed")
        reason = "来源未就绪或任务被跳过" if status == "skipped" else ""
    except BusyError:
        status, reason = "skipped", "已有维护任务运行"
    except KeyboardInterrupt:
        status, reason = "cancelled", "维护任务已取消"
    except Exception:
        pass
    finally:
        if previous is None:
            os.environ.pop("DIVISIONS_ADMIN_REQUEST_ID", None)
        else:
            os.environ["DIVISIONS_ADMIN_REQUEST_ID"] = previous
    with auth.connection() as db:
        db.execute("UPDATE divisions_admin.task_requests SET status=%s,reason=%s,finished_at=now() WHERE id=%s", (status, reason, request_id))
        audit(db, actor, "task.finished", request_id, result="success" if status == "succeeded" else "failed", details={"status": status})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--request", required=True)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    config = load_config(args.config)
    options = settings(config, args.config, args.root)
    if not options:
        raise RuntimeError("维护后台未启用")
    auth = AdminAuth(options, args.root)
    try:
        perform(auth, args.request)
    finally:
        auth.close()


if __name__ == "__main__":
    def cancel(_signal, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, cancel)
    try:
        main()
    except BaseException:
        raise SystemExit("维护进程已结束；详细结果请查看后台任务记录。") from None
