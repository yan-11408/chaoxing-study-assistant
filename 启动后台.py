from __future__ import annotations

from 一键启动 import ensure_dependencies, probe, read_port, start_service


def main() -> None:
    if not ensure_dependencies():
        print("依赖自动安装失败，请手动执行：pip install -r requirements.txt")
        raise SystemExit(2)
    port = read_port()
    if probe(port):
        print(f"后台服务已在运行：http://127.0.0.1:{port}")
        return
    proc = start_service(port)
    if proc is None:
        print(f"后台服务已在运行：http://127.0.0.1:{port}")
        return
    print(f"后台服务已启动，PID={proc.pid}，面板地址：http://127.0.0.1:{port}")


if __name__ == "__main__":
    main()
