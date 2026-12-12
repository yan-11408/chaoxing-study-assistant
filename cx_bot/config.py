from __future__ import annotations

import copy
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"
CONFIG_LOCAL_PATH = BASE_DIR / "config.local.json"
DATA_DIR = BASE_DIR / "data"
LOGS_DIR = BASE_DIR / "logs"
COOKIES_PATH = DATA_DIR / "cookies.json"
STATE_PATH = DATA_DIR / "state.json"
BANK_DB_PATH = DATA_DIR / "question_bank.db"
PID_PATH = DATA_DIR / "bot.pid"
PANEL_TOKEN_PATH = DATA_DIR / "panel.token"
QR_IMAGE_PATH = DATA_DIR / "login_qr.png"

_VALID_QUIZ_MODES = {"auto", "always_draft", "always_submit"}
_UI_ONLY_LLM_FIELDS = {"has_api_key", "api_key_masked"}
_UI_ONLY_TIKU_FIELDS = {"has_token", "token_masked"}

DEFAULT_CONFIG: Dict[str, Any] = {
    "target_course_keywords": [],
    "locked_course_id": "",
    "locked_clazz_id": "",
    "locked_course_name": "",
    "web_host": "127.0.0.1",
    "web_port": 18628,
    "speed": 1.0,
    "report_interval_sec": 58,
    "enable_video": True,
    "enable_audio": True,
    "enable_document": True,
    "enable_quiz": True,
    "quiz_submit_mode": "auto",  # auto | always_draft | always_submit
    "quiz_min_confidence_ratio": 0.8,
    "max_chapter_rounds": 3,
    "request_timeout": 20,
    "retry_times": 4,
    "llm": {
        "enabled": False,
        "provider_name": "DeepSeek / OpenAI 兼容接口",
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
        "temperature": 0.1,
        "timeout": 45,
    },
    "tiku": {
        "enabled": False,
        "provider": "generic_json",
        "url": "",
        "method": "POST",
        "token": "",
        "question_field": "question",
        "type_field": "type",
        "options_field": "options",
        "headers": {},
    },
}

_CONFIG_LOCK = threading.RLock()


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8", retries: int = 5) -> None:
    """跨线程/Windows 安全的原子文本写入，应对杀软或索引服务瞬时占锁。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp_path.write_text(text, encoding=encoding)
    last_err: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            os.replace(tmp_path, path)
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.05 * (attempt + 1))
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    tmp_path.unlink(missing_ok=True)
    if last_err is not None:
        raise last_err


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def _sanitize_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    merged = _deep_merge(DEFAULT_CONFIG, cfg)
    # 清理历史遗留或前端派生字段，保持配置干净
    merged.pop("enable_video_inline_quiz", None)
    if isinstance(merged.get("llm"), dict):
        for field in _UI_ONLY_LLM_FIELDS:
            merged["llm"].pop(field, None)
    if isinstance(merged.get("tiku"), dict):
        for field in _UI_ONLY_TIKU_FIELDS:
            merged["tiku"].pop(field, None)

    try:
        spd = float(merged.get("speed", 1.0))
    except (TypeError, ValueError):
        spd = 1.0
    merged["speed"] = max(1.0, min(2.0, round(spd, 2)))

    try:
        interval = int(merged.get("report_interval_sec", 58))
    except (TypeError, ValueError):
        interval = 58
    merged["report_interval_sec"] = max(25, min(60, interval))

    try:
        ratio = float(merged.get("quiz_min_confidence_ratio", 0.8))
    except (TypeError, ValueError):
        ratio = 0.8
    merged["quiz_min_confidence_ratio"] = max(0.0, min(1.0, round(ratio, 2)))

    try:
        rounds = int(merged.get("max_chapter_rounds", 3))
    except (TypeError, ValueError):
        rounds = 3
    merged["max_chapter_rounds"] = max(1, min(5, rounds))

    if merged.get("quiz_submit_mode") not in _VALID_QUIZ_MODES:
        merged["quiz_submit_mode"] = "auto"

    raw_keywords = merged.get("target_course_keywords", [])
    if isinstance(raw_keywords, str):
        raw_keywords = [x.strip() for x in raw_keywords.replace("，", ",").split(",")]
    if isinstance(raw_keywords, list):
        seen: set[str] = set()
        cleaned_kw = []
        for item in raw_keywords:
            kw = str(item).strip()
            if kw and kw not in seen:
                seen.add(kw)
                cleaned_kw.append(kw)
        merged["target_course_keywords"] = cleaned_kw
    else:
        merged["target_course_keywords"] = []

    return merged


def load_config() -> Dict[str, Any]:
    """加载配置：DEFAULT_CONFIG <- config.json <- config.local.json（本地私有覆盖，不入 Git）。"""
    ensure_dirs()
    with _CONFIG_LOCK:
        if not CONFIG_PATH.exists():
            atomic_write_text(CONFIG_PATH, json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2))
        merged = copy.deepcopy(DEFAULT_CONFIG)
        for path in (CONFIG_PATH, CONFIG_LOCAL_PATH):
            if path.exists():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        merged = _deep_merge(merged, raw)
                except Exception:
                    pass
        return _sanitize_config(merged)


def save_config(cfg: Dict[str, Any], *, force_local: bool = True) -> Dict[str, Any]:
    """保存配置：默认写入 config.local.json，避免污染 Git 跟踪的 config.json。"""
    ensure_dirs()
    with _CONFIG_LOCK:
        merged = _sanitize_config(cfg)
        target_path = CONFIG_LOCAL_PATH if force_local else CONFIG_PATH
        atomic_write_text(target_path, json.dumps(merged, ensure_ascii=False, indent=2))
        return merged


def redact_config_for_ui(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """返回给前端界面的配置副本，避免直接暴露完整密钥，仅保留脱敏提示。"""
    out = copy.deepcopy(cfg)
    llm_key = out.get("llm", {}).get("api_key", "")
    out["llm"]["has_api_key"] = bool(llm_key)
    out["llm"]["api_key_masked"] = (
        f"{llm_key[:4]}****{llm_key[-4:]}" if len(llm_key) >= 10 else ("****" if llm_key else "")
    )
    out["llm"]["api_key"] = ""

    tk_token = out.get("tiku", {}).get("token", "")
    out["tiku"]["has_token"] = bool(tk_token)
    out["tiku"]["token_masked"] = (
        f"{tk_token[:3]}****{tk_token[-3:]}" if len(tk_token) >= 8 else ("****" if tk_token else "")
    )
    out["tiku"]["token"] = ""
    return out
