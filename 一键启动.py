from __future__ import annotations

import importlib
import importlib.util
import json
import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
INFO_PATH = DATA_DIR / "service.json"
PID_PATH = DATA_DIR / "bot.pid"
REQ_PATH = BASE_DIR / "requirements.txt"
SERVICE_LOG_MAX_BYTES = 2 * 1024 * 1024

REQUIRED_MODULES = ("requests", "bs4", "Crypto", "flask")


def _rotate_service_log(log_path: Path) -> None:
    """服务日志超过 2MB 时自动轮转备份，避免长期运行无限膨胀。"""
    try:
        if log_path.exists() and log_path.stat().st_size > SERVICE_LOG_MAX_BYTES:
            backup = log_path.with_suffix(".log.1")
            os.replace(log_path, backup)
    except Exception:
        pass


def _resolve_python(windowless: bool = True) -> str:
    exe = Path(sys.executable)
    if os.name == "nt":
        target = "pythonw.exe" if windowless else "python.exe"
        candidate = exe.with_name(target)
        if candidate.exists():
            return str(candidate)
    return str(exe)


def ensure_dependencies() -> bool:
    """首次运行自动检查并补齐缺失依赖，确保别人下载后双击即可直接用。"""
    missing = [m for m in REQUIRED_MODULES if importlib.util.find_spec(m) is None]
    if not missing or not REQ_PATH.exists():
        return True
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    py_exe = _resolve_python(windowless=False)
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    cmds = [
        [py_exe, "-m", "pip", "install", "-r", str(REQ_PATH), "--disable-pip-version-check"],
        [
            py_exe,
            "-m",
            "pip",
            "install",
            "-r",
            str(REQ_PATH),
            "-i",
            "https://pypi.tuna.tsinghua.edu.cn/simple",
            "--disable-pip-version-check",
        ],
    ]
    service_log = LOG_DIR / "service.log"
    _rotate_service_log(service_log)
    with open(service_log, "a", encoding="utf-8") as log_file:
        log_file.write(f"[Launcher] 检测到缺失依赖 {missing}，正在自动安装...\n")
        log_file.flush()
        for cmd in cmds:
            try:
                res = subprocess.run(
                    cmd,
                    cwd=str(BASE_DIR),
                    stdout=log_file,
                    stderr=log_file,
                    stdin=subprocess.DEVNULL,
                    creationflags=creationflags,
                    timeout=180,
                )
                if res.returncode == 0:
                    importlib.invalidate_caches()
                    return True
            except Exception as exc:
                log_file.write(f"[Launcher] 依赖安装尝试失败：{exc}\n")
                log_file.flush()
    importlib.invalidate_caches()
    return all(importlib.util.find_spec(m) is not None for m in REQUIRED_MODULES)


def read_port() -> int:
    try:
        from cx_bot.config import load_config

        return int(load_config().get("web_port", 18628))
    except Exception:
        return 18628


def probe(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/probe", timeout=1.5) as response:
            data = json.loads(response.read().decode("utf-8"))
            return response.status == 200 and data.get("ok") is True
    except Exception:
        return False


def start_service(port: int) -> subprocess.Popen | None:
    """服务已运行则不重复启动，否则启动一个完全分离的后台进程。"""
    if probe(port):
        return None
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    kwargs = {
        "cwd": str(BASE_DIR),
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    service_log = LOG_DIR / "service.log"
    _rotate_service_log(service_log)
    with open(service_log, "a", encoding="utf-8") as log_file:
        kwargs["stdout"] = log_file
        kwargs["stderr"] = log_file
        process = subprocess.Popen([_resolve_python(windowless=True), "-m", "cx_bot.web"], **kwargs)
    PID_PATH.write_text(str(process.pid), encoding="utf-8")
    INFO_PATH.write_text(
        json.dumps({"pid": process.pid, "port": port, "started_at": time.time()}),
        encoding="utf-8",
    )
    return process


def main() -> int:
    if not ensure_dependencies():
        return 2
    port = read_port()
    process = start_service(port)
    # 已运行时只打开面板；新启动时最多等待 30 秒。
    for _ in range(60):
        if probe(port):
            webbrowser.open(f"http://127.0.0.1:{port}/", new=2, autoraise=True)
            return 0
        if process is not None and process.poll() is not None:
            break
        time.sleep(0.5)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
