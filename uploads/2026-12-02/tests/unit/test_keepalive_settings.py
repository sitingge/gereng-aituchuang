"""Cookie 续期参数可自由修改（控制台覆盖 config.yaml）的测试。"""

from __future__ import annotations

from aistudio_api.infrastructure.gateway import model_defaults


def test_override_file_wins_over_yaml(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "cookie_keepalive:\n  enabled: true\n  interval_minutes: 30\n", encoding="utf-8"
    )

    fake = type("_Settings", (), {"data_dir": str(data_dir)})()
    monkeypatch.setattr("aistudio_api.config.settings", fake, raising=False)
    # 只有 yaml 时按 yaml
    assert model_defaults.get_configured_cookie_keepalive(cfg_path)["interval_minutes"] == 30.0

    # 控制台改成 2 分钟后，覆盖 yaml
    model_defaults.set_cookie_keepalive({"interval_minutes": 2}, cfg_path)
    merged = model_defaults.get_configured_cookie_keepalive(cfg_path)
    assert merged["interval_minutes"] == 2.0
    assert (data_dir / "keepalive_override.json").is_file()


def test_interval_is_clamped_and_guarded(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    fake = type("_Settings", (), {"data_dir": str(data_dir)})()
    monkeypatch.setattr("aistudio_api.config.settings", fake, raising=False)

    merged = model_defaults.set_cookie_keepalive({"interval_minutes": 1000})
    assert merged["interval_minutes"] == 240.0
    merged = model_defaults.set_cookie_keepalive({"interval_minutes": 0})
    assert merged["interval_minutes"] == 1.0
    # 非法类型被忽略，保留旧值
    merged = model_defaults.set_cookie_keepalive({"interval_minutes": "abc"})
    assert merged["interval_minutes"] == 1.0


def test_enabled_toggle_persists(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    fake = type("_Settings", (), {"data_dir": str(data_dir)})()
    monkeypatch.setattr("aistudio_api.config.settings", fake, raising=False)
    model_defaults.set_cookie_keepalive({"enabled": False})
    assert model_defaults.get_configured_cookie_keepalive()["enabled"] is False
    model_defaults.set_cookie_keepalive({"enabled": True})
    assert model_defaults.get_configured_cookie_keepalive()["enabled"] is True
