"""浏览器续期能力的单元测试（不启动真浏览器、不发网络请求）。"""

from __future__ import annotations

from aistudio_api.infrastructure.browser import browser_cookies, browser_session


def test_looks_logged_out_detects_login_pages():
    assert browser_session._looks_logged_out("https://aistudio.google.com/welcome") is True
    assert (
        browser_session._looks_logged_out(
            "https://accounts.google.com/ServiceLogin?continue=x"
        )
        is True
    )
    assert browser_session._looks_logged_out("https://aistudio.google.com/prompts/new") is False
    assert browser_session._looks_logged_out("https://aistudio.google.com/") is False


def test_extract_google_cookies_filters_and_prefers_aistudio():
    raw = [
        {"name": "SID", "value": "sid-value", "domain": ".google.com"},
        {"name": "SAPISID", "value": "sapi", "domain": ".google.com"},
        {"name": "SID", "value": "sid-aistudio", "domain": "aistudio.google.com"},
        {"name": "NID", "value": "nid", "domain": ".google.com"},
        {"name": "__Secure-1PSIDTS", "value": "", "domain": ".google.com"},
    ]
    jar = browser_session._extract_google_cookies(raw)
    assert jar["SID"] == "sid-aistudio"  # aistudio 域名优先
    assert jar["SAPISID"] == "sapi"
    assert "NID" not in jar
    assert "__Secure-1PSIDTS" not in jar  # 空值被丢弃


def test_to_playwright_cookies_sets_domain_and_samesite():
    items = browser_session._to_playwright_cookies(
        {"SID": "x", "__Secure-1PSIDTS": "y", "LSID": "z", "EMPTY": ""}
    )
    assert len(items) == 3
    sid = next(i for i in items if i["name"] == "SID")
    psidts = next(i for i in items if i["name"] == "__Secure-1PSIDTS")
    lsid = next(i for i in items if i["name"] == "LSID")
    assert sid["domain"] == ".google.com"
    assert sid["sameSite"] == "Lax"
    assert sid["httpOnly"] is False
    assert sid["expires"] > 0
    assert psidts["sameSite"] == "None"
    assert psidts["secure"] is True
    assert psidts["httpOnly"] is True
    assert lsid["domain"] == "accounts.google.com"


def test_list_browser_profiles_returns_paths():
    rows = browser_cookies.list_browser_profiles()
    assert isinstance(rows, list)
    for row in rows:
        assert {"browser", "profile", "path"} <= set(row)
        assert row["path"].endswith("Cookies")


def test_profile_dir_created(tmp_path, monkeypatch):
    class _S:
        data_dir = str(tmp_path)

    monkeypatch.setattr("aistudio_api.config.settings", _S(), raising=False)
    path = browser_session.profile_dir("acc_test")
    assert path.is_dir()
    assert path.name == "acc_test"
    assert browser_session.has_profile("acc_test") is False
    (path / "marker").write_text("x", encoding="utf-8")
    assert browser_session.has_profile("acc_test") is True
