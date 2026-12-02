"""Cookie 保活（续期）的单元测试：只测状态记录与配置读取，不发真实网络请求。"""

from __future__ import annotations

import time

from aistudio_api.application import cookie_keepalive
from aistudio_api.infrastructure.gateway.model_defaults import (
    get_configured_cookie_keepalive,
)


def test_record_account_success_and_failure():
    cookie_keepalive._state["accounts"].clear()
    cookie_keepalive._state["errors"].clear()

    cookie_keepalive.record_account("acc_a", ok=True, changed=True, status=200)
    entry = cookie_keepalive.snapshot()["accounts"]["acc_a"]
    assert entry["ok"] is True
    assert entry["changed"] is True
    assert entry["status"] == 200
    assert entry["last_ok_text"]

    cookie_keepalive.record_account("acc_b", ok=False, status=401, error="signed_out")
    snap = cookie_keepalive.snapshot()
    assert snap["accounts"]["acc_b"]["ok"] is False
    assert "signed_out" in snap["accounts"]["acc_b"]["error"]
    assert snap["errors"][-1]["account_id"] == "acc_b"


def test_snapshot_computes_cookie_age():
    class _Acc:
        id = "acc_age"
        email = "age@example.com"
        auth_user = "0"
        enabled = True
        needs_verification = False
        last_rotated_at = time.time() - 600  # 10 分钟前

    snap = cookie_keepalive.snapshot([_Acc()])
    row = snap["rows"][0]
    assert row["id"] == "acc_age"
    assert row["age_minutes"] is not None
    assert 9.0 <= row["age_minutes"] <= 11.0


def test_keepalive_config_defaults_and_override(tmp_path, monkeypatch):
    # 隔离真实 data 目录里的 keepalive_override.json，避免测试互相污染
    fake = type("_Settings", (), {"data_dir": str(tmp_path / "data")})()
    (tmp_path / "data").mkdir(exist_ok=True)
    monkeypatch.setattr("aistudio_api.config.settings", fake, raising=False)
    cfg = get_configured_cookie_keepalive()
    assert cfg["enabled"] is True
    assert cfg["interval_minutes"] == 5.0

    path = tmp_path / "config.yaml"
    path.write_text(
        "cookie_keepalive:\n  enabled: false\n  interval_minutes: 30\n", encoding="utf-8"
    )
    cfg2 = get_configured_cookie_keepalive(path)
    assert cfg2["enabled"] is False
    assert cfg2["interval_minutes"] == 30.0


def test_refresh_all_skips_when_already_running():
    import asyncio

    cookie_keepalive._state["running"] = True
    try:
        result = asyncio.run(cookie_keepalive.refresh_all(reason="test"))
        assert result["ok"] is False
        assert "进行中" in str(result["error"])
    finally:
        cookie_keepalive._state["running"] = False


def test_pool_import_dedupe_updates_all_siblings_and_clears_cooldown(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from aistudio_api.api.routes_system import PoolImportRequest, pool_import
    from aistudio_api.application.account_rotator import AccountRotator
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_store import AccountStore

    accounts_dir = tmp_path / "accounts"
    monkeypatch.setenv("AISTUDIO_ACCOUNTS_DIR", str(accounts_dir))
    store = AccountStore(accounts_dir=accounts_dir)
    service = AccountService(store)
    rotator = AccountRotator(store)

    a0 = store.save_account(
        name="G0",
        email="u0@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "anchor-1"},
                {"name": "SID", "value": "sid-old"},
                {"name": "SIDCC", "value": "sidcc-old"},
            ]
        },
        auth_user="0",
        cookie_id="cid_1",
        enabled=False,
    )
    a1 = store.save_account(
        name="G1",
        email="u1@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "anchor-1"},
                {"name": "SID", "value": "sid-old"},
                {"name": "SIDCC", "value": "sidcc-old"},
            ]
        },
        auth_user="1",
        cookie_id="cid_1",
        enabled=True,
    )
    rotator.record_session_expired(a1.id)
    assert rotator.get_account_stats(a1.id).session_expired is True

    rt = SimpleNamespace(account_service=service, rotator=rotator, client=None)
    req = PoolImportRequest(
        content='[{"name":"SAPISID","value":"anchor-1"},{"name":"SID","value":"sid-new"},{"name":"SIDCC","value":"sidcc-new"}]',
        verify=False,
        dedupe=True,
    )
    res = asyncio.run(pool_import(req, runtime_state=rt))
    assert res["ok"] is True
    assert res["accounts"][0]["id"] == a1.id
    assert res["accounts"][0]["verdict"] == "updated"
    assert rotator.get_account_stats(a1.id).session_expired is False
