"""Unit and integration tests for Fronius /surplus-driven PV automation."""

from __future__ import annotations

import json
from typing import Any

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
import pytest

from bosch_dry.cli import _run_command, build_parser as build_cli_parser
from bosch_dry.daemon import (
    build_parser as build_daemon_parser,
    create_app,
    surplus_config_from_args,
)
from bosch_dry.surplus import SurplusConfig, SurplusController
from test_daemon_and_cli import FakeBoschDryManager


class FakeFroniusSurplusServer:
    """In-memory test double mimicking fronius-exporter's GET /surplus endpoint."""

    def __init__(self) -> None:
        self.status_code: int = 200
        self.payload: dict[str, Any] = {
            "surplus": False,
            "state": "OFF",
            "reason": "insufficient_surplus",
            "surplus_watts": -250.0,
            "grid_export_watts": 0.0,
            "battery_soc_percent": 65.0,
            "backup_mode": False,
            "stale": False,
            "hold_remaining_seconds": 0,
            "delay_remaining_seconds": 0,
        }
        self.requests: int = 0

    def set_surplus(self, available: bool, *, watts: float = 1200.0, reason: str | None = None) -> None:
        self.status_code = 200
        self.payload = {
            **self.payload,
            "surplus": available,
            "state": "ON" if available else "OFF",
            "reason": reason or ("grid_export" if available else "insufficient_surplus"),
            "surplus_watts": watts if available else -200.0,
            "grid_export_watts": watts if available else 0.0,
            "stale": False,
        }

    def set_stale(self) -> None:
        self.status_code = 503
        self.payload = {
            **self.payload,
            "surplus": False,
            "state": "OFF",
            "reason": "stale_telemetry",
            "stale": True,
        }

    def build_app(self) -> web.Application:
        app = web.Application()

        async def handle_surplus(request: web.Request) -> web.Response:
            self.requests += 1
            return web.json_response(self.payload, status=self.status_code)

        app.router.add_get("/surplus", handle_surplus)
        return app


@pytest.mark.asyncio
async def test_surplus_power_strategy_transitions_and_manual_override() -> None:
    fronius = FakeFroniusSurplusServer()
    mgr = FakeBoschDryManager()
    # Start powered on with no PV surplus
    assert mgr.record.is_on is True

    async with TestServer(fronius.build_app()) as f_server:
        url = f"{str(f_server.make_url('')).rstrip('/')}/surplus"
        cfg = SurplusConfig(
            url=url,
            enabled=True,
            strategy="power",
            on_mode="laundry",
            on_humidity=40,
            max_errors=2,
        )
        ctrl = SurplusController(mgr, cfg)  # type: ignore[arg-type]
        try:
            # 1) Initial sync with surplus=False turns unit off
            st = await ctrl.poll_once()
            assert st["active"] is False
            assert st["applied_surplus"] is False
            assert st["last_action"] == "power_off"
            assert mgr.record.is_on is False

            # 2) Manual power-on while surplus remains False is NOT overridden
            await mgr.set_power(True)
            assert mgr.record.is_on is True
            st = await ctrl.poll_once()
            assert st["active"] is False
            assert st["applied_surplus"] is False
            assert mgr.record.is_on is True  # manual override preserved

            # 3) Surplus flips False -> True: ensures power ON + applies mode & humidity
            await mgr.set_power(False)
            fronius.set_surplus(True, watts=1850.0)
            st = await ctrl.poll_once()
            assert st["active"] is True
            assert st["applied_surplus"] is True
            assert st["last_action"] == "power_on"
            assert st["surplus_watts"] == 1850.0
            assert mgr.record.is_on is True
            assert mgr.record.to_dict()["mode"] == "laundry"
            assert mgr.record.to_dict()["target_humidity"] == 40

            # 4) Manual power-off while surplus stays True is respected
            await mgr.set_power(False)
            st = await ctrl.poll_once()
            assert st["applied_surplus"] is True
            assert mgr.record.is_on is False

            # 5) Turn back on, then HTTP 503 stale fail-safe turns unit OFF immediately
            await mgr.set_power(True)
            fronius.set_stale()
            st = await ctrl.poll_once()
            assert st["active"] is False
            assert st["applied_surplus"] is False
            assert st["last_status_code"] == 503
            assert st["last_action"] == "power_off"
            assert mgr.record.is_on is False
        finally:
            await ctrl.stop()


