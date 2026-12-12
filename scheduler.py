"""One-shot, lease-protected scheduled jobs.

The web process intentionally does not start a background scheduler. Invoke
these jobs from cron, systemd timers, or an equivalent platform scheduler.
"""
from __future__ import annotations

import logging
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone

from service import LAGOS

LOG = logging.getLogger(__name__)
JOB_NAMES = ("notifications", "schedule", "month-end", "calendar", "declarations")


def _lease_seconds():
    # Long enough that a large Telegram batch cannot overlap its next cron
    # invocation. A missed minute is safe: delivery grace and durable retries
    # handle recovery.
    return max(60, int(os.getenv("SCHEDULER_JOB_LEASE_SECONDS", "1800")))


def run_job(service, name, now=None):
    """Run one independent job; return False when another instance owns it."""
    if name not in JOB_NAMES:
        raise ValueError(f"unknown scheduled job: {name}")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"
    if not service.db.claim_scheduler_lock(
            name, holder, (now + timedelta(seconds=_lease_seconds())).isoformat(),
            now.isoformat()):
        LOG.info("Scheduled job %s is already running elsewhere", name)
        return False
    try:
        if name == "notifications":
            # This hot path performs exactly one bounded claim (and, when
            # work exists, one batched completion).  It must not scan users or
            # reconstruct calendar/reminder occurrences.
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
        elif name == "schedule":
            if hasattr(service, "reconcile_notification_schedule"):
                service.reconcile_notification_schedule(now)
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
