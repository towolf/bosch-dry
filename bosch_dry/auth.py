"""SingleKey ID authentication helpers and atomic local credential storage."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Iterator

from aiohttp import ClientSession
from homecom_alt import (
    ConnectionOptions,
    HomeComAlt,
    async_get_bacon_devices,
    generate_client_id,
)
from homecom_alt.const import BACON_DEFAULT_REGION, BACON_KNOWN_REGIONS

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "bosch-dry" / "config.json"

# Identical to bosch-homecom-hass/const.py (paired with homecom_alt.const.OAUTH_BROWSER_VERIFIER).
SINGLEKEY_LOGIN_URL = (
    "https://singlekey-id.com/auth/connect/authorize"
    "?state=nKqS17oMAxqUsQpMznajIr"
    "&nonce=5yPvyTqMS3iPb4c8RfGJg1"
    "&code_challenge=Fc6eY3uMBJkFqa4VqcULuLuKC5Do70XMw7oa_Pxafw0"
    "&redirect_uri=com.bosch.tt.dashtt.pointt://app/login"
    "&client_id=762162C0-FA2D-4540-AE66-6489F189FADC"
    "&response_type=code"
    "&prompt=login"
    "&scope=openid+email+profile+offline_access"
    "+pointt.gateway.claiming+pointt.gateway.removal"
    "+pointt.gateway.list+pointt.gateway.users"
    "+pointt.gateway.resource.dashapp+pointt.castt.flow.token-exchange"
    "+bacon+hcc.tariff.read"
    "&code_challenge_method=S256"
    "&style_id=tt_bsch"
)

SINGLEKEY_LOGIN_URL_BUDERUS = (
    "https://singlekey-id.com/auth/connect/authorize"
    "?state=nKqS17oMAxqUsQpMznajIr"
    "&nonce=5yPvyTqMS3iPb4c8RfGJg1"
    "&code_challenge=Fc6eY3uMBJkFqa4VqcULuLuKC5Do70XMw7oa_Pxafw0"
    "&redirect_uri=com.buderus.tt.dashtt://app/login"
    "&client_id=762162C0-FA2D-4540-AE66-6489F189FADC"
    "&response_type=code"
    "&prompt=login"
    "&scope=openid+email+profile+offline_access"
    "+pointt.gateway.claiming+pointt.gateway.removal"
    "+pointt.gateway.list+pointt.gateway.users"
    "+pointt.gateway.resource.dashapp+pointt.castt.flow.token-exchange"
    "+bacon+hcc.tariff.read"
    "&code_challenge_method=S256"
    "&style_id=tt_bud"
)

_AUTH_CODE_IN_TEXT = re.compile(r"[?&]code=([^&#\s'\"]+)")


def resolve_config_path(path: str | Path | None = None) -> Path:
    """Resolve config file path from explicit argument, env var, or default."""
    if path is not None:
        return Path(path).expanduser()
    env_path = os.environ.get("BOSCH_DRY_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_CONFIG_PATH


def login_url_for_brand(brand: str = "bosch") -> str:
    """Return the SingleKey authorization URL for Bosch or Buderus."""
    return SINGLEKEY_LOGIN_URL_BUDERUS if brand.lower() == "buderus" else SINGLEKEY_LOGIN_URL


def extract_auth_code(text: str) -> str:
    """Extract the OAuth authorization code from pasted text, URL, or console line.

    Accepts:
    - Full Chrome/Edge console error: ``Failed to launch 'com.bosch.tt.dashtt.pointt://app/login?code=...'``
    - Full redirect URL: ``com.bosch.tt.dashtt.pointt://app/login?code=...&state=...``
    - Bare code value (typically ending in ``-1``)
    """
    cleaned = text.strip()
    if match := _AUTH_CODE_IN_TEXT.search(cleaned):
        return match.group(1)
    return cleaned.strip("'\"")


@dataclass
class AuthConfig:
    """Persisted SingleKey tokens and Bacon MQTT client identity."""

    token: str | None = None
    refresh_token: str | None = None
    client_id: str = field(default_factory=generate_client_id)
    brand: str = "bosch"
    region: str = BACON_DEFAULT_REGION
    default_serial: str | None = None
    titles: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "brand": self.brand,
            "region": self.region,
            "token": self.token,
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "default_serial": self.default_serial,
            "titles": dict(self.titles),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuthConfig:
        region = str(data.get("region") or BACON_DEFAULT_REGION)
        if region not in BACON_KNOWN_REGIONS:
            region = BACON_DEFAULT_REGION
        brand = str(data.get("brand") or "bosch").lower()
        if brand not in ("bosch", "buderus"):
            brand = "bosch"
        raw_titles = data.get("titles")
        titles = (
            {str(k): str(v) for k, v in raw_titles.items() if k and v}
            if isinstance(raw_titles, dict)
            else {}
        )
        return cls(
            token=data.get("token"),
            refresh_token=data.get("refresh_token"),
            client_id=str(data.get("client_id") or generate_client_id()),
            brand=brand,
            region=region,
            default_serial=data.get("default_serial"),
            titles=titles,
        )


class ConfigStore:
    """Atomic, file-locked JSON config store with 0600 permissions."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = resolve_config_path(path)
        self._lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    def exists(self) -> bool:
        return self.path.exists()

    def _ensure_dir(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Acquire an exclusive advisory lock around token reads/writes."""
        self._ensure_dir()
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def load(self) -> AuthConfig:
        """Load the config from disk. Raises FileNotFoundError if not logged in yet."""
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Invalid config format in {self.path}")
        return AuthConfig.from_dict(raw)

    def save(self, config: AuthConfig) -> None:
        """Atomically persist config with mode 0600."""
        self._ensure_dir()
        payload = json.dumps(config.to_dict(), indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".config-", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


async def exchange_auth_code(
    raw_code_input: str,
    *,
    brand: str = "bosch",
    region: str = BACON_DEFAULT_REGION,
    store: ConfigStore | None = None,
    session: ClientSession | None = None,
) -> tuple[AuthConfig, list[dict[str, Any]]]:
    """Exchange a SingleKey authorization code for tokens and discover Bacon devices."""
    code = extract_auth_code(raw_code_input)
    if not code:
        raise ValueError("Authorization code is empty")

    cfg_store = store or ConfigStore()
    existing: AuthConfig | None = None
    if cfg_store.exists():
        try:
            existing = cfg_store.load()
        except Exception:
            existing = None

    owns_session = session is None
    http = session or ClientSession()
    try:
        options = ConnectionOptions(code=code, brand=brand)
        bhc = await HomeComAlt.create(http, options, auth_provider=True)
        await bhc.get_token()
        if not bhc.token or not bhc.refresh_token:
            raise RuntimeError("SingleKey token exchange returned no tokens")

        devices = await async_get_bacon_devices(http, bhc.token, region=region)
        default_serial = existing.default_serial if existing else None
        if len(devices) == 1:
            default_serial = devices[0]["deviceId"]
        elif default_serial and not any(
            d.get("deviceId") == default_serial for d in devices
        ):
            default_serial = devices[0]["deviceId"] if devices else None

        config = AuthConfig(
            token=bhc.token,
            refresh_token=bhc.refresh_token,
            client_id=existing.client_id if existing else generate_client_id(),
            brand=brand,
            region=region,
            default_serial=default_serial,
            titles=dict(existing.titles) if existing else {},
        )
        with cfg_store.lock():
            cfg_store.save(config)
        return config, devices
    finally:
        if owns_session:
            await http.close()