@pytest.mark.asyncio
async def test_surplus_power_skips_tank_full_offline_and_fails_safe_on_errors() -> None:
    fronius = FakeFroniusSurplusServer()
    fronius.set_surplus(True)
    mgr = FakeBoschDryManager()
    await mgr.set_power(False)

    async with TestServer(fronius.build_app()) as f_server:
        url = f"{str(f_server.make_url('')).rstrip('/')}/surplus"
        ctrl = SurplusController(
            mgr,  # type: ignore[arg-type]
            SurplusConfig(url=url, enabled=True, strategy="power", max_errors=2),
        )
        try:
            # Tank full -> skips turning on without marking applied
            mgr.record.update_sensor({**mgr.record.sensor, "waterTankFull": True})  # type: ignore[arg-type]
            st = await ctrl.poll_once()
            assert st["last_action"] == "skipped_tank_full"
            assert st["applied_surplus"] is None
            assert mgr.record.is_on is False

            # Tank emptied, but device offline -> skips until online
            mgr.record.update_sensor({**mgr.record.sensor, "waterTankFull": False})  # type: ignore[arg-type]
            mgr.record.update_info({**mgr.record.info, "online": False})  # type: ignore[arg-type]
            st = await ctrl.poll_once()
            assert st["last_action"] == "skipped_offline"
            assert st["applied_surplus"] is None
            assert mgr.record.is_on is False

            # Device back online -> applies power on
            mgr.record.update_info({**mgr.record.info, "online": True})  # type: ignore[arg-type]
            st = await ctrl.poll_once()
            assert st["last_action"] == "power_on"
            assert st["applied_surplus"] is True
            assert mgr.record.is_on is True

            # Single HTTP 500 error (1/2) holds current state
            fronius.status_code = 500
            st = await ctrl.poll_once()
            assert st["consecutive_errors"] == 1
            assert mgr.record.is_on is True

            # Second consecutive error (2/2) triggers fail-safe OFF
            st = await ctrl.poll_once()
            assert st["consecutive_errors"] == 2
            assert st["active"] is False
            assert st["applied_surplus"] is False
            assert st["last_action"] == "power_off"
            assert mgr.record.is_on is False
        finally:
            await ctrl.stop()


@pytest.mark.asyncio
async def test_surplus_humidity_strategy_boost_and_restore() -> None:
    fronius = FakeFroniusSurplusServer()
    mgr = FakeBoschDryManager()
    assert mgr.record.is_on is True
    assert mgr.record.to_dict()["target_humidity"] == 55
    assert mgr.record.to_dict()["mode"] == "auto"

    async with TestServer(fronius.build_app()) as f_server:
        url = f"{str(f_server.make_url('')).rstrip('/')}/surplus"
        cfg = SurplusConfig(
            url=url,
            enabled=True,
            strategy="humidity",
            on_humidity=40,
            on_mode="auto",
        )
        ctrl = SurplusController(mgr, cfg)  # type: ignore[arg-type]
        try:
            # Initial poll: no surplus -> leaves baseline 55% untouched
            st = await ctrl.poll_once()
            assert st["applied_surplus"] is False
            assert mgr.record.to_dict()["target_humidity"] == 55

            # Surplus ON -> lowers setpoint to 40% and remembers baseline 55%
            fronius.set_surplus(True)
            st = await ctrl.poll_once()
            assert st["applied_surplus"] is True
            assert st["last_action"] == "humidity_boost"
            assert st["saved_humidity"] == 55
            assert mgr.record.to_dict()["target_humidity"] == 40

            # Manual tweak while surplus stays ON is respected
            await mgr.set_humidity(45)
            st = await ctrl.poll_once()
            assert mgr.record.to_dict()["target_humidity"] == 45

            # Surplus OFF -> restores saved baseline 55%
            fronius.set_surplus(False)
            st = await ctrl.poll_once()
            assert st["applied_surplus"] is False
            assert st["last_action"] == "humidity_restore"
            assert mgr.record.to_dict()["target_humidity"] == 55
            assert mgr.record.is_on is True  # stays powered on

            # Powered off -> skips humidity boost cleanly
            await mgr.set_power(False)
            fronius.set_surplus(True)
            st = await ctrl.poll_once()
            assert st["last_action"] == "skipped_powered_off"
            assert mgr.record.is_on is False
        finally:
            await ctrl.stop()


