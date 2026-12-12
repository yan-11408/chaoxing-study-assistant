from __future__ import annotations

import hmac
import logging
import secrets
import threading
import time
from typing import Any, Dict
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, render_template, request, send_file

from . import __version__
from .client import ChaoxingClient, LoginExpiredError, QRTimeoutError
from .config import (
    BASE_DIR,
    COOKIES_PATH,
    PANEL_TOKEN_PATH,
    QR_IMAGE_PATH,
    atomic_write_text,
    ensure_dirs,
    load_config,
    redact_config_for_ui,
    save_config,
)
from .logger import LOG_BUFFER, get_logger
from .worker import CourseWorker

ensure_dirs()
app = Flask(__name__, template_folder=str(BASE_DIR / "templates"), static_folder=str(BASE_DIR / "static"))
app.json.ensure_ascii = False

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_ALLOWED_CONFIG_KEYS = {
    "target_course_keywords",
    "locked_course_id",
    "locked_clazz_id",
    "locked_course_name",
    "speed",
    "report_interval_sec",
    "enable_video",
    "enable_audio",
    "enable_document",
    "enable_quiz",
    "quiz_submit_mode",
    "quiz_min_confidence_ratio",
    "max_chapter_rounds",
    "request_timeout",
    "retry_times",
}
_ALLOWED_LLM_KEYS = {"enabled", "provider_name", "base_url", "api_key", "model", "temperature", "timeout"}
_ALLOWED_TIKU_KEYS = {"enabled", "provider", "url", "method", "token", "question_field", "type_field", "options_field", "headers"}

_client_lock = threading.RLock()
_client: ChaoxingClient | None = None
_worker: CourseWorker | None = None
_qr_session: Dict[str, Any] = {}
_panel_token = secrets.token_urlsafe(24)
logger = get_logger()


def _persist_panel_token() -> None:
    try:
        atomic_write_text(PANEL_TOKEN_PATH, _panel_token)
    except Exception as exc:
        logger.warning("写入面板令牌文件失败：%s", exc)


def _is_valid_http_url(url: str) -> bool:
    if not url:
        return True
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _host_is_local(host_header: str) -> bool:
    raw = (host_header or "").strip().lower()
    if not raw:
        return True
    if raw.startswith("["):
        host = raw.split("]", 1)[0] + "]"
    else:
        host = raw.split(":", 1)[0]
    return host in _LOCAL_HOSTS


def get_client() -> ChaoxingClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = ChaoxingClient(load_config())
        return _client


def _dispose_worker_locked() -> None:
    global _worker
    if _worker is not None:
        _worker.close()
        _worker = None


def _sync_runtime_config_locked(cfg: Dict[str, Any]) -> None:
    """将最新保存的配置实时同步给内存中的 client 与 worker，无需重启服务。"""
    if _client is not None:
        _client.update_config(cfg)
    if _worker is not None:
        if _worker.is_alive():
            _worker.update_config(cfg)
        else:
            _dispose_worker_locked()


def reset_client() -> ChaoxingClient:
    global _client
    with _client_lock:
        if _worker and _worker.is_alive():
            _worker.stop(wait_timeout=1.5)
        if _worker and not _worker.is_alive():
            _dispose_worker_locked()
        _client = ChaoxingClient(load_config())
        return _client


def get_worker() -> CourseWorker:
    global _worker
    with _client_lock:
        if _worker is None:
            _worker = CourseWorker(get_client(), load_config())
        return _worker


