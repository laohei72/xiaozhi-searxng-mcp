#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run automatic news discovery on a fixed interval."""
from __future__ import annotations

import argparse
import json
import os
import signal
import threading
import time

from .discovery import DiscoveryConfig, NewsDiscovery


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Xiaozhi automatic daily news discovery worker")
    parser.add_argument("--once", action="store_true", help="run one discovery cycle and exit")
    parser.add_argument("--list-latest", type=int, default=0,
                        help="print recent stored candidates as JSON and exit")
    args = parser.parse_args(argv)

    interval_minutes = max(5, int(os.environ.get("NEWS_DISCOVERY_INTERVAL_MINUTES", "60")))
    discovery = NewsDiscovery(DiscoveryConfig.from_env())

    if args.list_latest:
        print(json.dumps(discovery.list_latest(args.list_latest), ensure_ascii=False, indent=2), flush=True)
        return 0

    if args.once:
        print(json.dumps(discovery.run_once(), ensure_ascii=False), flush=True)
        return 0

    stop_event = threading.Event()

    def request_stop(signum, frame):
        print(f"[news-discovery] received signal {signum}; stopping", flush=True)
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    print(
        f"[news-discovery] worker_started interval_minutes={interval_minutes} "
        f"db={discovery.config.db_path} queries={len(discovery.query_specs)}",
        flush=True,
    )
    while not stop_event.is_set():
        wait_seconds = interval_minutes * 60
        try:
            summary = discovery.run_once()
            if summary["successful_queries"] == 0:
                # A just-started SearXNG may not be ready yet. Retry soon rather
                # than waiting a full hour after a completely failed first cycle.
                wait_seconds = min(wait_seconds, 5 * 60)
        except Exception as exc:
            print(f"[news-discovery] cycle_failed error={type(exc).__name__}", flush=True)
            wait_seconds = min(wait_seconds, 5 * 60)
        stop_event.wait(wait_seconds)
    print("[news-discovery] worker_stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
