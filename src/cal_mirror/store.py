"""Mirror store: conditional upstream polling, atomic disk cache, and query helpers."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .config import CalendarConfig, ServerConfig, sanitize_error_text
from .normalizer import NormalizedCalendar, NormalizedEvent, normalize_ics

log = logging.getLogger("cal_mirror.store")

FetchResult = tuple[int, bytes | None, str | None, str | None]
FetchFn = Callable[[CalendarConfig, str | None, str | None], FetchResult]


def default_fetch_ics(
    cal_cfg: CalendarConfig,
    etag: str | None,
    last_modified: str | None,
) -> FetchResult:
    """Fetch upstream .ics over HTTPS with conditional GET headers."""
    headers = {
        "User-Agent": "cal-mirror/0.1 (+https://github.com/esko997/cal-mirror)",
        "Accept": "text/calendar, text/plain;q=0.9, */*;q=0.1",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    req = urllib.request.Request(cal_cfg.url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=cal_cfg.fetch_timeout_seconds) as resp:
            body = resp.read(32 * 1024 * 1024)
            return (
                int(resp.status),
                body,
                resp.headers.get("ETag"),
                resp.headers.get("Last-Modified"),
            )
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return (304, None, exc.headers.get("ETag") or etag, exc.headers.get("Last-Modified") or last_modified)
        raise RuntimeError(f"Upstream HTTP {exc.code} {exc.reason}") from None


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _event_overlaps_dates(ev: NormalizedEvent, start_d: date, end_d: date, tz: ZoneInfo) -> bool:
    """Return True if EV overlaps inclusive [start_d, end_d] in TZ."""
    if ev.all_day:
        ev_start = date.fromisoformat(ev.start)
        ev_end_excl = date.fromisoformat(ev.end)
        ev_last = max(ev_start, ev_end_excl - timedelta(days=1))
        return ev_start <= end_d and ev_last >= start_d

    ev_start_utc = datetime.fromisoformat(ev.start.replace("Z", "+00:00"))
    ev_end_utc = datetime.fromisoformat(ev.end.replace("Z", "+00:00"))
    range_start = datetime(start_d.year, start_d.month, start_d.day, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    range_end_excl = (
        datetime(end_d.year, end_d.month, end_d.day, 0, 0, 0, tzinfo=tz) + timedelta(days=1)
    ).astimezone(timezone.utc)
    if ev_end_utc == ev_start_utc:
        return range_start <= ev_start_utc < range_end_excl
    return ev_start_utc < range_end_excl and ev_end_utc > range_start


@dataclass
class CalendarSlot:
    config: CalendarConfig
    normalized: NormalizedCalendar | None = None
    upstream_etag: str | None = None
    upstream_last_modified: str | None = None
    last_attempt_utc: str | None = None
    last_sync_utc: str | None = None
    last_sync_mono: float = 0.0
    last_error: str | None = None
    sync_count: int = 0
    refresh_lock: threading.Lock = field(default_factory=threading.Lock)

    def metadata(self) -> dict[str, Any]:
        now = time.monotonic()
        stale = self.normalized is None or (
            self.last_sync_mono > 0 and (now - self.last_sync_mono) > (self.config.poll_interval_seconds * 2.5)
        )
        return {
            **self.config.public_summary(),
            "ready": self.normalized is not None,
            "stale": stale,
            "event_count": len(self.normalized.events) if self.normalized else 0,
            "etag": self.normalized.etag if self.normalized else None,
            "window_start": self.normalized.window_start if self.normalized else None,
            "window_end": self.normalized.window_end if self.normalized else None,
            "last_sync_utc": self.last_sync_utc,
            "last_attempt_utc": self.last_attempt_utc,
            "last_error": self.last_error,
            "sync_count": self.sync_count,
        }


class CalendarStore:
    """Thread-safe calendar mirror store with disk persistence and background polling."""

    def __init__(
        self,
        config: ServerConfig,
        *,
        fetch_fn: FetchFn = default_fetch_ics,
        today_fn: Callable[[], date] | None = None,
    ) -> None:
        self.config = config
        self._fetch_fn = fetch_fn
        self._today_fn = today_fn or (lambda: datetime.now(timezone.utc).date())
        self._secrets = config.secret_values()
        self._lock = threading.RLock()
        self._slots: dict[str, CalendarSlot] = {
            c.id: CalendarSlot(config=c) for c in config.calendars
        }
        self._stop_event = threading.Event()
        self._poller_thread: threading.Thread | None = None
        self._load_disk_caches()

    def _cache_paths(self, cal_id: str) -> tuple[Path, Path]:
        base = self.config.state_dir / "cache"
        return base / f"{cal_id}.ics", base / f"{cal_id}.meta.json"

    def _load_disk_caches(self) -> None:
        for cal_id, slot in self._slots.items():
            ics_path, meta_path = self._cache_paths(cal_id)
            if not (ics_path.exists() and meta_path.exists()):
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                ics_bytes = ics_path.read_bytes()
                events = tuple(
                    NormalizedEvent(
                        uid=e["uid"],
                        series_uid=e["series_uid"],
                        calendar_id=e["calendar_id"],
                        calendar_name=e["calendar_name"],
                        summary=e["summary"],
                        all_day=bool(e["all_day"]),
                        start=e["start"],
                        end=e["end"],
                        location=e.get("location", ""),
                        description=e.get("description", ""),
                        categories=tuple(e.get("categories", ())),
                        url=e.get("url", ""),
                        recurring=bool(e.get("recurring", False)),
                    )
                    for e in meta.get("events", [])
                )
                slot.normalized = NormalizedCalendar(
                    calendar_id=cal_id,
                    calendar_name=slot.config.name,
                    events=events,
                    ics_bytes=ics_bytes,
                    etag=meta["etag"],
                    window_start=meta.get("window_start", ""),
                    window_end=meta.get("window_end", ""),
                )
                slot.upstream_etag = meta.get("upstream_etag")
                slot.upstream_last_modified = meta.get("upstream_last_modified")
                slot.last_sync_utc = meta.get("last_sync_utc")
                log.info("Loaded cached snapshot for %s (%d events)", cal_id, len(events))
            except Exception as exc:
                log.warning(
                    "Ignoring unreadable disk cache for %s: %s",
                    cal_id,
                    sanitize_error_text(str(exc), self._secrets),
                )

    def _save_disk_cache(self, slot: CalendarSlot) -> None:
        if slot.normalized is None:
            return
        ics_path, meta_path = self._cache_paths(slot.config.id)
        meta = {
            "calendar_id": slot.config.id,
            "etag": slot.normalized.etag,
            "window_start": slot.normalized.window_start,
            "window_end": slot.normalized.window_end,
            "upstream_etag": slot.upstream_etag,
            "upstream_last_modified": slot.upstream_last_modified,
            "last_sync_utc": slot.last_sync_utc,
            "events": [ev.to_dict() for ev in slot.normalized.events],
        }
        _atomic_write_bytes(ics_path, slot.normalized.ics_bytes)
        _atomic_write_bytes(meta_path, json.dumps(meta, indent=2).encode("utf-8"))

    def refresh_calendar(self, cal_id: str, *, force: bool = False) -> dict[str, Any]:
        slot = self._slots.get(cal_id)
        if slot is None:
            raise KeyError(f"Unknown calendar: {cal_id}")

        with slot.refresh_lock:
            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            with self._lock:
                slot.last_attempt_utc = now_utc
                cond_etag = None if force else slot.upstream_etag
                cond_lm = None if force else slot.upstream_last_modified
                # Also force full fetch if rolling date window shifted since last build.
                today = self._today_fn()
                win_start = today - timedelta(days=slot.config.window_past_days)
                win_end = today + timedelta(days=slot.config.window_future_days)
                if slot.normalized is None or slot.normalized.window_start != win_start.isoformat():
                    cond_etag = None
                    cond_lm = None

            try:
                status, body, new_etag, new_lm = self._fetch_fn(slot.config, cond_etag, cond_lm)
                if status == 304 and slot.normalized is not None:
                    with self._lock:
                        slot.upstream_etag = new_etag or slot.upstream_etag
                        slot.upstream_last_modified = new_lm or slot.upstream_last_modified
                        slot.last_sync_utc = now_utc
                        slot.last_sync_mono = time.monotonic()
                        slot.last_error = None
                        slot.sync_count += 1
                    return slot.metadata()

                if body is None:
                    raise RuntimeError(f"Empty upstream response (status {status})")

                normalized = normalize_ics(
                    body,
                    calendar_id=slot.config.id,
                    calendar_name=slot.config.name,
                    window_start=win_start,
                    window_end=win_end,
                    default_timezone=slot.config.default_timezone,
                    skip_cancelled=slot.config.skip_cancelled,
                    skip_declined=slot.config.skip_declined,
                    owner_emails=slot.config.owner_emails,
                )
                with self._lock:
                    slot.normalized = normalized
                    slot.upstream_etag = new_etag
                    slot.upstream_last_modified = new_lm
                    slot.last_sync_utc = now_utc
                    slot.last_sync_mono = time.monotonic()
                    slot.last_error = None
                    slot.sync_count += 1
                    self._save_disk_cache(slot)
                log.info(
                    "Synced calendar %s: %d events (%s..%s)",
                    cal_id,
                    len(normalized.events),
                    normalized.window_start,
                    normalized.window_end,
                )
            except Exception as exc:
                safe_msg = sanitize_error_text(str(exc), self._secrets)
                with self._lock:
                    slot.last_error = safe_msg
                log.warning("Sync failed for %s: %s", cal_id, safe_msg)

            with self._lock:
                return slot.metadata()

    def refresh_all(self, *, force: bool = False) -> list[dict[str, Any]]:
        return [self.refresh_calendar(cal_id, force=force) for cal_id in self._slots]

    def start_background_poller(self) -> None:
        if self._poller_thread is not None and self._poller_thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            self.refresh_all(force=False)
            while not self._stop_event.wait(15.0):
                now = time.monotonic()
                for cal_id, slot in list(self._slots.items()):
                    if self._stop_event.is_set():
                        break
                    with self._lock:
                        due = slot.last_sync_mono == 0.0 or (now - slot.last_sync_mono) >= slot.config.poll_interval_seconds
                    if due:
                        self.refresh_calendar(cal_id, force=False)

        self._poller_thread = threading.Thread(target=_loop, name="cal-mirror-poller", daemon=True)
        self._poller_thread.start()

    def stop_background_poller(self) -> None:
        self._stop_event.set()
        if self._poller_thread is not None:
            self._poller_thread.join(timeout=5.0)

    def list_calendars(self) -> list[dict[str, Any]]:
        with self._lock:
            return [slot.metadata() for slot in self._slots.values()]

    def get_ics(self, cal_id: str) -> tuple[bytes, str] | None:
        with self._lock:
            slot = self._slots.get(cal_id)
            if slot is None or slot.normalized is None:
                return None
            return slot.normalized.ics_bytes, slot.normalized.etag

    def has_calendar(self, cal_id: str) -> bool:
        return cal_id in self._slots

    def health_summary(self) -> dict[str, Any]:
        with self._lock:
            total = len(self._slots)
            ready = sum(1 for s in self._slots.values() if s.normalized is not None)
            errors = sum(1 for s in self._slots.values() if s.last_error is not None)
        return {
            "ok": True,
            "calendars_configured": total,
            "calendars_ready": ready,
            "calendars_with_errors": errors,
        }

    def query_events(
        self,
        *,
        calendar_id: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        query: str | None = None,
        tz_name: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        if calendar_id is not None and calendar_id not in self._slots:
            raise KeyError(f"Unknown calendar: {calendar_id}")

        tz = ZoneInfo(tz_name) if tz_name else ZoneInfo(self.config.default_timezone)
        q = (query or "").strip().lower()
        max_rows = max(1, min(int(limit), 1000))

        with self._lock:
            slots = [self._slots[calendar_id]] if calendar_id else list(self._slots.values())
            candidates: list[NormalizedEvent] = []
            for slot in slots:
                if slot.normalized is not None:
                    candidates.extend(slot.normalized.events)

        out: list[NormalizedEvent] = []
        for ev in candidates:
            if start_date is not None or end_date is not None:
                sd = start_date or date(1970, 1, 1)
                ed = end_date or date(2100, 12, 31)
                if not _event_overlaps_dates(ev, sd, ed, tz):
                    continue
            if q:
                haystack = " ".join((ev.summary, ev.location, ev.description, " ".join(ev.categories))).lower()
                if q not in haystack:
                    continue
            out.append(ev)

        out.sort(key=lambda e: (e.start if not e.all_day else f"{e.start}T00:00:00Z", e.uid))
        return [ev.to_dict(tz=tz if tz_name else None) for ev in out[:max_rows]]
