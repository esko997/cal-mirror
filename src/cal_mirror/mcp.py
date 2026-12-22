"""Read-only Streamable HTTP MCP (JSON-RPC 2.0) interface for cal-mirror."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from . import __version__
from .store import CalendarStore

PROTOCOL_VERSION = "2025-03-26"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_calendars",
        "description": "List mirrored calendars and their sync status, event counts, and freshness (never exposes secret URLs).",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "list_events",
        "description": "List normalized calendar events overlapping an inclusive date range [start_date, end_date].",
        "inputSchema": {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Inclusive start date (YYYY-MM-DD)."},
                "end_date": {"type": "string", "description": "Inclusive end date (YYYY-MM-DD)."},
                "calendar": {"type": "string", "description": "Optional calendar ID filter."},
                "timezone": {"type": "string", "description": "Optional IANA timezone (e.g. America/New_York) for range matching and local_start/local_end fields."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
            },
            "required": ["start_date", "end_date"],
            "additionalProperties": False,
        },
    },
    {
        "name": "upcoming_events",
        "description": "List upcoming calendar events starting from today over the next N days (default 7).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "minimum": 1, "maximum": 180, "default": 7},
                "calendar": {"type": "string", "description": "Optional calendar ID filter."},
                "timezone": {"type": "string", "description": "Optional IANA timezone (e.g. America/New_York)."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "search_events",
        "description": "Search mirrored calendar events by case-insensitive substring across summary, location, description, and categories.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "description": "Search text."},
                "calendar": {"type": "string", "description": "Optional calendar ID filter."},
                "start_date": {"type": "string", "description": "Optional inclusive start date (YYYY-MM-DD)."},
                "end_date": {"type": "string", "description": "Optional inclusive end date (YYYY-MM-DD)."},
                "timezone": {"type": "string", "description": "Optional IANA timezone (e.g. America/New_York)."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "refresh_calendar",
        "description": "Trigger an immediate upstream sync for one calendar (or all calendars if omitted) and return updated sync metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "calendar": {"type": "string", "description": "Optional calendar ID to refresh; refreshes all if omitted."},
                "force": {"type": "boolean", "default": False, "description": "Bypass upstream ETag/If-Modified-Since cache."},
            },
            "additionalProperties": False,
        },
    },
]


def _parse_iso_date(value: Any, field_name: str) -> date:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be an ISO date string (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid {field_name} {value!r}: expected YYYY-MM-DD") from exc


def _validate_tz(tz_name: Any) -> str | None:
    if tz_name is None or tz_name == "":
        return None
    if not isinstance(tz_name, str):
        raise ValueError("timezone must be an IANA timezone string")
    try:
        ZoneInfo(tz_name.strip())
    except Exception as exc:
        raise ValueError(f"Unknown timezone: {tz_name!r}") from exc
    return tz_name.strip()


def _call_tool(store: CalendarStore, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "list_calendars":
        cals = store.list_calendars()
        return {"calendars": cals, "count": len(cals)}

    if name == "list_events":
        start_d = _parse_iso_date(args.get("start_date"), "start_date")
        end_d = _parse_iso_date(args.get("end_date"), "end_date")
        if end_d < start_d:
            raise ValueError("end_date must be on or after start_date")
        tz_name = _validate_tz(args.get("timezone"))
        events = store.query_events(
            calendar_id=args.get("calendar") or None,
            start_date=start_d,
            end_date=end_d,
            tz_name=tz_name,
            limit=int(args.get("limit", 100)),
        )
        return {
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "timezone": tz_name or store.config.default_timezone,
            "count": len(events),
            "events": events,
        }

    if name == "upcoming_events":
        days = max(1, min(int(args.get("days", 7)), 180))
        tz_name = _validate_tz(args.get("timezone"))
        tz = ZoneInfo(tz_name) if tz_name else ZoneInfo(store.config.default_timezone)
        today = datetime.now(timezone.utc).astimezone(tz).date()
        end_d = today + timedelta(days=days - 1)
        events = store.query_events(
            calendar_id=args.get("calendar") or None,
            start_date=today,
            end_date=end_d,
            tz_name=tz_name,
            limit=int(args.get("limit", 100)),
        )
        return {
            "start_date": today.isoformat(),
            "end_date": end_d.isoformat(),
            "days": days,
            "timezone": tz_name or store.config.default_timezone,
            "count": len(events),
            "events": events,
        }

    if name == "search_events":
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("query is required and must be non-empty")
        start_d = _parse_iso_date(args["start_date"], "start_date") if args.get("start_date") else None
        end_d = _parse_iso_date(args["end_date"], "end_date") if args.get("end_date") else None
        tz_name = _validate_tz(args.get("timezone"))
        events = store.query_events(
            calendar_id=args.get("calendar") or None,
            start_date=start_d,
            end_date=end_d,
            query=query,
            tz_name=tz_name,
            limit=int(args.get("limit", 50)),
        )
        return {"query": query, "count": len(events), "events": events}

    if name == "refresh_calendar":
        cal_id = args.get("calendar") or None
        force = bool(args.get("force", False))
        if cal_id:
            meta = [store.refresh_calendar(cal_id, force=force)]
        else:
            meta = store.refresh_all(force=force)
        return {"refreshed": meta}

    raise KeyError(f"Unknown tool: {name}")


def handle_mcp_request(store: CalendarStore, payload: Any) -> tuple[int, dict[str, Any] | None]:
    """Process a single JSON-RPC 2.0 MCP message and return (http_status, response_dict_or_None)."""
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" or "method" not in payload:
        return 400, {
            "jsonrpc": "2.0",
            "id": payload.get("id") if isinstance(payload, dict) else None,
            "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"},
        }

    req_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params") or {}

    # Notifications have no id and return 202 Accepted with empty body.
    if "id" not in payload or req_id is None:
        return 202, None

    if method == "initialize":
        return 200, {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "cal-mirror", "version": __version__},
            },
        }

    if method == "ping":
        return 200, {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return 200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        if not isinstance(params, dict):
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "params must be an object"},
            }
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid tools/call parameters"},
            }
        try:
            data = _call_tool(store, tool_name, arguments)
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(data, indent=2)}],
                    "structuredContent": data,
                    "isError": False,
                },
            }
        except KeyError as exc:
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc.args[0])}],
                    "isError": True,
                },
            }
        except ValueError as exc:
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }

    return 200, {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }
