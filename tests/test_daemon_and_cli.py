"""Integration tests for the aiohttp HTTP/JSON + SSE daemon and CLI."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from aiohttp import ClientSession
from aiohttp.test_utils import TestServer
import pytest

from bosch_dry.cli import _run_command, build_parser
from bosch_dry.client import DeviceNotFoundError
from bosch_dry.daemon import create_app
from bosch_dry.state import DeviceRecord


class FakeBoschDryManager:
    """In-memory double of BoschDryManager for fast HTTP/SSE and CLI tests."""

    def __init__(self) -> None:
        self.record = DeviceRecord(serial="86DM-580-999")
        self.record.update_info(
            {
                "online": True,
                "signalStrength": -55,
                "network": {"signalQuality": "excellent"},
                "appliance": {"type": "dry_6000i_v2", "firmwareVersion": "02.00.00"},
                "gateway": {"firmwareVersion": "2.0.1", "hardwareVersion": "G10-4"},
                "matterSecret": "DO-NOT-LEAK",
            }
        )
        self.record.merge_shadow(
            {
                "reported": {
                    "powerEnabled": True,
                    "opMode": "auto",
                    "humiditySetpoint": 55,
                    "childLockEnabled": False,
                    "displayEnabled": True,
                    "offTimestamp": 0,
                    "laundryModeTimestamp": 0,
                }
            }
        )
        self.record.update_sensor(
            {
                "relHumidity": 61,
                "roomTemperature": 20.5,
                "idleState": False,
                "waterTankFull": False,
                "defrostingActive": False,
                "timestamp": 1_700_000_000,
            }
        )
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.mqtt_connected = True

    @property
    def is_connected(self) -> bool:
        return self.mqtt_connected

    def health_info(self) -> dict[str, Any]:
        return {
            "ok": self.mqtt_connected,
            "mqtt_connected": self.mqtt_connected,
            "region": "euc1",
            "devices": 1,
            "dehumidifiers": 1,
            "token_expires_at": "2026-12-18T17:00:00+00:00",
            "last_heartbeat_at": "2026-12-18T16:10:00+00:00",
            "last_heartbeat_status": 200,
        }

    def list_records(self) -> list[DeviceRecord]:
        return [self.record]

    def resolve_serial(self, serial: str | None = None) -> str:
        if serial is None or serial in (self.record.serial, "dry 6000i v2"):
            return self.record.serial
        raise DeviceNotFoundError(f"Unknown device {serial!r}")

    def get_record(self, serial: str | None = None) -> DeviceRecord:
        self.resolve_serial(serial)
        return self.record

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def _emit(self, event: str) -> None:
        payload = {
            "event": event,
            "serial": self.record.serial,
            "state": self.record.to_dict(),
            "timestamp": "2026-12-18T16:15:00+00:00",
        }
        for q in list(self._subscribers):
            q.put_nowait(payload)

    async def refresh(self, serial: str | None = None, *, heartbeat: bool = True) -> DeviceRecord:
        self.resolve_serial(serial)
        return self.record

    async def set_power(
        self, on: bool, *, mode: str | None = None, serial: str | None = None
    ) -> DeviceRecord:
        self.resolve_serial(serial)
        update: dict[str, Any] = {"powerEnabled": bool(on)}
        if on and mode:
            update["opMode"] = self.record.validate_mode(mode)
        self.record.merge_shadow({"reported": update})
        self._emit("shadow")
        return self.record

    async def set_mode(self, mode: str, *, serial: str | None = None) -> DeviceRecord:
        self.resolve_serial(serial)
        validated = self.record.validate_mode(mode)
        self.record.merge_shadow({"reported": {"opMode": validated}})
        self._emit("shadow")
        return self.record

    async def set_humidity(
        self, percent: float, *, serial: str | None = None
    ) -> tuple[DeviceRecord, int]:
        self.resolve_serial(serial)
        snapped = self.record.validate_and_snap_humidity(percent)
        self.record.merge_shadow({"reported": {"humiditySetpoint": snapped}})
        self._emit("shadow")
        return self.record, snapped

    async def set_child_lock(
        self, enabled: bool, *, serial: str | None = None
    ) -> DeviceRecord:
        self.resolve_serial(serial)
        self.record.merge_shadow({"reported": {"childLockEnabled": bool(enabled)}})
        self._emit("shadow")
        return self.record

    async def set_display(
        self, enabled: bool, *, serial: str | None = None
    ) -> DeviceRecord:
        self.resolve_serial(serial)
        self.record.merge_shadow({"reported": {"displayEnabled": bool(enabled)}})
        self._emit("shadow")
        return self.record

    async def set_off_timer(
        self, minutes: int, *, serial: str | None = None
    ) -> DeviceRecord:
        self.resolve_serial(serial)
        if not 0 <= minutes <= 1440:
            raise ValueError("Off timer out of range")
        import time
        end = int(time.time()) + minutes * 60 if minutes else 0
        self.record.merge_shadow({"reported": {"offTimestamp": end}})
        self._emit("shadow")
        return self.record

    async def set_on_timer(
        self, minutes: int, *, serial: str | None = None
    ) -> DeviceRecord:
        self.resolve_serial(serial)
        if not 0 <= minutes <= 1440:
            raise ValueError("On timer out of range")
        import time
        end = int(time.time()) + minutes * 60 if minutes else 0
        self.record.merge_shadow({"reported": {"onTimestamp": end}})
        self._emit("shadow")
        return self.record

    async def set_laundry_timer(
        self, hours: int, *, serial: str | None = None
    ) -> DeviceRecord:
        self.resolve_serial(serial)
        if not 0 <= hours <= 12:
            raise ValueError("Laundry timer out of range")
        end = 1_700_000_000 + hours * 3600 if hours else 0
        self.record.merge_shadow({"reported": {"laundryModeTimestamp": end}})
        self._emit("shadow")
        return self.record


@pytest.mark.asyncio
async def test_daemon_http_endpoints_and_sse() -> None:
    mgr = FakeBoschDryManager()
    app = create_app(mgr)  # type: ignore[arg-type]

    async with TestServer(app) as server:
        base = str(server.make_url("")).rstrip("/")
        async with ClientSession() as http:
            # Health & status
            async with http.get(f"{base}/health") as r:
                assert r.status == 200
                health = await r.json()
                assert health["ok"] is True
                assert health["dehumidifiers"] == 1

            async with http.get(f"{base}/status") as r:
                assert r.status == 200
                st = await r.json()
                assert st["serial"] == "86DM-580-999"
                assert st["current_humidity"] == 61
                assert st["target_humidity"] == 55

            # Prometheus /metrics endpoint
            async with http.get(f"{base}/metrics") as r:
                assert r.status == 200
                assert "text/plain" in r.headers["Content-Type"]
                text = await r.text()
                assert "bosch_dry_mqtt_connected 1.0" in text
                assert 'bosch_dry_humidity_percent{name="Dry 6000i v2",serial="86DM-580-999"} 61.0' in text
                assert 'bosch_dry_target_humidity_percent{name="Dry 6000i v2",serial="86DM-580-999"} 55.0' in text
                assert 'bosch_dry_temperature_celsius{name="Dry 6000i v2",serial="86DM-580-999"} 20.5' in text
                assert 'bosch_dry_drying{name="Dry 6000i v2",serial="86DM-580-999"} 1.0' in text
                assert 'bosch_dry_mode{mode="auto",name="Dry 6000i v2",serial="86DM-580-999"} 1.0' in text
                assert 'bosch_dry_signal_quality{name="Dry 6000i v2",serial="86DM-580-999"} 4.0' in text
                assert "DO-NOT-LEAK" not in text

            # Raw endpoint redacts Matter secrets
            async with http.get(f"{base}/raw") as r:
                assert r.status == 200
                raw = await r.json()
                assert raw["info"]["matterSecret"] == "<REDACTED>"

            # Humidity snapping & validation
            async with http.post(f"{base}/humidity", json={"humidity": 48}) as r:
                assert r.status == 200
                data = await r.json()
                assert data["target_humidity"] == 50
                assert data["applied_humidity"] == 50

            async with http.post(f"{base}/humidity", json={"humidity": 10}) as r:
                assert r.status == 400

            # Display & off-timer endpoints
            async with http.post(f"{base}/display", json={"enabled": False}) as r:
                assert r.status == 200
                assert (await r.json())["display_enabled"] is False

            async with http.post(f"{base}/off-timer", json={"minutes": 45}) as r:
                assert r.status == 200
                data = await r.json()
                assert data["off_timer_minutes"] == 45

            async with http.post(f"{base}/off-timer", json={"minutes": -5}) as r:
                assert r.status == 400

            # Multi-control endpoint
            async with http.post(
                f"{base}/control",
                json={
                    "power": True,
                    "mode": "laundry",
                    "child_lock": True,
                    "display": True,
                    "off_timer": 0,
                    "laundry_timer": 4,
                },
            ) as r:
                assert r.status == 200
                data = await r.json()
                assert data["mode"] == "laundry"
                assert data["child_lock"] is True
                assert data["display_enabled"] is True
                assert data["off_timer_minutes"] == 0

            # SSE stream delivers initial snapshot + live change
            async with http.get(f"{base}/events") as sse:
                assert sse.status == 200
                ev_line = (await sse.content.readline()).decode().strip()
                data_line = (await sse.content.readline()).decode().strip()
                assert ev_line == "event: snapshot"
                snap = json.loads(data_line.removeprefix("data:").strip())
                assert snap["devices"][0]["serial"] == "86DM-580-999"

                # Trigger an update and verify live event arrives
                await mgr.set_power(False)
                # Read blank line then event + data
                lines = []
                while len(lines) < 2:
                    raw_line = (await sse.content.readline()).decode().strip()
                    if raw_line:
                        lines.append(raw_line)
                assert lines[0] == "event: shadow"
                ev_payload = json.loads(lines[1].removeprefix("data:").strip())
                assert ev_payload["state"]["power"] is False


@pytest.mark.asyncio
async def test_cli_against_running_daemon(capsys: pytest.CaptureFixture[str]) -> None:
    mgr = FakeBoschDryManager()
    app = create_app(mgr)  # type: ignore[arg-type]

    async with TestServer(app) as server:
        base = str(server.make_url("")).rstrip("/")
        parser = build_parser()

        # default command (no subcommand) runs status
        args = parser.parse_args(["--json", "--daemon-url", base])
        rc = await _run_command(args)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["serial"] == "86DM-580-999"
        assert out["target_humidity"] == 55

        # status --json (both flag positions)
        args = parser.parse_args(["status", "--json", "--daemon-url", base])
        rc = await _run_command(args)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["serial"] == "86DM-580-999"
        assert out["target_humidity"] == 55

        # humidity 45 --json
        args = parser.parse_args(["--daemon-url", base, "--json", "humidity", "45"])
        rc = await _run_command(args)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["target_humidity"] == 45

        # display off --json
        args = parser.parse_args(["display", "off", "--json", "--daemon-url", base])
        rc = await _run_command(args)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["display_enabled"] is False

        # off-timer 90 --json
        args = parser.parse_args(["off-timer", "90", "--json", "--daemon-url", base])
        rc = await _run_command(args)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["off_timer_minutes"] == 90

        # on-timer 30 --json
        args = parser.parse_args(["on-timer", "30", "--json", "--daemon-url", base])
        rc = await _run_command(args)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["on_timer_minutes"] == 30

        # Pretty output displays displayCode/errorClass, on-timer, and schedule
        mgr.record.update_info(
            {**mgr.record.info, "displayCode": "E04", "errorClass": "fault"}  # type: ignore[arg-type]
        )
        mgr.record.merge_schedule(
            {
                "reported": {
                    "on": True,
                    "idx": 1,
                    "tz": "Europe/Berlin",
                    "type": "appliance",
                    "schedules": '[{"id":1}]',
                }
            }
        )
        args = parser.parse_args(["--daemon-url", base])
        rc = await _run_command(args)
        assert rc == 0
        pretty = capsys.readouterr().out
        assert "Error:" in pretty
        assert "E04" in pretty
        assert "class fault" in pretty
        assert "On timer:" in pretty
        assert "30m remaining" in pretty
        assert "Schedule:" in pretty
        assert "on" in pretty
        assert "#1" in pretty
        assert "Europe/Berlin" in pretty

        # Verbose output also prints decoded schedule programs
        args = parser.parse_args(["-v", "--daemon-url", base])
        rc = await _run_command(args)
        assert rc == 0
        verbose_out = capsys.readouterr().out
        assert '[{"id":1}]' in verbose_out

        # off --json
        args = parser.parse_args(["--daemon-url", base, "--json", "off"])
        rc = await _run_command(args)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["power"] is False
        assert out["action"] == "off"

        # devices --json
        args = parser.parse_args(["--daemon-url", base, "--json", "devices"])
        rc = await _run_command(args)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert len(out["devices"]) == 1


@pytest.mark.asyncio
async def test_metrics_omit_stale_telemetry_when_offline_or_disconnected() -> None:
    mgr = FakeBoschDryManager()
    app = create_app(mgr)  # type: ignore[arg-type]

    async with TestServer(app) as server:
        base = str(server.make_url("")).rstrip("/")
        async with ClientSession() as http:
            # 1) Offline device (e.g. cut off via smart plug): keep availability,
            # identity, and last-seen timestamps; omit all live telemetry/state.
            mgr.record.update_info({**mgr.record.info, "online": False})  # type: ignore[arg-type]
            async with http.get(f"{base}/metrics") as r:
                assert r.status == 200
                text = await r.text()
                assert "bosch_dry_mqtt_connected 1.0" in text
                assert 'bosch_dry_online{name="Dry 6000i v2",serial="86DM-580-999"} 0.0' in text
                assert "bosch_dry_info{" in text
                assert "bosch_dry_sensor_timestamp_seconds{" in text
                assert "bosch_dry_last_shadow_timestamp_seconds{" in text
                assert "bosch_dry_last_sensor_timestamp_seconds{" in text
                for omitted in (
                    "bosch_dry_power_on{",
                    "bosch_dry_drying{",
                    "bosch_dry_idle{",
                    "bosch_dry_action{",
                    "bosch_dry_mode{",
                    "bosch_dry_humidity_percent{",
                    "bosch_dry_target_humidity_percent{",
                    "bosch_dry_temperature_celsius{",
                    "bosch_dry_water_tank_full{",
                    "bosch_dry_defrosting{",
                    "bosch_dry_condensate_pump_running{",
                    "bosch_dry_child_lock_enabled{",
                    "bosch_dry_display_enabled{",
                    "bosch_dry_off_timer_remaining_seconds{",
                    "bosch_dry_laundry_timer_remaining_seconds{",
                    "bosch_dry_signal_strength_dbm{",
                    "bosch_dry_signal_quality{",
                ):
                    assert omitted not in text, f"Unexpected stale metric emitted: {omitted}"

            # 2) Device returns online before publishing a fresh sensor reading:
            # shadow/online metrics resume, but pre-outage sensor metrics stay omitted.
            mgr.record.update_info({**mgr.record.info, "online": True})  # type: ignore[arg-type]
            async with http.get(f"{base}/metrics") as r:
                assert r.status == 200
                text = await r.text()
                assert 'bosch_dry_online{name="Dry 6000i v2",serial="86DM-580-999"} 1.0' in text
                assert 'bosch_dry_power_on{name="Dry 6000i v2",serial="86DM-580-999"} 1.0' in text
                assert 'bosch_dry_target_humidity_percent{name="Dry 6000i v2",serial="86DM-580-999"} 55.0' in text
                assert "bosch_dry_humidity_percent{" not in text
                assert "bosch_dry_temperature_celsius{" not in text
                assert "bosch_dry_drying{" not in text
                assert "bosch_dry_defrosting{" not in text

            # 3) Fresh sensor reading arrives: full telemetry resumes.
            mgr.record.update_sensor({**mgr.record.sensor, "timestamp": 1_700_005_000, "relHumidity": 58})  # type: ignore[arg-type]
            async with http.get(f"{base}/metrics") as r:
                assert r.status == 200
                text = await r.text()
                assert 'bosch_dry_humidity_percent{name="Dry 6000i v2",serial="86DM-580-999"} 58.0' in text
                assert 'bosch_dry_drying{name="Dry 6000i v2",serial="86DM-580-999"} 1.0' in text

            # 4) MQTT disconnected: omit online and all live telemetry metrics.
            mgr.mqtt_connected = False
            async with http.get(f"{base}/metrics") as r:
                assert r.status == 200
                text = await r.text()
                assert "bosch_dry_mqtt_connected 0.0" in text
                assert "bosch_dry_info{" in text
                assert "bosch_dry_online{" not in text
                assert "bosch_dry_humidity_percent{" not in text
                assert "bosch_dry_power_on{" not in text
