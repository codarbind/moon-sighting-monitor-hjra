#!/usr/bin/env python3
"""Always-running Nigerian moon-sighting monitor and Telegram bot."""
from __future__ import annotations

import argparse
import logging
import os
import signal
import threading
from pathlib import Path

from scheduler import JOB_NAMES, run_all, run_background_scheduler, run_job
from service import MonitorService
from storage import create_database
from web import ApplicationServer, make_handler

BASE_DIR = Path(__file__).resolve().parent
_startup_precompute_lock = threading.Lock()
_startup_precomputed = False


def precompute_notifications_on_startup(service):
    """Best-effort, once-per-process queue warmup after database init."""
    global _startup_precomputed
    with _startup_precompute_lock:
        if _startup_precomputed:
            return None
        _startup_precomputed = True
    try:
        summary = service.reconcile_notification_schedule(trigger="startup")
        logging.getLogger(__name__).info(
            "[notification-queue] startup precompute result=%s", summary)
        return summary
    except Exception:
        # The schedule cron will retry.  A transient queue warmup failure must
        # not take down webhook handling or make the deployment unavailable.
        logging.getLogger(__name__).exception(
            "[notification-queue] startup precompute failed; schedule cron will retry")
        return None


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
    if provider == "local" and os.getenv("APP_ENV", "development").lower() == "production":
        raise RuntimeError("Production requires DATABASE_PROVIDER=postgres or cloudsync")
    if provider == "cloudsync":
        for name in ("CLOUDSYNC_DATABASE_ID", "CLOUDSYNC_API_KEY", "CLOUDSYNC_EXTENSION_PATH"):
            if not os.getenv(name):
                raise RuntimeError(f"{name} is required")
    if provider in {"postgres", "postgresql"} and not os.getenv("DATABASE_URL"):
        raise RuntimeError("DATABASE_URL is required for DATABASE_PROVIDER=postgres")
    if not args.once and not args.set_anchor and not os.getenv("TELEGRAM_BOT_TOKEN"):
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required")


def main() -> int:
    load_simple_env(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--job", choices=JOB_NAMES,
                        help="run one lease-protected scheduled job and exit")
    parser.add_argument(
        "--check-now", action="store_true",
        help="request an RSS check (only runs on Hijri day 29)")
    parser.add_argument("--set-anchor", nargs=2, metavar=("MONTH", "YYYY-MM-DD"))
    parser.add_argument("--setup-webhook", action="store_true")
    parser.add_argument("--webhook-status", action="store_true")
    parser.add_argument("--delete-webhook", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    validate_config(args)
    # Cron jobs assume migrations were applied by the web deployment.  This
    # avoids repeating PostgreSQL CREATE/ALTER/INDEX work every minute.
    db = create_database(migrate=not bool(args.job))
    service = MonitorService(
        db=db, recover_calendar=not bool(args.job) or args.job == "calendar")
    if not args.job and not args.set_anchor and not args.setup_webhook and not args.webhook_status and not args.delete_webhook:
        precompute_notifications_on_startup(service)
    if service.telegram.token and not args.job:
        service.telegram.set_my_commands([
            ("date", "Today's Hijri and Gregorian date"),
            ("hijri", "Today's Islamic date"),
            ("today", "Today's date"),
            ("subscribe", "Receive moon-sighting announcements"),
            ("unsubscribe", "Stop moon-sighting announcements"),
            ("daily_on", "Enable daily Hijri updates"),
            ("daily_off", "Disable daily Hijri updates"),
            ("reminders_on", "Enable fasting reminders"),
            ("reminders_off", "Disable fasting reminders"),
            ("worship_on", "Enable all worship reminders"),
            ("worship_off", "Disable all worship reminders"),
            ("fasting_on", "Enable Monday/Thursday fast reminders"),
            ("fasting_off", "Disable Monday/Thursday fast reminders"),
            ("prayer_on", "Enable daily prayer reminders"),
            ("prayer_off", "Disable daily prayer reminders"),
            ("duha_tahajjud_on", "Enable Duha and Tahajjud reminders"),
            ("duha_tahajjud_off", "Disable Duha and Tahajjud reminders"),
            ("timezone", "Set timezone: /timezone Africa/Lagos"),
            ("settings", "Manage notification preferences"),
            ("help", "View command help"),
        ])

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
    if args.job:
        try:
            run_job(service, args.job)
        except Exception as exc:
            logging.exception("Scheduled job %s failed", args.job)
            try:
                service.db.log("ERROR", f"Scheduled job {args.job} failed: {exc}")
            except Exception:
                pass
            return 1
        return 0
    if args.once:
        run_all(service)
        return 0

    stop_event = threading.Event()

    webhook_url = os.getenv("TELEGRAM_WEBHOOK_URL")
    webhook_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET")
    webhook_path = os.getenv("TELEGRAM_WEBHOOK_PATH", "/telegram/webhook")
    if webhook_url and webhook_secret:
        service.telegram.set_webhook(
            webhook_url, webhook_secret,
            int(os.getenv("TELEGRAM_WEBHOOK_MAX_CONNECTIONS", "40")))

    port = int(os.getenv("PORT", "10000"))
    server = ApplicationServer(
        ("0.0.0.0", port),
        make_handler(
            service, webhook_path, webhook_secret,
            os.getenv("ADMIN_DASHBOARD_TOKEN", "").strip()))

    def shutdown(signum, frame):
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    scheduler_setting = os.getenv("RUN_SCHEDULER_IN_WEB")
    if scheduler_setting is None:
        run_scheduler_in_web = os.getenv("APP_ENV", "development").lower() != "production"
    else:
        run_scheduler_in_web = scheduler_setting.strip().lower() in {
            "1", "true", "yes", "on",
        }
    scheduler_thread = None
    if run_scheduler_in_web:
        scheduler_thread = threading.Thread(
            target=run_background_scheduler, args=(service, stop_event),
            name="notification-scheduler", daemon=True)
        scheduler_thread.start()
    logging.info("Moon monitor web service started on port %d", port)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        stop_event.set()
        if scheduler_thread:
            scheduler_thread.join(timeout=5)
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