@app.before_request
def restrict_local_panel() -> Any:
    # 1. 仅允许本机回环地址访问；远程地址即使扫描到端口也直接拒绝。
    if request.remote_addr not in ("127.0.0.1", "::1", None):
        return jsonify({"ok": False, "error": "仅允许本机访问。"}), 403
    # 2. 防范 DNS Rebinding，拒绝非本机 Host 头。
    if not _host_is_local(request.host):
        return jsonify({"ok": False, "error": "非法 Host 请求头。"}), 403
    # 3. 写操作强制校验 X-Panel-Token（防范任意网页跨站触发关机、改配置或操控任务）。
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("Origin", "").strip()
        if origin:
            origin_host = urlparse(origin).hostname or ""
            if origin_host.lower() not in {"127.0.0.1", "localhost", "::1"}:
                return jsonify({"ok": False, "error": "拒绝跨站请求。"}), 403
        provided = request.headers.get("X-Panel-Token", "")
        if not provided or not hmac.compare_digest(provided, _panel_token):
            return jsonify({"ok": False, "error": "面板安全令牌无效，请刷新页面后重试。"}), 403
    return None


@app.get("/")
def index() -> str:
    return render_template("index.html", token=_panel_token)


@app.get("/favicon.ico")
def favicon() -> Response:
    return Response(status=204)


@app.get("/api/status")
def api_status() -> Any:
    client = get_client()
    worker = get_worker()
    # 状态轮询只读内存，不在每次刷新时访问学习通，避免后台面板产生额外请求。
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

    filtered_top = {k: v for k, v in body.items() if k in _ALLOWED_CONFIG_KEYS}

    llm_raw = body.get("llm")
    llm_patch: Dict[str, Any] = {}
    if isinstance(llm_raw, dict):
        llm_patch = {k: v for k, v in llm_raw.items() if k in _ALLOWED_LLM_KEYS}
        base_url = str(llm_patch.get("base_url", current.get("llm", {}).get("base_url", ""))).strip()
        if not _is_valid_http_url(base_url):
            return jsonify({"ok": False, "error": "大模型 Base URL 必须以 http:// 或 https:// 开头。"}), 400
        if "base_url" in llm_patch:
            llm_patch["base_url"] = base_url
        # 面板留空密钥时保留原值；显式填 clear 才清除。
        if not llm_patch.get("api_key") and llm_patch.get("api_key") != "clear":
            llm_patch["api_key"] = current.get("llm", {}).get("api_key", "")
        elif llm_patch.get("api_key") == "clear":
            llm_patch["api_key"] = ""

    tiku_raw = body.get("tiku")
    tiku_patch: Dict[str, Any] = {}
    if isinstance(tiku_raw, dict):
        tiku_patch = {k: v for k, v in tiku_raw.items() if k in _ALLOWED_TIKU_KEYS}
        tiku_url = str(tiku_patch.get("url", current.get("tiku", {}).get("url", ""))).strip()
        if not _is_valid_http_url(tiku_url):
            return jsonify({"ok": False, "error": "题库接口 URL 必须以 http:// 或 https:// 开头。"}), 400
        if "url" in tiku_patch:
            tiku_patch["url"] = tiku_url
        if not tiku_patch.get("token") and tiku_patch.get("token") != "clear":
            tiku_patch["token"] = current.get("tiku", {}).get("token", "")
        elif tiku_patch.get("token") == "clear":
            tiku_patch["token"] = ""

    merged = {
        **current,
        **filtered_top,
        "llm": {**current.get("llm", {}), **llm_patch},
        "tiku": {**current.get("tiku", {}), **tiku_patch},
    }
    saved = save_config(merged, force_local=True)
    with _client_lock:
        _sync_runtime_config_locked(saved)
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
        with _client_lock:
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
    with _client_lock:
        session_snapshot = dict(_qr_session)
    if not session_snapshot:
        return jsonify({"ok": False, "error": "请先获取二维码。"}), 400
    if time.time() - session_snapshot["created_at"] > 180:
        with _client_lock:
            _qr_session = {}
        return jsonify({"ok": False, "expired": True, "error": "二维码已过期，请重新获取。"})
    try:
        result = get_client().check_qr_code(
            session_snapshot["uuid"],
            session_snapshot["enc"],
            session_snapshot.get("fields", {}),
        )
        phase = result.get("phase")
        if result.get("status"):
            with _client_lock:
                _qr_session = {}
                client = get_client()
                client.uid = result.get("uid") or client.uid
                client.name = result.get("name") or client.name
        elif phase == "expired":
            with _client_lock:
                _qr_session = {}
            return jsonify({"ok": False, "expired": True, "error": result.get("message", "二维码已过期，请重新获取。")})
        elif phase == "cancelled":
            with _client_lock:
                _qr_session = {}
            return jsonify({"ok": False, "cancelled": True, "error": result.get("message", "手机端取消了登录。")})
        return jsonify({"ok": True, "result": result})
    except QRTimeoutError:
        with _client_lock:
            _qr_session = {}
        return jsonify({"ok": False, "expired": True, "error": "二维码已过期，请重新获取。"})
    except Exception as exc:
        logger.warning("扫码状态查询失败：%s", exc)
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.post("/api/logout")
def api_logout() -> Any:
    global _client, _qr_session
    with _client_lock:
        if _worker:
            _worker.stop(wait_timeout=1.5)
            if not _worker.is_alive():
                _dispose_worker_locked()
        _qr_session = {}
        # 必须先删除磁盘上的 cookies.json，再重建空白客户端，防止旧 uid/name 被重新载入内存。
        if COOKIES_PATH.exists():
            COOKIES_PATH.unlink(missing_ok=True)
        if _client is not None:
            _client.clear_session()
        _client = ChaoxingClient(load_config())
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
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "参数格式错误。"}), 400
    cfg = load_config()
    cfg["locked_course_id"] = str(body.get("course_id", "")).strip()
    cfg["locked_clazz_id"] = str(body.get("clazz_id", "")).strip()
    cfg["locked_course_name"] = str(body.get("course_name", "")).strip()
    saved = save_config(cfg, force_local=True)
    with _client_lock:
        _sync_runtime_config_locked(saved)
    return jsonify(
        {
            "ok": True,
            "target": {
                "course_name": saved["locked_course_name"],
                "course_id": saved["locked_course_id"],
                "clazz_id": saved["locked_clazz_id"],
            },
        }
    )