@pytest.mark.asyncio
async def test_daemon_surplus_http_metrics_and_cli(capsys: pytest.CaptureFixture[str]) -> None:
    fronius = FakeFroniusSurplusServer()
    fronius.set_surplus(True, watts=2100.0)
    mgr = FakeBoschDryManager()
    await mgr.set_power(False)

    async with TestServer(fronius.build_app()) as f_server:
        surplus_url = f"{str(f_server.make_url('')).rstrip('/')}/surplus"
        ctrl = SurplusController(mgr, SurplusConfig())  # type: ignore[arg-type]
        app = create_app(mgr, surplus=ctrl)  # type: ignore[arg-type]

        async with TestServer(app) as server:
            base = str(server.make_url("")).rstrip("/")
            async with ClientSession() as http:
                # Initially unconfigured
                async with http.get(f"{base}/surplus") as r:
                    assert r.status == 200
                    st = await r.json()
                    assert st["configured"] is False
                    assert st["enabled"] is False

                # Enabling without URL fails with 400
                async with http.post(f"{base}/surplus", json={"enabled": True}) as r:
                    assert r.status == 400

                # Configure and enable via CLI `bosch-dry surplus on`
                cli_parser = build_cli_parser()
                args = cli_parser.parse_args(
                    [
                        "surplus",
                        "on",
                        "--url",
                        surplus_url,
                        "--strategy",
                        "power",
                        "--mode",
                        "auto",
                        "--humidity",
                        "45",
                        "--json",
                        "--daemon-url",
                        base,
                    ]
                )
                rc = await _run_command(args)
                assert rc == 0
                out = json.loads(capsys.readouterr().out)
                assert out["enabled"] is True
                assert out["active"] is True
                assert out["applied_surplus"] is True
                assert mgr.record.is_on is True
                assert mgr.record.to_dict()["target_humidity"] == 45

                # Health, /status, CLI default status, and Prometheus metrics reflect surplus status
                async with http.get(f"{base}/health") as r:
                    health = await r.json()
                    assert health["surplus_enabled"] is True
                    assert health["surplus_active"] is True

                async with http.get(f"{base}/status") as r:
                    dev_status = await r.json()
                    assert dev_status["surplus"]["enabled"] is True
                    assert dev_status["surplus"]["active"] is True
                    assert dev_status["surplus"]["surplus_watts"] == 2100.0

                args = cli_parser.parse_args(["--daemon-url", base])
                rc = await _run_command(args)
                assert rc == 0
                pretty_status = capsys.readouterr().out
                assert "PV surplus:" in pretty_status
                assert "enabled (power)" in pretty_status
                assert "+2100 W" in pretty_status
                assert "allowed range" not in pretty_status
                assert "(auto, night, laundry)" not in pretty_status
                lines = [line.strip() for line in pretty_status.splitlines() if line.strip()]
                status_idx = next(i for i, ln in enumerate(lines) if ln.startswith("Status:"))
                assert lines[status_idx + 1].startswith("Info:")
                assert "tank OK" in lines[status_idx]
                assert "lock unlocked" in lines[status_idx]
                assert "display on" in lines[status_idx]
                assert "laundry constant" in lines[status_idx]

                # Verbose mode (-v) reveals allowed humidity range and mode list
                args = cli_parser.parse_args(["-v", "--daemon-url", base])
                rc = await _run_command(args)
                assert rc == 0
                verbose_status = capsys.readouterr().out
                assert "allowed range:" in verbose_status
                assert "(auto, night, laundry)" in verbose_status

                async with http.get(f"{base}/metrics") as r:
                    text = await r.text()
                    assert "bosch_dry_surplus_enabled 1.0" in text
                    assert "bosch_dry_surplus_active 1.0" in text
                    assert "bosch_dry_surplus_applied 1.0" in text
                    assert "bosch_dry_surplus_last_poll_status 200.0" in text

                # CLI `bosch-dry surplus off` pauses automation without turning unit off
                args = cli_parser.parse_args(["surplus", "off", "--json", "--daemon-url", base])
                rc = await _run_command(args)
                assert rc == 0
                out = json.loads(capsys.readouterr().out)
                assert out["enabled"] is False
                assert mgr.record.is_on is True

                # CLI `bosch-dry surplus` (status) works
                args = cli_parser.parse_args(["surplus", "--json", "--daemon-url", base])
                rc = await _run_command(args)
                assert rc == 0
                out = json.loads(capsys.readouterr().out)
                assert out["configured"] is True
                assert out["enabled"] is False
        await ctrl.stop()


def test_surplus_config_from_env_and_daemon_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOSCH_DRY_SURPLUS_URL", "http://arpi:9184/surplus")
    monkeypatch.setenv("BOSCH_DRY_SURPLUS_STRATEGY", "humidity")
    monkeypatch.setenv("BOSCH_DRY_SURPLUS_HUMIDITY", "40")
    monkeypatch.setenv("BOSCH_DRY_SURPLUS_OFF_HUMIDITY", "55")
    monkeypatch.delenv("BOSCH_DRY_SURPLUS_ENABLED", raising=False)

    cfg = SurplusConfig.from_env()
    assert cfg.url == "http://arpi:9184/surplus"
    assert cfg.enabled is True
    assert cfg.strategy == "humidity"
    assert cfg.on_humidity == 40
    assert cfg.off_humidity == 55

    # CLI flags override env vars
    parser = build_daemon_parser()
    args = parser.parse_args(
        ["--surplus-strategy", "power", "--no-surplus-enabled", "--surplus-interval", "15"]
    )
    merged = surplus_config_from_args(args)
    assert merged.strategy == "power"
    assert merged.enabled is False
    assert merged.poll_interval == 15.0
