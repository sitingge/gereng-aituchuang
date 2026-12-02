"""最近错误环形缓冲：把每一次对客户端可见的报错完整留档，供控制台查看与复制。

设计目标：
1. **不丢信息**：状态码、错误类型、上游原始消息、请求路径、模型、账号、耗时、堆栈片段全部保留；
2. **不占内存**：固定长度环形缓冲（默认 200 条），超过自动淘汰最旧记录；
3. **可定位**：每条记录带 ``err_xxx`` 编号，API 错误响应里也会回传该编号，用户报错时可直接对照。
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import traceback
from collections import deque
from contextlib import suppress
from pathlib import Path
from typing import Any

_MAX_BODY_CHARS = 20000
_CAPACITY = max(20, min(2000, int(os.getenv("AISTUDIO_ERROR_BUFFER", "200") or 200)))

_buffer: deque[dict[str, Any]] = deque(maxlen=_CAPACITY)
_lock = threading.Lock()
_totals: dict[str, int] = {}
_persist_path: str | None = os.getenv("AISTUDIO_ERROR_FILE", "").strip() or None
_loaded = False


def _resolve_persist_path() -> Path | None:
    """错误记录落盘路径：默认 data/errors.jsonl，可用 AISTUDIO_ERROR_FILE 覆盖。"""
    global _persist_path
    if _persist_path is not None:
        return Path(_persist_path) if _persist_path else None
    try:
        from aistudio_api.config import settings

        path = Path(settings.data_dir) / "errors.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        _persist_path = str(path)
        return path
    except Exception:
        _persist_path = ""
        return None


def _load_persisted() -> None:
    """启动时把上次的报错读回来（只取最后 capacity 条）。"""
    global _loaded
    if _loaded:
        return
    _loaded = True
    path = _resolve_persist_path()
    if path is None or not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-_CAPACITY:]
    except Exception:
        return
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except Exception:
            continue
        if isinstance(item, dict) and item.get("id"):
            _buffer.append(item)
            key = f"{item.get('status')}:{item.get('code') or 'unknown'}"
            _totals[key] = _totals.get(key, 0) + 1


def _append_persisted(record: dict[str, Any]) -> None:
    path = _resolve_persist_path()
    if path is None:
        return
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        # 超过 8MB 时只保留最后 capacity 条，避免无限增长
        if path.stat().st_size > 8 * 1024 * 1024:
            keep = path.read_text(encoding="utf-8").splitlines()[-_CAPACITY:]
            path.write_text("\n".join(keep) + "\n", encoding="utf-8")
    except Exception:
        return

def _clip(text: str | None, limit: int = _MAX_BODY_CHARS) -> str | None:
    if not text:
        return None
    value = str(text)
    if len(value) <= limit:
        return value
    return value[:limit] + f"\n…[已截断，原始长度 {len(value)} 字符]"


def record_error(
    *,
    path: str,
    status: int,
    message: str,
    code: str | None = None,
    model: str | None = None,
    account_id: str | None = None,
    auth_user: str | None = None,
    account_email: str | None = None,
    method: str = "POST",
    duration_ms: float | None = None,
    detail: Any = None,
    exc: BaseException | None = None,
    upstream_body: str | None = None,
    source: str = "http",
) -> dict[str, Any]:
    """记录一条错误并返回记录（含 error_id）。"""
    # 没有显式传账号时，用请求上下文里的「本次尝试账号」，保证每条报错都能对上是哪个号
    from aistudio_api.infrastructure.utils.attempt_context import (
        current_attempt_account,
    )

    ctx = current_attempt_account() or {}
    account_id = account_id or ctx.get("account_id")
    auth_user = auth_user or ctx.get("auth_user")
    account_email = account_email or ctx.get("account_email")
    model = model or ctx.get("model")
    error_id = f"err_{secrets.token_hex(6)}"
    record: dict[str, Any] = {
        "id": error_id,
        "ts": time.time(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "method": method,
        "path": path,
        "status": int(status),
        "code": code,
        "message": str(message),
        "model": model,
        "account_id": account_id,
        "auth_user": auth_user,
        "account_email": account_email,
        "duration_ms": round(duration_ms, 1) if duration_ms is not None else None,
        "source": source,
        "upstream_body": _clip(upstream_body),
        "detail": _clip(
            json.dumps(detail, ensure_ascii=False, default=str)
            if detail is not None and not isinstance(detail, str)
            else detail
        ),
        "traceback": _clip(
            "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            if exc is not None
            else None
        ),
        "exc_type": type(exc).__name__ if exc is not None else None,
    }
    with _lock:
        _load_persisted()
        _buffer.append(record)
        key = f"{status}:{code or 'unknown'}"
        _totals[key] = _totals.get(key, 0) + 1
    _append_persisted(record)
    return record


def list_errors(limit: int = 100, *, status: int | None = None) -> list[dict[str, Any]]:
    """按时间倒序返回最近错误。"""
    _load_persisted()
    with _lock:
        items = list(_buffer)
    if status is not None:
        items = [it for it in items if int(it.get("status") or 0) == status]
    items.reverse()
    return items[: max(1, min(500, limit))]


def get_error(error_id: str) -> dict[str, Any] | None:
    with _lock:
        for item in _buffer:
            if item.get("id") == error_id:
                return item
    return None


def clear_errors() -> int:
    with _lock:
        count = len(_buffer)
        _buffer.clear()
        _totals.clear()
    path = _resolve_persist_path()
    if path is not None and path.is_file():
        with suppress(OSError):
            path.write_text("", encoding="utf-8")
    return count


def summary() -> dict[str, Any]:
    _load_persisted()
    with _lock:
        return {
            "count": len(_buffer),
            "capacity": _CAPACITY,
            "totals": dict(_totals),
        }


__all__ = [
    "clear_errors",
    "get_error",
    "list_errors",
    "record_error",
    "summary",
]
