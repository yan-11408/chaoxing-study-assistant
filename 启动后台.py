from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

from 一键启动 import _resolve_python, ensure_dependencies, probe

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
PID_PATH = DATA_DIR / "bot.pid"
INFO_PATH = DATA_DIR / "service.json"


def main() -> None:
    if not ensure_dependencies():
        print("依赖自动安装失败，请手动执行：pip install -r requirements.txt")
        raise SystemExit(2)
    from cx_bot.config import load_config

    cfg = load_config()
    port = int(cfg.get("web_port", 18628))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if probe(port):
        print(f"后台服务已在运行：http://127.0.0.1:{port}")
        return
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    with open(log_dir / "service.log", "a", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            [_resolve_python(windowless=True), "-m", "cx_bot.web"],
            cwd=str(BASE_DIR),
            stdout=log_file,
            stderr=log_file,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
    PID_PATH.write_text(str(proc.pid), encoding="utf-8")
    INFO_PATH.write_text(json.dumps({"pid": proc.pid, "port": port, "started_at": time.time()}), encoding="utf-8")
    print(f"后台服务已启动，PID={proc.pid}，面板地址：http://127.0.0.1:{port}")


if __name__ == "__main__":
    main()
