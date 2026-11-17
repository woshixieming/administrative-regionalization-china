"""本地服务管理；只停止具有匹配实例标识的本项目进程。"""
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .config import ROOT, load_config
from .doctor import read_endpoint, service_url
from .operations import FileLock, private_write, read_json

_children = {}


def identity(config_path, root=ROOT):
    import hashlib
    key = hashlib.sha256(str(Path(config_path).resolve()).encode()).hexdigest()[:16]
    return Path(root) / "data/runtime" / f"service-{key}.json"


def status(config_path, root=ROOT):
    config = load_config(config_path)
    record = read_json(identity(config_path, root))
    try:
        live = read_endpoint(config, "/api/live", timeout=2, base_url=record.get("url"))
        owned = bool(record.get("instanceId") and live.get("instanceId") == record["instanceId"] and live.get("pid") == record.get("pid"))
        if owned:
            changed = record.get("url", service_url(config)) != service_url(config) or record.get("configStamp", Path(config_path).stat().st_mtime_ns) != Path(config_path).stat().st_mtime_ns
            return {"status": "running", "pid": record["pid"], "url": record.get("url", service_url(config)), "configurationChanged": changed}
        raise ValueError("服务实例不匹配")
    except Exception:
        try:
            read_endpoint(config, "/api/health", timeout=2)
            return {"status": "external", "url": service_url(config)}
        except Exception:
            return {"status": "stopped", "url": service_url(config)}


def start(config_path, root=ROOT):
    config_path, root = Path(config_path).resolve(), Path(root).resolve()
    record_path = identity(config_path, root)
    with FileLock(record_path.with_suffix(".lock")):
        current = status(config_path, root)
        if current["status"] == "running":
            if current.get("configurationChanged"):
                raise RuntimeError("配置已经改变，请使用 service restart 应用新配置")
            return current
        if current["status"] == "external":
            raise RuntimeError("该端口由未托管的服务占用，请使用其原有方式管理")
        instance = uuid.uuid4().hex
        log_path = record_path.with_suffix(".log")
        with os.fdopen(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as log:
            kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS} if os.name == "nt" else {"start_new_session": True}
            process = subprocess.Popen([sys.executable, "-u", "-m", "backend.server", "--config", str(config_path)], cwd=root,
                                       env={**os.environ, "DIVISIONS_SERVICE_ID": instance}, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **kwargs)
        config = load_config(config_path)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("服务启动失败，请运行 doctor 检查配置与依赖")
                try:
                    health = read_endpoint(config, "/api/health", timeout=2)
                    if health.get("instanceId") == instance and health.get("status") == "ok":
                        private_write(record_path, {"pid": process.pid, "instanceId": instance, "url": service_url(config), "configStamp": config_path.stat().st_mtime_ns})
                        _children[process.pid] = process
                        return {"status": "running", "pid": process.pid, "url": service_url(config)}
                except Exception:
                    pass
                time.sleep(0.2)
            raise RuntimeError("服务启动超时")
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            raise


def stop(config_path, root=ROOT):
    record_path = identity(config_path, root)
    with FileLock(record_path.with_suffix(".lock")):
        current = status(config_path, root)
        if current["status"] == "external":
            raise RuntimeError("不是本管理器启动的服务，不发送停止信号")
        if current["status"] == "stopped":
            return current
        record = read_json(record_path)
        # 通过独立于数据库的 /api/live 再次验证，数据库不可用也能安全停止。
        live = read_endpoint(load_config(config_path), "/api/live", timeout=2, base_url=record.get("url"))
        if live.get("instanceId") != record.get("instanceId") or live.get("pid") != record.get("pid") or not isinstance(record.get("pid"), int) or record["pid"] <= 1:
            raise RuntimeError("服务实例标识不匹配，不发送停止信号")
        os.kill(record["pid"], signal.SIGTERM)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                live = read_endpoint(load_config(config_path), "/api/live", timeout=2, base_url=record.get("url"))
                still_running = live.get("instanceId") == record.get("instanceId") and live.get("pid") == record.get("pid")
            except Exception:
                still_running = False
            if not still_running:
                child = _children.pop(record["pid"], None)
                if child:
                    child.wait(timeout=5)
                record_path.unlink(missing_ok=True)
                return {"status": "stopped", "url": current["url"]}
            time.sleep(0.2)
        raise RuntimeError("服务停止超时，请检查进程状态")
