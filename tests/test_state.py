"""Tests for Bosch Dry 6000i state normalization, bounds, and redaction."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
import gzip
import json
import stat

import pytest

from bosch_dry.state import (
    DeviceRecord,
    StateCache,
    decode_schedules_blob,
    humanize_appliance_type,
    redact_sensitive,
)


def test_humanize_appliance_type() -> None:
    assert humanize_appliance_type("dry_6000i_v2") == "Dry 6000i v2"
    assert humanize_appliance_type("Dry 6000i") == "Dry 6000i"
    assert humanize_appliance_type("") is None
    assert humanize_appliance_type(None) is None


def test_shadow_merge_preserves_fields_and_ignores_nulls() -> None:
    rec = DeviceRecord(serial="86DM-580-001")
    rec.merge_shadow(
        {
            "reported": {
                "powerEnabled": True,
                "opMode": "auto",
                "humiditySetpoint": 50,
                "childLockEnabled": False,
                "customTitle": "Basement%|extra",
            }
        }
    )
    assert rec.name == "Basement"
    assert rec.is_on is True
    assert rec.reported["humiditySetpoint"] == 50

    # Partial delta with explicit null for humiditySetpoint must not wipe it.
    rec.merge_shadow(
        {
            "reported": {
                "powerEnabled": False,
                "humiditySetpoint": None,
            }
        }
    )
    assert rec.is_on is False
    assert rec.reported["humiditySetpoint"] == 50
    assert rec.meta_stale is True


def test_humidity_bounds_and_snapping() -> None:
    rec = DeviceRecord(serial="86DM-580-001")
    # Default bounds match dry_6000i_v2 (40..70 step 5)
    assert rec.humidity_bounds == {"min": 40, "max": 70, "step": 5}
    assert rec.validate_and_snap_humidity(52) == 50
    assert rec.validate_and_snap_humidity(53) == 55
    with pytest.raises(ValueError):
        rec.validate_and_snap_humidity(35)
    with pytest.raises(ValueError):
        rec.validate_and_snap_humidity(75)

    # Custom bounds from topics/meta override defaults
    rec.update_metadata(
        {
            "shadows": {
                "state": {
                    "humiditySetpoint": {"min": 35, "max": 85, "step": 5},
                    "opMode": {"enum": ["auto", "laundry", "night"]},
                }
            }
        }
    )
    assert rec.humidity_bounds == {"min": 35, "max": 85, "step": 5}
    assert rec.validate_and_snap_humidity(35) == 35
    assert rec.validate_mode("LAUNDRY") == "laundry"
    with pytest.raises(ValueError):
        rec.validate_mode("turbo")


def test_to_dict_actions_and_timers() -> None:
    rec = DeviceRecord(serial="86DM-580-001")
    rec.update_info(
        {
            "online": True,
            "network": {"signalQuality": "excellent"},
            "appliance": {"type": "dry_6000i_v2", "firmwareVersion": "02.00.00"},
            "gateway": {"firmwareVersion": "1.0.0-EU", "hardwareVersion": "G10-4"},
            "matterOnboardingPayload": "MT:SECRET-QR-CODE",
        }
    )
    rec.merge_shadow(
        {
            "reported": {
                "powerEnabled": True,
                "opMode": "laundry",
                "humiditySetpoint": 50,
                "childLockEnabled": True,
                "displayEnabled": False,
                "offTimestamp": 1_700_003_600,
                "onTimestamp": 0,
                "laundryModeTimestamp": 1_700_007_000,
            }
        }
    )
    rec.update_sensor(
        {
            "relHumidity": 62.0,
            "roomTemperature": 21.5,
            "idleState": False,
            "waterTankFull": False,
            "defrostingActive": False,
            "timestamp": 1_700_000_000,
        }
    )

    d = rec.to_dict(now=1_700_000_000)
    assert d["name"] == "Dry 6000i v2"
    assert d["action"] == "drying"
    assert d["current_humidity"] == 62.0
    assert d["target_humidity"] == 50
    assert d["room_temperature"] == 21.5
    assert d["child_lock"] is True
    assert d["display_enabled"] is False
    assert d["off_timer_minutes"] == 60
    assert d["off_timer_ends_at"] is not None
    assert d["on_timer_minutes"] == 0
    assert d["laundry_timer_hours"] == 2  # ceil(7000 / 3600)
    assert d["firmware_version"] == "1.0.0-EU"
    assert d["appliance_firmware_version"] == "02.00.00"
    assert d["signal_quality"] == "excellent"

    # Idle when target is reached
    rec.update_sensor({**rec.sensor, "idleState": True})
    assert rec.to_dict(now=1_700_000_000)["action"] == "idle"

    # Constant drying when timestamp is 0
    rec.merge_shadow({"reported": {"laundryModeTimestamp": 0, "offTimestamp": 0}})
    assert rec.to_dict(now=1_700_000_000)["laundry_timer_hours"] == 0
    assert rec.to_dict(now=1_700_000_000)["laundry_timer_ends_at"] is None
    assert rec.to_dict(now=1_700_000_000)["off_timer_minutes"] == 0


def test_state_cache_roundtrip_and_seed_precedence(tmp_path) -> None:
    cache_path = tmp_path / "state.json"
    cache = StateCache(cache_path)

    rec = DeviceRecord(serial="86DM-580-001")
    rec.update_info(
        {
            "online": True,
            "appliance": {"type": "dry_6000i_v2"},
            "matterPasscode": 999999,
        }
    )
    rec.update_metadata(
        {"shadows": {"state": {"humiditySetpoint": {"min": 40, "max": 70, "step": 5}}}}
    )
    rec.update_sensor({"relHumidity": 50, "roomTemperature": 18.5, "timestamp": 1_700_000_000})
    rec.persisted_title = "Basement Dry"

    cache.save({rec.serial: rec})
    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600

    loaded = cache.load()
    assert rec.serial in loaded
    assert loaded[rec.serial]["info"]["matterPasscode"] == "<REDACTED>"

    # Fresh record seeded from cache gets sensor/meta/info (without stale online flag)
    fresh = DeviceRecord(serial=rec.serial)
    fresh.seed_from_cache(loaded[rec.serial])
    assert fresh.sensor["relHumidity"] == 50
    assert fresh.metadata is not None
    assert fresh.name == "Basement Dry"
    assert fresh.is_online is None

    # Live data is NOT overwritten by cache
    live = DeviceRecord(serial=rec.serial)
    live.update_sensor({"relHumidity": 46, "roomTemperature": 19.0})
    live.seed_from_cache(loaded[rec.serial])
    assert live.sensor["relHumidity"] == 46
    assert live.metadata is not None  # missing field still seeded


def test_redact_sensitive_strips_matter_secrets() -> None:
    raw = {
        "online": True,
        "matterPasscode": 12345678,
        "nested": {"qrCode": "MT:1234", "discriminator": 3840, "firmwareVersion": "1.0"},
    }
    redacted = redact_sensitive(raw)
    assert redacted["online"] is True
    assert redacted["matterPasscode"] == "<REDACTED>"
    assert redacted["nested"]["qrCode"] == "<REDACTED>"
    assert redacted["nested"]["discriminator"] == "<REDACTED>"
    assert redacted["nested"]["firmwareVersion"] == "1.0"


def test_retained_replay_does_not_bump_timestamps_or_clear_sensor_staleness() -> None:
    t1 = datetime(2026, 12, 18, 22, 38, 48, tzinfo=UTC)
    t2 = datetime(2026, 12, 19, 1, 50, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 19, 10, 0, 0, tzinfo=UTC)

    rec = DeviceRecord(serial="86DM-580-001")
    rec.update_info({"online": True})
    assert rec.merge_shadow({"reported": {"powerEnabled": True, "opMode": "auto"}}, now=t1) is True
    assert rec.last_shadow_at == t1

    sensor = {"timestamp": 1_797_633_528, "relHumidity": 46, "roomTemperature": 18.5, "defrostingActive": True}
    assert rec.update_sensor(sensor, now=t1) is True
    assert rec.last_sensor_at == t1
    assert rec.sensor_stale is False

    # Device goes offline (e.g. smart plug switched off)
    assert rec.update_info({"online": False}) is True
    assert rec.is_online is False
    assert rec.sensor_stale is True

    # MQTT reconnect replays the exact same retained shadow & sensor payloads
    assert rec.merge_shadow({"reported": {"powerEnabled": True, "opMode": "auto"}}, now=t2) is False
    assert rec.last_shadow_at == t1
    assert rec.update_sensor(dict(sensor), now=t2) is False
    assert rec.last_sensor_at == t1
    assert rec.sensor_stale is True

    # Device powers back on: sensor remains stale until a fresh reading arrives
    assert rec.update_info({"online": True}) is True
    assert rec.is_online is True
    assert rec.sensor_stale is True
    assert rec.update_sensor(dict(sensor), now=t3) is False
    assert rec.sensor_stale is True

    # Fresh reading clears sensor_stale and advances last_sensor_at
    fresh_sensor = {**sensor, "timestamp": 1_797_674_400, "relHumidity": 52, "defrostingActive": False}
    assert rec.update_sensor(fresh_sensor, now=t3) is True
    assert rec.last_sensor_at == t3
    assert rec.sensor_stale is False


def test_schedule_shadow_merge_and_gzip_base64_decode() -> None:
    programs = [{"id": 1, "days": {"Mon": [{"t": 480, "powerEnabled": True, "opMode": "auto"}]}}]
    encoded = base64.b64encode(gzip.compress(json.dumps(programs).encode("utf-8"))).decode("ascii")

    assert decode_schedules_blob(encoded) == programs
    assert decode_schedules_blob(json.dumps(programs)) == programs
    assert decode_schedules_blob("not-valid-b64!!!") is None

    rec = DeviceRecord(serial="86DM-580-001")
    assert rec.to_dict()["schedule"] is None

    payload = {
        "reported": {
            "on": True,
            "idx": 1,
            "tz": "Europe/Berlin",
            "type": "appliance",
            "schedules": encoded,
        }
    }
    assert rec.merge_schedule(payload) is True
    assert rec.merge_schedule(payload) is False

    sched = rec.to_dict()["schedule"]
    assert sched is not None
    assert sched["enabled"] is True
    assert sched["active_index"] == 1
    assert sched["timezone"] == "Europe/Berlin"
    assert sched["type"] == "appliance"
    assert sched["count"] == 1
    assert sched["programs"] == programs
    assert rec.to_raw_dict()["schedule"]["reported"]["on"] is True
