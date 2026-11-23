from __future__ import annotations

import secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict

from flask import Flask, jsonify, render_template, request, send_file

from . import __version__
from .client import ChaoxingClient, LoginExpiredError, QRTimeoutError, RequestError, RiskControlError
from .config import (
    BASE_DIR, QR_IMAGE_PATH, ensure_dirs, load_config, redact_config_for_ui, save_config,
)
from .logger import LOG_BUFFER, get_logger
from .worker import CourseWorker

ensure_dirs()
app = Flask(__name__, template_folder=str(BASE_DIR / "templates"), static_folder=str(BASE_DIR / "static"))
app.config["JSON_AS_ASCII"] = False

_client_lock = threading.RLock()
_client: ChaoxingClient | None = None
_worker: CourseWorker | None = None
_qr_session: Dict[str, Any] = {}
_panel_token = secrets.token_urlsafe(18)
logger = get_logger()


def get_client() -> ChaoxingClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = ChaoxingClient(load_config())
        return _client


def reset_client() -> ChaoxingClient:
    global _client, _worker
    with _client_lock:
        if _worker and _worker.state.data.get("running"):
            _worker.stop()
        _client = ChaoxingClient(load_config())
        _worker = None
        return _client


def get_worker() -> CourseWorker:
    global _worker
    with _client_lock:
        if _worker is None:
            _worker = CourseWorker(get_client(), load_config())
        return _worker


@app.before_request
def restrict_local_panel() -> Any:
    # 仅允许本机访问；远程地址即使扫描到端口也直接拒绝。
    if request.remote_addr not in ("127.0.0.1", "::1", None):
        return jsonify({"ok": False, "error": "仅允许本机访问。"}), 403
    return None


@app.get("/")
def index() -> str:
    return render_template("index.html", token=_panel_token)


@app.get("/api/status")
def api_status() -> Any:
    client = get_client()
    worker = get_worker()
    # 状态轮询只读内存，不在每次刷新时访问学习通，避免后台面板产生额外请求。
    # 登录状态由登录接口和启动任务时校验；有本地 uid 时显示为“已保存会话”。
    state = worker.state.snapshot()
    state["logged_in"] = bool(client.uid)
    state["session_saved"] = bool(client.uid)
    state["uid"] = client.uid
    state["user_name"] = client.name
    return jsonify({"ok": True, "state": state})


@app.get("/api/config")
def api_get_config() -> Any:
    return jsonify({"ok": True, "config": redact_config_for_ui(load_config())})


@app.post("/api/config")
def api_save_config() -> Any:
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "配置格式错误。"}), 400
    current = load_config()
    # 面板留空密钥时保留原值；显式填 clear 才清除。
    llm = body.get("llm") or {}
    if isinstance(llm, dict):
        if not llm.get("api_key") and llm.get("api_key") != "clear":
            llm["api_key"] = current.get("llm", {}).get("api_key", "")
        elif llm.get("api_key") == "clear":
            llm["api_key"] = ""
    tiku = body.get("tiku") or {}
    if isinstance(tiku, dict):
        if not tiku.get("token") and tiku.get("token") != "clear":
            tiku["token"] = current.get("tiku", {}).get("token", "")
        elif tiku.get("token") == "clear":
            tiku["token"] = ""
    body.pop("llm", None)
    body.pop("tiku", None)
    merged = {**current, **body, "llm": {**current.get("llm", {}), **llm}, "tiku": {**current.get("tiku", {}), **tiku}}
    saved = save_config(merged)
    global _worker
    with _client_lock:
        if _worker and not _worker.state.data.get("running"):
            _worker = None
    return jsonify({"ok": True, "config": redact_config_for_ui(saved)})


@app.post("/api/login/password")
def api_login_password() -> Any:
    body = request.get_json(silent=True) or {}
    phone = str(body.get("phone", "")).strip()
    password = str(body.get("password", ""))
    if not phone or not password:
        return jsonify({"ok": False, "error": "请输入手机号和密码。"}), 400
    try:
        client = reset_client()
        result = client.login_password(phone, password)
        return jsonify({"ok": bool(result.get("status")), "result": result})
    except Exception as exc:
        logger.warning("密码登录失败：%s", exc)
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.post("/api/login/qr")
def api_login_qr() -> Any:
    global _qr_session
    try:
        client = reset_client()
        result = client.get_qr_code()
        _qr_session = {
            "uuid": result["uuid"],
            "enc": result["enc"],
            "fields": result.get("qr_fields", {}),
            "created_at": time.time(),
        }
        return jsonify({"ok": True, "result": result})
    except Exception as exc:
        logger.warning("获取二维码失败：%s", exc)
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.get("/api/qr-image")
def api_qr_image() -> Any:
    if not QR_IMAGE_PATH.exists():
        return jsonify({"ok": False, "error": "二维码不存在，请重新获取。"}), 404
    return send_file(QR_IMAGE_PATH, mimetype="image/png", max_age=0)


