from __future__ import annotations

import datetime
import logging
import threading
from collections import deque
from logging.handlers import RotatingFileHandler
from typing import Any, Deque, Dict, List

from .config import LOGS_DIR, ensure_dirs


class MemoryLogBuffer:
    def __init__(self, maxlen: int = 500) -> None:
        self._buf: Deque[Dict[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._seq = 0

    def push(self, level: str, msg: str) -> None:
        with self._lock:
            self._seq += 1
            self._buf.append(
                {
                    "seq": self._seq,
                    "time": datetime.datetime.now().strftime("%H:%M:%S"),
                    "level": level,
                    "msg": msg,
                }
            )

    def get_since(self, last_seq: int = 0, limit: int = 200) -> List[Dict[str, Any]]:
        with self._lock:
            items = [x for x in self._buf if x["seq"] > last_seq]
            return items[-limit:]


class _BufferHandler(logging.Handler):
    def __init__(self, buf: MemoryLogBuffer) -> None:
        super().__init__()
        self.buf = buf

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.buf.push(record.levelname, record.getMessage())
        except Exception:
            pass


LOG_BUFFER = MemoryLogBuffer(maxlen=600)
_INITIALIZED = False
_INIT_LOCK = threading.Lock()


def setup_logger(console: bool = False) -> logging.Logger:
    global _INITIALIZED
    ensure_dirs()
    logger = logging.getLogger("cx_bot")
    with _INIT_LOCK:
        if _INITIALIZED:
            return logger
        logger.setLevel(logging.INFO)
        logger.propagate = False

        fmt = logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        fh = RotatingFileHandler(
            LOGS_DIR / "run.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        logger.addHandler(fh)
        logger.addHandler(_BufferHandler(LOG_BUFFER))

        if console:
            sh = logging.StreamHandler()
            sh.setFormatter(fmt)
            logger.addHandler(sh)

        _INITIALIZED = True
    return logger


def get_logger() -> logging.Logger:
    return setup_logger(console=False)
