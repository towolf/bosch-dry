"""Tests for SingleKey auth code parsing and atomic config storage."""

from __future__ import annotations

import stat

import pytest

from bosch_dry.auth import AuthConfig, ConfigStore, extract_auth_code, login_url_for_brand


def test_extract_auth_code_variants() -> None:
    console_line = (
        "Failed to launch 'com.bosch.tt.dashtt.pointt://app/login"
        "?code=ABC_123-1&scope=openid&state=xyz' because the scheme does not have a registered handler."
    )
    assert extract_auth_code(console_line) == "ABC_123-1"

    redirect_url = "com.bosch.tt.dashtt.pointt://app/login?state=xyz&code=DEF%2B456-1#frag"
    assert extract_auth_code(redirect_url) == "DEF%2B456-1"

    assert extract_auth_code("  'RAWCODE-1'  ") == "RAWCODE-1"


def test_login_url_brands() -> None:
    assert "tt_bsch" in login_url_for_brand("bosch")
    assert "tt_bud" in login_url_for_brand("buderus")


def test_config_store_roundtrip_and_permissions(tmp_path) -> None:
    cfg_path = tmp_path / "subdir" / "config.json"
    store = ConfigStore(cfg_path)
    assert not store.exists()

    cfg = AuthConfig(
        token="jwt.token.here",
        refresh_token="refresh-123",
        client_id="a" * 64,
        brand="bosch",
        region="euc1",
        default_serial="86DM-580-123",
        titles={"86DM-580-123": "Basement Dry 6000i"},
    )
    with store.lock():
        store.save(cfg)

    assert store.exists()
    mode = stat.S_IMODE(cfg_path.stat().st_mode)
    assert mode == 0o600

    loaded = store.load()
    assert loaded.token == "jwt.token.here"
    assert loaded.refresh_token == "refresh-123"
    assert loaded.client_id == "a" * 64
    assert loaded.default_serial == "86DM-580-123"
    assert loaded.titles == {"86DM-580-123": "Basement Dry 6000i"}


def test_config_store_missing_raises(tmp_path) -> None:
    store = ConfigStore(tmp_path / "missing.json")
    with pytest.raises(FileNotFoundError):
        store.load()
