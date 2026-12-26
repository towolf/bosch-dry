"""Async Bosch HomeCom (Bacon) MQTT manager with heartbeat and token rotation."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import logging
import os
import time
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from homecom_alt import (
    ApiError,
    AuthFailedError,
    BaconMqttClient,
    ConnectionOptions,
    HomeComAlt,
    HomeComBaconDevice,
    HomeComBaconDh,
    MqttNotAuthorizedError,
    async_classify_bacon_device,
    async_get_bacon_devices,
    decode_jwt_exp,
    decode_jwt_sub,
)
from homecom_alt.bacon import SHADOW_SCHEDULE, bacon_host, mask_serial
from homecom_alt.const import BACON_DH_TYPE, BACON_USER_AGENT

from .auth import DEFAULT_CONFIG_PATH, AuthConfig, ConfigStore
from .state import (
    DH_LAUNDRY_MAX_HOURS,
    DH_OFF_TIMER_MAX_MINUTES,
    DH_ON_TIMER_MAX_MINUTES,
    DeviceRecord,
    StateCache,
    _parse_iso,
    is_dehumidifier,
)

_LOGGER = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 300.0  # 5 minutes (HomeCom Easy app cadence)
HEARTBEAT_PATH = "/v1/users/self/live"
RECONNECT_MARGIN = timedelta(minutes=10)
RECONNECT_MIN_DELAY = timedelta(minutes=1)
WATCHDOG_INTERVAL_SECONDS = 60.0


def heartbeat_url(region: str) -> str:
    """Return the Bacon presence heartbeat endpoint for ``region``."""
    return f"https://{bacon_host('claiming', region)}{HEARTBEAT_PATH}"


async def async_send_heartbeat(
    session: ClientSession, token: str, region: str
) -> int | None:
    """POST one presence heartbeat; returns HTTP status or None on transport error."""
    url = heartbeat_url(region)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": BACON_USER_AGENT,
    }
    try:
        async with session.post(
            url, data=b"{}", headers=headers, timeout=ClientTimeout(total=15)
        ) as resp:
            body = (await resp.text())[:200]
            if resp.status < 300:
                _LOGGER.debug("Bacon presence heartbeat: %s -> %s", url, resp.status)
            else:
                _LOGGER.warning(
                    "Bacon presence heartbeat: %s -> %s %s", url, resp.status, body
                )
            return resp.status
    except (ClientError, TimeoutError) as err:
        _LOGGER.warning("Bacon presence heartbeat: %s failed: %s", url, err)
        return None


class BoschDryError(RuntimeError):
    """Base error for Bosch Dry client operations."""


class DeviceNotFoundError(BoschDryError):
    """Raised when a requested serial does not exist on the account."""


class BoschDryManager:
    """Manages SingleKey auth, shared Bacon MQTT session, heartbeat, and Dry devices."""

    def __init__(
        self,
        store: ConfigStore | None = None,
        *,
        cache: StateCache | None = None,
        background_tasks: bool = True,
        sensor_wait_seconds: float = 2.5,
    ) -> None:
        self.store = store or ConfigStore()
        if cache is not None:
            self.cache = cache
        elif os.environ.get("BOSCH_DRY_CACHE") or self.store.path == DEFAULT_CONFIG_PATH:
            self.cache = StateCache()
        else:
            self.cache = StateCache(self.store.path.parent / "state-cache.json")
        self._background_tasks = background_tasks
        self._sensor_wait_seconds = sensor_wait_seconds

        self._config: AuthConfig | None = None
        self._session: ClientSession | None = None
        self._token_manager: HomeComAlt | None = None
        self._mqtt: BaconMqttClient | None = None
        self._lock = asyncio.Lock()

        self._records: dict[str, DeviceRecord] = {}
        self._facades: dict[str, HomeComBaconDevice] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._shadow_events: dict[str, asyncio.Event] = {}

        self._tasks: list[asyncio.Task[Any]] = []
        self._running = False
        self._last_heartbeat_at: datetime | None = None
        self._last_heartbeat_status: int | None = None

    @property
    def is_connected(self) -> bool:
        return bool(self._mqtt and self._mqtt.is_connected)

    @property
    def token_expires_at(self) -> datetime | None:
        if self._mqtt and self._mqtt.token_expires_at:
            return self._mqtt.token_expires_at
        if self._token_manager:
            return self._token_manager.token_expires_at()
        return None

    @property
    def region(self) -> str:
        return self._config.region if self._config else "euc1"

    def health_info(self) -> dict[str, Any]:
        exp = self.token_expires_at
        return {
            "ok": self._running and self.is_connected,
            "mqtt_connected": self.is_connected,
            "region": self.region,
            "devices": len(self._records),
            "dehumidifiers": sum(
                1 for r in self._records.values() if is_dehumidifier(r.device_type)
            ),
            "token_expires_at": exp.astimezone(UTC).isoformat() if exp else None,
            "last_heartbeat_at": (
                self._last_heartbeat_at.astimezone(UTC).isoformat()
                if self._last_heartbeat_at
                else None
            ),
            "last_heartbeat_status": self._last_heartbeat_status,
        }

    def list_records(self) -> list[DeviceRecord]:
        """Return all discovered devices (dehumidifiers first)."""
        return sorted(
            self._records.values(),
            key=lambda r: (0 if is_dehumidifier(r.device_type) else 1, r.serial),
        )

    def resolve_serial(self, serial: str | None = None) -> str:
        """Resolve explicit serial, configured default, or sole dehumidifier."""
        if serial:
            if serial in self._records:
                return serial
            # Also match by prefix or friendly name (case-insensitive)
            lowered = serial.strip().lower()
            matches = [
                r.serial
                for r in self._records.values()
                if r.serial.lower().startswith(lowered) or r.name.lower() == lowered
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise DeviceNotFoundError(
                    f"Ambiguous device selector {serial!r}: {', '.join(matches)}"
                )
            raise DeviceNotFoundError(f"Unknown device {serial!r}")

        if self._config and self._config.default_serial in self._records:
            return self._config.default_serial

        dehumidifiers = [
            r.serial for r in self._records.values() if is_dehumidifier(r.device_type)
        ]
        if dehumidifiers:
            return sorted(dehumidifiers)[0]
        if self._records:
            return sorted(self._records)[0]
        raise DeviceNotFoundError("No Bosch Bacon devices found on this account")

    def get_record(self, serial: str | None = None) -> DeviceRecord:
        resolved = self.resolve_serial(serial)
        return self._records[resolved]

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        """Subscribe to real-time device & connection events."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    def _emit(self, event: str, serial: str | None = None, extra: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {
            "event": event,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        if serial is not None:
            payload["serial"] = serial
            record = self._records.get(serial)
            if record is not None:
                payload["state"] = record.to_dict()
        if extra:
            payload.update(extra)

        for queue in list(self._subscribers):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(payload)

    async def start(self) -> None:
        """Load credentials, connect MQTT, send initial heartbeat, and discover devices."""
        if not self.store.exists():
            raise BoschDryError(
                f"No credentials found at {self.store.path}. Run `bosch-dry login` first."
            )

        with self.store.lock():
            self._config = self.store.load()

        if not self._config.refresh_token and not self._config.token:
            raise BoschDryError(
                f"Credentials in {self.store.path} are incomplete. Run `bosch-dry login`."
            )

        self._session = ClientSession()
        try:
            options = ConnectionOptions(
                token=self._config.token,
                refresh_token=self._config.refresh_token,
                brand=self._config.brand,
            )
            self._token_manager = await HomeComAlt.create(
                self._session, options, auth_provider=True
            )
            self._mqtt = BaconMqttClient(
                client_id=self._config.client_id,
                region=self._config.region,
            )
            self._mqtt.register_raw_listener(self._on_raw_message)

            await self._ensure_connected()
            await self._discover_and_prime()
            self._running = True

            if self._background_tasks:
                self._tasks = [
                    asyncio.create_task(self._heartbeat_loop(), name="bosch-dry-heartbeat"),
                    asyncio.create_task(self._reconnect_loop(), name="bosch-dry-reconnect"),
                    asyncio.create_task(self._watchdog_loop(), name="bosch-dry-watchdog"),
                ]
        except Exception:
            await self.stop()
            raise

    async def stop(self) -> None:
        """Cancel background loops, disconnect MQTT, and close HTTP session."""
        self._running = False
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        if self._mqtt is not None:
            with suppress(Exception):
                await self._mqtt.async_disconnect()
            self._mqtt = None

        if self._session is not None:
            with suppress(Exception):
                await self._session.close()
            self._session = None

    async def __aenter__(self) -> BoschDryManager:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.stop()

    async def _refresh_tokens(self, *, force: bool = False) -> str:
        """Refresh SingleKey OAuth tokens if needed and persist atomically."""
        assert self._token_manager is not None
        assert self._config is not None

        with self.store.lock():
            if self.store.exists():
                latest = self.store.load()
                if (
                    latest.refresh_token
                    and latest.refresh_token != self._token_manager.refresh_token
                ):
                    self._token_manager.token = latest.token
                    self._token_manager.refresh_token = latest.refresh_token
                    self._config.token = latest.token
                    self._config.refresh_token = latest.refresh_token

            rotated = await self._token_manager.get_token(force=force)
            if not self._token_manager.token:
                raise AuthFailedError("No access token available after refresh")

            if (
                rotated
                or self._token_manager.token != self._config.token
                or self._token_manager.refresh_token != self._config.refresh_token
            ):
                self._config.token = self._token_manager.token
                self._config.refresh_token = self._token_manager.refresh_token
                self.store.save(self._config)
                _LOGGER.debug("Persisted rotated SingleKey tokens")

        return self._token_manager.token

    def _persist_title_if_changed(self, serial: str, title: str | None) -> None:
        if not title or self._config is None:
            return
        if self._config.titles.get(serial) == title:
            return
        self._config.titles[serial] = title
        try:
            with self.store.lock():
                if self.store.exists():
                    latest = self.store.load()
                    latest.titles[serial] = title
                    self.store.save(latest)
                else:
                    self.store.save(self._config)
        except OSError as err:
            _LOGGER.debug("Failed to persist device title: %s", err)

    async def _connect_mqtt_locked(self, token: str) -> None:
        assert self._mqtt is not None
        sub = decode_jwt_sub(token)
        if not sub:
            raise BoschDryError("Could not extract 'sub' claim from SingleKey JWT")
        await self._mqtt.async_connect(token, sub)
        _LOGGER.info("Connected to Bosch Bacon MQTT broker (%s)", self.region)
        self._emit("connected")

    async def _ensure_connected(self) -> None:
        """Ensure the shared MQTT session is connected, rotating tokens on refusal."""
        if self._mqtt is not None and self._mqtt.is_connected:
            return
        async with self._lock:
            if self._mqtt is not None and self._mqtt.is_connected:
                return
            token = await self._refresh_tokens(force=False)
            try:
                await self._connect_mqtt_locked(token)
            except MqttNotAuthorizedError:
                _LOGGER.info("MQTT refused access token; forcing SingleKey refresh")
                token = await self._refresh_tokens(force=True)
                await self._connect_mqtt_locked(token)

    async def send_heartbeat(self) -> int | None:
        """Send one presence heartbeat so Bosch keeps relaying topics/sensor."""
        if not self._session or not self._token_manager or not self._mqtt:
            return None
        if not self._mqtt.is_connected:
            return None
        token = self._token_manager.token
        if not token:
            return None
        status = await async_send_heartbeat(self._session, token, self.region)
        self._last_heartbeat_at = datetime.now(UTC)
        self._last_heartbeat_status = status
        self._emit("heartbeat", extra={"status": status})
        return status

    def _save_state_cache(self) -> None:
        if not self._records:
            return
        try:
            self.cache.save(self._records)
        except OSError as err:
            _LOGGER.debug("Failed to persist state cache: %s", err)

    async def _discover_and_prime(self) -> None:
        assert self._session is not None
        assert self._token_manager is not None
        assert self._mqtt is not None
        assert self._config is not None

        token = self._token_manager.token
        assert token is not None

        # Fire a heartbeat immediately so Bosch pushes fresh topics/sensor.
        await self.send_heartbeat()

        try:
            devices = await async_get_bacon_devices(
                self._session, token, region=self.region
            )
        except AuthFailedError:
            token = await self._refresh_tokens(force=True)
            devices = await async_get_bacon_devices(
                self._session, token, region=self.region
            )

        cached_states = self.cache.load()
        missing_live_sensor: list[str] = []

        for dev in devices:
            serial = str(dev["deviceId"])
            dev_type = await async_classify_bacon_device(self._mqtt, serial)
            record = DeviceRecord(
                serial=serial,
                device_type=dev_type,
                persisted_title=self._config.titles.get(serial),
            )
            facade: HomeComBaconDevice = (
                HomeComBaconDh(self._mqtt, serial)
                if dev_type == BACON_DH_TYPE
                else HomeComBaconDevice(self._mqtt, serial)
            )
            self._records[serial] = record
            self._facades[serial] = facade
            self._shadow_events[serial] = asyncio.Event()
            self._mqtt.register_listener(
                serial, lambda state, s=serial: self._on_shadow_update(s, state)
            )

            # Seed push-only topics from live retained messages first, then fall
            # back to persisted disk cache for any topic not retained on connect.
            cached_entry = cached_states.get(serial)
            if facade.info is not None:
                record.update_info(facade.info)
            if facade.metadata is not None:
                record.update_metadata(facade.metadata)
            if facade.sensor is not None:
                cached_sensor_at = None
                if (
                    isinstance(cached_entry, dict)
                    and cached_entry.get("sensor") == facade.sensor
                ):
                    cached_sensor_at = _parse_iso(cached_entry.get("last_sensor_at"))
                record.update_sensor(facade.sensor, now=cached_sensor_at)
            else:
                missing_live_sensor.append(serial)

            if cached_entry is not None:
                record.seed_from_cache(cached_entry)

            # Read current state shadow.
            try:
                shadow = await facade.async_update()
                record.merge_shadow(shadow)
                self._persist_title_if_changed(serial, record.persisted_title)
            except ApiError as err:
                _LOGGER.warning(
                    "Initial shadow read failed for %s: %s", mask_serial(serial), err
                )

            # Best-effort read of the device's schedule shadow.
            try:
                sched = await self._mqtt.async_get_shadow(
                    serial, SHADOW_SCHEDULE, timeout=5.0
                )
                record.merge_schedule(sched)
            except ApiError as err:
                _LOGGER.debug(
                    "Initial schedule shadow read skipped for %s: %s",
                    mask_serial(serial),
                    err,
                )

        # Wait briefly for a live topics/sensor push triggered by our initial
        # presence heartbeat even if we seeded an older reading from disk cache.
        if self._sensor_wait_seconds > 0 and missing_live_sensor:
            await asyncio.gather(
                *(
                    self._wait_for_sensor(s, self._sensor_wait_seconds)
                    for s in missing_live_sensor
                ),
                return_exceptions=True,
            )

        self._save_state_cache()

        # Persist default dehumidifier if none set yet.
        if not self._config.default_serial and self._records:
            default = self.resolve_serial(None)
            self._config.default_serial = default
            try:
                with self.store.lock():
                    if self.store.exists():
                        latest = self.store.load()
                        if not latest.default_serial:
                            latest.default_serial = default
                            self.store.save(latest)
            except OSError:
                pass

    async def _wait_for_sensor(self, serial: str, timeout: float) -> None:
        if self._mqtt is None:
            return
        await self._mqtt.async_wait_for_topic(serial, "sensor", timeout=timeout)
        facade = self._facades.get(serial)
        record = self._records.get(serial)
        if facade and record and facade.sensor:
            record.update_sensor(facade.sensor)

    def _on_shadow_update(self, serial: str, state: dict[str, Any]) -> None:
        record = self._records.get(serial)
        if record is None:
            return
        changed = record.merge_shadow(state)
        self._persist_title_if_changed(serial, record.persisted_title)
        evt = self._shadow_events.get(serial)
        if evt is not None:
            evt.set()
        if changed:
            self._emit("shadow", serial=serial)

    def _on_raw_message(self, serial: str | None, channel_path: str, payload: Any) -> None:
        if serial is None:
            return
        record = self._records.get(serial)
        facade = self._facades.get(serial)
        if record is None or facade is None:
            return
        if channel_path == "topics/sensor":
            if record.update_sensor(facade.sensor):
                self._save_state_cache()
                self._emit("sensor", serial=serial)
        elif channel_path == "topics/meta":
            if record.update_metadata(facade.metadata):
                self._save_state_cache()
                self._emit("meta", serial=serial)
        elif channel_path in (
            "shadows/schedule/get/accepted",
            "shadows/schedule/update/accepted",
        ):
            if isinstance(payload, dict):
                state = payload.get("state")
                if isinstance(state, dict) and record.merge_schedule(state):
                    self._emit("schedule", serial=serial)
        elif channel_path == "topics/info":
            was_online = record.is_online
            if record.update_info(facade.info):
                self._save_state_cache()
                self._emit("info", serial=serial)
                if was_online is False and record.is_online is True and self._running:
                    _LOGGER.info(
                        "Device %s came back online; refreshing shadow and heartbeat",
                        mask_serial(serial),
                    )
                    asyncio.create_task(
                        self._refresh_on_online(serial),
                        name=f"bosch-dry-online-{mask_serial(serial)}",
                    )

    async def _refresh_on_online(self, serial: str) -> None:
        try:
            await self.refresh(serial, heartbeat=True)
        except Exception as err:
            _LOGGER.debug(
                "Post-online refresh failed for %s: %s", mask_serial(serial), err
            )

    async def _heartbeat_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
                await self.send_heartbeat()
        except asyncio.CancelledError:
            return

    async def _reconnect_loop(self) -> None:
        """Proactively refresh token and reconnect MQTT before JWT expiry."""
        try:
            while True:
                exp = self.token_expires_at
                if exp is None:
                    delay = 300.0
                else:
                    target = exp - RECONNECT_MARGIN
                    now = datetime.now(UTC)
                    delay = max(
                        RECONNECT_MIN_DELAY.total_seconds(),
                        (target - now).total_seconds(),
                    )
                _LOGGER.debug("Next proactive MQTT reconnect in %.0fs", delay)
                await asyncio.sleep(delay)

                try:
                    async with self._lock:
                        cur_exp = self._mqtt.token_expires_at if self._mqtt else None
                        if (
                            cur_exp is not None
                            and datetime.now(UTC) < cur_exp - RECONNECT_MARGIN
                        ):
                            continue
                        token = await self._refresh_tokens(force=True)
                        new_exp = decode_jwt_exp(token)
                        if cur_exp and new_exp and new_exp <= cur_exp:
                            continue
                        _LOGGER.info("Reconnecting Bacon MQTT ahead of JWT expiry")
                        await self._connect_mqtt_locked(token)
                    await self.send_heartbeat()
                except Exception as err:
                    _LOGGER.warning("Proactive MQTT reconnect failed: %s", err)
        except asyncio.CancelledError:
            return

    async def _watchdog_loop(self) -> None:
        """Reconnect if the broker dropped the session unexpectedly."""
        try:
            while True:
                await asyncio.sleep(WATCHDOG_INTERVAL_SECONDS)
                if not self.is_connected:
                    _LOGGER.warning("Bacon MQTT disconnected; attempting reconnect")
                    self._emit("disconnected")
                    try:
                        await self._ensure_connected()
                        await self.send_heartbeat()
                        for serial in list(self._records):
                            with suppress(ApiError):
                                await self.refresh(serial, heartbeat=False)
                    except Exception as err:
                        _LOGGER.warning("Watchdog reconnect failed: %s", err)
        except asyncio.CancelledError:
            return

    async def _after_control(self, serial: str, wait_timeout: float = 2.5) -> DeviceRecord:
        """Wait briefly for the shadow delta confirmation, else fetch shadow."""
        evt = self._shadow_events.get(serial)
        if evt is not None:
            try:
                await asyncio.wait_for(evt.wait(), timeout=wait_timeout)
            except TimeoutError:
                with suppress(ApiError):
                    await self.refresh(serial, heartbeat=False)
        return self._records[serial]

    def _prepare_control(self, serial: str | None) -> tuple[str, DeviceRecord, HomeComBaconDevice]:
        resolved = self.resolve_serial(serial)
        record = self._records[resolved]
        facade = self._facades[resolved]
        evt = self._shadow_events.get(resolved)
        if evt is not None:
            evt.clear()
        return resolved, record, facade

    async def refresh(
        self, serial: str | None = None, *, heartbeat: bool = True
    ) -> DeviceRecord:
        """Re-read the device shadow (and optionally poke presence heartbeat)."""
        await self._ensure_connected()
        resolved = self.resolve_serial(serial)
        record = self._records[resolved]
        facade = self._facades[resolved]
        if heartbeat:
            await self.send_heartbeat()
        shadow = await facade.async_update()
        record.merge_shadow(shadow)
        if self._mqtt is not None:
            with suppress(ApiError):
                sched = await self._mqtt.async_get_shadow(
                    resolved, SHADOW_SCHEDULE, timeout=5.0
                )
                record.merge_schedule(sched)
        if facade.info is not None:
            record.update_info(facade.info)
        if facade.metadata is not None:
            record.update_metadata(facade.metadata)
        if facade.sensor is not None:
            record.update_sensor(facade.sensor)
        return record

    async def set_power(
        self, on: bool, *, mode: str | None = None, serial: str | None = None
    ) -> DeviceRecord:
        """Turn the dehumidifier on or off (optionally switching mode when turning on)."""
        await self._ensure_connected()
        resolved, record, facade = self._prepare_control(serial)
        validated_mode = record.validate_mode(mode) if (on and mode) else None
        await facade.async_set_power(bool(on), mode=validated_mode)
        return await self._after_control(resolved)

    async def set_mode(self, mode: str, *, serial: str | None = None) -> DeviceRecord:
        """Set operating mode (auto / laundry / night)."""
        await self._ensure_connected()
        resolved, record, facade = self._prepare_control(serial)
        validated_mode = record.validate_mode(mode)
        await facade.async_set_mode(validated_mode)
        return await self._after_control(resolved)

    async def set_humidity(
        self, percent: float, *, serial: str | None = None
    ) -> tuple[DeviceRecord, int]:
        """Set target humidity (%), validated and snapped to the device's step."""
        await self._ensure_connected()
        resolved, record, facade = self._prepare_control(serial)
        if not isinstance(facade, HomeComBaconDh):
            raise BoschDryError(
                f"Device {resolved} ({record.device_type}) is not a dehumidifier"
            )
        snapped = record.validate_and_snap_humidity(percent)
        await facade.async_set_humidity(snapped)
        return await self._after_control(resolved), snapped

    async def set_child_lock(
        self, enabled: bool, *, serial: str | None = None
    ) -> DeviceRecord:
        """Enable or disable child lock."""
        await self._ensure_connected()
        resolved, _, facade = self._prepare_control(serial)
        await facade.async_set_feature("childLockEnabled", bool(enabled))
        return await self._after_control(resolved)

    async def set_display(
        self, enabled: bool, *, serial: str | None = None
    ) -> DeviceRecord:
        """Enable or disable the appliance display."""
        await self._ensure_connected()
        resolved, _, facade = self._prepare_control(serial)
        await facade.async_set_feature("displayEnabled", bool(enabled))
        return await self._after_control(resolved)

    async def set_off_timer(
        self, minutes: int, *, serial: str | None = None
    ) -> DeviceRecord:
        """Schedule power-off after ``minutes`` (0 cancels)."""
        await self._ensure_connected()
        resolved, _, _ = self._prepare_control(serial)
        minutes = int(minutes)
        if not 0 <= minutes <= DH_OFF_TIMER_MAX_MINUTES:
            raise ValueError(
                f"Off timer must be between 0 (cancel) and {DH_OFF_TIMER_MAX_MINUTES} minutes"
            )
        assert self._mqtt is not None
        end = int(time.time()) + minutes * 60 if minutes else 0
        await self._mqtt.async_set_desired(resolved, {"offTimestamp": end})
        return await self._after_control(resolved)

    async def set_on_timer(
        self, minutes: int, *, serial: str | None = None
    ) -> DeviceRecord:
        """Schedule power-on after ``minutes`` (0 cancels)."""
        await self._ensure_connected()
        resolved, _, _ = self._prepare_control(serial)
        minutes = int(minutes)
        if not 0 <= minutes <= DH_ON_TIMER_MAX_MINUTES:
            raise ValueError(
                f"On timer must be between 0 (cancel) and {DH_ON_TIMER_MAX_MINUTES} minutes"
            )
        assert self._mqtt is not None
        end = int(time.time()) + minutes * 60 if minutes else 0
        await self._mqtt.async_set_desired(resolved, {"onTimestamp": end})
        return await self._after_control(resolved)

    async def set_laundry_timer(
        self, hours: int, *, serial: str | None = None
    ) -> DeviceRecord:
        """Set laundry drying timer (0 = constant drying, 1..12 = hours)."""
        await self._ensure_connected()
        resolved, record, facade = self._prepare_control(serial)
        if not isinstance(facade, HomeComBaconDh):
            raise BoschDryError(
                f"Device {resolved} ({record.device_type}) is not a dehumidifier"
            )
        if not 0 <= hours <= DH_LAUNDRY_MAX_HOURS:
            raise ValueError(
                f"Laundry timer must be between 0 (constant) and {DH_LAUNDRY_MAX_HOURS} hours"
            )
        await facade.async_set_laundry_timer(int(hours))
        return await self._after_control(resolved)
