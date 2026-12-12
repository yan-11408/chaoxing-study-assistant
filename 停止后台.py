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
TOKEN_PATH = DATA_DIR / "panel.token"


def _read_panel_token() -> str:
    try:
        if TOKEN_PATH.exists():
            return TOKEN_PATH.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    return ""


def _kill_pid(pid: int) -> bool:
    try:
        os.kill(pid, signal.SIGTERM)
        print(f"已停止后台服务，PID={pid}")
        return True
    except ProcessLookupError:
        print("后台服务进程已不存在。")
        return True
    except PermissionError as exc:
        print(f"停止失败（权限不足）：{exc}")
        return False
    except OSError as exc:
        # Windows 下对已退出进程调用 os.kill 可能抛出 OSError (WinError 87)
        if getattr(exc, "winerror", None) == 87:
            print("后台服务进程已不存在。")
            return True
        print(f"停止失败：{exc}")
        return False


def main() -> None:
    port = 18628
    try:
        from cx_bot.config import load_config

        port = int(load_config().get("web_port", 18628))
    except Exception:
        pass

    stopped = False
    headers = {"Content-Type": "application/json"}
    token = _read_panel_token()
    if token:
        headers["X-Panel-Token"] = token

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/shutdown",
            data=b"{}",
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            if resp.status == 200:
                stopped = True
                print(f"已通过接口优雅停止后台服务 (port={port})。")
    except Exception:
        pass

    if not stopped and INFO_PATH.exists():
        try:
            info = json.loads(INFO_PATH.read_text(encoding="utf-8"))
            stopped = _kill_pid(int(info["pid"]))
        except Exception as exc:
            print(f"读取服务信息失败：{exc}")
    elif not stopped and PID_PATH.exists():
        try:
            pid = int(PID_PATH.read_text(encoding="utf-8").strip())
            stopped = _kill_pid(pid)
        except Exception as exc:
            print(f"读取 PID 文件失败：{exc}")
    elif not stopped:
        print("未找到运行中的后台服务。")

    if stopped:
        INFO_PATH.unlink(missing_ok=True)
        PID_PATH.unlink(missing_ok=True)
        TOKEN_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
