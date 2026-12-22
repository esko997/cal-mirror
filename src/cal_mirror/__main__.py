"""CLI entrypoint for cal-mirror."""

from __future__ import annotations

import argparse
import logging
import signal
import sys

from .config import load_config
from .server import CalMirrorHTTPServer
from .store import CalendarStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Slim RFC 5545 calendar mirror, normalizer, and read-only MCP server.")
    parser.add_argument("--config", help="Path to JSON config file (or set CAL_MIRROR_CONFIG).")
    parser.add_argument("--sync-once", action="store_true", help="Sync all calendars once, write cache, and exit.")
    parser.add_argument("--log-level", default="INFO", help="Logging level (DEBUG, INFO, WARNING, ERROR).")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    config = load_config(args.config)
    store = CalendarStore(config)

    if args.sync_once:
        store.refresh_all(force=True)
        return 0

    store.start_background_poller()
    httpd = CalMirrorHTTPServer((config.listen_host, config.listen_port), store)

    def _shutdown(signum: int, _frame: object) -> None:
        logging.getLogger("cal_mirror").info("Received signal %d, shutting down...", signum)
        store.stop_background_poller()
        httpd.shutdown()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    logging.getLogger("cal_mirror").info(
        "cal-mirror listening on http://%s:%d (%d calendar(s), auth=%s)",
        config.listen_host,
        config.listen_port,
        len(config.calendars),
        "bearer" if config.auth_token else "none",
    )
    try:
        httpd.serve_forever()
    finally:
        store.stop_background_poller()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
