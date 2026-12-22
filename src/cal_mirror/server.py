"""HTTP server exposing normalized .ics feeds, JSON API, and Streamable HTTP MCP."""

from __future__ import annotations

import hmac
import json
import logging
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from .mcp import handle_mcp_request
from .store import CalendarStore

log = logging.getLogger("cal_mirror.server")


class CalMirrorHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], store: CalendarStore) -> None:
        self.store = store
        super().__init__(server_address, CalMirrorHandler)


class CalMirrorHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: CalMirrorHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        log.info("%s - %s", self.client_address[0], format % args)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, status: int, data: Any, extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(data, indent=2).encode("utf-8") + b"\n"
        self._send_bytes(status, raw, "application/json; charset=utf-8", extra_headers=extra_headers)

    def _check_auth(self) -> bool:
        expected = self.server.store.config.auth_token
        if not expected:
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            supplied = auth[7:].strip()
            if hmac.compare_digest(supplied, expected):
                return True
        self._send_json(
            401,
            {"error": "Unauthorized"},
            extra_headers={"WWW-Authenticate": 'Bearer realm="cal-mirror"'},
        )
        return False

    def _read_json_body(self, limit: int = 1024 * 1024) -> Any:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("Invalid Content-Length") from None
        if length < 0 or length > limit:
            raise ValueError("Request body too large")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/health":
            self._send_json(200, self.server.store.health_summary())
            return

        if not self._check_auth():
            return

        if path == "/api/calendars":
            self._send_json(200, {"calendars": self.server.store.list_calendars()})
            return

        if path == "/api/events":
            try:
                cal_id = (qs.get("calendar") or [None])[0] or None
                start_s = (qs.get("start") or [None])[0]
                end_s = (qs.get("end") or [None])[0]
                query = (qs.get("q") or [None])[0]
                tz_name = (qs.get("tz") or qs.get("timezone") or [None])[0]
                if tz_name:
                    ZoneInfo(tz_name)
                limit = int((qs.get("limit") or ["200"])[0])
                start_d = date.fromisoformat(start_s) if start_s else None
                end_d = date.fromisoformat(end_s) if end_s else None
                events = self.server.store.query_events(
                    calendar_id=cal_id,
                    start_date=start_d,
                    end_date=end_d,
                    query=query,
                    tz_name=tz_name,
                    limit=limit,
                )
            except KeyError as exc:
                self._send_json(404, {"error": str(exc.args[0])})
                return
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"count": len(events), "events": events})
            return

        if path.startswith("/calendars/") and path.endswith(".ics"):
            cal_id = path[len("/calendars/") : -len(".ics")]
            if not self.server.store.has_calendar(cal_id):
                self._send_json(404, {"error": f"Unknown calendar: {cal_id}"})
                return
            result = self.server.store.get_ics(cal_id)
            if result is None:
                self._send_json(503, {"error": f"Calendar {cal_id} not yet synced"})
                return
            ics_bytes, etag = result
            inm = self.headers.get("If-None-Match", "").strip()
            if inm and (inm == etag or inm == f"W/{etag}"):
                self._send_bytes(304, b"", "text/calendar; charset=utf-8", extra_headers={"ETag": etag})
                return
            self._send_bytes(
                200,
                ics_bytes,
                "text/calendar; charset=utf-8",
                extra_headers={
                    "ETag": etag,
                    "Content-Disposition": f'inline; filename="{cal_id}.ics"',
                },
            )
            return

        if path == "/mcp":
            self._send_json(
                405,
                {"error": "Use POST /mcp with JSON-RPC 2.0 payloads"},
                extra_headers={"Allow": "POST"},
            )
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if not self._check_auth():
            return

        if path == "/api/refresh":
            cal_id = (qs.get("calendar") or [None])[0] or None
            force = ((qs.get("force") or ["0"])[0]).lower() in ("1", "true", "yes")
            try:
                if cal_id:
                    res = [self.server.store.refresh_calendar(cal_id, force=force)]
                else:
                    res = self.server.store.refresh_all(force=force)
            except KeyError as exc:
                self._send_json(404, {"error": str(exc.args[0])})
                return
            self._send_json(200, {"refreshed": res})
            return

        if path == "/mcp":
            try:
                payload = self._read_json_body()
            except Exception as exc:
                self._send_json(
                    400,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}},
                )
                return
            status, response = handle_mcp_request(self.server.store, payload)
            if response is None:
                self._send_bytes(status, b"", "application/json; charset=utf-8")
            else:
                self._send_json(status, response)
            return

        self._send_json(404, {"error": "Not found"})
