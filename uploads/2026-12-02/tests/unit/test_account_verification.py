"""账号「需要身份验证」标记的单元测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from aistudio_api.domain.errors import (
    AccountVerificationRequiredError,
    classify_error,
    is_account_verification_required_payload,
    is_captcha_challenge_payload,
)
from aistudio_api.infrastructure.account.account_store import AccountStore


def _make_store(tmp_path: Path) -> AccountStore:
    return AccountStore(tmp_path / "accounts")


def _add_account(store: AccountStore) -> str:
    account = store.save_account(
        name="verify-test",
        email="verify@example.com",
        storage_state={"cookies": [{"name": "SAPISID", "value": "synthetic-value"}]},
    )
    return account.id


def test_mark_and_clear_needs_verification(tmp_path):
    store = _make_store(tmp_path)
    account_id = _add_account(store)

    marked = store.mark_needs_verification(account_id, "must be verified")
    assert marked is not None
    assert marked.needs_verification is True
    assert marked.enabled is False
    assert marked.verification_reason == "must be verified"

    # 重新读盘也要保留（meta.json / registry.json 落盘）
    reloaded = store.get_account(account_id)
    assert reloaded is not None and reloaded.needs_verification is True
    assert [acc.id for acc in store.list_needing_verification()] == [account_id]

    cleared = store.clear_needs_verification(account_id)
    assert cleared is not None
    assert cleared.needs_verification is False
    assert cleared.enabled is True
    assert cleared.verification_reason is None
    assert store.list_needing_verification() == []


def test_mark_needs_verification_handles_unknown_account(tmp_path):
    store = _make_store(tmp_path)
    assert store.mark_needs_verification("acc_not_exist", "x") is None
    assert store.clear_needs_verification("acc_not_exist") is None


@pytest.mark.parametrize(
    "body",
    [
        "Your account must be verified to use the Gemini API",
        "https://aistudio.google.com/verify-account",
        "Please verify your identity to continue",
        "account verification required",
        "此账号需要验证后才能使用",
    ],
)
def test_verification_payload_detected(body):
    assert is_account_verification_required_payload(body) is True


def test_verification_payload_not_confused_with_plain_403():
    assert is_account_verification_required_payload("permission denied") is False
    err = classify_error(403, '{"error":{"code":7,"message":"quota"}')
    assert not isinstance(err, AccountVerificationRequiredError)


@pytest.mark.parametrize(
    "body",
    [
        "<!DOCTYPE html><html><body>请扫描此二维码，以验证您是真人</body></html>",
        '{"error":{"code":7,"message":"recaptcha challenge required"}}',
        "https://www.google.com/sorry/index?continue=https://aistudio.google.com",
        "Our systems have detected unusual traffic from your computer network",
        "verification: captcha",
    ],
)
def test_captcha_challenge_detected(body):
    assert is_captcha_challenge_payload(body) is True


def test_captcha_html_classified_as_verification_not_transport():
    html = (
        "<!DOCTYPE html><html><body>"
        "<h1>请扫描此二维码，以验证您是真人</h1><div class='g-recaptcha'></div>"
        "</body></html>"
    )
    err = classify_error(403, html, "text/html")
    assert isinstance(err, AccountVerificationRequiredError)
    assert "reCAPTCHA" in str(err)


def test_classify_error_maps_verification_403():
    body = '{"error":{"code":7,"message":"Account must be verified before use"}}'
    err = classify_error(403, body)
    assert isinstance(err, AccountVerificationRequiredError)
