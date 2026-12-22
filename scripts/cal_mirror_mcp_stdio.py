#!/usr/bin/env python3
"""Stdio-to-Streamable-HTTP MCP bridge for cal-mirror.

Reads newline-delimited JSON-RPC 2.0 messages on stdin, forwards each to a
cal-mirror Streamable HTTP MCP endpoint over HTTP/HTTPS (with optional pinned
CA certificate and bearer token read from a 0600 file), and writes JSON-RPC
responses to stdout. Zero third-party dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import ssl
import sys
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8755/mcp"
DEFAULT_TOKEN_FILE = "~/.config/cal-mirror/token"


def _build_ssl_context(ca_cert: str | None) -> ssl.SSLContext:
    if ca_cert:
        path = Path(ca_cert).expanduser()
        if not path.is_file():
            raise SystemExit(f"cal-mirror-mcp: CA cert not found: {path}")
        return ssl.create_default_context(cafile=str(path))
    return ssl.create_default_context()


def _read_token(token_file: str | None) -> str | None:
    if not token_file:
        return None
    tp = Path(token_file).expanduser()
    if not tp.is_file():
        return None
    raw = tp.read_text(encoding="utf-8").strip()
    if not raw:
        return None
    if "=" in raw and "\n" not in raw and raw.startswith("CAL_MIRROR_TOKEN="):
        raw = raw.split("=", 1)[1].strip().strip('"').strip("'")
    return raw or None


def _forward(url: str, ctx: ssl.SSLContext, raw_line: bytes, token: str | None) -> bytes | None:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "cal-mirror-mcp-stdio/0.1",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=raw_line, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=60) as resp:
            if resp.status == 202:
                return None
            body = resp.read().strip()
            if not body:
                return None
            try:
                compact = json.dumps(json.loads(body.decode("utf-8")), separators=(",", ":")).encode("utf-8")
                return compact
            except Exception:
                return b" ".join(body.splitlines())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        if token:
            detail = detail.replace(token, "<redacted>")
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Connection failed: {exc.reason}") from None


def main() -> None:
    parser = argparse.ArgumentParser(description="Stdio MCP bridge for cal-mirror")
    parser.add_argument("--url", default=os.environ.get("CAL_MIRROR_MCP_URL", DEFAULT_URL))
    parser.add_argument("--ca-cert", default=os.environ.get("CAL_MIRROR_CA_CERT", ""))
    parser.add_argument("--token-file", default=os.environ.get("CAL_MIRROR_TOKEN_FILE", DEFAULT_TOKEN_FILE))
    args = parser.parse_args()

    ctx = _build_ssl_context(args.ca_cert or None)
    token = _read_token(args.token_file)

    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer

    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        req_id = None
        has_id = False
        try:
            parsed = json.loads(line.decode("utf-8"))
            if isinstance(parsed, dict) and "id" in parsed:
                has_id = True
                req_id = parsed["id"]
        except Exception:
            pass
        try:
            resp = _forward(args.url, ctx, line, token)
        except Exception as exc:
            if not has_id:
                continue
            err_obj = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }
            resp = json.dumps(err_obj).encode("utf-8")
        if resp:
            stdout.write(resp + b"\n")
            stdout.flush()


if __name__ == "__main__":
    main()