@app.post("/api/task/start")
def api_task_start() -> Any:
    worker = get_worker()
    if not get_client().uid:
        return jsonify({"ok": False, "error": "请先登录学习通。"}), 400
    started = worker.start()
    if not started:
        return jsonify({"ok": False, "started": False, "error": "任务已在运行或正在停止收尾，请稍候重试。", "state": worker.state.snapshot()}), 409
    return jsonify({"ok": True, "started": True, "state": worker.state.snapshot()})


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
    """启动器用来判断已有后台实例，不暴露安全令牌，也不触发任何学习通请求。"""
    return jsonify({"ok": True, "name": "学习通后台刷课助手", "version": __version__})


@app.post("/api/shutdown")
def api_shutdown() -> Any:
    """优雅停止后台任务并退出自身进程。"""
    with _client_lock:
        if _worker:
            _worker.stop(wait_timeout=1.5)
            if not _worker.is_alive():
                _dispose_worker_locked()
    PANEL_TOKEN_PATH.unlink(missing_ok=True)

    def _exit_later() -> None:
        time.sleep(0.25)
        import os

        os._exit(0)

    threading.Thread(target=_exit_later, daemon=True).start()
    return jsonify({"ok": True})


def run(host: str | None = None, port: int | None = None) -> None:
    cfg = load_config()
    # 关闭 Werkzeug 默认 INFO 级请求日志，防止每 2.5s 的面板状态轮询把 service.log 刷爆。
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    _persist_panel_token()
    try:
        app.run(
            host=host or cfg.get("web_host", "127.0.0.1"),
            port=port or int(cfg.get("web_port", 18628)),
            debug=False,
            threaded=True,
            use_reloader=False,
        )
    finally:
        PANEL_TOKEN_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    run()
