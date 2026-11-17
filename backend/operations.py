"""维护任务的进程锁、阶段记录及脱敏日志，不包含连接凭据。"""
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .config import ROOT


class BusyError(RuntimeError):
    pass


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def private_write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    pending = path.with_name(path.name + ".tmp")
    with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    pending.replace(path)


def read_json(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


class FileLock:
    def __init__(self, path):
        self.path, self.stream = Path(path), None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                if self.path.stat().st_size == 0:
                    self.stream.write(b"0")
                    self.stream.flush()
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.stream.close()
            self.stream = None
            raise BusyError("已有维护任务运行，本次未执行") from None
        return self

    def __exit__(self, *_):
        if self.stream:
            if os.name == "nt":
                import msvcrt
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            self.stream.close()
            self.stream = None


LABELS = {"import-sql": "数据导入", "refresh": "数据刷新", "export-sql": "生成 SQL", "backup": "数据库备份", "restore": "数据库恢复"}
STAGES = {"starting": "准备", "fetch": "抓取", "build": "构建", "validate": "校验", "export": "生成 SQL", "import": "导入数据库", "backup": "备份", "restore": "恢复", "finished": "完成"}


def task_status(root=ROOT, job_id=None, database_key=None):
    folder = Path(root) / "data/runtime"
    if job_id:
        if not isinstance(job_id, str) or len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
            raise ValueError("任务 ID 无效")
        value = read_json(folder / "jobs" / f"{job_id}.json")
    else:
        value = read_json(folder / (f"latest-task-{database_key}.json" if database_key else "latest-task.json"))
    if value.get("status") == "running":
        try:
            with FileLock(folder / "maintenance.lock"):
                value = {**value, "status": "interrupted", "reason": "任务进程已退出，未报告完成"}
        except BusyError:
            pass
    return value


def public_task_status(root=ROOT, database_key=None):
    value = task_status(root, database_key=database_key)
    if not value:
        return None
    status = value.get("status")
    suffix = {"running": "进行中", "succeeded": "完成", "failed": "失败", "cancelled": "已取消", "skipped": "已跳过", "interrupted": "已中断"}.get(status, "状态未知")
    label = LABELS.get(value.get("action"), "维护任务") + suffix
    if status == "running":
        label += " · " + STAGES.get(value.get("stage"), "处理中")
    return {**{k: value.get(k) for k in ("id", "action", "status", "stage", "startedAt", "finishedAt", "lastSuccessAt")}, "label": label}


class Task:
    def __init__(self, action, root=ROOT, database_key=None):
        self.root, self.action = Path(root), action
        self.folder = self.root / "data/runtime"
        self.lock = FileLock(self.folder / "maintenance.lock")
        self.value = {}
        self.database_key = database_key

    def __enter__(self):
        self.lock.__enter__()
        try:
            old = task_status(self.root, database_key=self.database_key)
            self.value = {"id": uuid.uuid4().hex, "action": self.action, "status": "running", "stage": "starting", "startedAt": timestamp(), "lastSuccessAt": old.get("lastSuccessAt")}
            if self.database_key:
                self.value["databaseKey"] = self.database_key
            request_id = os.environ.get("DIVISIONS_ADMIN_REQUEST_ID", "")
            if len(request_id) == 32 and all(c in "0123456789abcdef" for c in request_id):
                self.value["requestId"] = request_id
            self.started = time.monotonic()
            self.update()
        except BaseException:
            self.lock.__exit__()
            raise
        return self

    def update(self, stage=None, **fields):
        if stage:
            self.value["stage"] = stage
        self.value.update(fields)
        private_write(self.folder / "jobs" / f"{self.value['id']}.json", self.value)
        private_write(self.folder / "latest-task.json", self.value)
        if self.database_key:
            private_write(self.folder / f"latest-task-{self.database_key}.json", self.value)

    def __exit__(self, kind, error, _traceback):
        try:
            if error:
                status = "skipped" if isinstance(error, BusyError) else "cancelled" if kind in (KeyboardInterrupt, SystemExit) else "failed"
                reason = {"skipped": "已有维护任务运行", "cancelled": "任务取消", "failed": "操作失败，请检查配置、权限、输入文件和维护日志"}[status]
                self.update(status=status, reason=reason)
                self.update(errorType=kind.__name__, sqlstate=getattr(error, "sqlstate", None))
            elif self.value["status"] == "running":
                self.update("finished", status="succeeded", lastSuccessAt=timestamp())
            self.update(finishedAt=timestamp(), elapsedSeconds=round(time.monotonic() - self.started, 2))
        finally:
            self.lock.__exit__()

    def run_refresh(self, skip_fetch=False, secrets=(), lock_fd=None):
        command = ["bash", str(self.root / "scripts/refresh.sh")]
        if skip_fetch:
            command.append("--skip-fetch")
        self.update("build" if skip_fetch else "fetch")
        # 持有文件管线的同一把锁，直到数据库导入完成，避免候选数据被并发替换。
        env = {**os.environ, "PY": sys.executable, "SKIP_BUILD": "1", "DIVISIONS_REFRESH_LOCKED": "1"}
        process = subprocess.Popen(command, cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   start_new_session=True, pass_fds=(lock_fd,) if lock_fd is not None else ())
        log_path = self.folder / "jobs" / f"{self.value['id']}.log"
        try:
            with os.fdopen(os.open(log_path, os.O_WRONLY | os.O_CREAT, 0o600), "w", encoding="utf-8") as log:
                for raw in process.stdout:
                    line = raw.decode("utf-8", errors="replace")
                    for secret in secrets:
                        if secret:
                            line = line.replace(secret, "[redacted]")
                    log.write(line)
                    log.flush()
                    for phrase, stage in (("合并并输出", "build"), ("健全性校验", "validate"), ("抓取民政部", "fetch")):
                        if phrase in line:
                            self.update(stage)
                if process.wait() != 0:
                    raise RuntimeError("数据加工失败")
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
            raise
        finally:
            process.stdout.close()
        report = read_json(self.root / "data/raw/last_refresh.json")
        if report.get("status") == "skipped":
            self.update(status="skipped", reason="来源接口未就绪，数据库版本未切换")
            return False
        return True
