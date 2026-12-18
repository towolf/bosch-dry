"""Local HTTP/JSON and SSE daemon for Bosch Dry 6000i dehumidifiers."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import json
import logging
import os
import signal
import sys
from typing import Any

from aiohttp import web
from homecom_alt import ApiError, AuthFailedError
from prometheus_client import CollectorRegistry

from .auth import ConfigStore
from .client import BoschDryError, BoschDryManager, DeviceNotFoundError
from .metrics import create_registry, render_metrics

_LOGGER = logging.getLogger(__name__)

DEFAULT_HOST = os.environ.get("BOSCH_DRY_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("BOSCH_DRY_PORT", "8765"))

_MANAGER_KEY: web.AppKey[BoschDryManager] = web.AppKey("manager", BoschDryManager)
_REGISTRY_KEY: web.AppKey[CollectorRegistry] = web.AppKey("metrics_registry", CollectorRegistry)


def _error_response(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


async def _read_json(request: web.Request) -> dict[str, Any]:
    if not request.can_read_body:
        return {}
    try:
        data = await request.json()
    except Exception as err:
        raise web.HTTPBadRequest(
            text=json.dumps({"error": f"Invalid JSON body: {err}"}),
            content_type="application/json",
        ) from err
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "JSON body must be an object"}),
            content_type="application/json",
        )
    return data


def _extract_serial(request: web.Request) -> str | None:
    return request.match_info.get("serial") or request.query.get("serial") or None


def _parse_bool(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "on", "yes"):
            return True
        if low in ("false", "0", "off", "no"):
            return False
    raise ValueError(f"Field {field!r} must be a boolean")


def create_app(manager: BoschDryManager) -> web.Application:
    """Create the aiohttp web Application backed by ``manager``."""
    app = web.Application()
    app[_MANAGER_KEY] = manager
    app[_REGISTRY_KEY] = create_registry(manager)

    async def handle_health(request: web.Request) -> web.Response:
        return web.json_response(request.app[_MANAGER_KEY].health_info())

    async def handle_metrics(request: web.Request) -> web.Response:
        body, content_type = render_metrics(request.app[_REGISTRY_KEY])
        return web.Response(body=body, headers={"Content-Type": content_type})

    async def handle_devices(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        return web.json_response(
            {"devices": [r.to_dict() for r in mgr.list_records()]}
        )

    async def handle_status(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        try:
            record = mgr.get_record(_extract_serial(request))
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        return web.json_response(record.to_dict())

    async def handle_raw(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        try:
            record = mgr.get_record(_extract_serial(request))
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        return web.json_response(record.to_raw_dict())

    async def handle_refresh(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        body = await _read_json(request)
        heartbeat = body.get("heartbeat", True)
        try:
            record = await mgr.refresh(
                _extract_serial(request), heartbeat=bool(heartbeat)
            )
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        except (AuthFailedError, ApiError, BoschDryError) as err:
            return _error_response(502, str(err))
        return web.json_response(record.to_dict())

    async def handle_power(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        body = await _read_json(request)
        if "on" not in body and "power" not in body:
            return _error_response(400, "Missing required boolean field 'on'")
        try:
            on = _parse_bool(body.get("on", body.get("power")), "on")
            mode = body.get("mode")
            record = await mgr.set_power(
                on, mode=mode, serial=_extract_serial(request)
            )
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        except ValueError as err:
            return _error_response(400, str(err))
        except (AuthFailedError, ApiError, BoschDryError) as err:
            return _error_response(502, str(err))
        return web.json_response(record.to_dict())

    async def handle_mode(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        body = await _read_json(request)
        mode = body.get("mode")
        if not isinstance(mode, str) or not mode.strip():
            return _error_response(400, "Missing required string field 'mode'")
        try:
            record = await mgr.set_mode(mode, serial=_extract_serial(request))
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        except ValueError as err:
            return _error_response(400, str(err))
        except (AuthFailedError, ApiError, BoschDryError) as err:
            return _error_response(502, str(err))
        return web.json_response(record.to_dict())

    async def handle_humidity(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        body = await _read_json(request)
        raw_val = body.get("humidity", body.get("target_humidity"))
        if raw_val is None or isinstance(raw_val, bool):
            return _error_response(400, "Missing required numeric field 'humidity'")
        try:
            percent = float(raw_val)
            record, snapped = await mgr.set_humidity(
                percent, serial=_extract_serial(request)
            )
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        except (TypeError, ValueError) as err:
            return _error_response(400, str(err))
        except (AuthFailedError, ApiError, BoschDryError) as err:
            return _error_response(502, str(err))
        result = record.to_dict()
        result["applied_humidity"] = snapped
        return web.json_response(result)

    async def handle_child_lock(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        body = await _read_json(request)
        if "enabled" not in body:
            return _error_response(400, "Missing required boolean field 'enabled'")
        try:
            enabled = _parse_bool(body["enabled"], "enabled")
            record = await mgr.set_child_lock(
                enabled, serial=_extract_serial(request)
            )
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        except ValueError as err:
            return _error_response(400, str(err))
        except (AuthFailedError, ApiError, BoschDryError) as err:
            return _error_response(502, str(err))
        return web.json_response(record.to_dict())

    async def handle_display(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        body = await _read_json(request)
        if "enabled" not in body and "on" not in body:
            return _error_response(400, "Missing required boolean field 'enabled'")
        try:
            enabled = _parse_bool(body.get("enabled", body.get("on")), "enabled")
            record = await mgr.set_display(
                enabled, serial=_extract_serial(request)
            )
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        except ValueError as err:
            return _error_response(400, str(err))
        except (AuthFailedError, ApiError, BoschDryError) as err:
            return _error_response(502, str(err))
        return web.json_response(record.to_dict())

    async def handle_off_timer(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        body = await _read_json(request)
        raw_minutes = body.get("minutes")
        if raw_minutes is None or isinstance(raw_minutes, bool):
            return _error_response(400, "Missing required integer field 'minutes'")
        try:
            minutes = int(raw_minutes)
            record = await mgr.set_off_timer(
                minutes, serial=_extract_serial(request)
            )
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        except (TypeError, ValueError) as err:
            return _error_response(400, str(err))
        except (AuthFailedError, ApiError, BoschDryError) as err:
            return _error_response(502, str(err))
        return web.json_response(record.to_dict())

    async def handle_laundry_timer(request: web.Request) -> web.Response:
        mgr = request.app[_MANAGER_KEY]
        body = await _read_json(request)
        raw_hours = body.get("hours")
        if raw_hours is None or isinstance(raw_hours, bool):
            return _error_response(400, "Missing required integer field 'hours'")
        try:
            hours = int(raw_hours)
            record = await mgr.set_laundry_timer(
                hours, serial=_extract_serial(request)
            )
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        except (TypeError, ValueError) as err:
            return _error_response(400, str(err))
        except (AuthFailedError, ApiError, BoschDryError) as err:
            return _error_response(502, str(err))
        return web.json_response(record.to_dict())

    async def handle_control(request: web.Request) -> web.Response:
        """Apply one or more controls sequentially in a single request."""
        mgr = request.app[_MANAGER_KEY]
        body = await _read_json(request)
        serial = _extract_serial(request)
        if not body:
            return _error_response(400, "Empty control payload")
        try:
            record = mgr.get_record(serial)
            if "power" in body or "on" in body:
                on = _parse_bool(body.get("on", body.get("power")), "power")
                mode = body.get("mode") if on else None
                record = await mgr.set_power(on, mode=mode, serial=serial)
                if mode is not None:
                    body = {k: v for k, v in body.items() if k != "mode"}
            if "mode" in body:
                record = await mgr.set_mode(str(body["mode"]), serial=serial)
            if "humidity" in body or "target_humidity" in body:
                val = float(body.get("humidity", body.get("target_humidity")))
                record, _ = await mgr.set_humidity(val, serial=serial)
            if "child_lock" in body:
                record = await mgr.set_child_lock(
                    _parse_bool(body["child_lock"], "child_lock"), serial=serial
                )
            if "display" in body or "display_enabled" in body:
                record = await mgr.set_display(
                    _parse_bool(
                        body.get("display", body.get("display_enabled")), "display"
                    ),
                    serial=serial,
                )
            if "off_timer" in body or "off_timer_minutes" in body:
                minutes = int(body.get("off_timer", body.get("off_timer_minutes")))
                record = await mgr.set_off_timer(minutes, serial=serial)
            if "laundry_timer" in body or "laundry_timer_hours" in body:
                hours = int(body.get("laundry_timer", body.get("laundry_timer_hours")))
                record = await mgr.set_laundry_timer(hours, serial=serial)
        except DeviceNotFoundError as err:
            return _error_response(404, str(err))
        except (TypeError, ValueError) as err:
            return _error_response(400, str(err))
        except (AuthFailedError, ApiError, BoschDryError) as err:
            return _error_response(502, str(err))
        return web.json_response(record.to_dict())

    async def handle_events(request: web.Request) -> web.StreamResponse:
        mgr = request.app[_MANAGER_KEY]
        filter_serial = request.query.get("serial")
        if filter_serial:
            try:
                filter_serial = mgr.resolve_serial(filter_serial)
            except DeviceNotFoundError as err:
                return _error_response(404, str(err))

        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )
        await resp.prepare(request)

        queue = mgr.subscribe()
        try:
            # Send initial snapshot so subscribers have current state immediately.
            snapshot_devices = (
                [mgr.get_record(filter_serial).to_dict()]
                if filter_serial
                else [r.to_dict() for r in mgr.list_records()]
            )
            init_line = f"event: snapshot\ndata: {json.dumps({'devices': snapshot_devices})}\n\n"
            await resp.write(init_line.encode("utf-8"))

            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=30.0)
                except TimeoutError:
                    await resp.write(b": keepalive\n\n")
                    continue
                if filter_serial and event.get("serial") not in (None, filter_serial):
                    continue
                line = (
                    f"event: {event.get('event', 'update')}\n"
                    f"data: {json.dumps(event)}\n\n"
                )
                await resp.write(line.encode("utf-8"))
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            mgr.unsubscribe(queue)
        return resp

    app.router.add_get("/health", handle_health)
    app.router.add_get("/metrics", handle_metrics)
    app.router.add_get("/devices", handle_devices)
    app.router.add_get("/status", handle_status)
    app.router.add_get("/raw", handle_raw)
    app.router.add_post("/refresh", handle_refresh)
    app.router.add_post("/power", handle_power)
    app.router.add_post("/mode", handle_mode)
    app.router.add_post("/humidity", handle_humidity)
    app.router.add_post("/child-lock", handle_child_lock)
    app.router.add_post("/display", handle_display)
    app.router.add_post("/off-timer", handle_off_timer)
    app.router.add_post("/laundry-timer", handle_laundry_timer)
    app.router.add_post("/control", handle_control)
    app.router.add_get("/events", handle_events)

    app.router.add_get("/devices/{serial}", handle_status)
    app.router.add_get("/devices/{serial}/raw", handle_raw)
    app.router.add_post("/devices/{serial}/refresh", handle_refresh)
    app.router.add_post("/devices/{serial}/power", handle_power)
    app.router.add_post("/devices/{serial}/mode", handle_mode)
    app.router.add_post("/devices/{serial}/humidity", handle_humidity)
    app.router.add_post("/devices/{serial}/child-lock", handle_child_lock)
    app.router.add_post("/devices/{serial}/display", handle_display)
    app.router.add_post("/devices/{serial}/off-timer", handle_off_timer)
    app.router.add_post("/devices/{serial}/laundry-timer", handle_laundry_timer)
    app.router.add_post("/devices/{serial}/control", handle_control)

    return app


async def run_daemon(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    config_path: str | None = None,
) -> None:
    """Start BoschDryManager and serve the local HTTP/JSON API until SIGINT/SIGTERM."""
    store = ConfigStore(config_path)
    manager = BoschDryManager(store=store, background_tasks=True)
    await manager.start()

    app = create_app(manager)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()

    _LOGGER.info(
        "bosch-dry daemon listening on http://%s:%d (%d device(s))",
        host,
        port,
        len(manager.list_records()),
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    try:
        await stop_event.wait()
    finally:
        _LOGGER.info("Shutting down bosch-dry daemon...")
        await runner.cleanup()
        await manager.stop()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bosch-dry-daemon",
        description="Local HTTP/JSON + SSE daemon for Bosch Dry 6000i dehumidifiers.",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default: {DEFAULT_PORT})")
    parser.add_argument("--config", default=None, help="Path to config.json (default: ~/.config/bosch-dry/config.json)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        asyncio.run(run_daemon(host=args.host, port=args.port, config_path=args.config))
    except BoschDryError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
