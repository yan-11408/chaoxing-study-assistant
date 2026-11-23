from __future__ import annotations

import json
import os
import signal
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
PID_PATH = DATA_DIR / "bot.pid"
INFO_PATH = DATA_DIR / "service.json"
CONFIG_PATH = BASE_DIR / "config.json"


def main() -> None:
    port = 18628
    try:
        from cx_bot.config import load_config
        port = int(load_config().get("web_port", 18628))
    except Exception:
        pass
    stopped = False
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            if resp.status == 200:
                stopped = True
                print(f"已通过接口优雅停止后台服务 (port={port})。")
    except Exception:
        pass
    if not stopped and INFO_PATH.exists():
        try:
            info = json.loads(INFO_PATH.read_text(encoding="utf-8"))
            pid = int(info["pid"])
            os.kill(pid, signal.SIGTERM)
            stopped = True
            print(f"已停止后台服务，PID={pid}")
        except ProcessLookupError:
            print("后台服务进程已不存在。")
        except Exception as exc:
            print(f"停止失败：{exc}")
    elif PID_PATH.exists():
        try:
            pid = int(PID_PATH.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
            stopped = True
            print(f"已停止后台服务，PID={pid}")
        except Exception as exc:
            print(f"停止失败：{exc}")
    else:
        print("未找到后台服务 PID。")
    if stopped:
        INFO_PATH.unlink(missing_ok=True)
        PID_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
