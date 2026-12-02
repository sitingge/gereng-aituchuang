"""调用活动表（实时进行中数量 + 模型/方式/结果/token/耗时）的单元测试。"""

from __future__ import annotations

import time

from aistudio_api.infrastructure.utils import activity_log


def setup_function() -> None:
    activity_log.clear()
    activity_log.set_protocol("gemini")


def test_begin_marks_active_and_finish_records_usage():
    entry_id = activity_log.begin(
        model="models/gemini-3.8-flash",
        mode="流式",
        stream=True,
        protocol="openai",
        account_id="acc_1",
        account_email="a@example.com",
        auth_user="0",
    )
    snap = activity_log.snapshot(limit=10)
    assert snap["active"] == 1
    assert snap["items"][0]["status"] == "active"
    assert snap["items"][0]["protocol"] == "openai"
    assert snap["items"][0]["account_email"] == "a@example.com"

    time.sleep(0.01)
    activity_log.finish(
        entry_id,
        status="ok",
        http_status=200,
        prompt_tokens=120,
        completion_tokens=80,
        total_tokens=200,
    )
    snap = activity_log.snapshot(limit=10)
    assert snap["active"] == 0
    row = snap["items"][0]
    assert row["status"] == "ok"
    assert row["prompt_tokens"] == 120
    assert row["completion_tokens"] == 80
    assert row["total_tokens"] == 200
    assert row["duration_ms"] is not None and row["duration_ms"] >= 0
    assert snap["totals"]["ok"] == 1


def test_error_entry_keeps_message_and_counts_as_failed():
    entry_id = activity_log.begin(model="models/x", mode="同步")
    activity_log.finish(entry_id, status="error", http_status=429, error="rate limited")
    snap = activity_log.snapshot(limit=5)
    row = snap["items"][0]
    assert row["status"] == "error"
    assert row["http_status"] == 429
    assert "rate limited" in (row["error"] or "")
    assert snap["totals"]["error"] == 1


def test_protocol_defaults_and_override():
    assert activity_log.current_protocol() == "gemini"
    activity_log.set_protocol("openai")
    assert activity_log.current_protocol() == "openai"
    entry_id = activity_log.begin(model="m")
    activity_log.finish(entry_id)
    assert activity_log.snapshot()["items"][0]["protocol"] == "openai"


def test_finish_is_idempotent_and_clear_works():
    entry_id = activity_log.begin(model="m")
    activity_log.finish(entry_id, status="ok", prompt_tokens=1)
    activity_log.finish(entry_id, status="error")  # 第二次调用应被忽略
    row = activity_log.snapshot()["items"][0]
    assert row["status"] == "ok"
    assert activity_log.clear() >= 1
    assert activity_log.snapshot()["items"] == []
    assert activity_log.active_count() == 0
