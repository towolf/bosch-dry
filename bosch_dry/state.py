"""Normalized state model, metadata helpers, redaction, and disk state cache."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
from datetime import UTC, datetime
import gzip
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
import zlib

from homecom_alt.const import BACON_AP_TYPE, BACON_DH_TYPE, BACON_RAC_TYPE

DH_MODES_DEFAULT: tuple[str, ...] = ("auto", "night", "laundry")
DH_MODE_LAUNDRY = "laundry"
# Verified from live dry_6000i_v2 topics/meta (also homecom_alt#199).
DH_HUMIDITY_DEFAULTS: dict[str, int] = {"min": 40, "max": 70, "step": 5}
DH_LAUNDRY_MAX_HOURS = 12
DH_OFF_TIMER_MAX_MINUTES = 1440  # 24 hours
DH_ON_TIMER_MAX_MINUTES = 1440  # 24 hours

DEFAULT_CACHE_PATH = Path.home() / ".cache" / "bosch-dry" / "state.json"

# Keys that may contain Matter onboarding secrets or credentials in topics/info.
_SENSITIVE_KEY_SUBSTRINGS = (
    "matter",
    "onboard",
    "passcode",
    "pincode",
    "discriminator",
    "qrcode",
    "setupcode",
    "pairingcode",
    "secret",
    "token",
    "password",
    "privatekey",
)


def bacon_number(value: Any) -> float | None:
    """Return a numeric value, or None for booleans, strings, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def bacon_meta_state(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Return ``metadata["shadows"]["state"]`` or an empty dict."""
    if not isinstance(metadata, dict):
        return {}
    shadows = metadata.get("shadows")
    if not isinstance(shadows, dict):
        return {}
    state = shadows.get("state")
    return state if isinstance(state, dict) else {}


def humanize_appliance_type(appliance_type: str | None) -> str | None:
    """Turn ``dry_6000i_v2`` into ``Dry 6000i v2``."""
    if not isinstance(appliance_type, str) or not appliance_type.strip():
        return None
    words = [w for w in appliance_type.strip().replace("-", "_").split("_") if w]
    if not words:
        return None
    return " ".join([words[0].capitalize(), *words[1:]])


def clean_custom_title(title: Any) -> str | None:
    """Extract clean user-assigned title (Bosch appends ``%|...`` metadata)."""
    if not isinstance(title, str):
        return None
    cleaned = title.split("%|")[0].strip()
    return cleaned or None


def redact_sensitive(obj: Any) -> Any:
    """Recursively redact Matter commissioning secrets from raw topic payloads."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            norm = re.sub(r"[^a-z0-9]", "", str(k).lower())
            if any(sub in norm for sub in _SENSITIVE_KEY_SUBSTRINGS):
                out[k] = "<REDACTED>"
            else:
                out[k] = redact_sensitive(v)
        return out
    if isinstance(obj, list):
        return [redact_sensitive(item) for item in obj]
    return obj


def _iso_or_none(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat() if dt is not None else None


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _epoch_to_iso(ts: Any) -> str | None:
    num = bacon_number(ts)
    if num is None or num <= 0:
        return None
    try:
        return datetime.fromtimestamp(num, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def decode_schedules_blob(raw: Any) -> Any | None:
    """Decode a Bosch Bacon gzip+base64 ``schedules`` payload into JSON data."""
    if isinstance(raw, (list, dict)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text[0] in "[{":
        try:
            return json.loads(text)
        except ValueError:
            return None
    try:
        blob = base64.b64decode(text)
    except (binascii.Error, ValueError):
        return None
    for decompress in (gzip.decompress, zlib.decompress, lambda b: b):
        try:
            decoded = decompress(blob)
            return json.loads(decoded.decode("utf-8"))
        except Exception:
            continue
    return None


@dataclass
class DeviceRecord:
    """Live in-memory state of one Bosch Bacon device."""

    serial: str
    device_type: str = BACON_DH_TYPE
    reported: dict[str, Any] = field(default_factory=dict)
    desired: dict[str, Any] = field(default_factory=dict)
    schedule_reported: dict[str, Any] = field(default_factory=dict)
    schedule_desired: dict[str, Any] = field(default_factory=dict)
    sensor: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    info: dict[str, Any] | None = None
    persisted_title: str | None = None
    last_shadow_at: datetime | None = None
    last_schedule_at: datetime | None = None
    last_sensor_at: datetime | None = None
    meta_stale: bool = False
    sensor_stale: bool = False

    @property
    def is_online(self) -> bool | None:
        info = self.info or {}
        online_val = info.get("online")
        if isinstance(online_val, bool):
            return online_val
        gateway = info.get("gateway")
        if isinstance(gateway, dict) and isinstance(gateway.get("online"), bool):
            return gateway["online"]
        return None

    def merge_shadow(self, state: dict[str, Any], now: datetime | None = None) -> bool:
        """Merge a full or delta shadow payload without dropping known fields.

        Returns True when this is the first shadow or any field value changed.
        """
        if not isinstance(state, dict):
            return False
        prev_power = self.reported.get("powerEnabled")
        prev_mode = self.reported.get("opMode")
        prev_reported = dict(self.reported)
        prev_desired = dict(self.desired)
        first_shadow = self.last_shadow_at is None

        incoming_reported = state.get("reported")
        if isinstance(incoming_reported, dict):
            for k, v in incoming_reported.items():
                if v is not None:
                    self.reported[k] = v

        incoming_desired = state.get("desired")
        if isinstance(incoming_desired, dict):
            for k, v in incoming_desired.items():
                if v is not None:
                    self.desired[k] = v

        changed = (
            first_shadow
            or self.reported != prev_reported
            or self.desired != prev_desired
        )

        if (
            not first_shadow
            and (
                self.reported.get("powerEnabled") != prev_power
                or self.reported.get("opMode") != prev_mode
            )
        ):
            self.meta_stale = True

        title = clean_custom_title(self.reported.get("customTitle"))
        if title:
            self.persisted_title = title

        if changed:
            self.last_shadow_at = now or datetime.now(UTC)
        return changed

    def merge_schedule(
        self, state: dict[str, Any] | None, now: datetime | None = None
    ) -> bool:
        """Merge a full or delta ``shadows/schedule`` payload.

        Returns True when this is the first schedule or any field changed.
        """
        if not isinstance(state, dict):
            return False
        prev_reported = dict(self.schedule_reported)
        prev_desired = dict(self.schedule_desired)
        first = self.last_schedule_at is None

        incoming_reported = state.get("reported")
        if isinstance(incoming_reported, dict):
            for k, v in incoming_reported.items():
                if v is not None:
                    self.schedule_reported[k] = v

        incoming_desired = state.get("desired")
        if isinstance(incoming_desired, dict):
            for k, v in incoming_desired.items():
                if v is not None:
                    self.schedule_desired[k] = v

        changed = (
            first
            or self.schedule_reported != prev_reported
            or self.schedule_desired != prev_desired
        )
        if changed:
            self.last_schedule_at = now or datetime.now(UTC)
        return changed

    def update_sensor(
        self, sensor: dict[str, Any] | None, now: datetime | None = None
    ) -> bool:
        """Store a sensor reading if it changed; returns True when updated."""
        if not isinstance(sensor, dict):
            return False
        if self.sensor == sensor and self.last_sensor_at is not None:
            return False
        self.sensor = dict(sensor)
        self.last_sensor_at = now or datetime.now(UTC)
        if self.is_online is not False:
            self.sensor_stale = False
        return True

    def update_metadata(self, metadata: dict[str, Any] | None) -> bool:
        """Store device capability metadata; returns True when changed."""
        if not isinstance(metadata, dict):
            return False
        changed = self.metadata != metadata
        self.metadata = metadata
        self.meta_stale = False
        return changed

    def update_info(self, info: dict[str, Any] | None) -> bool:
        """Store device info payload; marks cached sensor stale when offline."""
        if not isinstance(info, dict):
            return False
        changed = self.info != info
        self.info = info
        if self.is_online is False:
            self.sensor_stale = True
        return changed

    def to_cache_dict(self) -> dict[str, Any]:
        """Serialize push-only topics (redacted) so restarts keep last readings & meta."""
        return {
            "device_type": self.device_type,
            "persisted_title": self.persisted_title,
            "sensor": dict(self.sensor) if self.sensor is not None else None,
            "metadata": self.metadata,
            "info": redact_sensitive(self.info) if self.info is not None else None,
            "last_sensor_at": _iso_or_none(self.last_sensor_at),
        }

    def seed_from_cache(self, cached: dict[str, Any]) -> None:
        """Seed missing push-only fields from disk cache without overwriting live data."""
        if not isinstance(cached, dict):
            return
        if self.persisted_title is None and isinstance(cached.get("persisted_title"), str):
            self.persisted_title = cached["persisted_title"]
        if self.sensor is None and isinstance(cached.get("sensor"), dict):
            self.sensor = dict(cached["sensor"])
            self.last_sensor_at = _parse_iso(cached.get("last_sensor_at"))
        if self.metadata is None and isinstance(cached.get("metadata"), dict):
            self.metadata = cached["metadata"]
        if self.info is None and isinstance(cached.get("info"), dict):
            # Never trust a cached online flag across restarts; wait for live topics/info.
            cached_info = dict(cached["info"])
            cached_info.pop("online", None)
            if isinstance(cached_info.get("gateway"), dict):
                gw = dict(cached_info["gateway"])
                gw.pop("online", None)
                cached_info["gateway"] = gw
            self.info = cached_info

    @property
    def name(self) -> str:
        """Best human-readable name for the device."""
        title = clean_custom_title(self.reported.get("customTitle"))
        if title:
            return title
        if self.persisted_title:
            return self.persisted_title
        appliance = (self.info or {}).get("appliance")
        appliance_name = humanize_appliance_type(
            appliance.get("type") if isinstance(appliance, dict) else None
        )
        if appliance_name:
            return appliance_name
        return self.serial

    @property
    def model(self) -> str | None:
        appliance = (self.info or {}).get("appliance")
        if isinstance(appliance, dict):
            return humanize_appliance_type(appliance.get("type"))
        return None

    @property
    def humidity_bounds(self) -> dict[str, int]:
        meta_state = bacon_meta_state(self.metadata)
        field_meta = meta_state.get("humiditySetpoint")
        result: dict[str, int] = {}
        for key in ("min", "max", "step"):
            val = (
                bacon_number(field_meta.get(key))
                if isinstance(field_meta, dict)
                else None
            )
            if val is None or (key == "step" and val <= 0):
                result[key] = DH_HUMIDITY_DEFAULTS[key]
            else:
                result[key] = int(val)
        return result

    @property
    def available_modes(self) -> list[str]:
        meta_state = bacon_meta_state(self.metadata)
        field_meta = meta_state.get("opMode")
        enum = field_meta.get("enum") if isinstance(field_meta, dict) else None
        if isinstance(enum, list) and enum:
            return [str(m) for m in enum]
        return list(DH_MODES_DEFAULT)

    def validate_and_snap_humidity(self, percent: float) -> int:
        """Validate target humidity against device bounds and snap to step."""
        bounds = self.humidity_bounds
        low, high, step = bounds["min"], bounds["max"], bounds["step"]
        if not low <= percent <= high:
            raise ValueError(
                f"Target humidity {percent:g}% is outside allowed range {low}..{high}%"
            )
        snapped = low + round((percent - low) / step) * step
        return int(min(high, max(low, snapped)))

    def validate_mode(self, mode: str) -> str:
        """Validate operating mode against advertised/default modes."""
        normalized = mode.strip().lower()
        modes = self.available_modes
        if normalized not in modes:
            raise ValueError(
                f"Invalid mode {mode!r}; expected one of: {', '.join(modes)}"
            )
        return normalized

    @property
    def is_on(self) -> bool | None:
        val = self.reported.get("powerEnabled")
        return val if isinstance(val, bool) else None

    @property
    def action(self) -> str | None:
        """Return ``off``, ``idle``, ``drying``, or ``None`` if unknown."""
        if self.is_on is None:
            return None
        if not self.is_on:
            return "off"
        if (self.sensor or {}).get("idleState") is True:
            return "idle"
        return "drying"

    def laundry_timer_info(self, now: float | None = None) -> tuple[int | None, str | None]:
        """Return ``(hours_remaining, ends_at_iso)``; 0 means constant drying."""
        end = bacon_number(self.reported.get("laundryModeTimestamp"))
        if end is None:
            return None, None
        now_ts = time.time() if now is None else now
        remaining = end - now_ts
        if end <= 0 or remaining <= 0:
            return 0, None
        hours = min(DH_LAUNDRY_MAX_HOURS, math.ceil(remaining / 3600))
        return int(hours), _epoch_to_iso(end)

    def _minute_timer_info(
        self, field_name: str, now: float | None = None
    ) -> tuple[int | None, str | None]:
        """Return ``(minutes_remaining, ends_at_iso)`` for ``offTimestamp``/``onTimestamp``."""
        end = bacon_number(self.reported.get(field_name))
        if end is None:
            return None, None
        now_ts = time.time() if now is None else now
        remaining = end - now_ts
        if end <= 0 or remaining <= 0:
            return 0, None
        minutes = math.ceil(remaining / 60)
        return int(minutes), _epoch_to_iso(end)

    def off_timer_info(self, now: float | None = None) -> tuple[int | None, str | None]:
        return self._minute_timer_info("offTimestamp", now=now)

    def on_timer_info(self, now: float | None = None) -> tuple[int | None, str | None]:
        return self._minute_timer_info("onTimestamp", now=now)

    def schedule_info(self) -> dict[str, Any] | None:
        """Return normalized ``shadows/schedule`` summary, or None if unseen."""
        if not self.schedule_reported:
            return None
        rep = self.schedule_reported
        raw_blob = rep.get("schedules")
        decoded = decode_schedules_blob(raw_blob)
        count: int | None = None
        if isinstance(decoded, list):
            count = len(decoded)
        elif isinstance(decoded, dict):
            nested = decoded.get("schedules")
            count = len(nested) if isinstance(nested, list) else len(decoded)
        idx = bacon_number(rep.get("idx"))
        return {
            "enabled": rep.get("on") if isinstance(rep.get("on"), bool) else None,
            "active_index": int(idx) if idx is not None else None,
            "timezone": rep.get("tz") if isinstance(rep.get("tz"), str) else None,
            "type": rep.get("type") if isinstance(rep.get("type"), str) else None,
            "env": rep.get("env") if isinstance(rep.get("env"), str) else None,
            "count": count,
            "programs": decoded,
            "last_updated_at": _iso_or_none(self.last_schedule_at),
        }

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        """Serialize normalized dehumidifier state for CLI and HTTP API."""
        sensor = self.sensor or {}
        info = self.info or {}
        gateway = info.get("gateway") if isinstance(info.get("gateway"), dict) else {}
        network = info.get("network") if isinstance(info.get("network"), dict) else {}
        appliance = (
            info.get("appliance") if isinstance(info.get("appliance"), dict) else {}
        )
        bounds = self.humidity_bounds
        laundry_hours, laundry_ends = self.laundry_timer_info(now=now)
        off_minutes, off_ends = self.off_timer_info(now=now)
        on_minutes, on_ends = self.on_timer_info(now=now)

        online_val = self.is_online

        signal_strength = info.get("signalStrength")
        if signal_strength is None:
            signal_strength = gateway.get("signalStrength")
        signal_quality = network.get("signalQuality") or info.get("signalQuality")

        rel_hum = bacon_number(sensor.get("relHumidity"))
        room_temp = bacon_number(sensor.get("roomTemperature"))
        target_hum = bacon_number(self.reported.get("humiditySetpoint"))

        mode = self.reported.get("opMode")
        if not isinstance(mode, str):
            mode = None

        return {
            "serial": self.serial,
            "name": self.name,
            "model": self.model,
            "device_type": self.device_type,
            "online": online_val,
            "power": self.is_on,
            "action": self.action,
            "mode": mode,
            "available_modes": self.available_modes,
            "target_humidity": int(target_hum) if target_hum is not None else None,
            "humidity_min": bounds["min"],
            "humidity_max": bounds["max"],
            "humidity_step": bounds["step"],
            "current_humidity": rel_hum,
            "room_temperature": room_temp,
            "sensor_measured_at": _epoch_to_iso(sensor.get("timestamp")),
            "idle": (
                sensor.get("idleState")
                if isinstance(sensor.get("idleState"), bool)
                else None
            ),
            "water_tank_full": (
                sensor.get("waterTankFull")
                if isinstance(sensor.get("waterTankFull"), bool)
                else None
            ),
            "defrosting": (
                sensor.get("defrostingActive")
                if isinstance(sensor.get("defrostingActive"), bool)
                else None
            ),
            "condensate_pump_running": (
                sensor.get("condensatePumpRunning")
                if isinstance(sensor.get("condensatePumpRunning"), bool)
                else None
            ),
            "child_lock": (
                self.reported.get("childLockEnabled")
                if isinstance(self.reported.get("childLockEnabled"), bool)
                else None
            ),
            "display_enabled": (
                self.reported.get("displayEnabled")
                if isinstance(self.reported.get("displayEnabled"), bool)
                else None
            ),
            "off_timer_minutes": off_minutes,
            "off_timer_ends_at": off_ends,
            "on_timer_minutes": on_minutes,
            "on_timer_ends_at": on_ends,
            "laundry_timer_hours": laundry_hours,
            "laundry_timer_ends_at": laundry_ends,
            "firmware_version": gateway.get("firmwareVersion") or info.get("firmwareVersion"),
            "appliance_firmware_version": appliance.get("firmwareVersion"),
            "hardware_version": gateway.get("hardwareVersion") or info.get("hardwareVersion"),
            "signal_strength": signal_strength,
            "signal_quality": signal_quality,
            "display_code": info.get("displayCode") or appliance.get("displayCode"),
            "error_class": info.get("errorClass") or appliance.get("errorClass"),
            "schedule": self.schedule_info(),
            "last_shadow_at": _iso_or_none(self.last_shadow_at),
            "last_sensor_at": _iso_or_none(self.last_sensor_at),
        }

    def to_raw_dict(self) -> dict[str, Any]:
        """Return redacted raw shadow/topic payloads for diagnostics."""
        return {
            "serial": self.serial,
            "device_type": self.device_type,
            "reported": dict(self.reported),
            "desired": dict(self.desired),
            "schedule": (
                {
                    "reported": dict(self.schedule_reported),
                    "desired": dict(self.schedule_desired),
                }
                if self.schedule_reported or self.schedule_desired
                else None
            ),
            "sensor": dict(self.sensor) if self.sensor is not None else None,
            "metadata": self.metadata,
            "info": redact_sensitive(self.info) if self.info is not None else None,
            "last_shadow_at": _iso_or_none(self.last_shadow_at),
            "last_schedule_at": _iso_or_none(self.last_schedule_at),
            "last_sensor_at": _iso_or_none(self.last_sensor_at),
        }


class StateCache:
    """Atomic JSON cache of push-only topics (sensor/meta/info) across restarts."""

    def __init__(self, path: str | Path | None = None) -> None:
        if path is not None:
            self.path = Path(path).expanduser()
        else:
            env = os.environ.get("BOSCH_DRY_CACHE")
            self.path = Path(env).expanduser() if env else DEFAULT_CACHE_PATH

    def load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        devices = raw.get("devices")
        if not isinstance(devices, dict):
            return {}
        return {
            str(k): v for k, v in devices.items() if isinstance(v, dict)
        }

    def save(self, records: dict[str, DeviceRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "updated_at": datetime.now(UTC).isoformat(),
                "devices": {
                    serial: rec.to_cache_dict() for serial, rec in records.items()
                },
            },
            indent=2,
        ) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".state-", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
            os.replace(tmp_name, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def is_dehumidifier(device_type: str) -> bool:
    return device_type == BACON_DH_TYPE


def device_type_label(device_type: str) -> str:
    return {
        BACON_DH_TYPE: "Dehumidifier",
        BACON_AP_TYPE: "Air Purifier",
        BACON_RAC_TYPE: "Air Conditioner",
    }.get(device_type, device_type)
