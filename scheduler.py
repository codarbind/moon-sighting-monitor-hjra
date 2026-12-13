"""Lease-protected scheduled jobs for cron or the optional in-process runner."""
from __future__ import annotations

import logging
import os
import socket
import time
import uuid
from datetime import datetime, timedelta, timezone

from service import LAGOS

LOG = logging.getLogger(__name__)
JOB_NAMES = ("notifications", "schedule", "month-end", "calendar", "declarations")
BACKGROUND_JOB_INTERVALS = {
    "schedule": 3600,
    "month-end": 300,
    "calendar": 900,
    "declarations": 900,
}
NOTIFICATION_QUEUE_REFRESH_SECONDS = 1800


def _lease_seconds():
    # Long enough that a large Telegram batch cannot overlap its next
    # scheduled invocation. Delivery grace and durable retries handle recovery.
    return max(60, int(os.getenv("SCHEDULER_JOB_LEASE_SECONDS", "1800")))


def run_job(service, name, now=None):
    """Run one independent job; return False when another instance owns it."""
    if name not in JOB_NAMES:
        raise ValueError(f"unknown scheduled job: {name}")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    # Delivery ownership is per occurrence: PostgreSQL's row-level
    # SKIP LOCKED claim is the coordination mechanism.  A coarse scheduler
    # lock here caused healthy concurrent dispatchers to do no work.
    if name == "notifications":
        if hasattr(service, "dispatch_due_notifications"):
            service.dispatch_due_notifications(now)
        else:  # compatibility for older service integrations
            for task, task_now in ((service.reminders, now.astimezone(LAGOS)),
                                   (service.worship_reminders, now),
                                   (service.daily_broadcasts_at, now.astimezone(LAGOS))):
                try:
                    task(task_now)
                except Exception:
                    LOG.exception("Notification task %s failed", task.__name__)
        return True
    holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"
    if not service.db.claim_scheduler_lock(
            name, holder, (now + timedelta(seconds=_lease_seconds())).isoformat(),
            now.isoformat()):
        LOG.info("Scheduled job %s is already running elsewhere", name)
        return False
    try:
        if name == "schedule":
            if hasattr(service, "reconcile_notification_schedule"):
                service.reconcile_notification_schedule(now, trigger="schedule_cron")
            else:
                service._sync_daily_notification_schedule(now)
        elif name == "month-end":
            service.process_month_end(now.astimezone(LAGOS))
        elif name == "calendar":
            service.run_calendar_initialization()
        else:
            local_now = now.astimezone(LAGOS)
            if (local_now.hour >= int(os.getenv("MONITOR_START_HOUR", "22"))
                    or service.db.get_state("monitoring", fresh=True) == "1"):
                service.check_declarations()
        return True
    finally:
        service.db.release_scheduler_lock(name, holder)


def run_all(service, now=None):
    """Compatibility/recovery runner; a broken job cannot block its peers."""
    results = {}
    for name in JOB_NAMES:
        try:
            results[name] = run_job(service, name, now)
        except Exception:
            LOG.exception("Scheduled job %s failed", name)
            results[name] = None
    return results


def run_background_scheduler(service, stop_event):
    """Run scheduled jobs in-process for deployments without an external cron."""
    now = time.monotonic()
    next_runs = {
        name: now + interval
        for name, interval in BACKGROUND_JOB_INTERVALS.items()
    }
    next_delivery_refresh = now
    next_delivery_at = None
    refresh_seconds = max(60, int(os.getenv(
        "NOTIFICATION_QUEUE_REFRESH_SECONDS",
        str(NOTIFICATION_QUEUE_REFRESH_SECONDS),
    )))
    LOG.info("In-process scheduler started intervals_seconds=%s",
             {**BACKGROUND_JOB_INTERVALS,
              "notification_queue_refresh": refresh_seconds})

    while not stop_event.is_set():
        monotonic_now = time.monotonic()
        for name, interval in BACKGROUND_JOB_INTERVALS.items():
            if monotonic_now < next_runs[name]:
                continue
            try:
                run_job(service, name, datetime.now(timezone.utc))
            except Exception:
                LOG.exception("In-process scheduled job %s failed", name)
            next_runs[name] = time.monotonic() + interval
            if name == "schedule":
                next_delivery_refresh = time.monotonic()

        monotonic_now = time.monotonic()
        if monotonic_now >= next_delivery_refresh:
            try:
                next_delivery_at = service.db.next_due_delivery_at()
            except Exception:
                next_delivery_at = None
                next_delivery_refresh = monotonic_now + 60
            else:
                next_delivery_refresh = monotonic_now + refresh_seconds

        if next_delivery_at and next_delivery_at <= datetime.now(timezone.utc):
            try:
                run_job(service, "notifications")
            except Exception:
                LOG.exception("In-process notification dispatch failed")
                next_delivery_refresh = time.monotonic() + 60
            else:
                next_delivery_refresh = time.monotonic()
            next_delivery_at = None
            continue

        deadlines = list(next_runs.values()) + [next_delivery_refresh]
        if next_delivery_at:
            seconds_to_delivery = (
                next_delivery_at - datetime.now(timezone.utc)
            ).total_seconds()
            deadlines.append(time.monotonic() + max(0, seconds_to_delivery))
        wait_seconds = max(0.1, min(deadlines) - time.monotonic())
        stop_event.wait(wait_seconds)
