#!/usr/bin/env python3
"""Always-running Nigerian moon-sighting monitor and Telegram bot."""
from __future__ import annotations

import argparse
import logging
import os
import signal
import threading
import time
from datetime import datetime
from pathlib import Path

from service import MonitorService
from storage import create_database
from web import ApplicationServer, make_handler

BASE_DIR = Path(__file__).resolve().parent


def load_simple_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            key = key.strip()
            if key and key not in os.environ:
                os.environ[key] = value.strip().strip('"').strip("'")


def validate_config(args):
    provider = os.getenv("DATABASE_PROVIDER", "local").strip().lower()
    if provider != "cloudsync" and os.getenv("APP_ENV", "development").lower() == "production":
        raise RuntimeError("Production requires DATABASE_PROVIDER=cloudsync")
    if provider == "cloudsync":
        for name in ("CLOUDSYNC_DATABASE_ID", "CLOUDSYNC_API_KEY", "CLOUDSYNC_EXTENSION_PATH"):
            if not os.getenv(name):
                raise RuntimeError(f"{name} is required")
    if not args.once and not args.set_anchor and not os.getenv("TELEGRAM_BOT_TOKEN"):
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required")


def run_scheduler(service, stop_event):
    while not stop_event.wait(max(5, int(os.getenv("SCHEDULER_TICK_SECONDS", "30")))):
        service.reminders()
        now = datetime.now()
        if now.hour >= int(os.getenv("MONITOR_START_HOUR", "22")) or service.db.get_state("monitoring") == "1":
            service.check_declarations()


def main() -> int:
    load_simple_env(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--check-now", action="store_true")
    parser.add_argument("--set-anchor", nargs=2, metavar=("MONTH", "YYYY-MM-DD"))
    parser.add_argument("--setup-webhook", action="store_true")
    parser.add_argument("--webhook-status", action="store_true")
    parser.add_argument("--delete-webhook", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    validate_config(args)
    db = create_database()
    service = MonitorService(db=db)

    if args.set_anchor:
        service.calendar.set_anchor(*args.set_anchor)
        print("Hijri anchor saved.")
        return 0
    if args.setup_webhook:
        service.telegram.set_webhook(
            os.environ["TELEGRAM_WEBHOOK_URL"],
            os.environ["TELEGRAM_WEBHOOK_SECRET"],
            int(os.getenv("TELEGRAM_WEBHOOK_MAX_CONNECTIONS", "40")))
        print("Telegram webhook registered.")
        return 0
    if args.webhook_status:
        print(service.telegram.webhook_info())
        return 0
    if args.delete_webhook:
        service.telegram.delete_webhook()
        print("Telegram webhook removed.")
        return 0
    if args.check_now:
        service.check_declarations(force=True)
    if args.once:
        service.tick(scheduler_only=True)
        return 0

    stop_event = threading.Event()
    scheduler = threading.Thread(target=run_scheduler, args=(service, stop_event), daemon=True)
    scheduler.start()

    webhook_url = os.getenv("TELEGRAM_WEBHOOK_URL")
    webhook_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET")
    webhook_path = os.getenv("TELEGRAM_WEBHOOK_PATH", "/telegram/webhook")
    if webhook_url and webhook_secret:
        service.telegram.set_webhook(
            webhook_url, webhook_secret,
            int(os.getenv("TELEGRAM_WEBHOOK_MAX_CONNECTIONS", "40")))

    port = int(os.getenv("PORT", "10000"))
    server = ApplicationServer(("0.0.0.0", port), make_handler(service, webhook_path, webhook_secret))

    def shutdown(signum, frame):
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    logging.info("Moon monitor web service started on port %d", port)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
