"""安装数据库刷新任务；仅管理本项目的 crontab 标记块。"""
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .config import ROOT, load_config
from scripts.schedule import BEGIN, END, DEFAULT_SCHEDULE, read_crontab, split_crontab, validate_schedule


def block(config_path, schedule=DEFAULT_SCHEDULE, root=ROOT):
    root = Path(root).resolve()
    config_path = Path(config_path).resolve()
    load_config(config_path)
    required = {tool: shutil.which(tool) for tool in ("bash", "curl", "rsync", "node", "npm")}
    if not all(required.values()):
        raise ValueError("定时刷新缺少必要工具，请运行 doctor --maintenance")
    paths = list(dict.fromkeys([str(Path(sys.executable).parent), *(str(Path(p).parent) for p in required.values()), *os.defpath.split(os.pathsep)]))
    values = [str(root), sys.executable, str(config_path), str(root / "data/runtime/scheduled.log"), os.pathsep.join(paths)]
    if any("\n" in value or "\r" in value for value in values):
        raise ValueError("调度路径不能包含换行符")
    directory, python, config, log, path = map(shlex.quote, values)
    command = f"cd {directory} && PATH={path} {python} -m backend.manage --config {config} refresh >> {log} 2>&1"
    return f"{BEGIN}\n{validate_schedule(schedule)} {command.replace('%', chr(92) + '%')}\n{END}\n"


def update(action, config_path, schedule=DEFAULT_SCHEDULE, dry_run=False, root=ROOT):
    content = read_crontab()
    other, current = split_crontab(content)
    if action == "status":
        return current or "尚未安装本项目任务"
    if action == "remove":
        result = other
    else:
        addition = block(config_path, schedule, root)
        result = other + ("\n" if other and not other.endswith("\n") else "") + addition
    if not dry_run:
        log = Path(root) / "data/runtime/scheduled.log"
        log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab"):
            pass
        if read_crontab() != content:
            raise RuntimeError("crontab 在准备期间发生变化，请重新执行")
        subprocess.run(["crontab", "-"], input=result, text=True, check=True, capture_output=True)
    return result if dry_run else "本项目定时任务已更新"
