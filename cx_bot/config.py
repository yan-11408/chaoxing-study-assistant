from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"
CONFIG_LOCAL_PATH = BASE_DIR / "config.local.json"
DATA_DIR = BASE_DIR / "data"
LOGS_DIR = BASE_DIR / "logs"
COOKIES_PATH = DATA_DIR / "cookies.json"
STATE_PATH = DATA_DIR / "state.json"
FONT_CACHE_PATH = DATA_DIR / "font_cache.json"
BANK_DB_PATH = DATA_DIR / "question_bank.db"
PID_PATH = DATA_DIR / "bot.pid"
QR_IMAGE_PATH = DATA_DIR / "login_qr.png"

DEFAULT_CONFIG: Dict[str, Any] = {
    "target_course_keywords": [
        "大数据算法",
    ],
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
    "enable_video_inline_quiz": True,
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


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def load_config() -> Dict[str, Any]:
    """加载配置：DEFAULT_CONFIG <- config.json <- config.local.json（本地私有覆盖，不入 Git）。"""
    ensure_dirs()
    with _CONFIG_LOCK:
        if not CONFIG_PATH.exists():
            tmp_path = CONFIG_PATH.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, CONFIG_PATH)
        merged = copy.deepcopy(DEFAULT_CONFIG)
        for path in (CONFIG_PATH, CONFIG_LOCAL_PATH):
            if path.exists():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        merged = _deep_merge(merged, raw)
                except Exception:
                    pass
        return merged


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """保存配置：若存在 config.local.json 或包含密钥/课程锁定信息，则写入 config.local.json，保持 config.json 干净可开源。"""
    ensure_dirs()
    with _CONFIG_LOCK:
        merged = _deep_merge(DEFAULT_CONFIG, cfg)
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

        has_private = bool(
            CONFIG_LOCAL_PATH.exists()
            or merged.get("llm", {}).get("api_key")
            or merged.get("tiku", {}).get("token")
            or merged.get("locked_course_id")
        )
        target_path = CONFIG_LOCAL_PATH if has_private else CONFIG_PATH
        tmp_path = target_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, target_path)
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
