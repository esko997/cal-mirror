"""Configuration loading and secret-safe helpers for cal-mirror."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def redact_url(url: str) -> str:
    """Return scheme + host only, stripping paths, queries, and secret tokens."""
    if not url:
        return "<empty>"
    try:
        parts = urlsplit(url)
        if parts.scheme and parts.hostname:
            port = f":{parts.port}" if parts.port else ""
            return f"{parts.scheme}://{parts.hostname}{port}/<redacted>"
    except Exception:
        pass
    return "<redacted-url>"


def sanitize_error_text(text: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    """Remove any secret URLs or tokens from error messages before logging/display."""
    out = str(text or "")
    for secret in secrets:
        if secret and len(secret) >= 6:
            out = out.replace(secret, "<redacted>")
    # Also scrub any embedded https://.../private-... or token query strings defensively.
    out = re.sub(r"https?://[^\s'\"<>]+", lambda m: redact_url(m.group(0)), out)
    return out


def _read_secret_file(path: str | Path, env_key: str | None = None) -> str:
    raw = Path(path).expanduser().read_text(encoding="utf-8").strip()
    if not raw:
        return ""
    if env_key:
        for line in raw.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("export "):
                s = s[7:].strip()
            if "=" in s:
                k, v = s.split("=", 1)
                if k.strip() == env_key:
                    return v.strip().strip('"').strip("'")
    # Single-line raw secret or single KEY=VAL file
    if "\n" not in raw and "=" in raw and not raw.startswith(("http://", "https://")):
        _, v = raw.split("=", 1)
        return v.strip().strip('"').strip("'")
    return raw.strip().strip('"').strip("'")


def _strip_matching_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1].strip()
    return s


def _resolve_secret(
    direct: str | None,
    env_name: str | None,
    file_path: str | None,
) -> str:
    if direct:
        return _strip_matching_quotes(direct)
    if env_name:
        val = _strip_matching_quotes(os.environ.get(env_name, ""))
        if val:
            return val
    if file_path:
        return _read_secret_file(file_path, env_key=env_name)
    return ""


@dataclass(frozen=True)
class CalendarConfig:
    id: str
    name: str
    url: str = field(repr=False)
    poll_interval_seconds: int = 600
    window_past_days: int = 90
    window_future_days: int = 365
    skip_cancelled: bool = True
    skip_declined: bool = True
    owner_emails: tuple[str, ...] = ()
    default_timezone: str = "UTC"
    fetch_timeout_seconds: int = 30

    def public_summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "source_host": redact_url(self.url),
            "poll_interval_seconds": self.poll_interval_seconds,
            "window_past_days": self.window_past_days,
            "window_future_days": self.window_future_days,
        }


@dataclass(frozen=True)
class ServerConfig:
    listen_host: str = "127.0.0.1"
    listen_port: int = 8755
    state_dir: Path = Path("./state")
    default_timezone: str = "UTC"
    poll_interval_seconds: int = 600
    window_past_days: int = 90
    window_future_days: int = 365
    auth_token: str = field(default="", repr=False)
    calendars: tuple[CalendarConfig, ...] = ()

    def secret_values(self) -> tuple[str, ...]:
        vals = [c.url for c in self.calendars if c.url]
        if self.auth_token:
            vals.append(self.auth_token)
        return tuple(vals)


def load_config(path: str | Path | None = None) -> ServerConfig:
    """Load ServerConfig from a JSON file (or CAL_MIRROR_CONFIG env var)."""
    cfg_path = path or os.environ.get("CAL_MIRROR_CONFIG")
    if not cfg_path:
        raise ValueError("No config path provided (set CAL_MIRROR_CONFIG or pass --config)")

    raw = json.loads(Path(cfg_path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Configuration root must be a JSON object")

    default_tz = str(raw.get("default_timezone") or "UTC")
    default_poll = max(30, int(raw.get("poll_interval_seconds", 600)))
    default_past = max(0, int(raw.get("window_past_days", 90)))
    default_future = max(1, int(raw.get("window_future_days", 365)))

    auth_token = _resolve_secret(
        raw.get("auth_token"),
        raw.get("auth_token_env") or "CAL_MIRROR_TOKEN",
        raw.get("auth_token_file"),
    )

    calendars: list[CalendarConfig] = []
    seen_ids: set[str] = set()
    for entry in raw.get("calendars", []):
        if not isinstance(entry, dict):
            raise ValueError("Each calendar entry must be a JSON object")
        cal_id = str(entry.get("id") or "").strip()
        if not SAFE_ID_RE.match(cal_id):
            raise ValueError(f"Invalid calendar id: {cal_id!r}")
        if cal_id in seen_ids:
            raise ValueError(f"Duplicate calendar id: {cal_id!r}")
        seen_ids.add(cal_id)

        url = _resolve_secret(
            entry.get("url"),
            entry.get("url_env"),
            entry.get("url_file"),
        )
        if not url:
            raise ValueError(f"Calendar {cal_id!r} has no configured URL (url / url_env / url_file)")

        owners = tuple(
            str(e).strip().lower().removeprefix("mailto:")
            for e in (entry.get("owner_emails") or [])
            if str(e).strip()
        )
        calendars.append(
            CalendarConfig(
                id=cal_id,
                name=str(entry.get("name") or cal_id),
                url=url,
                poll_interval_seconds=max(30, int(entry.get("poll_interval_seconds", default_poll))),
                window_past_days=max(0, int(entry.get("window_past_days", default_past))),
                window_future_days=max(1, int(entry.get("window_future_days", default_future))),
                skip_cancelled=bool(entry.get("skip_cancelled", True)),
                skip_declined=bool(entry.get("skip_declined", True)),
                owner_emails=owners,
                default_timezone=str(entry.get("default_timezone") or default_tz),
                fetch_timeout_seconds=max(5, int(entry.get("fetch_timeout_seconds", 30))),
            )
        )

    if not calendars:
        raise ValueError("Configuration must define at least one calendar")

    listen_host = os.environ.get("CAL_MIRROR_HOST") or str(raw.get("listen_host") or "127.0.0.1")
    listen_port = int(os.environ.get("CAL_MIRROR_PORT") or raw.get("listen_port", 8755))
    state_dir = Path(os.environ.get("CAL_MIRROR_STATE_DIR") or raw.get("state_dir") or "./state").expanduser()

    return ServerConfig(
        listen_host=listen_host,
        listen_port=listen_port,
        state_dir=state_dir,
        default_timezone=default_tz,
        poll_interval_seconds=default_poll,
        window_past_days=default_past,
        window_future_days=default_future,
        auth_token=auth_token,
        calendars=tuple(calendars),
    )
