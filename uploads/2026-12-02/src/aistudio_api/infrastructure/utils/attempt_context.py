"""请求级「当前尝试账号」上下文。

用于把报错精确归因到具体账号：Gemini/OpenAI 两条协议最终都会经过
``handle_attempt_exception``，那里把本次尝试所用账号写入 ContextVar，
任何后续 ``record_error`` 都会自动带上 ``account_id`` / ``auth_user`` / ``account_email``，
不必在每个抛错点手写参数。
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

_current: ContextVar[dict[str, Any] | None] = ContextVar("aistudio_attempt", default=None)


def set_attempt_account(
    *,
    account_id: str | None,
    email: str | None = None,
    auth_user: str | None = None,
    model: str | None = None,
    attempt: int | None = None,
) -> None:
    """记录本次尝试所用的账号（None 表示清空）。"""
    if not account_id:
        _current.set(None)
        return
    _current.set(
        {
            "account_id": account_id,
            "account_email": email,
            "auth_user": auth_user,
            "model": model,
            "attempt": attempt,
        }
    )


def current_attempt_account() -> dict[str, Any] | None:
    return _current.get()


def clear_attempt_account() -> None:
    _current.set(None)


__all__ = [
    "clear_attempt_account",
    "current_attempt_account",
    "set_attempt_account",
]
