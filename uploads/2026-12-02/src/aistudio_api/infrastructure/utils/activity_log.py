"""实时调用活动表：谁在调用、调用的什么模型、耗时多少、进出各多少 token。

用途与控制台「调用记录」面板对应：

- ``begin()`` 在请求进入模型调用时登记一条「进行中」记录（前端可显示实时并发数）；
- ``finish()`` 在拿到响应/异常后补齐结果、token 与耗时；
- ``snapshot()`` 返回当前进行中的数量 + 最近若干条历史（按时间倒序）。

记录只放内存（环形缓冲），重启即清空；历史 token 汇总仍由 rotator 负责。
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections import deque
from contextvars import ContextVar
from typing import Any

_CAPACITY = max(20, min(2000, int(os.getenv("AISTUDIO_ACTIVITY_BUFFER", "200") or 200)))
_STALE_SECONDS = 600.0

_entries: deque[dict[str, Any]] = deque(maxlen=_CAPACITY)
_by_id: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
_active_count = 0
_protocol: ContextVar[str] = ContextVar("aistudio_protocol", default="gemini")


def set_protocol(protocol: str) -> None:
    """由路由层声明当前请求走的是哪套协议（gemini / openai）。"""
    _protocol.set(protocol or "gemini")


def current_protocol() -> str:
    return _protocol.get() or "gemini"


def begin(
    *,
    model: str | None,
    mode: str | None = None,
    stream: bool = False,
    protocol: str | None = None,
    account_id: str | None = None,
    account_email: str | None = None,
    auth_user: str | None = None,
) -> str:
    """登记一条进行中的调用，返回记录 id。"""
    global _active_count
    entry_id = f"req_{secrets.token_hex(6)}"
    now = time.time()
    entry: dict[str, Any] = {
        "id": entry_id,
        "ts": now,
        "time": time.strftime("%H:%M:%S", time.localtime(now)),
        "protocol": (protocol or current_protocol() or "gemini"),
        "model": model,
        "mode": mode or ("stream" if stream else "sync"),
        "stream": bool(stream),
        "account_id": account_id,
        "account_email": account_email,
        "auth_user": auth_user,
        "status": "active",
        "http_status": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "duration_ms": None,
        "error": None,
        "finished_at": None,
    }
    with _lock:
        _entries.append(entry)
        _by_id[entry_id] = entry
        _active_count += 1
        while len(_by_id) > _CAPACITY * 2:
            oldest = next(iter(_by_id))
            _by_id.pop(oldest, None)
    return entry_id


def finish(
    entry_id: str | None,
    *,
    status: str = "ok",
    http_status: int | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    total_tokens: int | None = None,
    error: str | None = None,
    model: str | None = None,
    account_id: str | None = None,
    account_email: str | None = None,
    auth_user: str | None = None,
) -> None:
    """补齐调用结果、token 与耗时。"""
    global _active_count
    if not entry_id:
        return
    with _lock:
        entry = _by_id.get(entry_id)
        if entry is None or entry["status"] != "active":
            return
        now = time.time()
        entry["status"] = status
        entry["finished_at"] = now
        entry["duration_ms"] = round((now - float(entry["ts"])) * 1000, 1)
        if http_status is not None:
            entry["http_status"] = int(http_status)
        if prompt_tokens:
            entry["prompt_tokens"] = int(prompt_tokens)
        if completion_tokens:
            entry["completion_tokens"] = int(completion_tokens)
        entry["total_tokens"] = int(
            total_tokens
            or (entry["prompt_tokens"] or 0) + (entry["completion_tokens"] or 0)
        )
        if error:
            entry["error"] = str(error)[:500]
        if model:
            entry["model"] = model
        if account_id:
            entry["account_id"] = account_id
        if account_email:
            entry["account_email"] = account_email
        if auth_user:
            entry["auth_user"] = auth_user
        _active_count = max(0, _active_count - 1)


def _sweep_stale() -> None:
    """客户端断开等情况下没走 finish 的记录，超时后标成中断，避免并发数一直挂着。"""
    global _active_count
    now = time.time()
    with _lock:
        for entry in _entries:
            if entry["status"] != "active":
                continue
            if now - float(entry["ts"]) < _STALE_SECONDS:
                continue
            entry["status"] = "aborted"
            entry["error"] = "客户端断开或超时未完成"
            entry["finished_at"] = now
            entry["duration_ms"] = round((now - float(entry["ts"])) * 1000, 1)
            _active_count = max(0, _active_count - 1)


def snapshot(limit: int = 100) -> dict[str, Any]:
    """当前进行中数量 + 最近调用记录（倒序）。"""
    _sweep_stale()
    with _lock:
        items = list(_entries)[::-1][: max(1, min(500, limit))]
        active = sum(1 for e in _entries if e["status"] == "active")
        ok = sum(1 for e in _entries if e["status"] == "ok")
        failed = sum(1 for e in _entries if e["status"] == "error")
        durations = [
            float(e["duration_ms"]) for e in _entries if e["duration_ms"] is not None
        ]
        return {
            "active": active,
            "capacity": _CAPACITY,
            "items": [dict(e) for e in items],
            "totals": {
                "ok": ok,
                "error": failed,
                "avg_ms": round(sum(durations) / len(durations), 1) if durations else 0,
            },
        }


def active_count() -> int:
    _sweep_stale()
    with _lock:
        return sum(1 for e in _entries if e["status"] == "active")


def clear() -> int:
    global _active_count
    with _lock:
        count = len(_entries)
        _entries.clear()
        _by_id.clear()
        _active_count = 0
    return count


__all__ = [
    "active_count",
    "begin",
    "clear",
    "current_protocol",
    "finish",
    "set_protocol",
    "snapshot",
]
