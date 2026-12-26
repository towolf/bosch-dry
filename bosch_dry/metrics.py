"""Prometheus metrics exporter for Bosch Dry 4000i/6000i/8000i dehumidifiers."""

from __future__ import annotations

from datetime import datetime
import time
from typing import TYPE_CHECKING, Any, Iterator

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
from prometheus_client.core import GaugeMetricFamily

if TYPE_CHECKING:
    from .client import BoschDryManager
    from .surplus import SurplusController

_SIGNAL_QUALITY_SCORES: dict[str, float] = {
    "poor": 1.0,
    "weak": 1.0,
    "fair": 2.0,
    "ok": 2.0,
    "moderate": 2.0,
    "good": 3.0,
    "excellent": 4.0,
}

_ACTIONS: tuple[str, ...] = ("off", "idle", "drying")


def _iso_to_epoch(iso_str: Any) -> float | None:
    if not isinstance(iso_str, str) or not iso_str:
        return None
    try:
        return datetime.fromisoformat(iso_str).timestamp()
    except ValueError:
        return None


def _remaining_seconds(ends_iso: Any, now: float) -> float:
    end = _iso_to_epoch(ends_iso)
    if end is None or end <= now:
        return 0.0
    return round(end - now, 1)


class BoschDryCollector:
    """On-demand Prometheus collector reading live state directly from BoschDryManager."""

    def __init__(
        self,
        manager: BoschDryManager,
        surplus: SurplusController | None = None,
    ) -> None:
        self._manager = manager
        self._surplus = surplus

    def collect(self) -> Iterator[GaugeMetricFamily]:
        now = time.time()
        health = self._manager.health_info()
        records = self._manager.list_records()

        # --- Daemon & connection health ---
        mqtt_connected = bool(health.get("mqtt_connected"))
        g_mqtt = GaugeMetricFamily(
            "bosch_dry_mqtt_connected",
            "Bosch Bacon MQTT broker connection state (1=connected, 0=disconnected)",
        )
        g_mqtt.add_metric([], 1.0 if mqtt_connected else 0.0)
        yield g_mqtt

        g_devices = GaugeMetricFamily(
            "bosch_dry_devices_total",
            "Number of discovered Bosch Bacon devices",
        )
        g_devices.add_metric([], float(health.get("devices", len(records))))
        yield g_devices

        tok_exp = _iso_to_epoch(health.get("token_expires_at"))
        if tok_exp is not None:
            g_tok = GaugeMetricFamily(
                "bosch_dry_token_expiry_timestamp_seconds",
                "Unix timestamp when the current SingleKey JWT access token expires",
            )
            g_tok.add_metric([], tok_exp)
            yield g_tok

        hb_ts = _iso_to_epoch(health.get("last_heartbeat_at"))
        if hb_ts is not None:
            g_hb_ts = GaugeMetricFamily(
                "bosch_dry_last_heartbeat_timestamp_seconds",
                "Unix timestamp of the last presence heartbeat sent to Bosch cloud",
            )
            g_hb_ts.add_metric([], hb_ts)
            yield g_hb_ts

            g_hb_status = GaugeMetricFamily(
                "bosch_dry_last_heartbeat_status",
                "HTTP status code of the last presence heartbeat (0 on transport error)",
            )
            hb_status = health.get("last_heartbeat_status")
            g_hb_status.add_metric([], float(hb_status if hb_status is not None else 0))
            yield g_hb_status

        # --- PV surplus automation health ---
        if self._surplus is not None and self._surplus.configured:
            sst = self._surplus.status()
            g_s_en = GaugeMetricFamily(
                "bosch_dry_surplus_enabled",
                "Whether PV surplus automation mode is enabled (1=enabled, 0=disabled)",
            )
            g_s_en.add_metric([], 1.0 if sst.get("enabled") else 0.0)
            yield g_s_en

            g_s_act = GaugeMetricFamily(
                "bosch_dry_surplus_active",
                "Whether Fronius /surplus currently reports available PV surplus (1=yes, 0=no)",
            )
            g_s_act.add_metric([], 1.0 if sst.get("active") else 0.0)
            yield g_s_act

            applied = sst.get("applied_surplus")
            if isinstance(applied, bool):
                g_s_app = GaugeMetricFamily(
                    "bosch_dry_surplus_applied",
                    "Last PV surplus state applied to the dehumidifier (1=surplus active, 0=surplus inactive)",
                )
                g_s_app.add_metric([], 1.0 if applied else 0.0)
                yield g_s_app

            poll_ts = _iso_to_epoch(sst.get("last_poll_at"))
            if poll_ts is not None:
                g_s_ts = GaugeMetricFamily(
                    "bosch_dry_surplus_last_poll_timestamp_seconds",
                    "Unix timestamp of the last Fronius /surplus poll",
                )
                g_s_ts.add_metric([], poll_ts)
                yield g_s_ts

                g_s_code = GaugeMetricFamily(
                    "bosch_dry_surplus_last_poll_status",
                    "HTTP status code of the last Fronius /surplus poll (0 on transport error)",
                )
                code = sst.get("last_status_code")
                g_s_code.add_metric([], float(code if code is not None else 0))
                yield g_s_code

        # --- Per-device metrics ---
        labels = ["serial", "name"]

        g_online = GaugeMetricFamily("bosch_dry_online", "Device online status (1=online, 0=offline)", labels=labels)
        g_power = GaugeMetricFamily("bosch_dry_power_on", "Power state (1=on, 0=off)", labels=labels)
        g_drying = GaugeMetricFamily("bosch_dry_drying", "Actively drying right now (1=drying, 0=idle/off)", labels=labels)
        g_idle = GaugeMetricFamily("bosch_dry_idle", "Target humidity reached / idle (1=idle, 0=not idle)", labels=labels)
        g_hum = GaugeMetricFamily("bosch_dry_humidity_percent", "Current room relative humidity (%)", labels=labels)
        g_target = GaugeMetricFamily("bosch_dry_target_humidity_percent", "Target relative humidity setpoint (%)", labels=labels)
        g_temp = GaugeMetricFamily("bosch_dry_temperature_celsius", "Current room temperature (°C)", labels=labels)
        g_tank = GaugeMetricFamily("bosch_dry_water_tank_full", "Water tank full alert (1=full, 0=ok)", labels=labels)
        g_defrost = GaugeMetricFamily("bosch_dry_defrosting", "Defrosting active (1=yes, 0=no)", labels=labels)
        g_pump = GaugeMetricFamily("bosch_dry_condensate_pump_running", "Condensate pump running (1=running, 0=idle)", labels=labels)
        g_lock = GaugeMetricFamily("bosch_dry_child_lock_enabled", "Child lock enabled (1=locked, 0=unlocked)", labels=labels)
        g_display = GaugeMetricFamily("bosch_dry_display_enabled", "Unit display LEDs enabled (1=on, 0=off)", labels=labels)
        g_off_rem = GaugeMetricFamily("bosch_dry_off_timer_remaining_seconds", "Remaining seconds on power-off timer (0=inactive)", labels=labels)
        g_on_rem = GaugeMetricFamily("bosch_dry_on_timer_remaining_seconds", "Remaining seconds on power-on timer (0=inactive)", labels=labels)
        g_laundry_rem = GaugeMetricFamily("bosch_dry_laundry_timer_remaining_seconds", "Remaining seconds on laundry timer (0=constant/inactive)", labels=labels)
        g_rssi = GaugeMetricFamily("bosch_dry_signal_strength_dbm", "Wi-Fi signal strength (dBm)", labels=labels)
        g_sig_qual = GaugeMetricFamily(
            "bosch_dry_signal_quality",
            "Wi-Fi signal quality score (1=poor, 2=fair, 3=good, 4=excellent)",
            labels=labels,
        )
        g_mode = GaugeMetricFamily("bosch_dry_mode", "Active operating mode (1=active, 0=inactive)", labels=[*labels, "mode"])
        g_action = GaugeMetricFamily("bosch_dry_action", "Current dehumidifier action (1=active, 0=inactive)", labels=[*labels, "action"])
        g_sensor_measured = GaugeMetricFamily(
            "bosch_dry_sensor_timestamp_seconds",
            "Unix timestamp reported by the device for the latest sensor reading",
            labels=labels,
        )
        g_last_shadow = GaugeMetricFamily(
            "bosch_dry_last_shadow_timestamp_seconds",
            "Unix timestamp when the daemon last received a shadow update",
            labels=labels,
        )
        g_last_sensor = GaugeMetricFamily(
            "bosch_dry_last_sensor_timestamp_seconds",
            "Unix timestamp when the daemon last received a sensor push",
            labels=labels,
        )
        g_info = GaugeMetricFamily(
            "bosch_dry_info",
            "Device identity and firmware metadata (value is always 1)",
            labels=[
                "serial",
                "name",
                "model",
                "device_type",
                "firmware_version",
                "appliance_firmware_version",
                "hardware_version",
                "signal_quality",
            ],
        )

        for record in records:
            st = record.to_dict(now=now)
            lv = [str(st["serial"]), str(st["name"])]

            # Always emit static device identity and last-seen timestamps so
            # Prometheus/Grafana can still list the device and track reading
            # age while offline or disconnected.
            measured_ts = _iso_to_epoch(st["sensor_measured_at"])
            if measured_ts is not None:
                g_sensor_measured.add_metric(lv, measured_ts)
            shadow_ts = _iso_to_epoch(st["last_shadow_at"])
            if shadow_ts is not None:
                g_last_shadow.add_metric(lv, shadow_ts)
            sensor_ts = _iso_to_epoch(st["last_sensor_at"])
            if sensor_ts is not None:
                g_last_sensor.add_metric(lv, sensor_ts)

            g_info.add_metric(
                [
                    str(st["serial"]),
                    str(st["name"]),
                    str(st["model"] or ""),
                    str(st["device_type"] or ""),
                    str(st["firmware_version"] or ""),
                    str(st["appliance_firmware_version"] or ""),
                    str(st["hardware_version"] or ""),
                    str(st["signal_quality"] or ""),
                ],
                1.0,
            )

            # Without an active MQTT session we cannot observe live availability
            # or telemetry; omit them so Prometheus marks those series stale.
            if not mqtt_connected:
                continue

            online = st["online"]
            if isinstance(online, bool):
                g_online.add_metric(lv, 1.0 if online else 0.0)

            # When a device is offline (e.g. switched off via a smart plug),
            # Bosch cloud keeps retaining the last shadow and sensor payloads
            # indefinitely. Omit live state/telemetry metrics until the device
            # is confirmed online again so Prometheus marks them stale instead
            # of flat-lining old values.
            if online is not True:
                continue

            sensor_fresh = not record.sensor_stale

            if isinstance(st["power"], bool):
                g_power.add_metric(lv, 1.0 if st["power"] else 0.0)
            if st["action"] is not None and (sensor_fresh or st["action"] == "off"):
                g_drying.add_metric(lv, 1.0 if st["action"] == "drying" else 0.0)
                for action_name in _ACTIONS:
                    g_action.add_metric(
                        [*lv, action_name],
                        1.0 if st["action"] == action_name else 0.0,
                    )
            if isinstance(st["target_humidity"], (int, float)):
                g_target.add_metric(lv, float(st["target_humidity"]))
            if sensor_fresh:
                if isinstance(st["idle"], bool):
                    g_idle.add_metric(lv, 1.0 if st["idle"] else 0.0)
                if isinstance(st["current_humidity"], (int, float)):
                    g_hum.add_metric(lv, float(st["current_humidity"]))
                if isinstance(st["room_temperature"], (int, float)):
                    g_temp.add_metric(lv, float(st["room_temperature"]))
                if isinstance(st["water_tank_full"], bool):
                    g_tank.add_metric(lv, 1.0 if st["water_tank_full"] else 0.0)
                if isinstance(st["defrosting"], bool):
                    g_defrost.add_metric(lv, 1.0 if st["defrosting"] else 0.0)
                if isinstance(st["condensate_pump_running"], bool):
                    g_pump.add_metric(lv, 1.0 if st["condensate_pump_running"] else 0.0)
            if isinstance(st["child_lock"], bool):
                g_lock.add_metric(lv, 1.0 if st["child_lock"] else 0.0)
            if isinstance(st["display_enabled"], bool):
                g_display.add_metric(lv, 1.0 if st["display_enabled"] else 0.0)

            if st["off_timer_minutes"] is not None:
                g_off_rem.add_metric(lv, _remaining_seconds(st["off_timer_ends_at"], now))
            if st["on_timer_minutes"] is not None:
                g_on_rem.add_metric(lv, _remaining_seconds(st["on_timer_ends_at"], now))
            if st["laundry_timer_hours"] is not None:
                g_laundry_rem.add_metric(lv, _remaining_seconds(st["laundry_timer_ends_at"], now))

            if isinstance(st["signal_strength"], (int, float)):
                g_rssi.add_metric(lv, float(st["signal_strength"]))
            if isinstance(st["signal_quality"], str):
                score = _SIGNAL_QUALITY_SCORES.get(st["signal_quality"].strip().lower())
                if score is not None:
                    g_sig_qual.add_metric(lv, score)

            if st["mode"] is not None:
                modes = list(st.get("available_modes") or [])
                if st["mode"] not in modes:
                    modes.append(st["mode"])
                for mode_name in modes:
                    g_mode.add_metric(
                        [*lv, mode_name],
                        1.0 if st["mode"] == mode_name else 0.0,
                    )

        for family in (
            g_online,
            g_power,
            g_drying,
            g_idle,
            g_hum,
            g_target,
            g_temp,
            g_tank,
            g_defrost,
            g_pump,
            g_lock,
            g_display,
            g_off_rem,
            g_on_rem,
            g_laundry_rem,
            g_rssi,
            g_sig_qual,
            g_mode,
            g_action,
            g_sensor_measured,
            g_last_shadow,
            g_last_sensor,
            g_info,
        ):
            if family.samples:
                yield family


def create_registry(
    manager: BoschDryManager,
    *,
    surplus: SurplusController | None = None,
) -> CollectorRegistry:
    """Create an isolated Prometheus CollectorRegistry backed by ``manager``."""
    registry = CollectorRegistry()
    registry.register(BoschDryCollector(manager, surplus=surplus))
    return registry


def render_metrics(registry: CollectorRegistry) -> tuple[bytes, str]:
    """Render Prometheus exposition bytes and Content-Type header."""
    return generate_latest(registry), CONTENT_TYPE_LATEST
