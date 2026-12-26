"""Standalone CLI for Bosch Dry 4000i/6000i/8000i dehumidifiers.

Talks to the local ``bosch-dry-daemon`` HTTP API automatically when it is
running, or falls back cleanly to a direct Bosch HomeCom (Bacon) connection.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import json
import logging
import os
import sys
from typing import Any
from urllib.parse import quote
import webbrowser

from aiohttp import ClientConnectorError, ClientSession, ClientTimeout
from homecom_alt import ApiError, AuthFailedError
from homecom_alt.const import BACON_DEFAULT_REGION, BACON_KNOWN_REGIONS

from .auth import ConfigStore, exchange_auth_code, login_url_for_brand
from .client import BoschDryError, BoschDryManager, DeviceNotFoundError
from .daemon import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    add_surplus_arguments,
    run_daemon,
    surplus_config_from_args,
)
from .state import (
    DH_LAUNDRY_MAX_HOURS,
    DH_OFF_TIMER_MAX_MINUTES,
    DH_ON_TIMER_MAX_MINUTES,
    device_type_label,
)
from .surplus import SURPLUS_STRATEGIES

DEFAULT_DAEMON_URL = os.environ.get(
    "BOSCH_DRY_URL", f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
)

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else str(text)


BOLD = lambda s: _c("1", s)
DIM = lambda s: _c("2", s)
RED = lambda s: _c("31", s)
GREEN = lambda s: _c("32", s)
YELLOW = lambda s: _c("33", s)
BLUE = lambda s: _c("34", s)
CYAN = lambda s: _c("36", s)
BOLD_GREEN = lambda s: _c("1;32", s)
BOLD_RED = lambda s: _c("1;31", s)
BOLD_YELLOW = lambda s: _c("1;33", s)
BOLD_CYAN = lambda s: _c("1;36", s)


def _fmt_humidity_bar(current: float | None, target: float | None, width: int = 20) -> str:
    if current is None:
        return DIM("░" * width)
    ratio = min(max(current / 100.0, 0.0), 1.0)
    filled = int(round(ratio * width))
    chars = list("█" * filled + "░" * (width - filled))
    if target is not None:
        t_idx = min(max(int(round((target / 100.0) * (width - 1))), 0), width - 1)
        chars[t_idx] = "┃"
    bar = "".join(chars)
    if current >= 70:
        return RED(bar)
    if current >= 55:
        return YELLOW(bar)
    return CYAN(bar)


def _fmt_action(
    power: bool | None, action: str | None, *, online: bool | None = None
) -> str:
    if online is False:
        last_label = (
            "off"
            if power is False or action == "off"
            else "idle"
            if action == "idle"
            else "drying"
            if power is True
            else "unknown"
        )
        return f"{BOLD_RED('OFFLINE')} {DIM(f'(last reported: {last_label})')}"
    if power is None:
        return DIM("UNKNOWN")
    if not power or action == "off":
        return DIM("OFF")
    if action == "idle":
        return BOLD_GREEN("IDLE (target reached)")
    return BOLD_CYAN("DRYING")


def _fmt_bool_flag(val: bool | None, true_label: str, false_label: str, *, warn: bool = False) -> str:
    if val is None:
        return DIM("unknown")
    if val:
        return BOLD_RED(true_label) if warn else BOLD_YELLOW(true_label)
    return GREEN(false_label)


def _fmt_local_time(iso_str: str | None) -> str:
    if not iso_str:
        return DIM("—")
    try:
        dt = datetime.fromisoformat(iso_str).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso_str


def print_status(state: dict[str, Any], *, verbose: bool = False) -> None:
    """Pretty-print dehumidifier status in terminal style."""
    name = state.get("name") or state.get("serial")
    model = state.get("model")
    header = BOLD(name)
    if model and model.lower() != str(name).lower():
        header += f" {DIM(f'({model})')}"
    online = state.get("online")
    online_str = (
        GREEN("online")
        if online is True
        else RED("offline")
        if online is False
        else DIM("status unknown")
    )
    print(f"{header}  [{online_str}]  {DIM(state.get('serial', ''))}")
    print(DIM("─" * 58))

    cur_h = state.get("current_humidity")
    tgt_h = state.get("target_humidity")
    temp = state.get("room_temperature")
    mode = state.get("mode") or "—"
    modes = state.get("available_modes") or []

    print(
        f"  State:        {_fmt_action(state.get('power'), state.get('action'), online=online)}"
    )

    disp_code = state.get("display_code")
    err_class = state.get("error_class")
    if disp_code is not None or err_class is not None:
        err_parts: list[str] = []
        if disp_code is not None and str(disp_code) != "":
            err_parts.append(str(disp_code))
        if err_class is not None and str(err_class) != "":
            err_parts.append(f"class {err_class}")
        if err_parts:
            print(f"  Error:        {BOLD_RED(' · '.join(err_parts))}")
    elif verbose:
        print(f"  Error:        {GREEN('none')}")
    mode_hint = DIM(f"  ({', '.join(modes)})") if (verbose and modes) else ""
    print(f"  Mode:         {BOLD(str(mode))}{mode_hint}")

    cur_h_str = f"{cur_h:g}%" if cur_h is not None else DIM("N/A")
    tgt_h_str = f"{tgt_h:g}%" if tgt_h is not None else DIM("N/A")
    print(
        f"  Humidity:     {BOLD(cur_h_str)} / target {BOLD(tgt_h_str)}  "
        f"{_fmt_humidity_bar(cur_h, tgt_h)}"
    )
    if verbose:
        bounds = f"{state.get('humidity_min', 40)}–{state.get('humidity_max', 70)}% step {state.get('humidity_step', 5)}%"
        print(f"                {DIM(f'allowed range: {bounds}')}")

    temp_str = f"{temp:.1f} °C" if isinstance(temp, (int, float)) else DIM("N/A")
    print(f"  Temperature:  {temp_str}")

    if state.get("off_timer_minutes"):
        off_min = state["off_timer_minutes"]
        off_ends = state.get("off_timer_ends_at")
        print(f"  Off timer:    {off_min}m remaining (ends {_fmt_local_time(off_ends)})")

    if state.get("on_timer_minutes"):
        on_min = state["on_timer_minutes"]
        on_ends = state.get("on_timer_ends_at")
        print(f"  On timer:     {on_min}m remaining (ends {_fmt_local_time(on_ends)})")

    sched = state.get("schedule")
    if isinstance(sched, dict):
        sched_on = sched.get("enabled")
        sched_badge = (
            GREEN("on")
            if sched_on is True
            else DIM("off")
            if sched_on is False
            else DIM("unknown")
        )
        sched_parts: list[str] = []
        if sched.get("active_index") is not None:
            sched_parts.append(f"#{sched['active_index']}")
        if sched.get("count") is not None:
            cnt = sched["count"]
            sched_parts.append(f"{cnt} program{'s' if cnt != 1 else ''}")
        if sched.get("timezone"):
            sched_parts.append(str(sched["timezone"]))
        if verbose and sched.get("type"):
            sched_parts.append(str(sched["type"]))
        sched_detail = f"  {DIM(' · '.join(sched_parts))}" if sched_parts else ""
        print(f"  Schedule:     {sched_badge}{sched_detail}")
        if verbose and sched.get("programs"):
            formatted = json.dumps(sched["programs"], separators=(",", ":"))
            if len(formatted) > 200:
                formatted = formatted[:197] + "..."
            print(f"                {DIM(formatted)}")

    surplus = state.get("surplus")
    if isinstance(surplus, dict) and surplus.get("configured"):
        s_enabled = surplus.get("enabled")
        s_strategy = surplus.get("strategy", "power")
        s_badge = (
            GREEN(f"enabled ({s_strategy})")
            if s_enabled
            else YELLOW(f"paused ({s_strategy})")
        )
        s_parts: list[str] = []
        if s_enabled:
            active = surplus.get("active")
            s_parts.append(BOLD_GREEN("YES") if active else DIM("no"))
            watts = surplus.get("surplus_watts")
            if isinstance(watts, (int, float)):
                s_parts.append(DIM(f"{watts:+.0f} W"))
            if surplus.get("reason"):
                s_parts.append(DIM(str(surplus["reason"])))
            if surplus.get("last_action"):
                s_parts.append(DIM(str(surplus["last_action"])))
            if surplus.get("last_error"):
                s_parts.append(RED(str(surplus["last_error"])))
        detail = f"  {' · '.join(s_parts)}" if s_parts else ""
        print(f"  PV surplus:   {s_badge}{detail}")

    status_parts: list[str] = []
    tank = _fmt_bool_flag(state.get("water_tank_full"), "FULL", "OK", warn=True)
    status_parts.append(f"tank {tank}")
    if state.get("defrosting") is not None:
        defrost = _fmt_bool_flag(state.get("defrosting"), "ACTIVE", "no")
        status_parts.append(f"defrost {defrost}")
    if state.get("condensate_pump_running") is not None:
        pump = _fmt_bool_flag(state.get("condensate_pump_running"), "RUNNING", "idle")
        status_parts.append(f"pump {pump}")
    lock_val = state.get("child_lock")
    lock_str = (
        YELLOW("locked")
        if lock_val is True
        else GREEN("unlocked")
        if lock_val is False
        else DIM("unknown")
    )
    status_parts.append(f"lock {lock_str}")
    disp_val = state.get("display_enabled")
    disp_str = (
        GREEN("on")
        if disp_val is True
        else DIM("off")
        if disp_val is False
        else DIM("unknown")
    )
    status_parts.append(f"display {disp_str}")
    if state.get("laundry_timer_hours") is not None:
        hours = state["laundry_timer_hours"]
        ends = state.get("laundry_timer_ends_at")
        if hours == 0:
            laundry_str = DIM("constant")
        else:
            laundry_str = f"{hours}h (ends {_fmt_local_time(ends)})"
        status_parts.append(f"laundry {laundry_str}")
    print(f"  Status:       {' · '.join(status_parts)}")

    meta_parts: list[str] = []
    if state.get("firmware_version"):
        fw = f"fw {state['firmware_version']}"
        if state.get("appliance_firmware_version"):
            fw += f" (app {state['appliance_firmware_version']})"
        meta_parts.append(fw)
    if state.get("signal_strength") is not None:
        meta_parts.append(f"RSSI {state['signal_strength']} dBm")
    elif state.get("signal_quality"):
        meta_parts.append(f"Wi-Fi {state['signal_quality']}")
    if state.get("sensor_measured_at"):
        meta_parts.append(f"sensor {_fmt_local_time(state['sensor_measured_at'])}")
    elif state.get("last_shadow_at"):
        meta_parts.append(f"shadow {_fmt_local_time(state['last_shadow_at'])}")
    if meta_parts:
        print(f"  Info:         {DIM(' · '.join(meta_parts))}")


def print_devices(devices: list[dict[str, Any]]) -> None:
    if not devices:
        print(YELLOW("No Bosch Bacon devices found on this account."))
        return
    for dev in devices:
        label = device_type_label(dev.get("device_type", ""))
        online = (
            GREEN("online")
            if dev.get("online") is True
            else RED("offline")
            if dev.get("online") is False
            else DIM("?")
        )
        name = BOLD(dev.get("name") or dev.get("serial"))
        serial = DIM(dev.get("serial", ""))
        print(f"  • {name}  [{label}]  [{online}]  {serial}")


def print_surplus(st: dict[str, Any]) -> None:
    """Pretty-print PV surplus automation status."""
    enabled = st.get("enabled")
    configured = st.get("configured")
    badge = (
        BOLD_GREEN("enabled")
        if enabled
        else YELLOW("paused")
        if configured
        else DIM("not configured")
    )
    print(f"{BOLD('PV Surplus Automation')}  [{badge}]")
    print(DIM("─" * 58))
    print(f"  URL:          {st.get('url') or DIM('—')}")
    strategy = st.get("strategy", "power")
    strat_details: list[str] = [strategy]
    if st.get("on_mode"):
        strat_details.append(f"mode={st['on_mode']}")
    if st.get("on_humidity") is not None:
        strat_details.append(f"on={st['on_humidity']}%")
    if st.get("off_humidity") is not None:
        strat_details.append(f"off={st['off_humidity']}%")
    elif st.get("saved_humidity") is not None:
        strat_details.append(f"baseline={st['saved_humidity']}%")
    print(f"  Strategy:     {BOLD(strat_details[0])}  {DIM(' '.join(strat_details[1:]))}".rstrip())
    print(f"  Interval:     {st.get('poll_interval')}s")

    active = st.get("active")
    surplus_str = BOLD_GREEN("YES") if active else DIM("no")
    watts = st.get("surplus_watts")
    reason = st.get("reason")
    extra: list[str] = []
    if isinstance(watts, (int, float)):
        extra.append(f"{watts:.0f} W")
    if isinstance(st.get("battery_soc_percent"), (int, float)):
        extra.append(f"SoC {st['battery_soc_percent']:.0f}%")
    if reason:
        extra.append(str(reason))
    extra_s = f"  {DIM(' · '.join(extra))}" if extra else ""
    print(f"  PV Surplus:   {surplus_str}{extra_s}")

    applied = st.get("applied_surplus")
    applied_str = (
        CYAN("surplus active")
        if applied is True
        else DIM("surplus inactive")
        if applied is False
        else DIM("pending")
    )
    last_action = st.get("last_action")
    action_s = f"  ({last_action})" if last_action else ""
    print(f"  Applied:      {applied_str}{DIM(action_s)}")

    if st.get("last_poll_at"):
        code = st.get("last_status_code")
        code_s = f"HTTP {code}" if code else "error"
        print(f"  Last poll:    {_fmt_local_time(st['last_poll_at'])}  {DIM(f'({code_s})')}")
    if st.get("last_error"):
        print(f"  Last error:   {RED(st['last_error'])}")


class DaemonUnavailable(Exception):
    """Raised when the local HTTP daemon is not reachable."""


class DaemonApiError(BoschDryError):
    """Raised when the local HTTP daemon returned an error status."""


async def _daemon_request(
    base_url: str,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    timeout = ClientTimeout(connect=1.5, total=15.0)
    try:
        async with ClientSession(timeout=timeout) as session:
            async with session.request(
                method, url, json=json_body, params=params
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    msg = data.get("error", str(data)) if isinstance(data, dict) else str(data)
                    raise DaemonApiError(msg)
                return data
    except (ClientConnectorError, OSError) as err:
        raise DaemonUnavailable(str(err)) from err


async def _watch_via_daemon(
    base_url: str, *, serial: str | None, as_json: bool, verbose: bool = False
) -> None:
    url = base_url.rstrip("/") + "/events"
    params = {"serial": serial} if serial else None
    timeout = ClientTimeout(connect=1.5, total=None, sock_read=None)
    try:
        async with ClientSession(timeout=timeout) as session:
            async with session.get(url, params=params) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    raise DaemonApiError(f"HTTP {resp.status}: {text}")
                event_type = "message"
                async for raw_line in resp.content:
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line or line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_type = line[6:].strip()
                    elif line.startswith("data:"):
                        payload = json.loads(line[5:].strip())
                        _render_watch_event(
                            event_type, payload, as_json=as_json, verbose=verbose
                        )
    except (ClientConnectorError, OSError) as err:
        raise DaemonUnavailable(str(err)) from err


def _render_watch_event(
    event_type: str, payload: dict[str, Any], *, as_json: bool, verbose: bool = False
) -> None:
    if as_json:
        print(json.dumps({"event": event_type, **payload}), flush=True)
        return
    ts = _fmt_local_time(payload.get("timestamp"))
    if event_type == "snapshot":
        for dev in payload.get("devices") or []:
            print_status(dev, verbose=verbose)
            print()
        print(DIM("Watching for live updates (Ctrl-C to stop)..."), flush=True)
        return
    state = payload.get("state")
    if isinstance(state, dict):
        hum = state.get("current_humidity")
        tgt = state.get("target_humidity")
        temp = state.get("room_temperature")
        hum_s = f"{hum:g}%" if hum is not None else "?"
        tgt_s = f"{tgt:g}%" if tgt is not None else "?"
        temp_s = f"{temp:.1f}°C" if isinstance(temp, (int, float)) else "?"
        tank_s = RED(" TANK FULL!") if state.get("water_tank_full") else ""
        print(
            f"[{DIM(ts)}] {CYAN(event_type):>10}  {BOLD(state.get('name', ''))}  "
            f"action={state.get('action')} mode={state.get('mode')} "
            f"humidity={hum_s}/{tgt_s} temp={temp_s}{tank_s}",
            flush=True,
        )
    else:
        extra = {k: v for k, v in payload.items() if k not in ("event", "timestamp")}
        print(f"[{DIM(ts)}] {DIM(event_type)}  {extra}", flush=True)


async def _cmd_login(args: argparse.Namespace) -> int:
    url = login_url_for_brand(args.brand)
    code_input = args.code
    if not code_input:
        print(BOLD("Bosch SingleKey ID Login"))
        print(DIM("─" * 58))
        print(
            "1. Open this URL in a desktop browser (private/incognito window recommended):\n"
        )
        print(f"   {CYAN(url)}\n")
        if args.open:
            webbrowser.open(url)
        print(
            "2. Log in with your SingleKey ID.\n"
            "   (Tip: create a dedicated SingleKey ID and share the Dry 6000i with it,\n"
            "    because Bosch only allows one active Bacon session per account.)\n"
            "3. After login the browser fails to open com.bosch.tt.dashtt.pointt://.\n"
            "   Press F12 → Console tab, copy the red 'Failed to launch ...?code=...' line\n"
            "   (or copy the redirect URL / bare code from the Network tab).\n"
        )
        code_input = input("Paste the console line, redirect URL, or code: ").strip()

    store = ConfigStore(args.config)
    config, devices = await exchange_auth_code(
        code_input, brand=args.brand, region=args.region, store=store
    )
    if args.json:
        print(
            json.dumps(
                {
                    "config_path": str(store.path),
                    "brand": config.brand,
                    "region": config.region,
                    "default_serial": config.default_serial,
                    "devices": devices,
                },
                indent=2,
            )
        )
        return 0

    print(BOLD_GREEN(f"\nLogin successful! Credentials saved to {store.path}"))
    if devices:
        print(f"Discovered {len(devices)} Bacon device(s):")
        for d in devices:
            print(f"  • {d['deviceId']}")
    else:
        print(
            YELLOW(
                "No Bacon devices returned by claiming endpoint. "
                "Verify the device is shared with this SingleKey ID and region is correct."
            )
        )
    return 0


async def _run_command(args: argparse.Namespace) -> int:
    if args.command == "login":
        return await _cmd_login(args)

    if args.command == "daemon":
        surplus_cfg = surplus_config_from_args(args)
        await run_daemon(
            host=args.host,
            port=args.port,
            config_path=args.config,
            surplus_config=surplus_cfg,
        )
        return 0

    if args.command == "surplus":
        action = getattr(args, "surplus_action", "status") or "status"
        try:
            if action == "status":
                data = await _daemon_request(args.daemon_url, "GET", "/surplus")
            else:
                body: dict[str, Any] = {"enabled": action == "on"}
                if getattr(args, "url", None) is not None:
                    body["url"] = args.url
                if getattr(args, "strategy", None) is not None:
                    body["strategy"] = args.strategy
                if getattr(args, "mode", None) is not None:
                    body["on_mode"] = args.mode
                if getattr(args, "humidity", None) is not None:
                    body["on_humidity"] = args.humidity
                if getattr(args, "off_humidity", None) is not None:
                    body["off_humidity"] = args.off_humidity
                if getattr(args, "off_mode", None) is not None:
                    body["off_mode"] = args.off_mode
                if getattr(args, "interval", None) is not None:
                    body["poll_interval"] = args.interval
                if args.serial:
                    body["serial"] = args.serial
                data = await _daemon_request(
                    args.daemon_url, "POST", "/surplus", json_body=body
                )
        except DaemonUnavailable as err:
            raise BoschDryError(
                f"PV surplus mode requires a running bosch-dry daemon at {args.daemon_url}: {err}"
            ) from err
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            print_surplus(data)
        return 0

    use_daemon = not args.direct
    serial_q = {"serial": args.serial} if args.serial else None
    serial_prefix = f"/devices/{quote(args.serial, safe='')}" if args.serial else ""

    # 1) Try local HTTP daemon first (instant, shared MQTT + heartbeat).
    if use_daemon:
        try:
            if args.command == "devices":
                data = await _daemon_request(args.daemon_url, "GET", "/devices")
                if args.json:
                    print(json.dumps(data, indent=2))
                else:
                    print_devices(data.get("devices") or [])
                return 0

            if args.command == "status":
                if args.refresh:
                    await _daemon_request(
                        args.daemon_url,
                        "POST",
                        f"{serial_prefix}/refresh" if serial_prefix else "/refresh",
                        json_body={"heartbeat": True},
                    )
                if args.raw:
                    path = f"{serial_prefix}/raw" if serial_prefix else "/raw"
                    data = await _daemon_request(args.daemon_url, "GET", path)
                    print(json.dumps(data, indent=2))
                    return 0
                path = serial_prefix if serial_prefix else "/status"
                data = await _daemon_request(args.daemon_url, "GET", path)
                if args.json:
                    print(json.dumps(data, indent=2))
                else:
                    print_status(data, verbose=args.verbose)
                return 0

            if args.command == "on":
                body: dict[str, Any] = {"on": True}
                if args.mode:
                    body["mode"] = args.mode
                data = await _daemon_request(
                    args.daemon_url,
                    "POST",
                    f"{serial_prefix}/power" if serial_prefix else "/power",
                    json_body=body,
                )
                _output_result(data, as_json=args.json, verbose=args.verbose)
                return 0

            if args.command == "off":
                data = await _daemon_request(
                    args.daemon_url,
                    "POST",
                    f"{serial_prefix}/power" if serial_prefix else "/power",
                    json_body={"on": False},
                )
                _output_result(data, as_json=args.json, verbose=args.verbose)
                return 0

            if args.command == "mode":
                data = await _daemon_request(
                    args.daemon_url,
                    "POST",
                    f"{serial_prefix}/mode" if serial_prefix else "/mode",
                    json_body={"mode": args.mode},
                )
                _output_result(data, as_json=args.json, verbose=args.verbose)
                return 0

            if args.command == "humidity":
                data = await _daemon_request(
                    args.daemon_url,
                    "POST",
                    f"{serial_prefix}/humidity" if serial_prefix else "/humidity",
                    json_body={"humidity": args.percent},
                )
                _output_result(data, as_json=args.json, verbose=args.verbose)
                return 0

            if args.command == "child-lock":
                data = await _daemon_request(
                    args.daemon_url,
                    "POST",
                    f"{serial_prefix}/child-lock" if serial_prefix else "/child-lock",
                    json_body={"enabled": args.state == "on"},
                )
                _output_result(data, as_json=args.json, verbose=args.verbose)
                return 0

            if args.command == "display":
                data = await _daemon_request(
                    args.daemon_url,
                    "POST",
                    f"{serial_prefix}/display" if serial_prefix else "/display",
                    json_body={"enabled": args.state == "on"},
                )
                _output_result(data, as_json=args.json, verbose=args.verbose)
                return 0

            if args.command == "off-timer":
                data = await _daemon_request(
                    args.daemon_url,
                    "POST",
                    f"{serial_prefix}/off-timer" if serial_prefix else "/off-timer",
                    json_body={"minutes": args.minutes},
                )
                _output_result(data, as_json=args.json, verbose=args.verbose)
                return 0

            if args.command == "on-timer":
                data = await _daemon_request(
                    args.daemon_url,
                    "POST",
                    f"{serial_prefix}/on-timer" if serial_prefix else "/on-timer",
                    json_body={"minutes": args.minutes},
                )
                _output_result(data, as_json=args.json, verbose=args.verbose)
                return 0

            if args.command == "laundry-timer":
                data = await _daemon_request(
                    args.daemon_url,
                    "POST",
                    f"{serial_prefix}/laundry-timer" if serial_prefix else "/laundry-timer",
                    json_body={"hours": args.hours},
                )
                _output_result(data, as_json=args.json, verbose=args.verbose)
                return 0

            if args.command == "watch":
                await _watch_via_daemon(
                    args.daemon_url,
                    serial=args.serial,
                    as_json=args.json,
                    verbose=args.verbose,
                )
                return 0
        except DaemonUnavailable:
            if not args.json:
                print(
                    DIM("(daemon not running; connecting directly to Bosch cloud...)"),
                    file=sys.stderr,
                )

    # 2) Direct one-shot / live MQTT fallback.
    is_watch = args.command == "watch"
    store = ConfigStore(args.config)
    async with BoschDryManager(
        store=store,
        background_tasks=is_watch,
    ) as mgr:
        if args.command == "devices":
            devices = [r.to_dict() for r in mgr.list_records()]
            if args.json:
                print(json.dumps({"devices": devices}, indent=2))
            else:
                print_devices(devices)
            return 0

        if args.command == "status":
            record = mgr.get_record(args.serial)
            if args.raw:
                print(json.dumps(record.to_raw_dict(), indent=2))
                return 0
            data = record.to_dict()
            if args.json:
                print(json.dumps(data, indent=2))
            else:
                print_status(data, verbose=args.verbose)
            return 0

        if args.command == "on":
            record = await mgr.set_power(True, mode=args.mode, serial=args.serial)
            _output_result(record.to_dict(), as_json=args.json, verbose=args.verbose)
            return 0

        if args.command == "off":
            record = await mgr.set_power(False, serial=args.serial)
            _output_result(record.to_dict(), as_json=args.json, verbose=args.verbose)
            return 0

        if args.command == "mode":
            record = await mgr.set_mode(args.mode, serial=args.serial)
            _output_result(record.to_dict(), as_json=args.json, verbose=args.verbose)
            return 0

        if args.command == "humidity":
            record, snapped = await mgr.set_humidity(args.percent, serial=args.serial)
            data = record.to_dict()
            data["applied_humidity"] = snapped
            _output_result(data, as_json=args.json, verbose=args.verbose)
            return 0

        if args.command == "child-lock":
            record = await mgr.set_child_lock(args.state == "on", serial=args.serial)
            _output_result(record.to_dict(), as_json=args.json, verbose=args.verbose)
            return 0

        if args.command == "display":
            record = await mgr.set_display(args.state == "on", serial=args.serial)
            _output_result(record.to_dict(), as_json=args.json, verbose=args.verbose)
            return 0

        if args.command == "off-timer":
            record = await mgr.set_off_timer(args.minutes, serial=args.serial)
            _output_result(record.to_dict(), as_json=args.json, verbose=args.verbose)
            return 0

        if args.command == "on-timer":
            record = await mgr.set_on_timer(args.minutes, serial=args.serial)
            _output_result(record.to_dict(), as_json=args.json, verbose=args.verbose)
            return 0

        if args.command == "laundry-timer":
            record = await mgr.set_laundry_timer(args.hours, serial=args.serial)
            _output_result(record.to_dict(), as_json=args.json, verbose=args.verbose)
            return 0

        if args.command == "watch":
            target_serial = mgr.resolve_serial(args.serial) if args.serial else None
            init_devices = (
                [mgr.get_record(target_serial).to_dict()]
                if target_serial
                else [r.to_dict() for r in mgr.list_records()]
            )
            _render_watch_event(
                "snapshot",
                {"devices": init_devices},
                as_json=args.json,
                verbose=args.verbose,
            )
            queue = mgr.subscribe()
            try:
                while True:
                    event = await queue.get()
                    if target_serial and event.get("serial") not in (None, target_serial):
                        continue
                    _render_watch_event(
                        str(event.get("event", "update")), event, as_json=args.json
                    )
            finally:
                mgr.unsubscribe(queue)
            return 0

    return 0


def _output_result(
    data: dict[str, Any], *, as_json: bool, verbose: bool = False
) -> None:
    if as_json:
        print(json.dumps(data, indent=2))
    else:
        print_status(data, verbose=verbose)


def build_parser() -> argparse.ArgumentParser:
    # Shared options accepted either before OR after the subcommand.
    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument(
        "--config", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
    sub_common.add_argument(
        "--daemon-url", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
    sub_common.add_argument(
        "--direct", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
    sub_common.add_argument(
        "-s", "--serial", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
    sub_common.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
    sub_common.add_argument(
        "-v", "--verbose", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )

    parser = argparse.ArgumentParser(
        prog="bosch-dry",
        description="Local CLI for Bosch Dry 4000i/6000i/8000i dehumidifiers.",
    )
    parser.add_argument(
        "--config", default=None, help="Path to config.json (default: ~/.config/bosch-dry/config.json)"
    )
    parser.add_argument(
        "--daemon-url",
        default=DEFAULT_DAEMON_URL,
        help=f"Local daemon base URL (default: {DEFAULT_DAEMON_URL})",
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Bypass the local daemon and connect directly to Bosch cloud",
    )
    parser.add_argument(
        "-s", "--serial", default=None, help="Target device serial, prefix, or name"
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    parser.set_defaults(raw=False, refresh=False)

    sub = parser.add_subparsers(dest="command")
    sub.default = "status"

    p_login = sub.add_parser("login", parents=[sub_common], help="Authenticate with Bosch SingleKey ID")
    p_login.add_argument(
        "--brand", choices=("bosch", "buderus"), default="bosch", help="Account brand (default: bosch)"
    )
    p_login.add_argument(
        "--region",
        choices=list(BACON_KNOWN_REGIONS),
        default=BACON_DEFAULT_REGION,
        help=f"Bosch Bacon cloud region (default: {BACON_DEFAULT_REGION})",
    )
    p_login.add_argument(
        "--code",
        default=None,
        help="Authorization code, redirect URL, or Chrome console error line (skips prompt)",
    )
    p_login.add_argument(
        "--open", action="store_true", help="Open the SingleKey login URL in your browser"
    )

    sub.add_parser("devices", parents=[sub_common], help="List discovered Bosch Bacon devices")

    p_status = sub.add_parser(
        "status",
        parents=[sub_common],
        help="Show current dehumidifier status (default)",
    )
    p_status.add_argument(
        "--raw", action="store_true", help="Dump redacted raw shadow/sensor/meta/info JSON"
    )
    p_status.add_argument(
        "--refresh",
        action="store_true",
        help="Force a fresh shadow read + presence heartbeat on the daemon",
    )

    p_on = sub.add_parser("on", parents=[sub_common], help="Turn the dehumidifier on")
    p_on.add_argument(
        "--mode", choices=("auto", "laundry", "night"), default=None, help="Optional operating mode"
    )

    sub.add_parser("off", parents=[sub_common], help="Turn the dehumidifier off")

    p_mode = sub.add_parser("mode", parents=[sub_common], help="Set operating mode")
    p_mode.add_argument("mode", choices=("auto", "laundry", "night"), help="Operating mode")

    p_hum = sub.add_parser("humidity", parents=[sub_common], help="Set target humidity percentage")
    p_hum.add_argument("percent", type=float, help="Target humidity (e.g. 50; snapped to device step)")

    p_lock = sub.add_parser("child-lock", parents=[sub_common], help="Enable or disable child lock")
    p_lock.add_argument("state", choices=("on", "off"), help="Child lock state")

    p_disp = sub.add_parser("display", parents=[sub_common], help="Turn the unit display on or off")
    p_disp.add_argument("state", choices=("on", "off"), help="Display state")

    p_off_timer = sub.add_parser(
        "off-timer",
        parents=[sub_common],
        help=f"Schedule power-off in minutes (0 cancels, 1..{DH_OFF_TIMER_MAX_MINUTES})",
    )
    p_off_timer.add_argument(
        "minutes",
        type=int,
        help=f"0 to cancel, or 1..{DH_OFF_TIMER_MAX_MINUTES} minutes",
    )

    p_on_timer = sub.add_parser(
        "on-timer",
        parents=[sub_common],
        help=f"Schedule power-on in minutes (0 cancels, 1..{DH_ON_TIMER_MAX_MINUTES})",
    )
    p_on_timer.add_argument(
        "minutes",
        type=int,
        help=f"0 to cancel, or 1..{DH_ON_TIMER_MAX_MINUTES} minutes",
    )

    p_timer = sub.add_parser(
        "laundry-timer",
        parents=[sub_common],
        help=f"Set laundry mode timer in hours (0 = constant drying, 1..{DH_LAUNDRY_MAX_HOURS})",
    )
    p_timer.add_argument(
        "hours", type=int, help=f"0 for constant drying, or 1..{DH_LAUNDRY_MAX_HOURS} hours"
    )

    sub.add_parser("watch", parents=[sub_common], help="Stream live shadow and sensor updates")

    p_surplus = sub.add_parser(
        "surplus",
        parents=[sub_common],
        help="Inspect or control Fronius PV surplus automation on the daemon",
    )
    p_surplus.add_argument(
        "surplus_action",
        nargs="?",
        choices=("status", "on", "off"),
        default="status",
        help="Action: status (default), on, or off",
    )
    p_surplus.add_argument("--url", default=None, help="Set Fronius /surplus URL")
    p_surplus.add_argument(
        "--strategy",
        choices=SURPLUS_STRATEGIES,
        default=None,
        help="Control strategy: 'power' (on/off) or 'humidity' (setpoint boost)",
    )
    p_surplus.add_argument(
        "--mode",
        choices=("auto", "laundry", "night"),
        default=None,
        help="Optional operating mode during PV surplus",
    )
    p_surplus.add_argument(
        "--humidity",
        type=int,
        default=None,
        help="Target humidity %% during PV surplus",
    )
    p_surplus.add_argument(
        "--off-humidity",
        type=int,
        default=None,
        help="Baseline humidity %% to restore after surplus ('humidity' strategy)",
    )
    p_surplus.add_argument(
        "--off-mode",
        choices=("auto", "laundry", "night"),
        default=None,
        help="Baseline mode to restore after surplus ('humidity' strategy)",
    )
    p_surplus.add_argument(
        "--interval",
        type=float,
        default=None,
        help="Polling interval in seconds",
    )

    p_daemon = sub.add_parser("daemon", parents=[sub_common], help="Run the local HTTP/JSON + SSE daemon")
    p_daemon.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST})")
    p_daemon.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default: {DEFAULT_PORT})")
    add_surplus_arguments(p_daemon)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    if args.command == "daemon" and not args.verbose:
        logging.getLogger().setLevel(logging.INFO)
    try:
        return asyncio.run(_run_command(args))
    except (BoschDryError, DeviceNotFoundError, ValueError, AuthFailedError, ApiError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
