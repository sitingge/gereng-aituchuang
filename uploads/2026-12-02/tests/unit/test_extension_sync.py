"""浏览器扩展桥接与「只更新号池已有账号」同步逻辑单元测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.cookie_parser import (
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.browser import extension_bridge


def _make_runtime(tmp_path, monkeypatch):
    accounts_dir = tmp_path / "accounts"
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("AISTUDIO_ACCOUNTS_DIR", str(accounts_dir))
    fake_settings = SimpleNamespace(data_dir=str(data_dir), proxy_url=None)
    monkeypatch.setattr("aistudio_api.config.settings", fake_settings, raising=False)

    store = AccountStore(accounts_dir=accounts_dir)
    service = AccountService(store)
    rotator = AccountRotator(store)
    rt = SimpleNamespace(account_service=service, rotator=rotator, client=None)
    return store, service, rotator, rt


def test_extension_sync_updates_only_existing_pool_accounts_by_anchor(tmp_path, monkeypatch):
    store, service, rotator, rt = _make_runtime(tmp_path, monkeypatch)
    acc = store.save_account(
        name="PG Account",
        email="pg@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "anchor-pg"},
                {"name": "SID", "value": "sid-old"},
                {"name": "HSID", "value": "hsid-old"},
                {"name": "__Secure-1PSIDTS", "value": "psidts-old"},
            ]
        },
        auth_user="0",
        cookie_id="cid_pg",
    )
    rotator.record_session_expired(acc.id)

    payload = [
        {"name": "SAPISID", "value": "anchor-pg", "domain": ".google.com"},
        {"name": "SID", "value": "sid-new", "domain": ".google.com"},
        {"name": "HSID", "value": "hsid-old", "domain": ".google.com"},
        {"name": "__Secure-1PSIDTS", "value": "psidts-new", "domain": ".google.com"},
    ]
    res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            payload, runtime_state=rt, reason="test_anchor", version="2.0.0", browser_hint="edge"
        )
    )
    assert res["ok"] is True
    assert res["update_only"] is True
    assert res["updated_count"] == 1
    assert res["skipped_unmatched"] is False
    assert len(service.list_accounts()) == 1
    assert rotator.get_account_stats(acc.id).session_expired is False

    stored = load_cookies_from_auth_file(service.get_account_auth_path(acc.id))
    assert stored["__Secure-1PSIDTS"] == "psidts-new"
    assert stored["SID"] == "sid-new"


def test_extension_sync_matches_by_email_when_anchor_rotated(tmp_path, monkeypatch):
    store, service, _, rt = _make_runtime(tmp_path, monkeypatch)
    acc = store.save_account(
        name="ReLogin Account",
        email="user@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "old-anchor"},
                {"name": "SID", "value": "old-sid"},
                {"name": "HSID", "value": "old-hsid"},
            ]
        },
    )

    async def _fake_probe_emails(_cookies, auth_user="0", **_kw):
        return {"0": "USER@example.com"}

    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_account_emails_map",
        _fake_probe_emails,
    )

    payload = [
        {"name": "SAPISID", "value": "brand-new-anchor", "domain": ".google.com"},
        {"name": "SID", "value": "brand-new-sid", "domain": ".google.com"},
        {"name": "HSID", "value": "brand-new-hsid", "domain": ".google.com"},
    ]
    res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            payload, runtime_state=rt, reason="test_email_fallback"
        )
    )
    assert res["ok"] is True
    assert res["updated_count"] == 1
    assert len(service.list_accounts()) == 1

    stored = load_cookies_from_auth_file(service.get_account_auth_path(acc.id))
    assert stored["SAPISID"] == "brand-new-anchor"


def test_extension_sync_skips_unmatched_account_without_creating(tmp_path, monkeypatch):
    store, service, _, rt = _make_runtime(tmp_path, monkeypatch)
    store.save_account(
        name="Only In Pool",
        email="pool@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "pool-anchor"},
                {"name": "SID", "value": "pool-sid"},
                {"name": "HSID", "value": "pool-hsid"},
            ]
        },
    )

    async def _fake_probe_emails(_cookies, auth_user="0", **_kw):
        return {"0": "stranger@example.com"}

    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_account_emails_map",
        _fake_probe_emails,
    )

    payload = [
        {"name": "SAPISID", "value": "stranger-anchor", "domain": ".google.com"},
        {"name": "SID", "value": "stranger-sid", "domain": ".google.com"},
        {"name": "HSID", "value": "stranger-hsid", "domain": ".google.com"},
    ]
    res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            payload, runtime_state=rt, reason="test_skip"
        )
    )
    assert res["ok"] is True
    assert res["updated_count"] == 0
    assert res["skipped_unmatched"] is True
    assert len(service.list_accounts()) == 1


def test_extension_request_refresh_and_wait_roundtrip(tmp_path, monkeypatch):
    _, _, _, rt = _make_runtime(tmp_path, monkeypatch)

    async def _scenario():
        extension_bridge.mark_extension_seen(version="2.0.0", browser_hint="chrome")

        async def _ext_worker():
            cmd = await extension_bridge.wait_for_command(timeout=2.0, version="2.0.0", browser_hint="chrome")
            assert cmd["refresh_requested"] is True
            extension_bridge.report_from_extension(
                request_id=cmd["request_id"],
                ok=False,
                logged_in=False,
                message="浏览器未登录",
            )

        worker = asyncio.create_task(_ext_worker())
        await asyncio.sleep(0.05)
        res = await extension_bridge.request_refresh(force_tab=True, reason="unit", timeout=3.0)
        await worker
        assert res["ok"] is False
        assert res["needs_login"] is True
        assert rt.account_service is not None

    asyncio.run(_scenario())


def test_launcher_prefs_roundtrip(tmp_path, monkeypatch):
    _make_runtime(tmp_path, monkeypatch)
    assert extension_bridge.load_launcher_prefs() == {}
    saved = extension_bridge.save_launcher_prefs({"consent": "accepted", "browser": "chrome"})
    assert saved["consent"] == "accepted"
    assert saved["browser"] == "chrome"
    assert saved["extension_id"] == extension_bridge.EXTENSION_ID
    loaded = extension_bridge.load_launcher_prefs()
    assert loaded["browser"] == "chrome"


def test_extension_import_all_imports_new_and_updates_existing(tmp_path, monkeypatch):
    store, service, _, rt = _make_runtime(tmp_path, monkeypatch)
    existing = store.save_account(
        name="Existing u0",
        email="u0@example.com",
        storage_state={
            "cookies": [
                {"name": "SAPISID", "value": "old-anchor"},
                {"name": "SID", "value": "old-sid"},
                {"name": "HSID", "value": "old-hsid"},
            ]
        },
        auth_user="0",
    )

    async def _fake_probe_infinite(_cookies, **_kw):
        return [
            {"auth_user": "0", "email": "u0@example.com", "tier": "Pro", "status_code": 200},
            {"auth_user": "1", "email": "u1@example.com", "tier": "Free", "status_code": 200},
        ]

    monkeypatch.setattr(
        "aistudio_api.infrastructure.account.cookie_parser.probe_google_accounts_infinite",
        _fake_probe_infinite,
    )

    stores = [
        [
            {"name": "SAPISID", "value": "fresh-anchor", "domain": ".google.com"},
            {"name": "SID", "value": "fresh-sid", "domain": ".google.com"},
            {"name": "HSID", "value": "fresh-hsid", "domain": ".google.com"},
        ]
    ]
    res = asyncio.run(
        extension_bridge.import_all_from_extension(
            stores, runtime_state=rt, name_prefix="Batch", group="default"
        )
    )
    assert res["ok"] is True
    assert res["updated_count"] == 1
    assert res["imported_count"] == 1
    all_accounts = service.list_accounts()
    assert len(all_accounts) == 2
    assert load_cookies_from_auth_file(service.get_account_auth_path(existing.id))["SAPISID"] == "fresh-anchor"
    added = next(a for a in all_accounts if a.id != existing.id)
    assert added.email == "u1@example.com"
    assert added.auth_user == "1"


def test_parse_raw_cookies_accepts_flat_dict():
    from aistudio_api.infrastructure.account.cookie_parser import parse_raw_cookies

    parsed = parse_raw_cookies({"SAPISID": "abc", "SID": "def"})
    assert parsed == {"SAPISID": "abc", "SID": "def"}


def test_pool_logs_and_model_quotas_endpoints(tmp_path, monkeypatch):
    from aistudio_api.api.routes_system import pool_logs, pool_model_quotas
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
    from aistudio_api.infrastructure.utils.logger import get_logger, setup_logging

    store, _service, _rotator, rt = _make_runtime(tmp_path, monkeypatch)
    setup_logging("INFO")
    get_logger("test.diag").info("diag-log-line-check")
    logs_res = asyncio.run(pool_logs(limit=50, level="INFO"))
    assert logs_res["count"] >= 1
    assert any("diag-log-line-check" in str(x["message"]) for x in logs_res["items"])

    store.save_account(
        name="Quota Free",
        email="free@example.com",
        storage_state={"cookies": [{"name": "SAPISID", "value": "q1"}]},
        tier="Free",
    )

    async def _fake_get_models(session=None, force_refresh=False):
        del session, force_refresh
        return [
            {"id": "gemini-3.5-flash", "displayName": "Gemini 3.5 Flash"},
            {"id": "gemini-4-argon", "displayName": "Gemini 4 Argon"},
        ]

    monkeypatch.setattr(model_discovery, "get_models", _fake_get_models)
    quotas_res = asyncio.run(pool_model_quotas(runtime_state=rt, chat_only=True))
    assert quotas_res["ok"] is True
    by_id = {m["id"]: m for m in quotas_res["models"]}
    from aistudio_api.infrastructure.gateway.model_defaults import (
        resolve_tier_quota_limits,
    )

    expected_q = int(resolve_tier_quota_limits("Free", "gemini-3.5-flash").daily_limit)
    assert by_id["gemini-3.5-flash"]["total_quota"] == expected_q
    assert by_id["gemini-3.5-flash"]["remaining_requests"] == expected_q
    assert by_id["gemini-3.5-flash"]["remain_pct"] == 100.0
    assert by_id["gemini-4-argon"]["status"] == "locked"


def test_multi_instance_browser_binding_notify_and_skip_cooldown(tmp_path, monkeypatch):
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.account import cookie_parser
    from aistudio_api.infrastructure.browser import extension_bridge

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    extension_bridge._instances.clear()
    extension_bridge._pending_futures.clear()

    _, _, rotator, rt = _make_runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(extension_bridge, "discover_extension_profiles", list)

    async def _fake_probe_emails(*_args, **_kwargs):
        return {0: "multi@example.com"}

    async def _fake_probe_infinite(*_args, **_kwargs):
        return [{"auth_user": "0", "email": "multi@example.com", "tier": "Free"}]

    monkeypatch.setattr(cookie_parser, "probe_account_emails_map", _fake_probe_emails)
    monkeypatch.setattr(cookie_parser, "probe_google_accounts_infinite", _fake_probe_infinite)

    cookies = [
        {"name": "SAPISID", "value": "sap_1", "domain": ".google.com", "path": "/"},
        {"name": "__Secure-1PSID", "value": "psid_1", "domain": ".google.com", "path": "/"},
        {"name": "__Secure-3PSID", "value": "psid3_1", "domain": ".google.com", "path": "/"},
        {"name": "__Secure-1PAPISID", "value": "papi_1", "domain": ".google.com", "path": "/"},
        {"name": "__Secure-3PAPISID", "value": "papi3_1", "domain": ".google.com", "path": "/"},
        {"name": "SID", "value": "sid_1", "domain": ".google.com", "path": "/"},
        {"name": "HSID", "value": "hsid_1", "domain": ".google.com", "path": "/"},
        {"name": "SSID", "value": "ssid_1", "domain": ".google.com", "path": "/"},
        {"name": "APISID", "value": "apisid_1", "domain": ".google.com", "path": "/"},
    ]

    # 1. 注册两个独立浏览器实例，并测试 notify_config_changed 唤醒 wait_for_command
    extension_bridge.mark_extension_seen(
        version="2.1.0",
        browser_hint="edge",
        instance_id="br_edge_1",
        browser_label="Edge 个人1",
    )
    extension_bridge.mark_extension_seen(
        version="2.1.0",
        browser_hint="chrome",
        instance_id="br_chrome_1",
        browser_label="Chrome 工作",
    )

    async def _run_wait_with_notify():
        wait_task = asyncio.create_task(
            extension_bridge.wait_for_command(
                timeout=2.0,
                version="2.1.0",
                browser_hint="edge",
                instance_id="br_edge_1",
                browser_label="Edge 个人1",
            )
        )
        await asyncio.sleep(0.05)
        extension_bridge.notify_config_changed()
        return await wait_task

    wait_res = asyncio.run(_run_wait_with_notify())
    assert wait_res["config_updated"] is True

    # 2. 导入账号并记录浏览器实例绑定
    imp_res = asyncio.run(
        extension_bridge.import_all_from_extension(
            cookies,
            runtime_state=rt,
            version="2.1.0",
            browser_hint="edge",
            instance_id="br_edge_1",
            browser_label="Edge 个人1",
        )
    )
    assert imp_res["ok"] is True
    assert imp_res["imported_count"] == 1

    overview = extension_bridge.get_browsers_overview(rt)
    assert overview["connected_count"] == 2
    assert len(overview["cookie_id_to_browser"]) == 1
    assert next(iter(overview["cookie_id_to_browser"].values())) == "Edge 个人1"
    edge_inst = next(i for i in overview["instances"] if i["instance_id"] == "br_edge_1")
    assert edge_inst["browser_label"] == "Edge 个人1"
    assert len(edge_inst["accounts"]) == 1

    # 3. Cookie 无变化且账号未冷却时，sync_pool_cookies_only 不应重复调用 clear_cooldown
    clear_calls: list[str] = []
    orig_clear = rotator.clear_cooldown

    def _spy_clear(account_id: str, model: str | None = None):
        clear_calls.append(account_id)
        return orig_clear(account_id, model=model)

    monkeypatch.setattr(rotator, "clear_cooldown", _spy_clear)
    sync_res = asyncio.run(
        extension_bridge.sync_pool_cookies_only(
            cookies,
            runtime_state=rt,
            reason="alarm",
            version="2.1.0",
            browser_hint="edge",
            instance_id="br_edge_1",
            browser_label="Edge 个人1",
        )
    )
    assert sync_res["ok"] is True
    assert sync_res["updated_count"] == 1
    assert sync_res["changed_count"] == 0
    assert clear_calls == []


def test_update_browser_profile_setting_persists_prefs(tmp_path, monkeypatch):
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.browser import extension_bridge

    monkeypatch.setattr(settings, "data_dir", tmp_path)

    res = extension_bridge.update_browser_profile_setting(
        "edge:Profile 1",
        auto_launch=False,
        display_name="Edge 配置2",
    )
    assert res["ok"] is True
    assert res["disabled_profiles"] == ["edge:Profile 1"]
    assert res["profile_aliases"] == {"edge:Profile 1": "Edge 配置2"}

    prefs = extension_bridge.load_launcher_prefs()
    assert prefs["disabled_profiles"] == ["edge:Profile 1"]
    assert prefs["profile_aliases"] == {"edge:Profile 1": "Edge 配置2"}


def test_same_browser_two_profiles_match_exact_instance_ids(tmp_path, monkeypatch):
    from aistudio_api.config import settings
    from aistudio_api.infrastructure.browser import extension_bridge

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    extension_bridge._instances.clear()
    extension_bridge._pending_futures.clear()

    _, _, _, rt = _make_runtime(tmp_path, monkeypatch)

    fake_root = tmp_path / "EdgeUserData"
    for prof_dir, iid in [("Default", "br_aaaa1111bbbb"), ("Profile 1", "br_cccc2222dddd")]:
        p = fake_root / prof_dir
        (p / "Local Extension Settings" / extension_bridge.EXTENSION_ID).mkdir(parents=True)
        (p / "Local Extension Settings" / extension_bridge.EXTENSION_ID / "000003.log").write_bytes(
            f'{{"instanceId":"{iid}"}}'.encode()
        )
        (p / "Secure Preferences").write_text(
            f'{{"extensions":{{"settings":{{"{extension_bridge.EXTENSION_ID}":{{"location":4}}}}}}}}',
            encoding="utf-8",
        )
    (fake_root / "Local State").write_text(
        '{"profile":{"info_cache":{"Default":{"name":"配置1"},"Profile 1":{"name":"配置2"}}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        extension_bridge,
        "_browser_roots",
        lambda: [("edge", "Microsoft Edge", fake_root)],
    )

    extension_bridge.mark_extension_seen(
        version="2.1.0",
        browser_hint="edge",
        instance_id="br_aaaa1111bbbb",
        browser_label="Microsoft Edge",
    )
    extension_bridge.mark_extension_seen(
        version="2.1.0",
        browser_hint="edge",
        instance_id="br_cccc2222dddd",
        browser_label="Microsoft Edge",
    )

    overview = extension_bridge.get_browsers_overview(rt)
    assert len(overview["profiles"]) == 2
    by_dir = {p["profile_dir"]: p for p in overview["profiles"]}
    assert by_dir["Default"]["connected"] is True
    assert by_dir["Default"]["instance_id"] == "br_aaaa1111bbbb"
    assert by_dir["Profile 1"]["connected"] is True
    assert by_dir["Profile 1"]["instance_id"] == "br_cccc2222dddd"


