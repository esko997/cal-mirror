# cal-mirror

A slim, self-hosted **RFC 5545 `.ics` calendar mirror, normalizer, and read-only MCP server**.

`cal-mirror` polls one or more private upstream iCalendar feeds (such as Google Calendar's *Secret address in iCal format*), expands all complex recurrences and timezone rules over a rolling window, filters cancelled and declined events, and serves:

- **Normalized flat `.ics` feeds** (`GET /calendars/<id>.ics`) with exact UTC timestamps (`...Z`), `VALUE=DATE` all-day events, unique per-occurrence UIDs, and conditional `ETag` / `304 Not Modified` support — so lightweight calendar clients never have to implement `VTIMEZONE`, ordinal `BYDAY`, or `RECURRENCE-ID` overrides.
- **Read-only JSON API** (`GET /api/calendars`, `GET /api/events`, `POST /api/refresh`).
- **Read-only Streamable HTTP MCP server** (`POST /mcp`) sharing the exact same bearer token and normalized cache (`list_calendars`, `list_events`, `upcoming_events`, `search_events`, `refresh_calendar`).

## Why?

- **Zero OAuth2 / 7-day token churn:** Uses Google Calendar's private Secret iCal URL (or any standard `.ics` URL) stored in one `0600` secret file on the server — never distributed to client machines.
- **Accurate local times everywhere:** Timed events are normalized to UTC after resolving `VTIMEZONE`, `TZID`, and DST transitions; clients simply convert UTC to their current local timezone.
- **Offline-friendly:** Keeps an atomic on-disk cache so restarts serve immediately while refreshing upstream in the background.
- **Secret-safe:** Upstream URLs and bearer tokens are scrubbed from logs, error messages, HTTP metadata, and MCP responses.

## Quick start

1. Copy `config.example.json` to `config.json` and set environment variables for your upstream URL and bearer token:

```sh
export GCAL_SEC="https://calendar.google.com/calendar/ical/.../basic.ics"
export CAL_MIRROR_TOKEN="$(openssl rand -hex 32)"
```

2. Build and run with Podman (or Docker):

```sh
podman build -t localhost/cal-mirror:latest -f Containerfile .
podman run --rm -p 127.0.0.1:8755:8755 \
  -e CAL_MIRROR_CONFIG=/config/config.json \
  -e GCAL_SEC -e CAL_MIRROR_TOKEN \
  -v "$PWD/config.json:/config/config.json:ro" \
  -v "$PWD/state:/data:rw" \
  localhost/cal-mirror:latest
```

3. Fetch the normalized `.ics` feed or query MCP:

```sh
curl -H "Authorization: Bearer $CAL_MIRROR_TOKEN" http://127.0.0.1:8755/calendars/personal.ics
```

See [deploy/cal-mirror.container.example](deploy/cal-mirror.container.example) for a rootless Podman Quadlet template.

## HTTP & MCP Endpoints

| Endpoint | Auth | Description |
| :--- | :--- | :--- |
| `GET /health` | None | Minimal liveness/readiness counts (no private names, URLs, or events) |
| `GET /calendars/<id>.ics` | Bearer | Flat normalized RFC 5545 `.ics` with `ETag` & `304 Not Modified` |
| `GET /api/calendars` | Bearer | Calendar list, event counts, last sync time, sanitized status |
| `GET /api/events` | Bearer | Query events (`calendar`, `start`, `end`, `q`, `tz`, `limit`) |
| `POST /api/refresh` | Bearer | Trigger immediate upstream pull (`calendar`, `force=1`) |
| `POST /mcp` | Bearer | Streamable HTTP JSON-RPC 2.0 MCP server (read-only tools) |

## Stdio MCP Bridge

For stdio-based MCP clients (Claude Code, Codex, Antigravity, OpenCode, etc.), install `scripts/cal_mirror_mcp_stdio.py` (stdlib-only Python 3):

```sh
install -m 0755 scripts/cal_mirror_mcp_stdio.py ~/.local/bin/cal-mirror-mcp
cal-mirror-mcp --url https://cal.example.internal/mcp --ca-cert /path/to/ca.crt --token-file ~/.config/cal-mirror/token
```

## Tests

```sh
python3 -m unittest discover -s tests -v
```

## License

MIT
