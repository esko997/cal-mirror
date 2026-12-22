"""Tests for cal-mirror normalization, store, HTTP API, auth, redaction, and MCP."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import icalendar

from cal_mirror.config import CalendarConfig, ServerConfig, load_config, redact_url, sanitize_error_text
from cal_mirror.normalizer import normalize_ics
from cal_mirror.server import CalMirrorHTTPServer
from cal_mirror.store import CalendarStore

SAMPLE_GOOGLE_ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Google Inc//Google Calendar 70.9054//EN
CALSCALE:GREGORIAN
X-WR-CALNAME:owner@example.com
X-WR-TIMEZONE:America/New_York
BEGIN:VTIMEZONE
TZID:America/New_York
BEGIN:DAYLIGHT
TZOFFSETFROM:-0500
TZOFFSETTO:-0400
TZNAME:EDT
DTSTART:19700308T020000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU
END:DAYLIGHT
BEGIN:STANDARD
TZOFFSETFROM:-0400
TZOFFSETTO:-0500
TZNAME:EST
DTSTART:19701101T020000
RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU
END:STANDARD
END:VTIMEZONE
BEGIN:VEVENT
UID:dst-standup@google.com
DTSTART;TZID=America/New_York:20260306T090000
DTEND;TZID=America/New_York:20260306T093000
RRULE:FREQ=WEEKLY;BYDAY=FR;COUNT=3
SUMMARY:Friday Standup
LOCATION:HQ
END:VEVENT
BEGIN:VEVENT
UID:dst-standup@google.com
RECURRENCE-ID;TZID=America/New_York:20260313T090000
DTSTART;TZID=America/New_York:20260313T110000
DTEND;TZID=America/New_York:20260313T113000
SUMMARY:Friday Standup (Moved)
LOCATION:Room B
END:VEVENT
BEGIN:VEVENT
UID:ordinal-monthly@google.com
DTSTART;TZID=America/New_York:20260113T140000
DTEND;TZID=America/New_York:20260113T150000
RRULE:FREQ=MONTHLY;BYDAY=2TU;COUNT=2
SUMMARY:Second Tuesday Sync
END:VEVENT
BEGIN:VEVENT
UID:cancelled-evt@google.com
DTSTART:20260310T150000Z
DTEND:20260310T160000Z
STATUS:CANCELLED
SUMMARY:Cancelled Meeting
END:VEVENT
BEGIN:VEVENT
UID:declined-evt@google.com
DTSTART:20260311T150000Z
DTEND:20260311T160000Z
ATTENDEE;PARTSTAT=DECLINED:mailto:owner@example.com
SUMMARY:Declined Invite
END:VEVENT
BEGIN:VEVENT
UID:allday-trip@google.com
DTSTART;VALUE=DATE:20260315
DTEND;VALUE=DATE:20260317
SUMMARY:Spring Trip
CATEGORIES:Personal,Travel
END:VEVENT
END:VCALENDAR
"""


class NormalizerTests(unittest.TestCase):
    def test_dst_recurrence_id_ordinal_byday_and_filters(self) -> None:
        result = normalize_ics(
            SAMPLE_GOOGLE_ICS,
            calendar_id="personal",
            calendar_name="Personal",
            window_start=date(2026, 1, 1),
            window_end=date(2026, 4, 30),
            default_timezone="America/New_York",
        )
        summaries = [e.summary for e in result.events]
        self.assertNotIn("Cancelled Meeting", summaries)
        self.assertNotIn("Declined Invite", summaries)

        # Verify DST shift across US spring-forward (2026-03-08):
        # Mar 6 09:00 EST -> 14:00Z; Mar 13 moved to 11:00 EDT -> 15:00Z; Mar 20 09:00 EDT -> 13:00Z.
        standups = [e for e in result.events if e.series_uid == "dst-standup@google.com"]
        self.assertEqual(len(standups), 3)
        self.assertEqual(standups[0].start, "2026-03-06T14:00:00Z")
        self.assertEqual(standups[1].start, "2026-03-13T15:00:00Z")
        self.assertEqual(standups[1].summary, "Friday Standup (Moved)")
        self.assertEqual(standups[1].location, "Room B")
        self.assertEqual(standups[2].start, "2026-03-20T13:00:00Z")
        # Unique UIDs per expanded occurrence
        self.assertEqual(len({e.uid for e in standups}), 3)

        # Ordinal BYDAY=2TU: Jan 13, Feb 10
        ordinals = [e for e in result.events if e.series_uid == "ordinal-monthly@google.com"]
        self.assertEqual([e.start for e in ordinals], ["2026-01-13T19:00:00Z", "2026-02-10T19:00:00Z"])

        # Multi-day all-day event preserved cleanly
        trips = [e for e in result.events if e.uid == "allday-trip@google.com"]
        self.assertEqual(len(trips), 1)
        self.assertTrue(trips[0].all_day)
        self.assertEqual((trips[0].start, trips[0].end), ("2026-03-15", "2026-03-17"))
        self.assertEqual(trips[0].categories, ("Personal", "Travel"))

        # Flat ICS parses cleanly and contains zero RRULEs
        reparsed = icalendar.Calendar.from_ical(result.ics_bytes)
        vevents = list(reparsed.walk("VEVENT"))
        self.assertEqual(len(vevents), len(result.events))
        for vev in vevents:
            self.assertIsNone(vev.get("RRULE"))

    def test_redaction(self) -> None:
        secret_url = "https://calendar.google.com/calendar/ical/abc%40gmail.com/private-supersecret123/basic.ics"
        self.assertEqual(redact_url(secret_url), "https://calendar.google.com/<redacted>")
        cleaned = sanitize_error_text(f"Failed fetching {secret_url} with token tok-999999", (secret_url, "tok-999999"))
        self.assertNotIn("private-supersecret123", cleaned)
        self.assertNotIn("tok-999999", cleaned)


class ServerAndMCPTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.secret_url = "https://calendar.google.com/calendar/ical/user/private-xyz987654/basic.ics"
        self.token = "test-bearer-token-123456"
        self.cfg = ServerConfig(
            listen_host="127.0.0.1",
            listen_port=0,
            state_dir=Path(self.tmpdir.name),
            default_timezone="America/New_York",
            auth_token=self.token,
            calendars=(
                CalendarConfig(
                    id="personal",
                    name="Personal",
                    url=self.secret_url,
                    window_past_days=90,
                    window_future_days=90,
                ),
            ),
        )
        self.fetch_calls = 0

        def fake_fetch(cal_cfg: CalendarConfig, etag: str | None, lm: str | None):
            self.fetch_calls += 1
            if etag == '"up-etag-1"':
                return (304, None, '"up-etag-1"', lm)
            return (200, SAMPLE_GOOGLE_ICS.encode("utf-8"), '"up-etag-1"', "Tue, 10 Mar 2026 00:00:00 GMT")

        self.store = CalendarStore(self.cfg, fetch_fn=fake_fetch, today_fn=lambda: date(2026, 3, 10))
        self.store.refresh_all(force=True)
        self.httpd = CalMirrorHTTPServer(("127.0.0.1", 0), self.store)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmpdir.cleanup()

    def _req(self, path: str, *, method: str = "GET", body: dict | None = None, headers: dict[str, str] | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_auth_ics_etag_and_mcp(self) -> None:
        # /health is unauthenticated and leaks nothing private
        status, _, raw = self._req("/health")
        self.assertEqual(status, 200)
        self.assertNotIn("private-xyz987654", raw.decode("utf-8"))

        # Protected endpoints reject missing auth
        status, _, _ = self._req("/calendars/personal.ics")
        self.assertEqual(status, 401)
        status, _, _ = self._req("/mcp", method="POST", body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(status, 401)

        auth = {"Authorization": f"Bearer {self.token}"}

        # /calendars/personal.ics returns normalized .ics + ETag -> 304 on repeat
        status, hdrs, ics_raw = self._req("/calendars/personal.ics", headers=auth)
        self.assertEqual(status, 200)
        self.assertIn(b"Friday Standup (Moved)", ics_raw)
        etag = hdrs["ETag"]
        status304, _, _ = self._req("/calendars/personal.ics", headers={**auth, "If-None-Match": etag})
        self.assertEqual(status304, 304)

        # /api/calendars never exposes the secret URL
        status, _, cal_raw = self._req("/api/calendars", headers=auth)
        self.assertEqual(status, 200)
        self.assertNotIn("private-xyz987654", cal_raw.decode("utf-8"))

        # MCP initialize + tools/list + tools/call
        status, _, init_raw = self._req(
            "/mcp",
            method="POST",
            headers=auth,
            body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        self.assertEqual(status, 200)
        init_json = json.loads(init_raw)
        self.assertEqual(init_json["result"]["serverInfo"]["name"], "cal-mirror")

        status, _, list_raw = self._req(
            "/mcp",
            method="POST",
            headers=auth,
            body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        tools = {t["name"] for t in json.loads(list_raw)["result"]["tools"]}
        self.assertEqual(tools, {"list_calendars", "list_events", "upcoming_events", "search_events", "refresh_calendar"})

        status, _, call_raw = self._req(
            "/mcp",
            method="POST",
            headers=auth,
            body={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "list_events",
                    "arguments": {
                        "start_date": "2026-03-13",
                        "end_date": "2026-03-15",
                        "timezone": "America/New_York",
                    },
                },
            },
        )
        self.assertEqual(status, 200)
        call_data = json.loads(call_raw)["result"]["structuredContent"]
        self.assertEqual(call_data["count"], 2)
        self.assertEqual(call_data["events"][0]["summary"], "Friday Standup (Moved)")
        self.assertEqual(call_data["events"][0]["local_start"], "2026-03-13T11:00:00-04:00")
        self.assertEqual(call_data["events"][1]["summary"], "Spring Trip")

        # Search tool
        status, _, search_raw = self._req(
            "/mcp",
            method="POST",
            headers=auth,
            body={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "search_events", "arguments": {"query": "room b"}},
            },
        )
        search_data = json.loads(search_raw)["result"]["structuredContent"]
        self.assertEqual(search_data["count"], 1)
        self.assertEqual(search_data["events"][0]["summary"], "Friday Standup (Moved)")

        # Disk cache reloads cleanly into a fresh store instance
        reloaded = CalendarStore(self.cfg, fetch_fn=lambda *a: (500, None, None, None), today_fn=lambda: date(2026, 3, 10))
        self.assertIsNotNone(reloaded.get_ics("personal"))


class ConfigLoaderTests(unittest.TestCase):
    def test_dotenv_secret_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            secret_file = p / "gcal.env"
            secret_file.write_text('GCAL_SEC="https://example.com/private-abc/basic.ics"\n', encoding="utf-8")
            cfg_file = p / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "calendars": [
                            {
                                "id": "personal",
                                "name": "Personal",
                                "url_env": "GCAL_SEC",
                                "url_file": str(secret_file),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_file)
            self.assertEqual(cfg.calendars[0].url, "https://example.com/private-abc/basic.ics")


if __name__ == "__main__":
    unittest.main()
