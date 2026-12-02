"""报错环形缓冲的单元测试。"""

from __future__ import annotations

from aistudio_api.infrastructure.utils import error_log


def setup_function() -> None:
    error_log.clear_errors()


def test_record_and_list_errors():
    first = error_log.record_error(
        path="/v1/chat/completions",
        status=401,
        message="missing api key",
        code="UNAUTHENTICATED",
        model="gemini-3.8-flash",
        source="http",
    )
    second = error_log.record_error(
        path="/v1beta/models/x:generateContent",
        status=429,
        message="rate limited",
        code="RESOURCE_EXHAUSTED",
        account_id="acc_1",
        auth_user="0",
        upstream_body='{"error":{"status":"RESOURCE_EXHAUSTED"}}',
        source="http",
    )
    assert first["id"].startswith("err_")
    assert second["id"] != first["id"]

    items = error_log.list_errors(limit=10)
    assert [it["id"] for it in items] == [second["id"], first["id"]]  # 倒序

    only_429 = error_log.list_errors(limit=10, status=429)
    assert len(only_429) == 1
    assert only_429[0]["account_id"] == "acc_1"
    assert "RESOURCE_EXHAUSTED" in (only_429[0]["upstream_body"] or "")

    detail = error_log.get_error(second["id"])
    assert detail is not None and detail["status"] == 429
    assert error_log.get_error("err_not_exist") is None


def test_summary_and_clear():
    error_log.record_error(path="/v1", status=500, message="boom", code="INTERNAL")
    error_log.record_error(path="/v1", status=500, message="boom2", code="INTERNAL")
    summary = error_log.summary()
    assert summary["count"] == 2
    assert summary["totals"]["500:INTERNAL"] == 2

    cleared = error_log.clear_errors()
    assert cleared == 2
    assert error_log.summary()["count"] == 0


def test_record_takes_account_from_attempt_context():
    """报错必须能归因到「这次用的是哪个号」。"""
    from aistudio_api.infrastructure.utils.attempt_context import (
        clear_attempt_account,
        current_attempt_account,
        set_attempt_account,
    )

    set_attempt_account(
        account_id="acc_ctx",
        email="ctx@example.com",
        auth_user="2",
        model="gemini-3.8-flash",
        attempt=1,
    )
    assert current_attempt_account()["account_id"] == "acc_ctx"
    record = error_log.record_error(
        path="/v1beta/models/gemini-3.8-flash:generateContent",
        status=429,
        message="rate limited",
    )
    assert record["account_id"] == "acc_ctx"
    assert record["account_email"] == "ctx@example.com"
    assert record["auth_user"] == "2"
    assert record["model"] == "gemini-3.8-flash"

    # 显式传参优先于上下文
    explicit = error_log.record_error(
        path="/v1/chat/completions",
        status=500,
        message="boom",
        account_id="acc_explicit",
        account_email="explicit@example.com",
    )
    assert explicit["account_id"] == "acc_explicit"
    assert explicit["account_email"] == "explicit@example.com"

    clear_attempt_account()
    assert current_attempt_account() is None
    anonymous = error_log.record_error(path="/v1/chat/completions", status=401, message="no key")
    assert anonymous["account_id"] is None


def test_record_keeps_traceback_and_clips_long_body():
    try:
        raise ValueError("synthetic failure")
    except ValueError as exc:
        record = error_log.record_error(
            path="/v1/test",
            status=500,
            message="synthetic",
            exc=exc,
            upstream_body="x" * 30000,
            detail={"k": "v"},
        )
    assert record["exc_type"] == "ValueError"
    assert "synthetic failure" in (record["traceback"] or "")
    assert "[已截断" in (record["upstream_body"] or "")
    assert '"k"' in (record["detail"] or "")
