"""RFC 5545 normalization: expand recurrences, resolve timezones, filter noise, emit flat UTC .ics."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events


@dataclass(frozen=True)
class NormalizedEvent:
    uid: str
    series_uid: str
    calendar_id: str
    calendar_name: str
    summary: str
    all_day: bool
    start: str  # YYYY-MM-DD (all-day) or ISO-8601 UTC YYYY-MM-DDTHH:MM:SSZ
    end: str  # exclusive YYYY-MM-DD (all-day) or ISO-8601 UTC YYYY-MM-DDTHH:MM:SSZ
    location: str = ""
    description: str = ""
    categories: tuple[str, ...] = ()
    url: str = ""
    recurring: bool = False

    def to_dict(self, tz: ZoneInfo | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "uid": self.uid,
            "series_uid": self.series_uid,
            "calendar_id": self.calendar_id,
            "calendar_name": self.calendar_name,
            "summary": self.summary,
            "all_day": self.all_day,
            "start": self.start,
            "end": self.end,
            "location": self.location,
            "description": self.description,
            "categories": list(self.categories),
            "url": self.url,
            "recurring": self.recurring,
        }
        if tz is not None and not self.all_day:
            start_dt = _parse_utc_iso(self.start).astimezone(tz)
            end_dt = _parse_utc_iso(self.end).astimezone(tz)
            out["local_start"] = start_dt.isoformat()
            out["local_end"] = end_dt.isoformat()
            out["timezone"] = str(tz)
        return out


@dataclass(frozen=True)
class NormalizedCalendar:
    calendar_id: str
    calendar_name: str
    events: tuple[NormalizedEvent, ...]
    ics_bytes: bytes
    etag: str
    window_start: str
    window_end: str


def _parse_utc_iso(val: str) -> datetime:
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    return datetime.fromisoformat(val)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_utc_stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _safe_zoneinfo(name: str | None) -> ZoneInfo:
    if name:
        try:
            return ZoneInfo(str(name).strip())
        except Exception:
            pass
    return ZoneInfo("UTC")


def _coerce_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join(_coerce_text(v) for v in value if v is not None)
    if hasattr(value, "to_ical"):
        try:
            return str(value)
        except Exception:
            pass
    return str(value)


def _extract_categories(comp: icalendar.Component) -> tuple[str, ...]:
    raw = comp.get("CATEGORIES")
    if raw is None:
        return ()
    items = raw if isinstance(raw, list) else [raw]
    cats: list[str] = []
    seen: set[str] = set()
    for item in items:
        vals = getattr(item, "cats", None)
        if vals is None:
            vals = [str(item)]
        for c in vals:
            s = str(c).strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                cats.append(s)
    return tuple(cats)


def _is_declined_by_owner(comp: icalendar.Component, owner_emails: set[str]) -> bool:
    if not owner_emails:
        return False
    attendees = comp.get("ATTENDEE")
    if attendees is None:
        return False
    if not isinstance(attendees, list):
        attendees = [attendees]
    for att in attendees:
        addr = str(att).strip().lower().removeprefix("mailto:")
        partstat = str(att.params.get("PARTSTAT", "")).strip().upper() if hasattr(att, "params") else ""
        if addr in owner_emails and partstat == "DECLINED":
            return True
    return False


def _normalize_dt_pair(
    comp: icalendar.Component,
    fallback_tz: ZoneInfo,
) -> tuple[bool, str, str, str, str] | None:
    """Return (all_day, start_iso, end_iso, uid_stamp, sort_key) or None."""
    dtstart_prop = comp.get("DTSTART")
    if dtstart_prop is None:
        return None
    start_val = dtstart_prop.dt

    dtend_prop = comp.get("DTEND")
    end_val = dtend_prop.dt if dtend_prop is not None else None
    dur_prop = comp.get("DURATION")
    dur_val = dur_prop.dt if dur_prop is not None else None

    # Timed event (datetime is a subclass of date, so check datetime first!)
    if isinstance(start_val, datetime):
        if start_val.tzinfo is None:
            start_dt = start_val.replace(tzinfo=fallback_tz)
        else:
            start_dt = start_val
        start_utc = start_dt.astimezone(timezone.utc)

        if isinstance(end_val, datetime):
            end_dt = end_val.replace(tzinfo=fallback_tz) if end_val.tzinfo is None else end_val
            end_utc = end_dt.astimezone(timezone.utc)
        elif isinstance(end_val, date):
            end_utc = datetime(end_val.year, end_val.month, end_val.day, tzinfo=fallback_tz).astimezone(timezone.utc)
        elif isinstance(dur_val, timedelta):
            end_utc = start_utc + dur_val
        else:
            end_utc = start_utc

        if end_utc < start_utc:
            end_utc = start_utc

        start_iso = _format_utc_iso(start_utc)
        end_iso = _format_utc_iso(end_utc)
        stamp = _format_utc_stamp(start_utc)
        return False, start_iso, end_iso, stamp, start_iso

    # All-day event (date only)
    if isinstance(start_val, date):
        start_d = start_val
        if isinstance(end_val, datetime):
            end_d = end_val.date()
        elif isinstance(end_val, date):
            end_d = end_val
        elif isinstance(dur_val, timedelta):
            end_d = start_d + dur_val
        else:
            end_d = start_d + timedelta(days=1)

        if end_d <= start_d:
            end_d = start_d + timedelta(days=1)

        start_iso = start_d.isoformat()
        end_iso = end_d.isoformat()
        stamp = start_d.strftime("%Y%m%d")
        return True, start_iso, end_iso, stamp, f"{start_iso}T00:00:00Z"

    return None


def _build_flat_ics(
    calendar_name: str,
    events: Iterable[NormalizedEvent],
) -> bytes:
    cal = icalendar.Calendar()
    cal.add("VERSION", "2.0")
    cal.add("PRODID", "-//cal-mirror//Normalized RFC 5545 Mirror//EN")
    cal.add("CALSCALE", "GREGORIAN")
    cal.add("X-WR-CALNAME", calendar_name)

    for ev in events:
        vev = icalendar.Event()
        vev.add("UID", ev.uid)
        vev.add("SUMMARY", ev.summary)
        if ev.all_day:
            vev.add("DTSTART", date.fromisoformat(ev.start))
            vev.add("DTEND", date.fromisoformat(ev.end))
        else:
            vev.add("DTSTART", _parse_utc_iso(ev.start))
            vev.add("DTEND", _parse_utc_iso(ev.end))
        if ev.location:
            vev.add("LOCATION", ev.location)
        if ev.description:
            vev.add("DESCRIPTION", ev.description)
        if ev.categories:
            vev.add("CATEGORIES", list(ev.categories))
        if ev.url:
            vev.add("URL", ev.url)
        if ev.recurring:
            vev.add("X-CAL-MIRROR-RECURRING", "TRUE")
            vev.add("X-CAL-MIRROR-SERIES-UID", ev.series_uid)
        cal.add_component(vev)

    return cal.to_ical()


def normalize_ics(
    raw_ics: bytes | str,
    *,
    calendar_id: str,
    calendar_name: str,
    window_start: date,
    window_end: date,
    default_timezone: str = "UTC",
    skip_cancelled: bool = True,
    skip_declined: bool = True,
    owner_emails: Iterable[str] = (),
) -> NormalizedCalendar:
    """Parse raw RFC 5545 bytes, expand recurrences in [window_start, window_end], and emit flat UTC .ics."""
    raw_bytes = raw_ics.encode("utf-8") if isinstance(raw_ics, str) else raw_ics
    cal = icalendar.Calendar.from_ical(raw_bytes)

    cal_tz_name = _coerce_text(cal.get("X-WR-TIMEZONE")).strip() or default_timezone
    fallback_tz = _safe_zoneinfo(cal_tz_name)

    owners = {e.strip().lower().removeprefix("mailto:") for e in owner_emails if e and e.strip()}
    if not owners and skip_declined:
        # Google personal calendars often put the owner's email in X-WR-CALNAME.
        wr_name = _coerce_text(cal.get("X-WR-CALNAME")).strip()
        if "@" in wr_name and " " not in wr_name:
            owners.add(wr_name.lower())

    # Identify UIDs that are recurring in the source calendar so flat occurrences get unique UIDs.
    recurring_uids: set[str] = set()
    uid_counts: dict[str, int] = {}
    for comp in cal.walk("VEVENT"):
        uid = _coerce_text(comp.get("UID")).strip()
        if not uid:
            continue
        uid_counts[uid] = uid_counts.get(uid, 0) + 1
        if comp.get("RRULE") is not None or comp.get("RDATE") is not None or comp.get("RECURRENCE-ID") is not None:
            recurring_uids.add(uid)
    for uid, count in uid_counts.items():
        if count > 1:
            recurring_uids.add(uid)

    # Expand across [window_start, window_end] inclusive (end + 1 day exclusive bound).
    start_bound = datetime(window_start.year, window_start.month, window_start.day, tzinfo=timezone.utc)
    end_bound = datetime(window_end.year, window_end.month, window_end.day, tzinfo=timezone.utc) + timedelta(days=1)
    expanded = recurring_ical_events.of(cal, keep_recurrence_attributes=True).between(start_bound, end_bound)

    rows: list[tuple[str, str, NormalizedEvent]] = []
    seen_uids: set[str] = set()
    for comp in expanded:
        if skip_cancelled and _coerce_text(comp.get("STATUS")).strip().upper() == "CANCELLED":
            continue
        if skip_declined and _is_declined_by_owner(comp, owners):
            continue

        dt_info = _normalize_dt_pair(comp, fallback_tz)
        if dt_info is None:
            continue
        all_day, start_iso, end_iso, stamp, sort_key = dt_info

        series_uid = _coerce_text(comp.get("UID")).strip() or f"anon-{stamp}"
        is_recurring = series_uid in recurring_uids
        occ_uid = f"{series_uid}#{stamp}" if is_recurring else series_uid
        if occ_uid in seen_uids:
            # Disambiguate rare duplicate UIDs at the exact same timestamp.
            idx = 2
            while f"{occ_uid}-{idx}" in seen_uids:
                idx += 1
            occ_uid = f"{occ_uid}-{idx}"
        seen_uids.add(occ_uid)

        summary = _coerce_text(comp.get("SUMMARY")).strip() or "Untitled Event"
        location = _coerce_text(comp.get("LOCATION")).strip()
        description = _coerce_text(comp.get("DESCRIPTION")).strip()
        url = _coerce_text(comp.get("URL")).strip()
        categories = _extract_categories(comp)

        ev = NormalizedEvent(
            uid=occ_uid,
            series_uid=series_uid,
            calendar_id=calendar_id,
            calendar_name=calendar_name,
            summary=summary,
            all_day=all_day,
            start=start_iso,
            end=end_iso,
            location=location,
            description=description,
            categories=categories,
            url=url,
            recurring=is_recurring,
        )
        rows.append((sort_key, occ_uid, ev))

    rows.sort(key=lambda r: (r[0], r[1]))
    ordered_events = tuple(r[2] for r in rows)
    ics_bytes = _build_flat_ics(calendar_name, ordered_events)
    etag = f'"{hashlib.sha256(ics_bytes).hexdigest()[:32]}"'

    return NormalizedCalendar(
        calendar_id=calendar_id,
        calendar_name=calendar_name,
        events=ordered_events,
        ics_bytes=ics_bytes,
        etag=etag,
        window_start=window_start.isoformat(),
        window_end=window_end.isoformat(),
    )
