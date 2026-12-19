"""PV surplus automation controller consuming fronius-exporter's /surplus endpoint."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import os
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from homecom_alt import ApiError, AuthFailedError

from .client import BoschDryError, DeviceNotFoundError

if TYPE_CHECKING:
    from .client import BoschDryManager

_LOGGER = logging.getLogger(__name__)

SURPLUS_STRATEGIES: tuple[str, ...] = ("power", "humidity")
DEFAULT_POLL_INTERVAL = 30.0
DEFAULT_HTTP_TIMEOUT = 5.0
DEFAULT_HUMIDITY_BOOST_TARGET = 40
DEFAULT_MAX_ERRORS = 2


def _parse_env_bool(name: str, default: bool | None = None) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean for {name}: {raw!r}")


def _parse_env_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return int(raw.strip())


def _parse_env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


def _iso_or_none(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat() if dt is not None else None


@dataclass
class SurplusConfig:
    """Configuration for Fronius /surplus-driven dehumidifier automation."""

    url: str | None = None
    enabled: bool = False
    strategy: str = "power"
    poll_interval: float = DEFAULT_POLL_INTERVAL
    timeout: float = DEFAULT_HTTP_TIMEOUT
    serial: str | None = None
    on_mode: str | None = None
    on_humidity: int | None = None
    off_humidity: int | None = None
    off_mode: str | None = None
    max_errors: int = DEFAULT_MAX_ERRORS

    def validate(self) -> None:
        if self.url is not None:
            self.url = self.url.strip() or None
        if self.strategy not in SURPLUS_STRATEGIES:
            raise ValueError(
                f"Invalid surplus strategy {self.strategy!r}; "
                f"expected one of: {', '.join(SURPLUS_STRATEGIES)}"
            )
        if self.poll_interval <= 0:
            raise ValueError("Surplus poll interval must be positive")
        if self.timeout <= 0:
            raise ValueError("Surplus HTTP timeout must be positive")
        if self.max_errors < 1:
            raise ValueError("Surplus max_errors must be >= 1")
        if self.on_mode is not None:
            self.on_mode = self.on_mode.strip().lower() or None
        if self.off_mode is not None:
            self.off_mode = self.off_mode.strip().lower() or None
        if self.enabled and not self.url:
            raise ValueError("Surplus URL must be configured before enabling surplus mode")

    @classmethod
    def from_env(cls) -> SurplusConfig:
        url = (os.environ.get("BOSCH_DRY_SURPLUS_URL") or "").strip() or None
        enabled_env = _parse_env_bool("BOSCH_DRY_SURPLUS_ENABLED", default=None)
        enabled = bool(url) if enabled_env is None else enabled_env
        cfg = cls(
            url=url,
            enabled=enabled,
            strategy=(os.environ.get("BOSCH_DRY_SURPLUS_STRATEGY") or "power").strip().lower(),
            poll_interval=_parse_env_float("BOSCH_DRY_SURPLUS_INTERVAL", DEFAULT_POLL_INTERVAL),
            timeout=_parse_env_float("BOSCH_DRY_SURPLUS_TIMEOUT", DEFAULT_HTTP_TIMEOUT),
            serial=(os.environ.get("BOSCH_DRY_SURPLUS_SERIAL") or "").strip() or None,
            on_mode=(os.environ.get("BOSCH_DRY_SURPLUS_MODE") or "").strip().lower() or None,
            on_humidity=_parse_env_int("BOSCH_DRY_SURPLUS_HUMIDITY"),
            off_humidity=_parse_env_int("BOSCH_DRY_SURPLUS_OFF_HUMIDITY"),
            off_mode=(os.environ.get("BOSCH_DRY_SURPLUS_OFF_MODE") or "").strip().lower() or None,
        )
        cfg.validate()
        return cfg


class SurplusController:
    """Polls a Fronius exporter ``/surplus`` endpoint and drives a Bosch Dry unit.

    Edge-triggered with manual-override preservation:
    - Syncs once on startup (or whenever enabled / reconfigured) and whenever
      the PV surplus boolean transitions (``False <-> True``).
    - While ``surplus`` stays unchanged after being applied, manual power,
      mode, or humidity adjustments are respected until the next transition.
    - Fail-safe: HTTP 503 (``stale: true``) immediately treats surplus as
      unavailable; transport errors fail safe after ``max_errors`` consecutive
      failures.
    """

    def __init__(
        self,
        manager: BoschDryManager,
        config: SurplusConfig | None = None,
        *,
        session: ClientSession | None = None,
    ) -> None:
        self._manager = manager
        self.config = config or SurplusConfig()
        self.config.validate()
        self._external_session = session
        self._owned_session: ClientSession | None = None

        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[Any] | None = None
        self._running = False

        # Live runtime state
        self._active: bool = False
        self._applied_surplus: bool | None = None
        self._saved_humidity: int | None = None
        self._saved_mode: str | None = None

        self._last_payload: dict[str, Any] | None = None
        self._last_poll_at: datetime | None = None
        self._last_status_code: int | None = None
        self._last_error: str | None = None
        self._consecutive_errors: int = 0
        self._last_action: str | None = None
        self._last_action_at: datetime | None = None

    @property
    def configured(self) -> bool:
        return bool(self.config.url)

    @property
    def enabled(self) -> bool:
        return self.config.enabled and bool(self.config.url)

    async def _get_session(self) -> ClientSession:
        if self._external_session is not None:
            return self._external_session
        if self._owned_session is None or self._owned_session.closed:
            self._owned_session = ClientSession()
        return self._owned_session

    async def start(self) -> None:
        """Start the background polling loop (if surplus mode is enabled)."""
        self._running = True
        if self.enabled and self._task is None:
            self._ensure_task()

    async def stop(self) -> None:
        """Stop the background loop and close any owned HTTP session."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._owned_session is not None:
            with suppress(Exception):
                await self._owned_session.close()
            self._owned_session = None

    def _ensure_task(self) -> None:
        if self._task is None or self._task.done():
            self._wake.clear()
            self._task = asyncio.create_task(self._loop(), name="bosch-dry-surplus")

    async def _loop(self) -> None:
        try:
            while self._running and self.enabled:
                try:
                    await self.poll_once()
                except Exception as err:
                    _LOGGER.warning("Surplus controller poll failed unexpectedly: %s", err)
                self._wake.clear()
                try:
                    await asyncio.wait_for(
                        self._wake.wait(), timeout=self.config.poll_interval
                    )
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            return

    def status(self) -> dict[str, Any]:
        """Return full diagnostic status for HTTP API, CLI, and metrics."""
        payload = self._last_payload or {}
        return {
            "configured": self.configured,
            "enabled": self.enabled,
            "url": self.config.url,
            "strategy": self.config.strategy,
            "poll_interval": self.config.poll_interval,
            "serial": self.config.serial,
            "on_mode": self.config.on_mode,
            "on_humidity": self.config.on_humidity,
            "off_humidity": self.config.off_humidity,
            "off_mode": self.config.off_mode,
            "active": self._active,
            "applied_surplus": self._applied_surplus,
            "saved_humidity": self._saved_humidity,
            "saved_mode": self._saved_mode,
            "last_action": self._last_action,
            "last_action_at": _iso_or_none(self._last_action_at),
            "last_poll_at": _iso_or_none(self._last_poll_at),
            "last_status_code": self._last_status_code,
            "last_error": self._last_error,
            "consecutive_errors": self._consecutive_errors,
            "surplus_watts": payload.get("surplus_watts"),
            "grid_export_watts": payload.get("grid_export_watts"),
            "battery_soc_percent": payload.get("battery_soc_percent"),
            "state": payload.get("state"),
            "reason": payload.get("reason"),
            "backup_mode": payload.get("backup_mode"),
            "stale": payload.get("stale"),
            "hold_remaining_seconds": payload.get("hold_remaining_seconds"),
            "delay_remaining_seconds": payload.get("delay_remaining_seconds"),
        }

    async def configure(
        self,
        *,
        enabled: bool | None = None,
        url: str | None = None,
        strategy: str | None = None,
        poll_interval: float | None = None,
        serial: str | None = None,
        on_mode: str | None = None,
        on_humidity: int | None = None,
        off_humidity: int | None = None,
        off_mode: str | None = None,
        clear_fields: set[str] | None = None,
    ) -> dict[str, Any]:
        """Update runtime surplus settings and trigger an immediate poll if enabled."""
        clear = clear_fields or set()
        new_cfg = SurplusConfig(
            url=None if "url" in clear else (url if url is not None else self.config.url),
            enabled=self.config.enabled if enabled is None else bool(enabled),
            strategy=strategy if strategy is not None else self.config.strategy,
            poll_interval=(
                poll_interval if poll_interval is not None else self.config.poll_interval
            ),
            timeout=self.config.timeout,
            serial=None if "serial" in clear else (serial if serial is not None else self.config.serial),
            on_mode=None if "on_mode" in clear else (on_mode if on_mode is not None else self.config.on_mode),
            on_humidity=(
                None
                if "on_humidity" in clear
                else (on_humidity if on_humidity is not None else self.config.on_humidity)
            ),
            off_humidity=(
                None
                if "off_humidity" in clear
                else (off_humidity if off_humidity is not None else self.config.off_humidity)
            ),
            off_mode=(
                None
                if "off_mode" in clear
                else (off_mode if off_mode is not None else self.config.off_mode)
            ),
            max_errors=self.config.max_errors,
        )
        new_cfg.validate()

        # Validate mode / humidity against target device if available.
        with suppress(DeviceNotFoundError):
            rec = self._manager.get_record(new_cfg.serial)
            if new_cfg.on_mode is not None:
                new_cfg.on_mode = rec.validate_mode(new_cfg.on_mode)
            if new_cfg.off_mode is not None:
                new_cfg.off_mode = rec.validate_mode(new_cfg.off_mode)
            if new_cfg.on_humidity is not None:
                new_cfg.on_humidity = rec.validate_and_snap_humidity(new_cfg.on_humidity)
            if new_cfg.off_humidity is not None:
                new_cfg.off_humidity = rec.validate_and_snap_humidity(new_cfg.off_humidity)

        async with self._lock:
            was_enabled = self.enabled
            behavior_changed = (
                new_cfg.strategy != self.config.strategy
                or new_cfg.on_mode != self.config.on_mode
                or new_cfg.on_humidity != self.config.on_humidity
                or new_cfg.off_humidity != self.config.off_humidity
                or new_cfg.off_mode != self.config.off_mode
                or new_cfg.serial != self.config.serial
                or new_cfg.url != self.config.url
            )
            self.config = new_cfg

            if not self.enabled:
                self._applied_surplus = None
                self._saved_humidity = None
                self._saved_mode = None
                self._wake.set()
            elif not was_enabled or behavior_changed:
                self._applied_surplus = None
                if self._running:
                    self._ensure_task()
                self._wake.set()

        if self.enabled:
            await self.poll_once()
        return self.status()

    async def poll_once(self) -> dict[str, Any]:
        """Fetch /surplus once and apply any needed control transition."""
        async with self._lock:
            if not self.enabled or not self.config.url:
                return self.status()

            surplus_val = await self._fetch_surplus()
            if surplus_val is None:
                # Transient error below max_errors threshold — hold current state.
                return self.status()

            self._active = surplus_val
            if self._applied_surplus != surplus_val:
                await self._apply(surplus_val)

            return self.status()

    async def _fetch_surplus(self) -> bool | None:
        """Query the Fronius /surplus endpoint.

        Returns:
            ``True`` when fresh PV surplus is available.
            ``False`` when unavailable, stale (HTTP 503), or after ``max_errors``
            consecutive transport failures (fail-safe).
            ``None`` on transient transport failure below ``max_errors``.
        """
        assert self.config.url is not None
        session = await self._get_session()
        now = datetime.now(UTC)
        try:
            async with session.get(
                self.config.url,
                timeout=ClientTimeout(total=self.config.timeout),
            ) as resp:
                self._last_poll_at = now
                self._last_status_code = resp.status
                data = await resp.json(content_type=None)
                if not isinstance(data, dict):
                    raise ValueError("Surplus response is not a JSON object")
                self._last_payload = data

                if resp.status == 503 or data.get("stale") is True:
                    self._last_error = f"HTTP {resp.status} (stale telemetry)"
                    self._consecutive_errors += 1
                    _LOGGER.warning(
                        "Fronius /surplus reported stale telemetry (HTTP %s); failing safe to OFF",
                        resp.status,
                    )
                    return False

                if resp.status != 200:
                    self._last_error = f"HTTP {resp.status}"
                    self._consecutive_errors += 1
                    _LOGGER.warning(
                        "Fronius /surplus returned HTTP %s (%d/%d)",
                        resp.status,
                        self._consecutive_errors,
                        self.config.max_errors,
                    )
                    return False if self._consecutive_errors >= self.config.max_errors else None

                self._last_error = None
                self._consecutive_errors = 0
                return bool(data.get("surplus", False))

        except (ClientError, TimeoutError, ValueError) as err:
            self._last_poll_at = now
            self._last_status_code = 0
            self._last_error = str(err)
            self._consecutive_errors += 1
            _LOGGER.warning(
                "Fronius /surplus request to %s failed (%d/%d): %s",
                self.config.url,
                self._consecutive_errors,
                self.config.max_errors,
                err,
            )
            if self._consecutive_errors >= self.config.max_errors:
                return False
            return None

    async def _apply(self, surplus_active: bool) -> None:
        now = datetime.now(UTC)
        try:
            record = self._manager.get_record(self.config.serial)
        except DeviceNotFoundError as err:
            self._last_action = "error"
            self._last_action_at = now
            self._last_error = str(err)
            _LOGGER.warning("Surplus control skipped: %s", err)
            return

        if not self._manager.is_connected or record.is_online is False:
            self._last_action = "skipped_offline"
            self._last_action_at = now
            _LOGGER.info(
                "Surplus=%s pending: device %s is offline or MQTT disconnected",
                surplus_active,
                record.name,
            )
            return

        serial = record.serial
        st = record.to_dict()

        try:
            if self.config.strategy == "power":
                action = await self._apply_power_strategy(record, st, surplus_active)
            else:
                action = await self._apply_humidity_strategy(record, st, surplus_active)
        except (AuthFailedError, ApiError, BoschDryError, ValueError) as err:
            self._last_action = "error"
            self._last_action_at = now
            self._last_error = f"Control failed: {err}"
            _LOGGER.warning("Surplus control failed for %s: %s", record.name, err)
            return

        if action in ("skipped_tank_full", "skipped_powered_off"):
            # Do not mark _applied_surplus so we apply once the condition clears
            # (or if surplus drops back to False).
            self._last_action = action
            self._last_action_at = now
            return

        self._applied_surplus = surplus_active
        self._last_action = action
        self._last_action_at = now
        _LOGGER.info(
            "Surplus=%s applied to %s via %s strategy: %s",
            surplus_active,
            record.name,
            self.config.strategy,
            action,
        )

    async def _apply_power_strategy(
        self, record: Any, st: dict[str, Any], surplus_active: bool
    ) -> str:
        serial = record.serial
        if surplus_active:
            if st.get("water_tank_full") is True:
                _LOGGER.info(
                    "Surplus available, skipping power-on for %s because water tank is full",
                    st.get("name"),
                )
                return "skipped_tank_full"

            did_change = False
            desired_mode = self.config.on_mode
            if st.get("power") is not True:
                await self._manager.set_power(True, mode=desired_mode, serial=serial)
                did_change = True
            elif desired_mode is not None and st.get("mode") != desired_mode:
                await self._manager.set_mode(desired_mode, serial=serial)
                did_change = True

            if self.config.on_humidity is not None:
                snapped = record.validate_and_snap_humidity(self.config.on_humidity)
                if st.get("target_humidity") != snapped:
                    await self._manager.set_humidity(snapped, serial=serial)
                    did_change = True

            return "power_on" if did_change else "noop"

        # Surplus ended -> turn unit off (stays online in standby)
        if st.get("power") is True:
            await self._manager.set_power(False, serial=serial)
            return "power_off"
        return "noop"

    async def _apply_humidity_strategy(
        self, record: Any, st: dict[str, Any], surplus_active: bool
    ) -> str:
        serial = record.serial
        if surplus_active:
            if st.get("power") is False:
                _LOGGER.info(
                    "Surplus available, skipping humidity boost for %s because unit is powered off",
                    st.get("name"),
                )
                return "skipped_powered_off"
            if st.get("water_tank_full") is True:
                _LOGGER.info(
                    "Surplus available, skipping humidity boost for %s because water tank is full",
                    st.get("name"),
                )
                return "skipped_tank_full"

            if self._applied_surplus is not True:
                if isinstance(st.get("target_humidity"), int):
                    self._saved_humidity = st["target_humidity"]
                if isinstance(st.get("mode"), str):
                    self._saved_mode = st["mode"]

            did_change = False
            desired_mode = self.config.on_mode
            if desired_mode is not None and st.get("mode") != desired_mode:
                await self._manager.set_mode(desired_mode, serial=serial)
                did_change = True

            raw_hum = (
                self.config.on_humidity
                if self.config.on_humidity is not None
                else (
                    None
                    if desired_mode == "laundry"
                    else DEFAULT_HUMIDITY_BOOST_TARGET
                )
            )
            if raw_hum is not None:
                snapped = record.validate_and_snap_humidity(raw_hum)
                if st.get("target_humidity") != snapped:
                    await self._manager.set_humidity(snapped, serial=serial)
                    did_change = True

            return "humidity_boost" if did_change else "noop"

        # Surplus ended -> restore baseline mode and/or humidity setpoint
        if st.get("power") is False:
            self._saved_humidity = None
            self._saved_mode = None
            return "noop"

        did_change = False
        restore_mode = (
            self.config.off_mode
            if self.config.off_mode is not None
            else (self._saved_mode if self.config.on_mode is not None else None)
        )
        if restore_mode is not None and st.get("mode") != restore_mode:
            await self._manager.set_mode(restore_mode, serial=serial)
            did_change = True

        raw_restore_hum = (
            self.config.off_humidity
            if self.config.off_humidity is not None
            else self._saved_humidity
        )
        if raw_restore_hum is not None:
            snapped = record.validate_and_snap_humidity(raw_restore_hum)
            if st.get("target_humidity") != snapped:
                await self._manager.set_humidity(snapped, serial=serial)
                did_change = True

        self._saved_humidity = None
        self._saved_mode = None
        return "humidity_restore" if did_change else "noop"