@app.post("/api/login/qr/check")
def api_login_qr_check() -> Any:
    global _qr_session
    if not _qr_session:
        return jsonify({"ok": False, "error": "请先获取二维码。"}), 400
    if time.time() - _qr_session["created_at"] > 180:
        _qr_session = {}
        return jsonify({"ok": False, "expired": True, "error": "二维码已过期，请重新获取。"})
    try:
        result = get_client().check_qr_code(
            _qr_session["uuid"], _qr_session["enc"], _qr_session.get("fields", {})
        )
        phase = result.get("phase")
        if result.get("status"):
            _qr_session = {}
            # 登录成功后让状态接口立即反映 uid，不必等待下一次刷新或重新登录。
            client = get_client()
            client.uid = result.get("uid") or client.uid
            client.name = result.get("name") or client.name
        elif phase == "expired":
            _qr_session = {}
            return jsonify({"ok": False, "expired": True, "error": result.get("message", "二维码已过期，请重新获取。")})
        elif phase == "cancelled":
            _qr_session = {}
            return jsonify({"ok": False, "cancelled": True, "error": result.get("message", "手机端取消了登录。")})
        # 等待扫码和等待确认都是正常的 HTTP 200 响应，前端据此更新提示，
        # 不再把它们误报成接口失败。
        return jsonify({"ok": True, "result": result})
    except QRTimeoutError:
        _qr_session = {}
        return jsonify({"ok": False, "expired": True, "error": "二维码已过期，请重新获取。"})
    except Exception as exc:
        logger.warning("扫码状态查询失败：%s", exc)
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.post("/api/logout")
def api_logout() -> Any:
    global _worker
    with _client_lock:
        if _worker:
            _worker.stop()
            _worker = None
        client = reset_client()
        client.session.cookies.clear()
        from .config import COOKIES_PATH
        if COOKIES_PATH.exists():
            COOKIES_PATH.unlink()
        return jsonify({"ok": True})


@app.get("/api/courses")
def api_courses() -> Any:
    try:
        courses = get_client().get_course_list()
        return jsonify({"ok": True, "courses": courses})
    except LoginExpiredError as exc:
        get_client().uid = None
        return jsonify({"ok": False, "login_expired": True, "error": str(exc)}), 401
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.post("/api/target")
def api_target() -> Any:
    body = request.get_json(silent=True) or {}
    cfg = load_config()
    cfg["locked_course_id"] = str(body.get("course_id", "")).strip()
    cfg["locked_clazz_id"] = str(body.get("clazz_id", "")).strip()
    cfg["locked_course_name"] = str(body.get("course_name", "")).strip()
    save_config(cfg)
    return jsonify({"ok": True, "target": {"course_name": cfg["locked_course_name"], "course_id": cfg["locked_course_id"]}})


@app.post("/api/task/start")
def api_task_start() -> Any:
    worker = get_worker()
    if not get_client().uid:
        return jsonify({"ok": False, "error": "请先登录学习通。"}), 400
    started = worker.start()
    return jsonify({"ok": True, "started": started, "state": worker.state.snapshot()})


@app.post("/api/task/pause")
def api_task_pause() -> Any:
    worker = get_worker()
    worker.pause()
    return jsonify({"ok": True, "state": worker.state.snapshot()})


@app.post("/api/task/resume")
def api_task_resume() -> Any:
    worker = get_worker()
    worker.resume()
    return jsonify({"ok": True, "state": worker.state.snapshot()})


@app.post("/api/task/stop")
def api_task_stop() -> Any:
    worker = get_worker()
    worker.stop()
    return jsonify({"ok": True, "state": worker.state.snapshot()})


@app.get("/api/logs")
def api_logs() -> Any:
    try:
        last_seq = int(request.args.get("since", 0))
    except ValueError:
        last_seq = 0
    return jsonify({"ok": True, "logs": LOG_BUFFER.get_since(last_seq)})


@app.get("/api/probe")
def api_probe() -> Any:
    """启动器用来判断已有后台实例，不触发任何学习通请求。"""
    return jsonify({"ok": True, "name": "学习通后台刷课助手", "version": __version__, "token": _panel_token})


@app.post("/api/shutdown")
def api_shutdown() -> Any:
    """优雅停止后台任务并退出自身进程。"""
    global _worker
    with _client_lock:
        if _worker:
            _worker.stop()
    def _exit_later() -> None:
        time.sleep(0.3)
        import os
        os._exit(0)
    threading.Thread(target=_exit_later, daemon=True).start()
    return jsonify({"ok": True})


def run(host: str | None = None, port: int | None = None) -> None:
    cfg = load_config()
    app.run(host=host or cfg.get("web_host", "127.0.0.1"), port=port or int(cfg.get("web_port", 18628)), debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    run()
