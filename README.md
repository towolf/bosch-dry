# bosch-dry

Standalone local CLI and HTTP/JSON + SSE daemon for **Bosch Dry 4000i / 6000i / 8000i** dehumidifiers, built on [`homecom_alt`](https://github.com/serbanb11/homecom_alt) and modeled after [`bosch-homecom-hass`](https://github.com/serbanb11/bosch-homecom-hass) — without Home Assistant.

## How it works

Bosch Dry 6000i dehumidifiers use Bosch's **Bacon** cloud backend (SingleKey ID OAuth2 + AWS-IoT-style MQTT v5 over WebSocket).

- **Presence heartbeat & state cache:** Bosch stops relaying live sensor topics (`relHumidity`, `roomTemperature`, `waterTankFull`, `defrostingActive`, `idleState`) unless an active client POSTs `{}` to `/v1/users/self/live` every 5 minutes, and fresh MQTT connections may not receive retained `topics/sensor` or `topics/meta`. Running the local daemon keeps the heartbeat and MQTT session alive continuously, rotates SingleKey tokens ahead of expiry, and caches the last-known push topics to `~/.cache/bosch-dry/state.json` (mode `0600`) across restarts.
- **Dedicated SingleKey ID recommended:** Bosch SingleKey allows only **one active Bacon session per account**. Logging into the HomeCom Easy mobile app with the same account logs the local client out. Create a second SingleKey ID and share the dehumidifier with it in the app.

## Docker

Multi-arch images (`linux/arm64`, `linux/amd64`) are published to GHCR at `ghcr.io/towolf/bosch-dry:latest`.

```bash
docker run -d \
  --name bosch-dry \
  --restart unless-stopped \
  -p 8765:8765 \
  -v ~/.config/bosch-dry:/data \
  ghcr.io/towolf/bosch-dry:latest
```

Make sure `~/.config/bosch-dry/config.json` (generated via `bosch-dry login`) is writable by UID 1000 so rotated SingleKey refresh tokens and the state cache (`/data/state.json`) persist cleanly across restarts.

## Setup

Create a virtual environment and install the package:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
```

### 1. Authenticate once with SingleKey ID

```bash
./bosch-dry login
```

1. Open the printed SingleKey URL in a desktop browser (private/incognito window recommended) and log in.
2. After login the browser will fail to open `com.bosch.tt.dashtt.pointt://app/login?code=...` — that is expected.
3. Press **F12 → Console** and copy the red `Failed to launch 'com.bosch.tt.dashtt.pointt://app/login?code=...'` line (or copy the URL / code from the Network tab).
4. Paste it into the prompt. Tokens and a stable MQTT `client_id` are saved to `~/.config/bosch-dry/config.json` (mode `0600`).

### 2. Start the local HTTP/JSON daemon (recommended)

```bash
./bosch-dry-daemon
# or: ./bosch-dry daemon --host 127.0.0.1 --port 8765
```

Or install as a systemd user service:

```bash
mkdir -p ~/.config/systemd/user
cp bosch-dry.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now bosch-dry.service
```

## CLI usage

When the daemon is running on `http://127.0.0.1:8765` (override via `BOSCH_DRY_URL` or `--daemon-url`), every CLI command talks to it instantly. If the daemon is stopped (or `--direct` is passed), the CLI falls back to a direct Bosch cloud connection.

```bash
./bosch-dry                         # Pretty terminal status (default)
./bosch-dry status --json           # Machine-readable JSON
./bosch-dry status --raw            # Redacted raw shadow/sensor/meta/info
./bosch-dry devices                 # List discovered Bacon devices

./bosch-dry on                      # Power on
./bosch-dry on --mode laundry       # Power on in laundry mode
./bosch-dry off                     # Power off
./bosch-dry mode auto               # Modes: auto, laundry, night
./bosch-dry humidity 50             # Target humidity % (snapped to device step, default 40..70 step 5)
./bosch-dry child-lock on           # Child lock: on | off
./bosch-dry display off             # Unit display LEDs: on | off
./bosch-dry off-timer 60            # Schedule power-off in minutes (0 cancels)
./bosch-dry laundry-timer 4         # Laundry timer: 1..12 hours, or 0 for constant drying

./bosch-dry surplus                 # Show PV surplus automation status
./bosch-dry surplus on              # Enable PV surplus automation on the daemon
./bosch-dry surplus off             # Pause PV surplus automation

./bosch-dry watch                   # Stream live updates (SSE via daemon, or MQTT directly)
./bosch-dry watch --json            # NDJSON event stream
```

## Local HTTP / JSON API

Default bind: `http://127.0.0.1:8765` (`BOSCH_DRY_HOST`, `BOSCH_DRY_PORT`).

| Method | Endpoint | Body / Query | Description |
|--------|----------|--------------|-------------|
| `GET` | `/health` | — | Daemon & MQTT connection health, token expiry, heartbeat status |
| `GET` | `/metrics` | — | Prometheus metrics exposition (`bosch_dry_*`) |
| `GET` | `/devices` | — | List all discovered devices and their normalized states |
| `GET` | `/status` | `?serial=...` | Normalized state of the default (or selected) device |
| `GET` | `/devices/{serial}` | — | Normalized state of a specific device |
| `GET` | `/devices/{serial}/raw` | — | Redacted raw shadow, sensor, metadata, and info payloads |
| `POST` | `/refresh` | `{"heartbeat": true}` | Force shadow read (+ optional heartbeat) |
| `POST` | `/power` | `{"on": true, "mode": "auto"}` | Turn on/off (`mode` optional when turning on) |
| `POST` | `/mode` | `{"mode": "laundry"}` | Set operating mode (`auto`, `laundry`, `night`) |
| `POST` | `/humidity` | `{"humidity": 50}` | Set target humidity (%) |
| `POST` | `/child-lock` | `{"enabled": true}` | Toggle child lock |
| `POST` | `/display` | `{"enabled": false}` | Turn unit display on/off |
| `POST` | `/off-timer` | `{"minutes": 60}` | Schedule power-off (`0` cancels, `1..1440` min) |
| `POST` | `/laundry-timer` | `{"hours": 4}` | Set laundry timer (`0` = constant, `1..12` = hours) |
| `POST` | `/control` | `{"power": true, "mode": "auto", "humidity": 55, "display": false, "off_timer": 60}` | Apply multiple controls in one request |
| `GET` | `/surplus` | — | Current PV surplus automation state and latest Fronius `/surplus` reading |
| `POST` | `/surplus` | `{"enabled": true, "strategy": "power", "url": "http://arpi:9184/surplus"}` | Enable, pause, or reconfigure PV surplus automation at runtime |
| `GET` | `/events` | `?serial=...` | Server-Sent Events (`text/event-stream`) live updates |

All control endpoints also exist under `/devices/{serial}/...`.

### Example `curl` calls

```bash
curl -s http://127.0.0.1:8765/status | jq .
curl -s http://127.0.0.1:8765/metrics
curl -s -X POST http://127.0.0.1:8765/humidity -H 'Content-Type: application/json' -d '{"humidity": 55}' | jq .
curl -s -X POST http://127.0.0.1:8765/power -H 'Content-Type: application/json' -d '{"on": false}' | jq .
curl -N http://127.0.0.1:8765/events
```

## PV Surplus Automation (Fronius `/surplus`)

The daemon can poll a [`fronius-exporter`](https://github.com/towolf/fronius-exporter) `GET /surplus` endpoint and automatically drive drying whenever PV surplus is available (reusing Fronius's hysteresis, spike delays, compressor hold timers, and backup-mode fail-safe):

- **Strategies (`--surplus-strategy` / `BOSCH_DRY_SURPLUS_STRATEGY`):**
  - `power` *(default)*: turns power ON during PV surplus (with optional `--surplus-mode` and `--surplus-humidity`) and turns power OFF when surplus ends, keeping the unit online in standby so room humidity & temperature metrics keep flowing.
  - `humidity`: keeps the unit powered on, lowers target humidity to `--surplus-humidity` (default `40%`, plus optional `--surplus-mode`) during surplus, and restores `--surplus-off-humidity` (or the pre-surplus setpoint) when surplus ends.
- **Manual-override friendly:** syncs on startup/enable and on every surplus state transition (`false <-> true`), without fighting manual `on`/`off`/setpoint changes in between.
- **Fail-safe & tank-aware:** skips starting if the water tank is full, retries automatically if the unit is temporarily offline, and treats HTTP `503` (`stale: true`) or repeated fetch failures as no surplus.

| CLI Flag | Env Var | Default | Description |
|----------|---------|---------|-------------|
| `--surplus-url` | `BOSCH_DRY_SURPLUS_URL` | *(disabled)* | Fronius exporter `/surplus` URL (e.g. `http://arpi:9184/surplus`) |
| `--surplus-enabled` / `--no-surplus-enabled` | `BOSCH_DRY_SURPLUS_ENABLED` | `true` if URL set | Enable/pause surplus mode on startup |
| `--surplus-strategy` | `BOSCH_DRY_SURPLUS_STRATEGY` | `power` | `power` (on/off) or `humidity` (setpoint boost) |
| `--surplus-interval` | `BOSCH_DRY_SURPLUS_INTERVAL` | `30` | Poll interval in seconds |
| `--surplus-mode` | `BOSCH_DRY_SURPLUS_MODE` | — | Optional mode during surplus (`auto`, `laundry`, `night`) |
| `--surplus-humidity` | `BOSCH_DRY_SURPLUS_HUMIDITY` | `40` (`humidity`) | Optional target humidity % during surplus |
| `--surplus-off-humidity` | `BOSCH_DRY_SURPLUS_OFF_HUMIDITY` | *(pre-surplus)* | Baseline target humidity % to restore (`humidity` strategy) |
| `--surplus-off-mode` | `BOSCH_DRY_SURPLUS_OFF_MODE` | *(pre-surplus)* | Baseline mode to restore (`humidity` strategy) |
| `--surplus-serial` | `BOSCH_DRY_SURPLUS_SERIAL` | *(default device)* | Target device serial or name |

### Prometheus scrape configuration

```yaml
scrape_configs:
  - job_name: bosch_dry
    scrape_interval: 30s
    static_configs:
      - targets: ['127.0.0.1:8765']
```

Exported metrics include `bosch_dry_humidity_percent`, `bosch_dry_target_humidity_percent`, `bosch_dry_temperature_celsius`, `bosch_dry_power_on`, `bosch_dry_drying`, `bosch_dry_idle`, `bosch_dry_water_tank_full`, `bosch_dry_defrosting`, `bosch_dry_condensate_pump_running`, `bosch_dry_child_lock_enabled`, `bosch_dry_display_enabled`, `bosch_dry_mode`, `bosch_dry_action`, `bosch_dry_off_timer_remaining_seconds`, `bosch_dry_laundry_timer_remaining_seconds`, `bosch_dry_signal_quality`, `bosch_dry_sensor_timestamp_seconds`, `bosch_dry_info`, and daemon health (`bosch_dry_mqtt_connected`, `bosch_dry_last_heartbeat_status`, `bosch_dry_token_expiry_timestamp_seconds`).
