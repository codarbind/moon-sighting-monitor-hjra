from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hijri_calendar import (
    HijriCalendar, MAGHRIB_TIME,
)
from moon_rss import fetch_recent_tweets
from moon_scoring import score_tweet
from moon_verifier import verify_tweet
from moon_months import get_next_month
from storage import create_database
from telegram_api import Telegram
from worship_reminders import (
    due_reminders, load_reminders, message, reminder_by_id, scheduled_reminders,
)

LAGOS = ZoneInfo("Africa/Lagos")
LOG = logging.getLogger(__name__)
MOSQUE_REMINDER_IDS = {"mosque_early", "mosque_attendance"}


def get_timezone_search_url(city, country):
    query = (
        f"what is the IANA timezone for {city}, {country}, "
        "just the timezone identifier"
    )
    return "https://www.google.com/search?" + urlencode({"q": query})


SETTING_LABELS = (
    ("Daily Hijri Date", "daily_hijri"),
    ("Moon-Sighting Alerts", "announcements"),
    ("White Days Fasting", "fasting_reminders"),
    ("Worship Reminders", "worship_reminders"),
    ("Sunnah Fasting (Mon/Thu)", "sunnah_fasting_reminders"),
    ("Prayer & Nawafil", "prayer_reminders"),
    ("Duha & Tahajjud", "duha_tahajjud_reminders"),
    ("Khaf Thursday", "khaf_thursday_reminders"),
    ("Khaf Friday", "khaf_friday_reminders"),
    ("Suratul Baqarah (every 3 days)", "baqarah_reminders"),
)
SETTING_NAMES = {field: label for label, field in SETTING_LABELS}
class MonitorService:
    def __init__(self, db=None, *, recover_calendar=True):
        self.db = db or create_database()
        self.calendar = HijriCalendar(self.db)
        self.telegram = Telegram(os.getenv("TELEGRAM_BOT_TOKEN", ""))
        ids = os.getenv("TELEGRAM_ADMIN_IDS", "") or os.getenv("TELEGRAM_ADMIN_ID", "")
        self.admins = {value.strip() for value in ids.split(",") if value.strip()}
        self._schedule_sync_key = None
        self._timezone_coverage_rows = []
        if recover_calendar:
            self._ensure_calendar_initialization()

    def _send_once(self, kind, event, chat, text, reply_markup=None,
                   scheduled_at=None, recipient=""):
        if not recipient:
            user = self.db.user(chat)
            recipient = (
                user["display_name"] or (
                    f"@{user['username']}" if user["username"] else f"Chat {chat}"
                )
            ) if user else f"Chat {chat}"
        if kind in {"reminder", "worship_reminder", "islamic_new_day"}:
            rows = list((reply_markup or {}).get("inline_keyboard", []))
            if not (kind == "worship_reminder"
                    and event.split(":", 1)[0] in MOSQUE_REMINDER_IDS):
                rows.append([{
                    "text": "Have you read the Qur'an today?",
                    "callback_data": "quran_read",
                }])
            reply_markup = {"inline_keyboard": rows} if rows else None
        if not self.db.claim_delivery(
                kind, event, chat, scheduled_at=scheduled_at, recipient=recipient,
                payload=json.dumps({"text": text, "reply_markup": reply_markup})):
            return False
        try:
            if reply_markup is None:
                self.telegram.send(chat, text)
            else:
                self.telegram.send(chat, text, reply_markup)
        except Exception as exc:
            error_detail = self._delivery_error_detail(exc)
            self.db.update_delivery_status(
                kind, event, chat, "failed", error_code="TELEGRAM_ERROR",
                status_detail=error_detail)
            self.db.log("ERROR", error_detail)
            self.db.log_event("ERROR", "telegram", "notification_dispatch",
                              result="FAILED", error_code="TELEGRAM_ERROR",
                              message=f"{kind}:{event} chat={chat}: {error_detail}")
            LOG.warning("Telegram delivery: %s", error_detail)
            return False
        self.db.update_delivery_status(kind, event, chat, "sent")
        self.db.log_event("INFO", "telegram", "notification_dispatch",
                          result="SENT", message=f"{kind}:{event} chat={chat}")
        return True

    def _delivery_error_detail(self, exc):
        detail = f"{type(exc).__name__}: {exc}"
        token = self.telegram.token
        if token:
            detail = detail.replace(token, "[redacted]")
        return " ".join(detail.split())[:1000]

    def reconcile_notification_schedule(self, now=None, *, trigger="schedule_cron"):
        """Persist the bounded notification horizon; never called by dispatch.

        This is deliberately the only path that reads users/preferences for
        recurring notifications. The dispatcher consumes these rows only.
        """
        started_at = datetime.now(timezone.utc)
        started = time.monotonic()
        now = now or started_at
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        horizon = max(1, int(os.getenv("NOTIFICATION_SCHEDULING_HORIZON_HOURS", "48")))
        end = now + timedelta(hours=horizon)
        rows = []
        users = self.db.all_users()  # one preference query per reconciliation
        reminders = load_reminders()
        def add(kind, event, user, scheduled, text, markup=None):
            scheduled = scheduled.astimezone(timezone.utc)
            if now <= scheduled <= end:
                rows.append((kind, event, user["chat_id"], scheduled.isoformat(),
                             self._dashboard_recipient(user),
                             json.dumps({"text": text, "reply_markup": markup})))

        for user in users:
            zone = self._user_timezone(user)
            local_start = now.astimezone(zone).date()
            for offset in range((horizon // 24) + 3):
                local_date = local_start + timedelta(days=offset)
                for reminder_id, category, scheduled, text in scheduled_reminders(
                        local_date, zone, reminders):
                    reminder = reminder_by_id(reminder_id, reminders)
                    if not reminder or not self._reminder_enabled(user, reminder):
                        continue
                    if category == "daily_hijri":
                        current = self.calendar.current(scheduled, zone)
                        if not current or not current["valid"]:
                            continue
                        event = self._reminder_event_key(
                            reminder_id, local_date, zone, scheduled)
                        gregorian = date.fromisoformat(current["today"])
                        text = ("Assalamu Alaikum wa Rahmatullahi wa Barakatuh.\n\n"
                                "A new Islamic day has begun after Maghrib.\n\n"
                                f"Islamic Date: {current['day']} {current['month']} {current['year']} AH\n"
                                f"Gregorian: {gregorian:%A, %d %B %Y}\n"
                                f"Calendar Status: {current['status'].title()}")
                        add("islamic_new_day", event, user, scheduled, text)
                    else:
                        markup = None
                        if reminder.attendance_prompt:
                            markup = {"inline_keyboard": [[
                                {"text": "Yes", "callback_data": f"attendance:yes:{local_date.isoformat()}"},
                                {"text": "No", "callback_data": f"attendance:no:{local_date.isoformat()}"},
                            ]]}
                        elif reminder.confirmable:
                            markup = {"inline_keyboard": [[{"text": "I've done it", "callback_data": f"done:{reminder_id}:{local_date.isoformat()}"}]]}
                        add("worship_reminder",
                            self._reminder_event_key(
                                reminder_id, local_date, zone, scheduled),
                            user, scheduled, text, markup)

            for offset in range((horizon // 24) + 3):
                local_date = local_start + timedelta(days=offset)
                broadcast = datetime.combine(local_date, datetime_time.min, zone).replace(
                    hour=int(os.getenv("DAILY_HIJRI_HOUR", "6")))
                current = self.calendar.current(broadcast, zone)
                if user["daily_hijri"] and current:
                    text = ("Assalamu Alaikum wa Rahmatullahi wa Barakatuh.\n\nToday's Islamic Date\n\n"
                            f"{current['day']} {current['month']} {current['year']} AH\n"
                            f"{broadcast:%A, %d %B %Y}\n\nCalendar Status: {current['status'].title()}\nMay Allah bless your day.")
                    add("daily_hijri", f"{local_date.isoformat()}:{zone.key}",
                        user, broadcast, text)

                white_at = datetime.combine(local_date, datetime_time.min, zone).replace(
                    hour=MAGHRIB_TIME.hour, minute=MAGHRIB_TIME.minute)
                current = self.calendar.current(white_at, zone)
                if current and current["valid"] and current["day"] in (13, 14):
                    day = current["day"]
                    if user["fasting_reminders"] and str(day) in user["reminder_days"].split(","):
                        text = ("Assalamu Alaikum.\n\nThe White Days fasting period is here.\n"
                                "Tomorrow is the 14th of the Hijri month, followed by the 15th.\nMay Allah accept your fasting and worship."
                                if day == 13 else "Assalamu Alaikum.\n\nTomorrow is the 15th of the Hijri month, the final White Day.\nYou may fast tomorrow if you wish.\nMay Allah accept your fasting and worship.")
                        event = (
                            f"{current['month']}:{current['start_date']}:{day}:"
                            f"{zone.key}:{local_date.isoformat()}"
                        )
                        add("reminder", event, user, white_at, text)
        self.db.schedule_deliveries(rows)
        active_keys = {(row[0], row[1], row[2]) for row in rows}
        start_utc = now.astimezone(timezone.utc)
        end_utc = end.astimezone(timezone.utc)
        for existing in self.db.daily_delivery_records(
                start_utc.isoformat(), end_utc.isoformat()):
            key = (existing["kind"], existing["event_key"], existing["chat_id"])
            if (existing["kind"] in {
                    "worship_reminder", "islamic_new_day", "daily_hijri", "reminder"}
                    and existing["status"] in {"scheduled", "failed"}
                    and key not in active_keys):
                self.db.cancel_delivery(
                    *key,
                    status_detail="Cancelled because the reminder schedule changed.",
                    now=start_utc)
        summary = dict(getattr(self.db, "last_notification_schedule_summary", {}))
        summary.setdefault("generated", len(rows))
        by_kind = {}
        for row in rows:
            by_kind[row[0]] = by_kind.get(row[0], 0) + 1
        summary.update({"trigger": trigger, "horizon_hours": horizon,
                        "started_at": started_at.isoformat(),
                        "completed_at": datetime.now(timezone.utc).isoformat(),
                        "duration_ms": round((time.monotonic() - started) * 1000),
                        "kinds": by_kind, "status": "success"})
        self.last_notification_precompute_summary = summary
        LOG.info("[notification-queue] precompute completed trigger=%s horizon_hours=%d generated=%d inserted=%d updated=%d unchanged=%d cancelled=%d duration_ms=%d status=success kinds=%s",
                 trigger, horizon, summary["generated"], summary.get("inserted", 0),
                 summary.get("updated", 0), summary.get("unchanged", 0),
                 summary.get("cancelled", 0), summary["duration_ms"], by_kind)
        return summary

    def dispatch_due_notifications(self, now=None):
        """Send one leased batch without reading users, preferences, or calendar state."""
        started = time.monotonic()
        dispatch_now = now or datetime.now(timezone.utc)
        if dispatch_now.tzinfo is None:
            dispatch_now = dispatch_now.replace(tzinfo=timezone.utc)
        LOG.info("notification.dispatch.batch.started now_utc=%s", dispatch_now.isoformat())
        claimed = self.db.claim_due_deliveries(now)
        claim_duration = round((time.monotonic() - started) * 1000)
        if not claimed:
            LOG.debug("notification.dispatch.batch.empty claim_duration_ms=%d", claim_duration)
        outcomes = []
        failed = exhausted = 0
        for row in claimed:
            fields = (row["kind"], row["event_key"], row["chat_id"], row["attempt_count"])
            LOG.info("notification.dispatch.send.started kind=%s event_key=%s chat_id=%s attempt_count=%s", *fields)
            try:
                payload = json.loads(row.get("payload") or "{}")
                if not isinstance(payload.get("text"), str) or not payload["text"]:
                    raise ValueError("invalid notification payload")
                markup = payload.get("reply_markup")
                if row["kind"] in {"reminder", "worship_reminder", "islamic_new_day"}:
                    buttons = list((markup or {}).get("inline_keyboard", []))
                    if not (row["kind"] == "worship_reminder"
                            and row["event_key"].split(":", 1)[0]
                            in MOSQUE_REMINDER_IDS):
                        buttons.append([{"text": "Have you read the Qur'an today?", "callback_data": "quran_read"}])
                    markup = {"inline_keyboard": buttons} if buttons else None
                if markup is None:
                    self.telegram.send(row["chat_id"], payload["text"])
                else:
                    self.telegram.send(row["chat_id"], payload["text"], markup)
                LOG.info("notification.dispatch.send.succeeded kind=%s event_key=%s chat_id=%s attempt_count=%s", *fields)
                outcomes.append((row["kind"], row["event_key"], row["chat_id"], True, None,
                                 None, row.get("lease_until")))
            except Exception as exc:
                failed += 1
                LOG.exception("notification.dispatch.send.failed kind=%s event_key=%s chat_id=%s attempt_count=%s",
                              *fields)
                error_detail = self._delivery_error_detail(exc)
                base = max(1, int(os.getenv("NOTIFICATION_RETRY_BASE_SECONDS", "60")))
                delay = min(base * (2 ** max(0, row["attempt_count"] - 1)),
                            max(base, int(os.getenv("NOTIFICATION_RETRY_MAX_SECONDS", "3600"))))
                terminal = row["attempt_count"] >= max(1, int(os.getenv("NOTIFICATION_MAX_ATTEMPTS", "5")))
                next_retry = dispatch_now + timedelta(seconds=delay)
                if terminal:
                    exhausted += 1
                    LOG.warning("notification.dispatch.retry_limit_reached kind=%s event_key=%s chat_id=%s attempt_count=%s",
                                *fields)
                else:
                    LOG.info("notification.dispatch.retry_scheduled kind=%s event_key=%s chat_id=%s attempt_count=%s next_retry_utc=%s",
                             *fields, next_retry.isoformat())
                outcomes.append((row["kind"], row["event_key"], row["chat_id"], False,
                                 "TELEGRAM_ERROR", next_retry,
                                 row.get("lease_until"), error_detail))
        try:
            self.db.complete_deliveries(outcomes, dispatch_now)
        except Exception:
            LOG.exception("notification.dispatch.outcome_persistence.failed outcomes=%d", len(outcomes))
            raise
        for row, outcome in zip(claimed, outcomes):
            LOG.info("notification.dispatch.outcome_persisted kind=%s event_key=%s chat_id=%s attempt_count=%s status=%s",
                     row["kind"], row["event_key"], row["chat_id"], row["attempt_count"],
                     "sent" if outcome[3] else "failed")
        LOG.info("notification.dispatch.batch.succeeded claimed=%d batch_size=%d claim_duration_ms=%d delivered=%d failed=%d retry=%d exhausted=%d duration_ms=%d",
                 len(claimed), int(os.getenv("NOTIFICATION_BATCH_SIZE", "50")), claim_duration,
                 len(claimed) - failed, failed, failed - exhausted, exhausted,
                 round((time.monotonic() - started) * 1000))
        return len(claimed)

    @staticmethod
    def _dashboard_recipient(user):
        return (
            user["display_name"] or (
                f"@{user['username']}" if user["username"] else f"Chat {user['chat_id']}"
            )
        )

    @staticmethod
    def _reminder_enabled(user, reminder):
        if reminder.category == "daily_hijri":
            return bool(user["daily_hijri"])
        if not user["worship_reminders"]:
            return False
        return reminder.preference is None or bool(user[reminder.preference])

    @staticmethod
    def _timezone_coverage(users, reminders):
        timezone_users = {}
        for user in users:
            zone = MonitorService._user_timezone(user).key
            timezone_users[zone] = timezone_users.get(zone, 0) + 1
        configured = {
            reminder.id: {
                zone for schedule in reminder.schedules for zone in schedule.timezones
            }
            for reminder in reminders
        }
        return [
            {
                "timezone": zone,
                "users": user_count,
                "reminders": [
                    reminder.name for reminder in reminders
                    if zone not in configured[reminder.id]
                ],
            }
            for zone, user_count in sorted(timezone_users.items())
            if any(zone not in configured[reminder.id] for reminder in reminders)
        ]

    @staticmethod
    def _reminder_event_key(reminder_id, local_date, timezone_info, scheduled):
        return (
            f"{reminder_id}:{local_date.isoformat()}:{timezone_info.key}:"
            f"{scheduled:%H%M}"
        )

    def _sync_daily_notification_schedule(self, now):
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        dashboard_timezone = LAGOS
        today = now.astimezone(dashboard_timezone).date()
        # This is dashboard projection data, not message delivery.  Rebuilding
        # it every 15 seconds scanned every user and rewrote delivery rows.
        sync_key = (today, now.astimezone(dashboard_timezone).hour,
                    getattr(self.db, "_schedule_revision", 0))
        if sync_key == self._schedule_sync_key:
            return
        start = datetime.combine(today, datetime_time.min, dashboard_timezone)
        end = datetime.combine(today + timedelta(days=1), datetime_time.min, dashboard_timezone)
        start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        active = set()
        scheduled_rows = []
        current_utc = now.astimezone(timezone.utc)

        def schedule(kind, event, user, scheduled_local, expires_after,
                     text, reply_markup=None):
            scheduled_utc = scheduled_local.astimezone(timezone.utc)
            if not start_utc <= scheduled_utc < end_utc:
                return
            scheduled_rows.append((
                kind, event, user["chat_id"], scheduled_utc.isoformat(),
                self._dashboard_recipient(user),
                json.dumps({"text": text, "reply_markup": reply_markup})))
            if current_utc <= scheduled_utc + expires_after:
                active.add((kind, event, user["chat_id"]))

        users = self.db.all_users()
        reminders = load_reminders()
        self._timezone_coverage_rows = self._timezone_coverage(users, reminders)
        users_by_chat = {user["chat_id"]: user for user in users}
        grace_seconds = max(
            0, int(os.getenv("WORSHIP_REMINDER_GRACE_SECONDS", "900")))

        def skipped_reason(row):
            try:
                scheduled = datetime.fromisoformat(row["scheduled_at"])
            except (TypeError, ValueError):
                return "The stored scheduled time is invalid."
            if scheduled.tzinfo is None:
                scheduled = scheduled.replace(tzinfo=timezone.utc)
            if current_utc > scheduled.astimezone(timezone.utc) + timedelta(
                    seconds=grace_seconds):
                return "The delivery grace period elapsed before dispatch."

            user = users_by_chat.get(row["chat_id"])
            if not user:
                return "The recipient record no longer exists."
            if row["kind"] == "worship_reminder":
                parts = row["event_key"].split(":", 2)
                reminder = reminder_by_id(parts[0], reminders)
                if not reminder:
                    return "The reminder was removed from configuration."
                if not self._reminder_enabled(user, reminder):
                    label = next(
                        (label for label, field in SETTING_LABELS
                         if field == reminder.preference),
                        (reminder.preference or "worship reminders").replace("_", " "),
                    )
                    return f"{label} was disabled before dispatch."
            elif row["kind"] in {"daily_hijri", "islamic_new_day"}:
                if not user["daily_hijri"]:
                    return "Daily Hijri notifications were disabled before dispatch."
            elif row["kind"] == "reminder":
                if not user["fasting_reminders"]:
                    return "White Days fasting reminders were disabled before dispatch."
                parts = row["event_key"].split(":")
                day = parts[2] if len(parts) >= 3 else parts[-1]
                if day not in user["reminder_days"].split(","):
                    return f"The {day}th White Days reminder is not enabled."
            return "The occurrence is no longer in the active schedule."
        for user in users:
            user_timezone = self._user_timezone(user)
            user_start = current_utc.astimezone(user_timezone).date()
            user_dates = tuple(
                user_start + timedelta(days=offset) for offset in range(-2, 3))
            for local_date in user_dates:
                for reminder_id, category, scheduled_local, text in scheduled_reminders(
                        local_date, user_timezone, reminders):
                    reminder = reminder_by_id(reminder_id, reminders)
                    if not reminder or not self._reminder_enabled(user, reminder):
                        continue
                    if category == "daily_hijri":
                        current = self.calendar.current(scheduled_local, user_timezone)
                        if not current or not current["valid"]:
                            continue
                        event = self._reminder_event_key(
                            reminder_id, local_date, user_timezone, scheduled_local)
                        kind = "islamic_new_day"
                        gregorian = date.fromisoformat(current["today"])
                        text = (
                            "Assalamu Alaikum wa Rahmatullahi wa Barakatuh.\n\n"
                            "A new Islamic day has begun after Maghrib.\n\n"
                            f"Islamic Date: {current['day']} {current['month']} "
                            f"{current['year']} AH\n"
                            f"Gregorian: {gregorian:%A, %d %B %Y}\n"
                            f"Calendar Status: {current['status'].title()}"
                        )
                    else:
                        event = self._reminder_event_key(
                            reminder_id, local_date, user_timezone, scheduled_local)
                        kind = "worship_reminder"
                    reply_markup = None
                    if reminder.attendance_prompt:
                        reply_markup = {"inline_keyboard": [[
                            {"text": "Yes", "callback_data": f"attendance:yes:{local_date.isoformat()}"},
                            {"text": "No", "callback_data": f"attendance:no:{local_date.isoformat()}"},
                        ]]}
                    elif reminder.confirmable:
                        reply_markup = {"inline_keyboard": [[{
                            "text": "I've done it",
                            "callback_data": f"done:{reminder_id}:{local_date.isoformat()}",
                        }]]}
                    schedule(
                        kind, event, user, scheduled_local,
                        timedelta(seconds=grace_seconds), text, reply_markup)

        for user in users:
            user_timezone = self._user_timezone(user)
            user_today = current_utc.astimezone(user_timezone).date()
            for offset in range(-2, 3):
                local_date = user_today + timedelta(days=offset)
                local_midnight = datetime.combine(
                    local_date, datetime_time.min, user_timezone)

                broadcast_hour = int(os.getenv("DAILY_HIJRI_HOUR", "6"))
                broadcast_at = local_midnight.replace(hour=broadcast_hour)
                current = self.calendar.current(broadcast_at, user_timezone)
                if user["daily_hijri"] and current:
                    text = (
                        "Assalamu Alaikum wa Rahmatullahi wa Barakatuh.\n\n"
                        "Today's Islamic Date\n\n"
                        f"{current['day']} {current['month']} "
                        f"{current['year']} AH\n"
                        f"{broadcast_at:%A, %d %B %Y}\n\n"
                        f"Calendar Status: {current['status'].title()}\n"
                        "May Allah bless your day."
                    )
                    schedule(
                        "daily_hijri",
                        f"{local_date.isoformat()}:{user_timezone.key}",
                        user, broadcast_at, timedelta(hours=1), text)

                white_days_at = local_midnight.replace(
                    hour=MAGHRIB_TIME.hour, minute=MAGHRIB_TIME.minute)
                white_day = self.calendar.current(white_days_at, user_timezone)
                if white_day and white_day["valid"] and white_day["day"] in (13, 14):
                    day = white_day["day"]
                    if (user["fasting_reminders"]
                            and str(day) in user["reminder_days"].split(",")):
                        text = (
                            "Assalamu Alaikum.\n\nThe White Days fasting period is here.\n"
                            "Tomorrow is the 14th of the Hijri month, followed by the 15th.\n"
                            "May Allah accept your fasting and worship."
                            if day == 13 else
                            "Assalamu Alaikum.\n\nTomorrow is the 15th of the Hijri month, "
                            "the final White Day.\nYou may fast tomorrow if you wish.\n"
                            "May Allah accept your fasting and worship."
                        )
                        event = (
                            f"{white_day['month']}:{white_day['start_date']}:{day}:"
                            f"{user_timezone.key}:{local_date.isoformat()}"
                        )
                        schedule(
                            "reminder", event, user, white_days_at,
                            timedelta(days=1), text)

        self.db.schedule_deliveries(scheduled_rows)
        for row in self.db.daily_delivery_records(
                start_utc.isoformat(), end_utc.isoformat()):
            key = (row["kind"], row["event_key"], row["chat_id"])
            if row["status"] == "scheduled" and key not in active:
                self.db.skip_scheduled_delivery(
                    *key, status_detail=skipped_reason(row))
        self._schedule_sync_key = sync_key

    @staticmethod
    def _dashboard_time(value, timezone_info):
        if not value:
            return None
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone_info).strftime("%H:%M:%S")

    @staticmethod
    def _dashboard_timestamp(value, timezone_info):
        if not value:
            return None
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone_info).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _notification_timezone(kind, event, fallback):
        if kind in {"worship_reminder", "islamic_new_day"}:
            parts = event.split(":")
            if len(parts) >= 3:
                try:
                    return ZoneInfo(parts[2])
                except (KeyError, ValueError):
                    LOG.warning(
                        "Invalid timezone in notification event %r; displaying in %s",
                        event, fallback.key)
        if kind == "daily_hijri":
            parts = event.split(":")
            if len(parts) >= 2:
                try:
                    return ZoneInfo(parts[1])
                except (KeyError, ValueError):
                    LOG.warning(
                        "Invalid timezone in notification event %r; displaying in %s",
                        event, fallback.key)
        if kind == "reminder":
            parts = event.split(":")
            if len(parts) >= 5:
                try:
                    return ZoneInfo(parts[3])
                except (KeyError, ValueError):
                    LOG.warning(
                        "Invalid timezone in notification event %r; displaying in %s",
                        event, fallback.key)
        return fallback

    def _notification_label(self, kind, event):
        if kind == "reminder":
            return "White Days fasting"
        if kind == "islamic_new_day":
            reminder = reminder_by_id(event.split(":", 1)[0])
            return reminder.name if reminder else "New Islamic day"
        if kind == "daily_hijri":
            return "Daily Hijri update"
        if kind == "worship_reminder":
            reminder_id = event.split(":", 1)[0]
            reminder = reminder_by_id(reminder_id)
            return reminder.name if reminder else reminder_id.replace("_", " ").title()
        return kind.replace("_", " ").title()

    def daily_notification_report(self, now=None):
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        dashboard_timezone = LAGOS
        local_now = now.astimezone(dashboard_timezone)
        start = datetime.combine(
            local_now.date(), datetime_time.min, dashboard_timezone)
        end = datetime.combine(
            local_now.date() + timedelta(days=1), datetime_time.min,
            dashboard_timezone)
        start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        # At most once per local hour; never on every dashboard refresh.
        self._sync_daily_notification_schedule(now)
        records = self.db.daily_delivery_records(
            start_utc.isoformat(), end_utc.isoformat())
        deliveries = []
        for row in records:
            scheduled_at = row["scheduled_at"] or None
            delivery_timezone = self._notification_timezone(
                row["kind"], row["event_key"], dashboard_timezone)
            deliveries.append({
                "type": self._notification_label(row["kind"], row["event_key"]),
                "timezone": delivery_timezone.key,
                "scheduled_time": self._dashboard_time(
                    scheduled_at, delivery_timezone),
                "dispatch_time": self._dashboard_time(
                    row["sent_at"] or row["attempted_at"], delivery_timezone),
                "recipient": row["recipient"] or f"Chat {row['chat_id']}",
                "status": row["status"],
                "attempts": row["attempt_count"],
                "payload": row["payload"] or "",
                "error_code": row["error_code"],
                "status_detail": row["status_detail"] or {
                    "scheduled": "Waiting for its scheduled time.",
                    "pending": "Claimed by a dispatcher; awaiting completion.",
                    "sent": "Telegram accepted the message; recipient delivery is not confirmed.",
                    "failed": "Delivery failed; no error detail was captured.",
                    "skipped": "Skipped; no reason was recorded.",
                    "cancelled": "Cancelled; no reason was recorded.",
                }.get(row["status"], ""),
                "last_activity_time": self._dashboard_time(
                    row["attempted_at"] or row["updated_at"], delivery_timezone),
                "next_attempt_time": self._dashboard_timestamp(
                    row["next_attempt_at"], delivery_timezone),
            })
        sent = sum(row["status"] == "sent" for row in records)
        failed = sum(row["status"] == "failed" for row in records)
        pending = sum(row["status"] in {"scheduled", "pending"} for row in records)
        skipped = sum(row["status"] == "skipped" for row in records)
        cancelled = sum(row["status"] == "cancelled" for row in records)
        attempted = sent + failed
        return {
            "date": local_now.date().isoformat(),
            "timezone": dashboard_timezone.key,
            "updated_at": local_now.isoformat(),
            "statistics": {
                "total_scheduled": len(records),
                "successfully_sent": sent,
                "pending": pending,
                "failed": failed,
                "skipped": skipped,
                "cancelled": cancelled,
                "intended_recipients": len({row["chat_id"] for row in records}),
                "successful_dispatch_rate": (
                    sent / attempted if attempted else None
                ),
            },
            "missing_reminder_schedules": self._timezone_coverage_rows,
            "upcoming": [
                delivery for delivery in deliveries
                if delivery["status"] in {"scheduled", "pending"}
            ],
            "history": [
                delivery for delivery in deliveries
                if delivery["status"] in {"sent", "failed", "skipped", "cancelled"}
            ],
        }

    def _settings_keyboard(self, chat):
        user = self.db.user(chat)
        if not user:
            return None
        rows = []
        for label, field in SETTING_LABELS:
            enabled = bool(user[field])
            rows.append([{
                "text": f"{label}: Turn {'Off' if enabled else 'On'}",
                "callback_data": f"toggle:{field}:{0 if enabled else 1}",
            }])
        selected_days = set(user["reminder_days"].split(","))
        for day in ("13", "14"):
            enabled = day in selected_days
            rows.append([{
                "text": f"{day}th Reminder: Turn {'Off' if enabled else 'On'}",
                "callback_data": f"toggle:reminder_day_{day}:{0 if enabled else 1}",
            }])
        return {"inline_keyboard": rows}

    def _reply_markup(self, chat, source):
        source = (source or "").strip().lower()
        command = source.split(maxsplit=1)[0] if source else ""
        onboarding = self._get_timezone_onboarding(chat)
        if onboarding and onboarding["step"] == "country":
            return {"inline_keyboard": [[
                {"text": "Yes", "callback_data": "onboard:nigeria:yes"},
                {"text": "No", "callback_data": "onboard:nigeria:no"},
                {"text": "Skip", "callback_data": "onboard:nigeria:skip"},
            ]]}
        if onboarding and onboarding["step"] == "timezone":
            return {"inline_keyboard": [[{
                "text": "Open Google search",
                "url": get_timezone_search_url(
                    onboarding["city"], onboarding["country"]),
            }]]}
        if command in {"/settings", "/status"}:
            return self._settings_keyboard(chat)

        direct_fields = {
            "/subscribe": "announcements",
            "/unsubscribe": "announcements",
            "/daily_on": "daily_hijri",
            "/daily_off": "daily_hijri",
            "/reminders_on": "fasting_reminders",
            "/reminders_off": "fasting_reminders",
            "/worship_on": "worship_reminders",
            "/worship_off": "worship_reminders",
            "/fasting_on": "sunnah_fasting_reminders",
            "/fasting_off": "sunnah_fasting_reminders",
            "/prayer_on": "prayer_reminders",
            "/prayer_off": "prayer_reminders",
            "/duha_tahajjud_on": "duha_tahajjud_reminders",
            "/duha_tahajjud_off": "duha_tahajjud_reminders",
        }
        field = direct_fields.get(command)
        if source.startswith("toggle:"):
            parts = source.split(":")
            if len(parts) == 3:
                field = parts[1]
        if not field:
            return self._settings_keyboard(chat) if source.startswith("/reminders_") else None
        if field not in SETTING_NAMES and field not in {
            "reminder_day_13", "reminder_day_14",
        }:
            return None
        user = self.db.user(chat)
        if not user:
            return None
        if field.startswith("reminder_day_"):
            enabled = field.rsplit("_", 1)[1] in user["reminder_days"].split(",")
        else:
            enabled = bool(user[field])
        if field.startswith("reminder_day_"):
            label = f"{field.rsplit('_', 1)[1]}th Reminder"
        else:
            label = SETTING_NAMES[field]
        return {"inline_keyboard": [[{
            "text": f"Turn {'Off' if enabled else 'On'} {label}",
            "callback_data": f"toggle:{field}:{0 if enabled else 1}",
        }]]}

    def _welcome_message(self, chat):
        timezone_info = self._user_timezone(self.db.user(chat))
        local_now = datetime.now(timezone_info)
        current = self.calendar.current(local_now, timezone_info)
        if current and current["valid"]:
            gregorian_date = date.fromisoformat(current["today"])
            date_line = (
                
                f"Today's date: {gregorian_date:%A, %d %B %Y} "
                f"({current['day']} {current['month']} {current['year']} AH)"
            )
        else:
            date_line = f"Today's date: {local_now:%A, %d %B %Y}"
        return (
            "Assalamu Alaikum wa Rahmatullahi wa Barakatuh.\n\n"
            "Welcome to the Hijri Calendar & Moon-Sighting Reminder Bot.\n\n"
            f"{date_line}\n\n"
            "Use /date for today's Islamic date, /subscribe for moon-sighting "
            "alerts, /daily_on for daily updates, and /reminders_on for White Days "
            "reminders. Use /worship_on for the daily worship reminders.\n\n/help displays all commands.\n\n"
            "/privacy explains stored Telegram information."
        )

    @staticmethod
    def _timezone_onboarding_key(chat):
        return f"timezone_onboarding:{chat}"

    def _get_timezone_onboarding(self, chat):
        raw = self.db.get_state(self._timezone_onboarding_key(chat))
        if not raw:
            return None
        state = json.loads(raw)
        if not isinstance(state, dict) or state.get("step") not in {
                "country", "nigeria_city", "other_city", "other_country", "timezone"}:
            raise ValueError(f"Invalid timezone onboarding state for chat {chat}")
        return state

    def _set_timezone_onboarding(self, chat, step, **values):
        self.db.set_state(
            self._timezone_onboarding_key(chat),
            json.dumps({"step": step, **values}),
        )

    def _begin_timezone_onboarding(self, chat):
        self._set_timezone_onboarding(chat, "country")
        return (
            "Your time zone helps us send reminders at the right local time.\n\n"
            "Are you in Nigeria?"
        )

    def _finish_timezone_onboarding(self, chat):
        self.db.set_state(self._timezone_onboarding_key(chat), "")
        self.db.set_user(chat, "location_onboarding_complete", 1)

    def _handle_timezone_onboarding(self, chat, raw):
        state = self._get_timezone_onboarding(chat)
        if not state:
            return None
        if raw.lower() == "skip":
            self._finish_timezone_onboarding(chat)
            user = self.db.user(chat)
            zone = user["timezone"] if user else "Africa/Lagos"
            return (
                "No problem. We will keep your current time zone "
                f"({zone}). You can change it later with /timezone."
            )
        step = state["step"]
        if step == "country":
            choice = raw.split(":", 2)
            if len(choice) != 3 or choice[:2] != ["onboard", "nigeria"]:
                return "Please choose Yes, No, or Skip."
            if choice[2] == "yes":
                self._set_timezone_onboarding(chat, "nigeria_city")
                return "Which city in Nigeria are you in?"
            if choice[2] == "no":
                self._set_timezone_onboarding(chat, "other_city")
                return "Which city are you in?"
            if choice[2] == "skip":
                return self._handle_timezone_onboarding(chat, "skip")
            return "Please choose Yes, No, or Skip."

        value = raw.strip()
        if not value or value.startswith("/"):
            return None
        if len(value) > 100:
            return "Please enter a shorter city or country name."
        if step == "nigeria_city":
            self.db.set_user(chat, "city", value)
            self.db.set_user(chat, "country", "Nigeria")
            self.db.set_user(chat, "timezone", "Africa/Lagos")
            self._finish_timezone_onboarding(chat)
            return (
                f"Saved your location as {value}, Nigeria. Your time zone is "
                "Africa/Lagos, so reminders will use Nigeria time."
            )
        if step == "other_city":
            self._set_timezone_onboarding(chat, "other_country", city=value)
            return f"Which country is {value} in?"
        if step == "other_country":
            self._set_timezone_onboarding(
                chat, "timezone", city=state["city"], country=value)
            return (
                f"A correct time zone helps us send reminders at the right local time. "
                f"Open the Google search for {state['city']}, {value} in your browser. "
                "Look at Google's response and enter the exact IANA time zone identifier it shows."
            )
        if step == "timezone":
            try:
                ZoneInfo(value)
            except (TypeError, ValueError, ZoneInfoNotFoundError):
                return (
                    "I could not recognize that time zone. Please enter the exact "
                    "IANA time zone identifier Google showed, such as Europe/London."
                )
            self.db.set_user(chat, "city", state["city"])
            self.db.set_user(chat, "country", state["country"])
            self.db.set_user(chat, "timezone", value)
            self._finish_timezone_onboarding(chat)
            return (
                f"Saved your location and time zone: {state['city']}, "
                f"{state['country']} ({value}). Reminders will use this local time."
            )
        return None

    def _toggle_preference(self, chat, field, enabled):
        try:
            enabled = int(enabled)
        except (TypeError, ValueError):
            return "That setting shortcut is invalid."
        if enabled not in (0, 1):
            return "That setting shortcut is invalid."
        if not self.db.user(chat):
            self.db.upsert_user(chat, chat)
        if field.startswith("reminder_day_"):
            day = field.rsplit("_", 1)[1]
            if day not in {"13", "14"}:
                return "That reminder shortcut is invalid."
            selected = set(self.db.user(chat)["reminder_days"].split(","))
            if enabled:
                selected.add(day)
            else:
                selected.discard(day)
            value = ",".join(day_value for day_value in ("13", "14") if day_value in selected)
            self.db.set_user(chat, "reminder_days", value)
            label = f"{day}th White Days reminder"
        else:
            if field not in SETTING_NAMES:
                return "That setting shortcut is invalid."
            self.db.set_user(chat, field, enabled)
            label = SETTING_NAMES[field]
            if enabled and field in {
                "sunnah_fasting_reminders", "prayer_reminders",
                "duha_tahajjud_reminders", "khaf_thursday_reminders",
                "khaf_friday_reminders", "baqarah_reminders",
            }:
                self.db.set_user(chat, "worship_reminders", 1)
            if enabled and field == "worship_reminders":
                for child in (
                    "sunnah_fasting_reminders", "prayer_reminders",
                    "duha_tahajjud_reminders", "khaf_thursday_reminders",
                    "khaf_friday_reminders", "baqarah_reminders",
                ):
                    self.db.set_user(chat, child, 1)
        state = "on" if enabled else "off"
        return f"{label} has been turned {state}."

    def _ensure_calendar_initialization(self):
        current = self.calendar.current()
        if current and current["valid"]:
            return
        if os.getenv("CALENDAR_AUTO_INITIALIZE", "true").strip().lower() not in {"1", "true", "yes"}:
            return
        active = self.db.active_initialization()
        if active:
            if active["status"] not in {"CONFIRMED", "CANCELLED", "FAILED_RETRY_LIMIT"}:
                self.db.log_event("INFO", "calendar", "restart_recovery",
                                  active["initialization_id"], result="RECOVERED",
                                  message="Recovered persistent calendar initialization after restart.")
                return
        self.initialize_calendar()

    def initialize_calendar(self, restart=False):
        existing = self.db.initialization_status()
        if existing and existing["status"] not in {"FAILED_RETRY_LIMIT", "CANCELLED", "CONFIRMED"} and not restart:
            return existing["initialization_id"]
        max_attempts = max(1, int(os.getenv("CALENDAR_INIT_MAX_RETRIES", "10")))
        initialization_id = str(uuid.uuid4())
        self.db.create_initialization(initialization_id, max_attempts)
        self.db.log_event("INFO", "calendar", "calendar_initialization",
                          initialization_id, result="STARTED",
                          message="Automatic calendar initialization started.")
        return initialization_id

    def cancel_calendar_initialization(self):
        row = self.db.initialization_status()
        if not row:
            return False
        self.db.update_initialization(row["initialization_id"], status="CANCELLED",
                                      administrator_review_status="CANCELLED",
                                      failure_reason="Cancelled by administrator",
                                      completion_at=datetime.now(LAGOS).isoformat())
        self.db.log_event("INFO", "calendar", "calendar_initialization",
                          row["initialization_id"], result="CANCELLED")
        return True

    def retry_calendar_initialization(self):
        row = self.db.initialization_status()
        if row and row["status"] not in {"FAILED_RETRY_LIMIT", "CANCELLED", "NEEDS_ADMIN_REVIEW"}:
            return row["initialization_id"]
        return self.initialize_calendar(restart=True)

    def _calendar_initialization_status_text(self):
        row = self.db.initialization_status()
        if not row:
            return "NOT_STARTED"
        return row["status"]

    def run_calendar_initialization(self, force=False):
        current = self.calendar.current()
        if not force:
            if current and current["valid"]:
                return
        if not self._is_hijri_day_29(current):
            return
        row = self.db.initialization_status()
        if not row:
            self.initialize_calendar()
            row = self.db.initialization_status()
        if row["status"] in {
            "CONFIRMED", "CANCELLED", "FAILED_RETRY_LIMIT", "NEEDS_ADMIN_REVIEW",
        } and not force:
            return
        if not force and row["next_retry_at"]:
            try:
                next_retry = datetime.fromisoformat(row["next_retry_at"])
                if next_retry.tzinfo is None:
                    next_retry = next_retry.replace(tzinfo=LAGOS)
                if datetime.now(LAGOS) < next_retry:
                    return
            except (TypeError, ValueError):
                pass

        max_attempts = int(row["max_attempts"])
        attempt = int(row["attempt_number"]) + 1
        if attempt > max_attempts:
            status = "FAILED_RETRY_LIMIT"
            self.db.update_initialization(
                row["initialization_id"], status=status,
                failure_reason=row["failure_reason"] or "Maximum retry count reached",
                completion_at=datetime.now(LAGOS).isoformat())
            self.db.log_event("ERROR", "calendar", "retry_exhausted",
                              row["initialization_id"], attempt_number=attempt - 1,
                              result=status)
            self._notify_admins(
                "Calendar initialization retry limit reached; RSS polling has stopped.")
            return

        started = time.monotonic()
        retry_minutes = max(1, int(os.getenv("CALENDAR_INIT_RETRY_INTERVAL_MINUTES", "15")))
        self.db.update_initialization(
            row["initialization_id"], status="FETCHING",
            attempt_number=attempt, last_attempt_at=datetime.now(LAGOS).isoformat())
        url = os.getenv(
            "MOON_SIGHTING_RSS_URL",
            f"https://fxtwitter.com/{os.getenv('MOON_SIGHTING_HANDLE', 'moonsightingng').lstrip('@')}/feed.xml"
            f"?count={os.getenv('RSS_LIMIT', '10')}",
        )
        try:
            posts = fetch_recent_tweets(url, int(os.getenv("RSS_LIMIT", "10")))
            http_status = posts[0].get("http_status", 200) if posts else 200
            self.db.update_initialization(
                row["initialization_id"], last_rss_fetch_status="OK",
                last_http_status=http_status)
        except Exception as exc:
            next_retry = datetime.now(LAGOS) + timedelta(minutes=retry_minutes)
            self.db.update_initialization(
                row["initialization_id"], status="NO_USABLE_DATA",
                last_rss_fetch_status="FAILED", failure_reason=str(exc),
                next_retry_at=next_retry.isoformat())
            self.db.log_event("ERROR", "rss", "rss_fetch",
                              row["initialization_id"], attempt_number=attempt,
                              error_code="RSS_FETCH_FAILED", duration_ms=int((time.monotonic()-started)*1000),
                              result="FAILED", message=str(exc))
            if attempt >= max_attempts:
                self.run_calendar_initialization(force=True)
            return

        configured_month = os.getenv("CURRENT_HIJRI_MONTH", "Jumada al-Thani")
        try:
            expected = self.calendar.expected_next() or get_next_month(
                self.calendar.find_month(configured_month))
        except Exception:
            try:
                expected = get_next_month(self.calendar.find_month(configured_month))
            except Exception:
                expected = {"name": configured_month, "aliases": [configured_month]}

        handle = os.getenv("MOON_SIGHTING_HANDLE", "moonsightingng").lower().lstrip("@")
        for post in posts:
            post_id = str(post.get("id") or post.get("link") or "")
            scored = score_tweet(post, expected)
            self.db.save_post(post, scored)
            self.db.update_initialization(
                row["initialization_id"], last_candidate_post_id=post_id,
                last_candidate_score=scored["score"])
            if not scored["eligible"] or scored["score"] < int(os.getenv("MIN_CANDIDATE_SCORE", "15")):
                continue

            source_url = str(post.get("link") or "")
            source_ok = handle.lower() in source_url.lower()
            if not source_ok:
                continue

            if os.getenv("OPENROUTER_ENABLED", "true").strip().lower() in {"1", "true", "yes"}:
                api_key = os.getenv("OPENROUTER_API_KEY", "")
                if api_key:
                    self.db.update_initialization(
                        row["initialization_id"], status="VERIFYING",
                        llm_verification_status="REQUESTED")
                    try:
                        verified = verify_tweet(
                            post, configured_month, expected["name"],
                            api_key, os.getenv("OPENROUTER_MODEL", ""),
                        )
                        response_json = json.dumps(verified)
                        self.db.update_initialization(
                            row["initialization_id"],
                            llm_verification_status="VALID_JSON",
                            verification_confidence=verified.get("confidence"),
                            verification_response=response_json)
                        valid = (
                            verified.get("is_declaration")
                            and verified.get("is_official")
                            and verified.get("sighting_confirmed")
                            and not verified.get("requires_human_review")
                        )
                        if not valid:
                            self.db.update_initialization(
                                row["initialization_id"], status="VERIFICATION_FAILED",
                                llm_verification_status="REJECTED",
                                failure_reason=verified.get("reason", "Verification rejected"))
                            continue
                    except Exception as exc:
                        self.db.update_initialization(
                            row["initialization_id"], status="VERIFICATION_FAILED",
                            llm_verification_status="FAILED",
                            failure_reason=str(exc))
                        self.db.log_event("ERROR", "llm", "llm_verification",
                                          row["initialization_id"], candidate_post_id=post_id,
                                          attempt_number=attempt, error_code="LLM_INVALID",
                                          result="FAILED", message=str(exc))
                        continue
                else:
                    self.db.update_initialization(
                        row["initialization_id"], status="VERIFICATION_FAILED",
                        llm_verification_status="DISABLED",
                        failure_reason="OpenRouter API key is not configured")
                    continue
            else:
                continue

            declared_month = verified.get("declared_month") or expected["name"]
            try:
                declared_month = self.calendar.find_month(declared_month)
            except Exception:
                continue
            if self.calendar.find_month(declared_month) != expected["name"]:
                continue

            first_day = verified.get("explicit_start_date")
            if not first_day and verified.get("first_day_is_tomorrow"):
                pub_date = self._parse_publication_date(post.get("pubDate"))
                if pub_date:
                    first_day = (pub_date.date() + timedelta(days=1)).isoformat()
                else:
                    first_day = None
            if not first_day:
                self.db.update_initialization(
                    row["initialization_id"], status="NEEDS_ADMIN_REVIEW",
                    administrator_review_status="PENDING",
                    failure_reason="Gregorian first day could not be established")
                self._notify_admins(
                    f"Candidate {post_id} needs administrator confirmation.")
                return

            try:
                date.fromisoformat(first_day)
            except ValueError:
                continue

            year = int(os.getenv("HIJRI_ANCHOR_YEAR")) if os.getenv("HIJRI_ANCHOR_YEAR") else None
            if year is None:
                year = int(self.db.get_state("hijri_year") or "0") or None
            if year is None:
                self.db.update_initialization(
                    row["initialization_id"], status="NEEDS_ADMIN_REVIEW",
                    administrator_review_status="PENDING",
                    failure_reason="Hijri year could not be established safely",
                    verification_response=response_json)
                self._notify_admins(
                    f"Candidate {post_id} establishes a date pair but needs the Hijri year confirmed.")
                self.db.set_state("pending_initialization_confirmation", json.dumps({
                    "initialization_id": row["initialization_id"], "post_id": post_id,
                    "month": declared_month, "gregorian": first_day,
                    "source": "official declaration", "verification": verified,
                }))
                return

            self.calendar.set_confirmed_month(
                declared_month, 1, year, first_day,
                reason="Verified official moon-sighting declaration",
                source=f"official declaration: {source_url}",
            )
            self.db.save_declaration(post_id, declared_month, first_day, verified)
            final_pair = f"1 {declared_month} {year} AH / {first_day}"
            self.db.update_initialization(
                row["initialization_id"], status="CONFIRMED",
                final_calendar_anchor=final_pair, administrator_review_status="CONFIRMED",
                completion_at=datetime.now(LAGOS).isoformat(),
                next_retry_at=None, failure_reason=None)
            self.db.log_event("INFO", "calendar", "calendar_initialization",
                              row["initialization_id"], candidate_post_id=post_id,
                              attempt_number=attempt, result="CONFIRMED",
                              message=final_pair)
            self._notify_admins(
                f"Calendar initialization confirmed: {final_pair}")
            return

        next_retry = datetime.now(LAGOS) + timedelta(minutes=retry_minutes)
        status = "NO_USABLE_DATA"
        failure = "No usable official declaration found in the RSS feed."
        if attempt >= max_attempts:
            status = "FAILED_RETRY_LIMIT"
            failure = "Maximum retry count reached; no usable official declaration found."
            next_retry = None
        self.db.update_initialization(
            row["initialization_id"], status=status, next_retry_at=(
                next_retry.isoformat() if next_retry else None),
            failure_reason=failure)
        self.db.log_event("INFO", "rss", "rss_fetch",
                          row["initialization_id"], attempt_number=attempt,
                          duration_ms=int((time.monotonic()-started)*1000),
                          result=status, message=failure)
        if status == "FAILED_RETRY_LIMIT":
            self.db.update_initialization(
                row["initialization_id"], completion_at=datetime.now(LAGOS).isoformat())
            self._notify_admins(
                "No usable official declaration was found after "
                f"{attempt} RSS attempts; calendar initialization has stopped.")

    def _parse_publication_date(self, value):
        if not value:
            return None
        try:
            from email.utils import parsedate_to_datetime
            pub = parsedate_to_datetime(str(value))
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=LAGOS)
            return pub.astimezone(LAGOS)
        except Exception:
            return None

    def _notify_admins(self, text):
        for admin in self.admins:
            try:
                self.telegram.send(int(admin), text)
            except Exception as exc:
                self.db.log_event("ERROR", "telegram", "notification_dispatch",
                                  result="FAILED", error_code="TELEGRAM_ERROR",
                                  message=str(exc))

    @staticmethod
    def _decision_label(day, month, year):
        suffix = "th" if 10 <= int(day) % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(int(day) % 10, "th")
        return f"{day}{suffix} {month} {year} AH"

    def _decision_text(self, decision, admin=False):
        proposed = self._decision_label(decision["proposed_day"], decision["proposed_month"], decision["proposed_year"])
        alternative = self._decision_label(decision["alternative_day"], decision["alternative_month"], decision["alternative_year"])
        if admin:
            return ("Month-end date review\n\n"
                    f"Current confirmed date: 29th {decision['month']} {decision['year']} AH\n"
                    f"Proposed next date: {proposed}\nAlternative: {alternative}\n"
                    f"RSS result: {decision['rss_status']}\nReason: {decision['reason']}\n"
                    f"Source: {decision['announcement_link'] or 'none'}\n"
                    f"Review deadline: {decision['review_deadline']}\n"
                    "Choose Date is Correct to review the proposal, or Date is Wrong to review the alternative.")
        confirmation = "confirmed" if decision["proposed_day"] == 1 else "not confirmed"
        link = f"\nSource: {decision['announcement_link']}" if decision["announcement_link"] else ""
        return (f"Hijri calendar update\n\nThe next observed date is {proposed}.\n"
                f"New month: {confirmation}.\n{decision['reason']}{link}\n"
                "This is subject to the administrators' review window.")

    def _notify_month_end_decision(self, decision):
        for admin in self.admins:
            markup = {"inline_keyboard": [[
                {"text": "Date is Wrong", "callback_data": f"monthend:{decision['decision_id']}:wrong"},
                {"text": "Date is Correct", "callback_data": f"monthend:{decision['decision_id']}:correct"},
            ]]}
            self._send_once("month_end_admin", decision["decision_id"], int(admin),
                            self._decision_text(decision, admin=True), markup)
        for user in self.db.subscribers("announcement"):
            self._send_once("month_end_provisional", decision["decision_id"], user["chat_id"],
                            self._decision_text(decision), recipient=self._dashboard_recipient(user))

    def _find_sultanate_announcement(self, current):
        """Return verified candidate details; feed failures never become 'no sighting'."""
        expected = self.calendar.expected_next()
        url = os.getenv("MOON_SIGHTING_RSS_URL") or os.getenv("RSS_URL") or (
            f"https://fxtwitter.com/{os.getenv('MOON_SIGHTING_HANDLE', 'moonsightingng').lstrip('@')}/feed.xml")
        try:
            posts = fetch_recent_tweets(url, int(os.getenv("RSS_LIMIT", "10")))
        except Exception as exc:
            LOG.warning("Month-end RSS fetch failed: %s", exc)
            return "RSS_FETCH_FAILED", None, str(exc)
        if not posts:
            return "RSS_UNAVAILABLE", None, "The configured RSS feed returned no usable entries."
        irrelevant = False
        for post in posts:
            scored = score_tweet(post, expected)
            self.db.save_post(post, scored)
            publication = self._parse_publication_date(post.get("pubDate"))
            # Old posts may describe a genuine declaration but cannot decide this month.
            if publication and publication.date() < date.fromisoformat(current["today"]) - timedelta(days=2):
                irrelevant = True
                continue
            text = post.get("text", "").lower()
            official = any(word in text for word in ("sultan", "sultanate")) or bool(os.getenv("MOON_SIGHTING_RSS_URL"))
            if scored["eligible"] and scored["expected_month_alias"] and official:
                return "CONFIRMED_SULTANATE_ANNOUNCEMENT", post, "Configured Sultanate feed contains a current-month declaration."
            irrelevant = True
        return ("INVALID_OR_IRRELEVANT_ANNOUNCEMENT" if irrelevant else "NO_ANNOUNCEMENT_FOUND",
                None, "No current-month Sultanate moon-sighting declaration was found.")

    def process_month_end(self, now=None):
        """Persist the day-29 decision and finalize expired reviews after restart-safe deadlines."""
        now = now or datetime.now(LAGOS)
        if now.tzinfo is None: now = now.replace(tzinfo=LAGOS)
        else: now = now.astimezone(LAGOS)
        pending = self.db.active_month_end_decision()
        if pending:
            deadline = datetime.fromisoformat(pending["review_deadline"])
            if deadline.tzinfo is None: deadline = deadline.replace(tzinfo=LAGOS)
            if now >= deadline:
                self._finalize_month_end(pending, None, "Review window expired")
            return
        previous = self._declaration_calendar_date(now)
        current = self.calendar.current(now, LAGOS)
        if not previous or previous["day"] != 29 or not current or current["day"] != 30:
            return
        status, post, reason = self._find_sultanate_announcement(previous)
        next_month = self.calendar.expected_next()
        next_year = previous["year"] + (1 if next_month["name"] == "Muharram" else 0)
        confirmed = status == "CONFIRMED_SULTANATE_ANNOUNCEMENT"
        proposed_day, proposed_month, proposed_year = (1, next_month["name"], next_year) if confirmed else (30, previous["month"], previous["year"])
        alternative_day, alternative_month, alternative_year = (30, previous["month"], previous["year"]) if confirmed else (1, next_month["name"], next_year)
        decision_id = f"{previous['year']}-{previous['month']}-{previous['start_date']}"
        values = {"decision_id": decision_id, "month": previous["month"], "year": previous["year"], "current_day": 29,
                  "proposed_day": proposed_day, "proposed_month": proposed_month, "proposed_year": proposed_year,
                  "proposed_gregorian": current["today"], "alternative_day": alternative_day,
                  "alternative_month": alternative_month, "alternative_year": alternative_year,
                  "status": "PENDING_REVIEW", "reason": reason, "rss_status": status,
                  "announcement_post_id": str(post.get("id")) if post else None,
                  "announcement_link": post.get("link") if post else None,
                  "evidence": json.dumps(post or {}), "created_at": now.isoformat(),
                  "review_deadline": (now + timedelta(minutes=30)).isoformat(), "previous_decision": None}
        self.db.create_month_end_decision(values)
        decision = self.db.month_end_decision(decision_id)
        self._notify_month_end_decision(decision)

    def _finalize_month_end(self, decision, administrator_id, reason):
        if decision["status"] == "FINALIZED": return "This decision has already been finalized."
        if decision["proposed_day"] == 1:
            self.calendar.set_confirmed_month(decision["proposed_month"], 1, decision["proposed_year"],
                                              decision["proposed_gregorian"], administrator_id,
                                              reason, "Sultanate announcement")
        else:
            self.db.set_state("hijri_month_days", "30")
            self.db.set_state("calendar_status", "confirmed")
        self.db.update_month_end_decision(decision["decision_id"], status="FINALIZED", reviewed_by=administrator_id,
                                          reviewed_at=datetime.now(LAGOS).isoformat() if administrator_id else None,
                                          finalized_at=datetime.now(LAGOS).isoformat(), notification_status="FINALIZED")
        finalized = self.db.month_end_decision(decision["decision_id"])
        final_text = self._decision_text(finalized).replace(
            "This is subject to the administrators' review window.", "This decision has now been finalized.")
        for user in self.db.subscribers("announcement"):
            self._send_once("month_end_final", decision["decision_id"], user["chat_id"], final_text,
                            recipient=self._dashboard_recipient(user))
        self._notify_admins("Month-end decision finalized: " + self._decision_label(
            finalized["proposed_day"], finalized["proposed_month"], finalized["proposed_year"]))
        self.db.log_event("INFO", "calendar", "month_end_finalized", result="FINALIZED", message=decision["decision_id"])
        return "Month-end decision finalized."

    def _month_end_callback(self, administrator_id, data):
        parts=data.split(":")
        if len(parts)!=3: return "This date-review control is invalid.", None
        decision=self.db.month_end_decision(parts[1])
        if not decision: return "This date-review control has expired.", None
        if decision["status"] == "FINALIZED": return "This decision has already been finalized.", None
        action=parts[2]
        if action in {"correct","wrong"}:
            selected = "proposed" if action == "correct" else "alternative"
            value = self._decision_label(decision[f"{selected}_day"], decision[f"{selected}_month"], decision[f"{selected}_year"])
            other = "alternative" if selected == "proposed" else "proposed"
            other_value = self._decision_label(decision[f"{other}_day"], decision[f"{other}_month"], decision[f"{other}_year"])
            self.db.update_month_end_decision(decision["decision_id"], status="AWAITING_CONFIRMATION", previous_decision=selected)
            markup={"inline_keyboard":[[
                {"text":f"YES, Date is {value}","callback_data":f"monthend:{decision['decision_id']}:yes"},
                {"text":f"NO, Date is {other_value}","callback_data":f"monthend:{decision['decision_id']}:no"}]]}
            return f"Are you sure the date is {value}?", markup
        if action in {"yes","no"}:
            selected=decision["previous_decision"] or "proposed"
            if action == "no": selected="alternative" if selected == "proposed" else "proposed"
            updates={"proposed_day": decision[f"{selected}_day"], "proposed_month":decision[f"{selected}_month"], "proposed_year":decision[f"{selected}_year"]}
            # Store selected result first, then finalize atomically enough for callback idempotency.
            with self.db.lock, self.db.conn:
                self.db.conn.execute("UPDATE month_end_decisions SET proposed_day=?, proposed_month=?, proposed_year=? WHERE decision_id=? AND status='AWAITING_CONFIRMATION'",
                                     (updates["proposed_day"],updates["proposed_month"],updates["proposed_year"],decision["decision_id"]))
            decision=self.db.month_end_decision(decision["decision_id"])
            return self._finalize_month_end(decision, administrator_id, "Administrator two-step confirmation"), None
        return "This date-review control is invalid.", None

    def _is_hijri_day_29(self, current=None):
        if current is None:
            current = self.calendar.current()
        if current is not None:
            return bool(current["valid"] and current["day"] == 29)
        configured_day = os.getenv("HIJRI_DAY")
        if configured_day is None:
            return False
        try:
            day = int(configured_day)
        except ValueError:
            LOG.error("HIJRI_DAY must be an integer from 1 to 30")
            return False
        if not 1 <= day <= 30:
            LOG.error("HIJRI_DAY must be an integer from 1 to 30")
            return False
        return day == 29

    def _declaration_calendar_date(self, now=None):
        now = now or datetime.now(LAGOS)
        if now.tzinfo is None:
            now = now.replace(tzinfo=LAGOS)
        else:
            now = now.astimezone(LAGOS)
        if now.time().replace(tzinfo=None) >= MAGHRIB_TIME:
            # Declaration polling runs after sunset but belongs to the Hijri
            # day that ended at Maghrib, matching the existing day-29 window.
            now = now.replace(
                hour=MAGHRIB_TIME.hour, minute=MAGHRIB_TIME.minute,
                second=0, microsecond=0) - timedelta(microseconds=1)
        return self.calendar.current(now, LAGOS)

    def _rss_attempt_state_key(self, current):
        return "declaration_rss:" + ":".join(
            (str(current["year"]), current["month"], current["start_date"]))

    def _notify_rss_retry_exhausted(self, current, state_key, attempts):
        message = (
            f"No verified official moon-sighting declaration was found after {attempts} "
            f"RSS attempts for {current['month']} {current['year']} AH. "
            "RSS polling has stopped for this Hijri month."
        )
        event = state_key[len("declaration_rss:"):]
        for admin in self.admins:
            try:
                self._send_once("rss_retry_alert", event, int(admin), message)
            except ValueError as exc:
                self.db.log_event(
                    "ERROR", "telegram", "notification_dispatch",
                    result="FAILED", error_code="INVALID_ADMIN_ID", message=str(exc))

    def _finish_rss_attempt(self, current, state_key, attempts, max_attempts):
        if attempts >= max_attempts:
            self.db.set_state(state_key + ":status", "EXHAUSTED")
            self.db.log_event(
                "ERROR", "rss", "retry_exhausted",
                attempt_number=attempts, result="EXHAUSTED",
                message=f"No declaration found for {current['month']} {current['year']} AH.",
            )
            self._notify_rss_retry_exhausted(current, state_key, attempts)
            return
        retry_minutes = max(1, int(os.getenv("RSS_RETRY_INTERVAL_MINUTES", "15")))
        next_retry = datetime.now(LAGOS) + timedelta(minutes=retry_minutes)
        self.db.set_state(state_key + ":next_retry_at", next_retry.isoformat())

    def check_declarations(self, force=False):
        if self.db.active_month_end_decision():
            return
        if force:
            LOG.info("Manual RSS check requested; day-29 and retry limits remain enforced.")
        current = self._declaration_calendar_date()
        if not current or not current["valid"] or current["day"] != 29:
            return
        state_key = self._rss_attempt_state_key(current)
        status = self.db.get_state(state_key + ":status")
        if status == "EXHAUSTED":
            attempts = int(self.db.get_state(state_key + ":attempts") or "0")
            self._notify_rss_retry_exhausted(current, state_key, attempts)
            return
        if status == "FOUND":
            return
        attempts = int(self.db.get_state(state_key + ":attempts") or "0")
        max_attempts = max(1, int(os.getenv("RSS_MAX_ATTEMPTS", "10")))
        retry_at = self.db.get_state(state_key + ":next_retry_at")
        if retry_at:
            try:
                next_retry = datetime.fromisoformat(retry_at)
                if next_retry.tzinfo is None:
                    next_retry = next_retry.replace(tzinfo=LAGOS)
                if datetime.now(LAGOS) < next_retry:
                    return
            except ValueError:
                LOG.warning("Invalid RSS retry time for %s: %s", state_key, retry_at)
        if attempts >= max_attempts:
            self._finish_rss_attempt(current, state_key, attempts, max_attempts)
            return
        attempts += 1
        self.db.set_state(state_key + ":attempts", str(attempts))

        expected = self.calendar.expected_next()
        url = os.getenv(
            "RSS_URL",
            f"https://fxtwitter.com/{os.getenv('X_HANDLE', 'moonsightingng').lstrip('@')}/feed.xml"
            f"?count={os.getenv('RSS_LIMIT', '10')}",
        )
        try:
            posts = fetch_recent_tweets(url, int(os.getenv("RSS_LIMIT", "10")))
            self.db.set_state("last_rss_fetch", datetime.now(LAGOS).isoformat())
        except Exception as exc:
            self.db.log("ERROR", f"RSS: {exc}")
            self._finish_rss_attempt(current, state_key, attempts, max_attempts)
            return

        for post in posts:
            scored = score_tweet(post, expected)
            self.db.save_post(post, scored)
            if (not scored["eligible"]
                    or scored["score"] < int(os.getenv("MIN_CANDIDATE_SCORE", "15"))
                    or self.db.declaration_exists(post["id"])):
                continue
            if not os.getenv("OPENROUTER_API_KEY"):
                continue
            try:
                verified = verify_tweet(
                    post, current["month"], expected["name"],
                    os.environ["OPENROUTER_API_KEY"],
                    os.getenv("OPENROUTER_MODEL", ""),
                )
            except Exception as exc:
                self.db.log("ERROR", f"OpenRouter: {exc}")
                continue
            if not (
                verified["is_declaration"]
                and verified["is_official"]
                and verified["sighting_confirmed"]
                and not verified["requires_human_review"]
            ):
                continue

            first = verified.get("explicit_start_date")
            if not first and verified.get("first_day_is_tomorrow"):
                first = (datetime.now(LAGOS).date() + timedelta(days=1)).isoformat()
            self.db.save_declaration(post["id"], expected["name"], first, verified)
            self.db.set_state(state_key + ":status", "FOUND")
            self.db.set_state("last_declaration_detected", datetime.now(LAGOS).isoformat())
            msg = (
                "Official moon-sighting declaration\n\n"
                f"Hijri month: {expected['name']}\n"
                f"First day: {first or 'see source'}\n"
                f"Source: @{os.getenv('X_HANDLE', 'moonsightingng')}\n"
                f"{post.get('link', '')}\n"
                f"Checked: {datetime.now(LAGOS):%Y-%m-%d %H:%M WAT}"
            )

            if os.getenv("AUTO_CONFIRM_MONTH", "false").strip().lower() in {"1", "true", "yes"} and first:
                year = int(current["year"])
                if expected["name"] == "Muharram":
                    year += 1
                self.calendar.set_confirmed_month(
                    expected["name"], 1, year, first,
                    reason="Verified official moon-sighting declaration",
                    source="verified official declaration",
                )
                self.db.set_state("monitoring", "0")
                self.db.log("INFO", f"Verified declaration {post['id']}")
                for user in self.db.subscribers("announcement"):
                    self._send_once("announcement", str(post["id"]), user["chat_id"], msg)
            else:
                self.db.set_state("pending_declaration", json.dumps({
                    "post_id": str(post["id"]),
                    "month": expected["name"],
                    "first_day": first,
                    "link": post.get("link", ""),
                }))
                for admin in self.admins:
                    self.telegram.send(
                        int(admin),
                        "Verified declaration awaiting confirmation:\n\n" + msg
                        + "\n\nUse /admin_confirmmonth "
                        + f"{expected['name']} 1448 {first or 'YYYY-MM-DD'}",
                    )
            return
        self._finish_rss_attempt(current, state_key, attempts, max_attempts)

    def reminders(self, now=None):
        now = now or datetime.now(LAGOS)
        if now.tzinfo is None:
            now = now.replace(tzinfo=LAGOS)
        for user in self.db.subscribers("reminder"):
            user_timezone = self._user_timezone(user)
            local_now = now.astimezone(user_timezone)
            current = self.calendar.current(local_now, user_timezone)
            if not current or current["day"] not in (13, 14):
                continue
            day = current["day"]
            if str(day) not in user["reminder_days"].split(","):
                continue
            text = (
                "Assalamu Alaikum.\n\nThe White Days fasting period is here.\n"
                "Tomorrow is the 14th of the Hijri month, followed by the 15th.\n"
                "May Allah accept your fasting and worship."
                if day == 13 else
                "Assalamu Alaikum.\n\nTomorrow is the 15th of the Hijri month, "
                "the final White Day.\nYou may fast tomorrow if you wish.\n"
                "May Allah accept your fasting and worship."
            )
            scheduled_at = local_now.replace(
                hour=MAGHRIB_TIME.hour, minute=MAGHRIB_TIME.minute,
                second=0, microsecond=0)
            event = (
                f"{current['month']}:{current['start_date']}:{day}:"
                f"{user_timezone.key}:{local_now.date().isoformat()}"
            )
            self._send_once(
                "reminder", event, user["chat_id"], text,
                scheduled_at=scheduled_at.astimezone(timezone.utc).isoformat(),
                recipient=self._dashboard_recipient(user))

    @staticmethod
    def _user_timezone(user):
        """Return a safe IANA zone, preserving Africa/Lagos as the fallback."""
        configured = os.getenv("TIMEZONE", "Africa/Lagos")
        try:
            return ZoneInfo(str(user["timezone"] or configured) if user else configured)
        except Exception:
            if user:
                LOG.warning("Invalid timezone for chat %s: %r; using %s",
                            user["chat_id"], user["timezone"], configured)
            else:
                LOG.warning("Invalid default timezone %r; using Africa/Lagos", configured)
            try:
                return ZoneInfo(configured)
            except Exception:
                return LAGOS

    def worship_reminders(self, now=None):
        """Dispatch due local-time worship reminders with durable per-user keys."""
        now = now or datetime.now(ZoneInfo("UTC"))
        if now.tzinfo is None:
            now = now.replace(tzinfo=ZoneInfo("UTC"))
        grace = max(0, int(os.getenv("WORSHIP_REMINDER_GRACE_SECONDS", "900")))
        reminders = load_reminders()
        for user in self.db.subscribers("worship"):
            user_timezone = self._user_timezone(user)
            local_now = now.astimezone(user_timezone)
            for reminder_id, category, scheduled, text in due_reminders(
                    local_now, grace, reminders):
                if category == "daily_hijri":
                    continue
                reminder = reminder_by_id(reminder_id, reminders)
                if not reminder or not self._reminder_enabled(user, reminder):
                    continue
                event = self._reminder_event_key(
                    reminder_id, local_now.date(), user_timezone, scheduled)
                reply_markup = None
                if reminder.attendance_prompt:
                    reply_markup = {"inline_keyboard": [[
                        {"text": "Yes", "callback_data": f"attendance:yes:{local_now.date().isoformat()}"},
                        {"text": "No", "callback_data": f"attendance:no:{local_now.date().isoformat()}"},
                    ]]}
                elif reminder.confirmable:
                    reply_markup = {"inline_keyboard": [[{
                        "text": "I've done it",
                        "callback_data": (
                            f"done:{reminder_id}:{local_now.date().isoformat()}"
                        ),
                    }]]}
                self._send_once(
                    "worship_reminder", event, user["chat_id"], text, reply_markup,
                    scheduled_at=scheduled.astimezone(timezone.utc).isoformat(),
                    recipient=self._dashboard_recipient(user))

        for user in self.db.subscribers("daily"):
            user_timezone = self._user_timezone(user)
            local_now = now.astimezone(user_timezone)
            occurrence = next((
                item for item in due_reminders(local_now, grace, reminders)
                if item[1] == "daily_hijri"
            ), None)
            if occurrence is None:
                continue
            reminder_id, _, scheduled, _ = occurrence
            current = self.calendar.current(scheduled, user_timezone)
            if not current or not current["valid"]:
                continue
            gregorian_date = date.fromisoformat(current["today"])
            text = (
                "Assalamu Alaikum wa Rahmatullahi wa Barakatuh.\n\n"
                "A new Islamic day has begun after Maghrib.\n\n"
                f"Islamic Date: {current['day']} {current['month']} "
                f"{current['year']} AH\n"
                f"Gregorian: {gregorian_date:%A, %d %B %Y}\n"
                f"Calendar Status: {current['status'].title()}"
            )
            event = self._reminder_event_key(
                reminder_id, local_now.date(), user_timezone, scheduled)
            self._send_once(
                "islamic_new_day", event, user["chat_id"], text,
                scheduled_at=scheduled.astimezone(timezone.utc).isoformat(),
                recipient=self._dashboard_recipient(user))

    def _record_reminder_completion(self, chat, user_id, data):
        parts = data.split(":")
        reminder = reminder_by_id(parts[1]) if len(parts) == 3 else None
        if (len(parts) != 3 or parts[0] != "done" or not reminder
                or not reminder.confirmable):
            return "This reminder confirmation is invalid."
        try:
            reminder_date = date.fromisoformat(parts[2]).isoformat()
        except ValueError:
            return "This reminder confirmation is invalid."
        if not self.db.worship_reminder_was_sent(chat, parts[1], reminder_date):
            return "This reminder was not found or is no longer available."
        if self.db.record_reminder_completion(user_id, parts[1], reminder_date):
            return "Your completion has been recorded."
        return "Your completion was already recorded."

    def _record_mosque_attendance(self, chat, user_id, data):
        parts = data.split(":")
        if (len(parts) != 3 or parts[0] != "attendance"
                or parts[1] not in {"yes", "no"}):
            return "This attendance answer is invalid."
        try:
            attendance_date = date.fromisoformat(parts[2]).isoformat()
        except ValueError:
            return "This attendance answer is invalid."
        if not self.db.worship_reminder_was_sent(
                chat, "mosque_attendance", attendance_date):
            return "This attendance question is no longer available."
        saved = self.db.record_mosque_attendance(
            user_id, attendance_date, parts[1] == "yes")
        return (
            "Thank you. Your answer has been saved."
            if saved else "Your answer for today has already been saved."
        )

    def daily_broadcasts(self):
        return self.daily_broadcasts_at(datetime.now(LAGOS))

    def daily_broadcasts_at(self, now):
        if now.tzinfo is None:
            now = now.replace(tzinfo=LAGOS)
        hour = int(os.getenv("DAILY_HIJRI_HOUR", "6"))
        for user in self.db.subscribers("daily"):
            user_timezone = self._user_timezone(user)
            local_now = now.astimezone(user_timezone)
            if local_now.hour != hour:
                continue
            current = self.calendar.current(local_now, user_timezone)
            if not current:
                continue
            event = f"{local_now.date().isoformat()}:{user_timezone.key}"
            text = (
                "Assalamu Alaikum wa Rahmatullahi wa Barakatuh.\n\nToday's Islamic Date\n\n"
                f"{current['day']} {current['month']} {current['year']} AH\n"
                f"{local_now:%A, %d %B %Y}\n\n"
                f"Calendar Status: {current['status'].title()}\n"
                "May Allah bless your day."
            )
            scheduled_at = local_now.replace(
                hour=hour, minute=0, second=0, microsecond=0)
            self._send_once(
                "daily_hijri", event, user["chat_id"], text,
                scheduled_at=scheduled_at.isoformat(),
                recipient=self._dashboard_recipient(user))
        self.db.set_state("last_daily_broadcast", now.astimezone(timezone.utc).isoformat())

    def handle_commands(self):
        if not self.telegram.token:
            return
        try:
            # Offset is a coordination checkpoint; never use a stale value.
            updates = self.telegram.updates(int(self.db.get_state("telegram_offset", fresh=True) or "0"))
        except Exception as exc:
            self.db.log("ERROR", str(exc))
            return
        for update in updates:
            self.db.set_state("telegram_offset", str(update["update_id"] + 1))
            callback = update.get("callback_query")
            if callback:
                message = callback.get("message") or {}
                chat = message.get("chat", {}).get("id")
                uid = (callback.get("from") or {}).get("id")
                data = callback.get("data", "")
                if data.startswith("done:"):
                    response = (
                        self._record_reminder_completion(chat, uid, data)
                        if chat and uid else "This reminder confirmation is invalid."
                    )
                    try:
                        self.telegram.answer_callback_query(callback["id"], response)
                    except Exception as exc:
                        self.db.log("ERROR", str(exc))
                    continue
                if data.startswith("attendance:"):
                    response = (
                        self._record_mosque_attendance(chat, uid, data)
                        if chat and uid else "This attendance answer is invalid."
                    )
                    try:
                        self.telegram.answer_callback_query(callback["id"], response)
                    except Exception as exc:
                        self.db.log("ERROR", str(exc))
                    continue
                if data == "quran_read":
                    try:
                        self.telegram.answer_callback_query(
                            callback["id"],
                            "Alhamdulillah! May Allah bless your recitation.")
                    except Exception as exc:
                        self.db.log("ERROR", str(exc))
                    continue
                if chat and uid:
                    self.db.register_telegram_update(update)
                    response = self.command(
                        chat, data, str(uid) in self.admins)
                    if response:
                        try:
                            self.telegram.send(
                                chat, response,
                                self._reply_markup(chat, data))
                        except Exception as exc:
                            self.db.log("ERROR", str(exc))
                try:
                    self.telegram.answer_callback_query(callback["id"])
                except Exception as exc:
                    self.db.log("ERROR", str(exc))
                continue
            message = update.get("message", {})
            chat = message.get("chat", {}).get("id")
            uid = message.get("from", {}).get("id")
            text = (message.get("text") or "").strip()
            if not chat or not uid or not text:
                continue
            self.db.upsert_user(chat, uid)
            response = self.command(chat, text, str(uid) in self.admins)
            if response:
                try:
                    self.telegram.send(chat, response, self._reply_markup(chat, text))
                except Exception as exc:
                    self.db.log("ERROR", str(exc))

    def handle_webhook_update(self, update):
        update_id = update.get("update_id")
        if update_id is None:
            raise ValueError("update_id is required")
        if not self.db.claim_update(update_id):
            return False
        self.db.register_telegram_update(update)
        self.db.log_event("INFO", "telegram", "webhook_update",
                          telegram_update_id=update_id, result="RECEIVED",
                          message="Telegram webhook update received.")

        callback = update.get("callback_query")
        if callback:
            message = callback.get("message") or {}
            chat = message.get("chat", {}).get("id")
            uid = (callback.get("from") or {}).get("id")
            data = callback.get("data", "")
            if data.startswith("monthend:"):
                if not chat or not uid or str(uid) not in self.admins:
                    response, markup = "Only an authorized administrator can review this decision.", None
                else:
                    response, markup = self._month_end_callback(uid, data)
                try:
                    self.telegram.answer_callback_query(callback["id"], response)
                    if response:
                        if markup:
                            self.telegram.send(chat, response, markup)
                        else:
                            self.telegram.send(chat, response)
                except Exception as exc:
                    self.db.log("ERROR", str(exc))
                return True
            if data.startswith("done:"):
                response = (
                    self._record_reminder_completion(chat, uid, data)
                    if chat and uid else "This reminder confirmation is invalid."
                )
                try:
                    self.telegram.answer_callback_query(callback["id"], response)
                except Exception as exc:
                    self.db.log("ERROR", str(exc))
                return True
            if data.startswith("attendance:"):
                response = (
                    self._record_mosque_attendance(chat, uid, data)
                    if chat and uid else "This attendance answer is invalid."
                )
                try:
                    self.telegram.answer_callback_query(callback["id"], response)
                except Exception as exc:
                    self.db.log("ERROR", str(exc))
                return True
            if data == "quran_read":
                try:
                    self.telegram.answer_callback_query(
                        callback["id"],
                        "Alhamdulillah! May Allah bless your recitation.")
                except Exception as exc:
                    self.db.log("ERROR", str(exc))
                return True
            if chat and uid:
                self.db.upsert_user(chat, uid)
                response = self.command(chat, data, str(uid) in self.admins)
                if response:
                    try:
                        self.telegram.send(chat, response, self._reply_markup(chat, data))
                    except Exception as exc:
                        self.db.log("ERROR", str(exc))
            try:
                self.telegram.answer_callback_query(callback["id"])
            except Exception as exc:
                self.db.log("ERROR", str(exc))
            return True

        message = update.get("message") or {}
        chat = message.get("chat", {}).get("id")
        uid = (message.get("from") or {}).get("id")
        text = (message.get("text") or "").strip()
        if not chat or not uid or not text:
            return True
        self.db.upsert_user(chat, uid)
        response = self.command(chat, text, str(uid) in self.admins)
        if response:
            try:
                self.telegram.send(chat, response, self._reply_markup(chat, text))
            except Exception as exc:
                self.db.log("ERROR", str(exc))
        return True

    def _parse_hijri(self, text):
        match = re.search(r"(\d{1,2})\s+(.+?)\s+(\d{4})", text, re.I)
        if not match:
            raise ValueError("Use: 17 Jumada al-Thani 1448")
        day = int(match.group(1))
        month = match.group(2).strip()
        year = int(match.group(3))
        month = self.calendar.find_month(month)
        return day, month, year

    def _pending(self, chat, payload, prompt, administrator_id):
        self.db.set_state(f"pending_admin_action:{chat}", json.dumps(payload))
        return prompt + "\n\nReply /admin_confirm or /admin_cancel."

    def _confirm_pending(self, chat, administrator_id):
        raw = self.db.get_state(f"pending_admin_action:{chat}")
        if not raw:
            return "No pending calendar change."
        payload = json.loads(raw)
        kind = payload["kind"]
        if kind == "hijri_pair":
            self.calendar.set_hijri_pair(
                payload["day"], payload["month"], payload["year"], payload["gregorian"],
                administrator_id, payload["reason"], "administrator",
            )
        elif kind == "confirmed_month":
            self.calendar.set_confirmed_month(
                payload["month"], 1, payload["year"], payload["gregorian"],
                administrator_id, payload["reason"], "official declaration",
            )
        else:
            return "Unknown pending calendar change."
        self.db.set_state(f"pending_admin_action:{chat}", "")
        return "Calendar change confirmed and saved."

    def _admin_manual(self):
        return (
            "Administrator Manual\n\n"
            "NOTIFICATIONS\n"
            "Open /admin/reminders in a browser to monitor today's scheduled notifications.\n\n"
            "MONITORING\n"
            "/admin_status\n"
            "/admin_monitor_on\n"
            "/admin_monitor_off\n"
            "/admin_fetch\n"
            "/admin_test (or /admin_test REMINDER_ID)\n\n"
            "Use /admin_test REMINDER_ID to send any configured reminder now. "
            "Each test is independent and can be repeated.\n"
            f"Available IDs: {', '.join(reminder.id for reminder in load_reminders())}\n\n"
            "CALENDAR\n"
            "/admin_date or /admin_calendarstatus\n"
            "/admin_monthend (view pending month-end review)\n"
            "/admin_calendarhistory\n"
            "/admin_setdate 16 Jumada al-Thani 1448 2026-12-06\n"
            "/admin_sethijri 17 Rajab 1448\n"
            "/admin_setgregorian 2026-12-07\n"
            "/admin_confirmmonth Rajab 1448 2026-12-07\n"
            "/admin_confirm\n"
            "/admin_cancel\n\n"
            "INITIALIZATION\n"
            "/admin_initcalendar\n"
            "/admin_initstatus\n"
            "/admin_retryinit\n"
            "/admin_cancelinit\n"
            "/admin_candidates\n"
            "/admin_verifycandidate POST_ID\n"
            "/admin_confirmcalendar 1448\n"
            "/admin_logs\n"
            "USERS\n"
            "/admin_users\n"
            "/admin_user TELEGRAM_ID\n\n"
            "Calendar changes are pending until /admin_confirm is sent. "
            "Use /admin_cancel to discard a pending change."
        )

    def command(self, chat, text, admin):
        raw = (text or "").strip()
        if raw.startswith("onboard:"):
            return self._handle_timezone_onboarding(chat, raw)
        if raw and not raw.startswith("/"):
            onboarding_response = self._handle_timezone_onboarding(chat, raw)
            if onboarding_response is not None:
                return onboarding_response
        if raw.startswith("toggle:"):
            parts = raw.split(":")
            if len(parts) != 3:
                return "That setting shortcut is invalid."
            return self._toggle_preference(chat, parts[1], parts[2])
        cmd = raw.split()[0].split("@")[0].lower()

        if cmd == "/start":
            user = self.db.user(chat)
            if user and not user["location_onboarding_complete"]:
                return self._begin_timezone_onboarding(chat)
            return self._welcome_message(chat)
        if cmd == "/privacy":
            return os.getenv(
                "PRIVACY_NOTICE",
                "This bot stores your Telegram user ID, available profile details, private chat ID, "
                "interaction timestamps, notification preferences, city, country, and time zone. "
                "It uses this information to prevent duplicate notifications and provide requested "
                "calendar reminders. If you answer a mosque attendance question, it stores your "
                "answer by date. It does not collect phone numbers or email addresses.",
            )
        if cmd in {"/help"}:
            manual = (
                "Hijri Calendar Bot - Help\n\n"
                "DATE\n/date, /hijri, /today\n\n"
                "NOTIFICATIONS\n/subscribe /unsubscribe\n/daily_on /daily_off\n"
                "/reminders_on /reminders_off\n/reminders_13 /reminders_14 /reminders_both\n"
                "/worship_on /worship_off\n/fasting_on /fasting_off\n"
                "/prayer_on /prayer_off\n/duha_tahajjud_on /duha_tahajjud_off\n"
                "/timezone AREA/CITY\n/settings /status /privacy"
            )
            if admin:
                manual += "\n\n" + self._admin_manual()
            return manual
        if cmd in {"/date", "/hijri", "/today"} or raw.lower() in {
            "what is today's hijri date?",
            "what date is it in islam today?",
            "what is today's islamic calendar date?",
        }:
            user = self.db.user(chat)
            timezone = self._user_timezone(user)
            current = self.calendar.current(datetime.now(timezone), timezone)
            if not current:
                status = self._calendar_initialization_status_text()
                if status == "FAILED_RETRY_LIMIT":
                    return (
                        "The Hijri calendar has not yet been confirmed.\n\n"
                        "The administrator has been notified, and the calendar is awaiting verification.\n"
                        "The Gregorian date is available, but an official Hijri date has not yet been established."
                    )
                return (
                    "Today's Hijri date is awaiting verification.\n\n"
                    "The official RSS feed is checked only on Hijri day 29. "
                    "Without a confirmed calendar anchor, automatic checks require "
                    "the administrator to set HIJRI_DAY=29."
                )
            if not current["valid"]:
                return (
                    f"Calendar needs review. Month: {current['month']} {current['year']} AH.\n"
                    f"Calculated Hijri day: {current['day']}."
                )
            return (
                "Today's Date\n\n"
                f"Hijri: {current['day']} {current['month']} {current['year']} AH\n"
                f"Gregorian: {date.fromisoformat(current['today']):%A, %d %B %Y}\n"
                f"Calendar Status: {current['status'].title()}\n"
                f"Timezone: {timezone.key}"
            )

        if cmd == "/subscribe":
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            self.db.set_user(chat, "announcements", 1)
            return "Moon-sighting announcements have been turned on."
        if cmd == "/unsubscribe":
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            self.db.set_user(chat, "announcements", 0)
            return "Moon-sighting announcements have been turned off."
        if cmd == "/daily_on":
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            self.db.set_user(chat, "daily_hijri", 1)
            return "Daily Hijri date updates have been turned on."
        if cmd == "/daily_off":
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            self.db.set_user(chat, "daily_hijri", 0)
            return "Daily Hijri date updates have been turned off."
        if cmd in {"/reminders_on", "/reminders_off"}:
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            enabled = 1 if cmd == "/reminders_on" else 0
            self.db.set_user(chat, "fasting_reminders", enabled)
            self.db.set_user(chat, "reminders", enabled)
            return ("White Days fasting reminders have been turned on." if enabled
                    else "White Days fasting reminders have been turned off.")
        if cmd in {"/reminders_13", "/reminders_14", "/reminders_both"}:
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            value = {"/reminders_13": "13", "/reminders_14": "14", "/reminders_both": "13,14"}[cmd]
            self.db.set_user(chat, "reminder_days", value)
            return "Reminder preference saved."
        if cmd in {"/worship_on", "/worship_off"}:
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            enabled = 1 if cmd == "/worship_on" else 0
            self.db.set_user(chat, "worship_reminders", enabled)
            if enabled:
                for field in ("sunnah_fasting_reminders", "prayer_reminders",
                              "duha_tahajjud_reminders", "khaf_thursday_reminders",
                              "khaf_friday_reminders", "baqarah_reminders"):
                    self.db.set_user(chat, field, 1)
            return ("Worship reminders have been turned on: prayer, Duha/Tahajjud, "
                    "Sunnah fasting, and Khaf. "
                    "Use the individual commands to tailor them.") if enabled else (
                    "All worship reminders have been turned off. "
                    "Your individual choices are saved.")
        if cmd in {"/fasting_on", "/fasting_off"}:
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            enabled = 1 if cmd == "/fasting_on" else 0
            self.db.set_user(chat, "sunnah_fasting_reminders", enabled)
            if enabled:
                self.db.set_user(chat, "worship_reminders", 1)
            return ("Sunnah Monday/Thursday fasting reminders have been turned on."
                    if enabled else "Sunnah Monday/Thursday fasting reminders have been turned off.")
        if cmd in {"/prayer_on", "/prayer_off"}:
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            enabled = 1 if cmd == "/prayer_on" else 0
            self.db.set_user(chat, "prayer_reminders", enabled)
            if enabled:
                self.db.set_user(chat, "worship_reminders", 1)
            return ("Daily prayer and Nawafil reminders have been turned on (enabled)."
                    if enabled else "Daily prayer and Nawafil reminders have been turned off.")
        if cmd in {"/duha_tahajjud_on", "/duha_tahajjud_off"}:
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            enabled = 1 if cmd == "/duha_tahajjud_on" else 0
            self.db.set_user(chat, "duha_tahajjud_reminders", enabled)
            if enabled:
                self.db.set_user(chat, "worship_reminders", 1)
            return ("Solatul Duha and Tahajjud reminders have been turned on."
                    if enabled else "Solatul Duha and Tahajjud reminders have been turned off.")
        if cmd == "/timezone":
            if len(raw.split(maxsplit=1)) != 2:
                return "Use an IANA timezone, for example: /timezone Africa/Lagos"
            zone = raw.split(maxsplit=1)[1].strip()
            try:
                ZoneInfo(zone)
            except Exception:
                return "That timezone is not recognised. Use an IANA name such as Africa/Lagos."
            if not self.db.user(chat):
                self.db.upsert_user(chat, chat)
            self.db.set_user(chat, "timezone", zone)
            self._finish_timezone_onboarding(chat)
            return (f"Timezone saved: {zone}. Reminder schedules configured for this "
                    "IANA timezone will use its local delivery times.")
        if cmd == "/settings":
            user = self.db.user(chat)
            if not user:
                return "No notification settings found."
            lines = [
                f"{label}: {'ON' if user[field] else 'OFF'}"
                for label, field in SETTING_LABELS
            ]
            selected_days = set(user["reminder_days"].split(","))
            lines.extend(
                f"{day}th Reminder: {'ON' if day in selected_days else 'OFF'}"
                for day in ("13", "14")
            )
            return "Your Notification Settings\n\n" + "\n".join(lines)
        if cmd == "/status":
            user = self.db.user(chat)
            if not user:
                return "No status found."
            return self.command(chat, "/settings", admin)

        if not admin:
            return None

        if cmd in {"/admin_help", "/admin_manual", "/admin"}:
            return self._admin_manual()
        if cmd == "/admin_confirm":
            return self._confirm_pending(chat, chat)
        if cmd == "/admin_confirmcalendar":
            raw_pending = self.db.get_state("pending_initialization_confirmation")
            if not raw_pending:
                return "No verified calendar date is awaiting confirmation."
            payload = json.loads(raw_pending)
            year_raw = raw.split(maxsplit=1)[1].strip() if len(raw.split()) > 1 else ""
            year_match = re.search(r"\b(14\d{2})\b", year_raw)
            if not year_match:
                return "Use: /admin_confirmcalendar 1448"
            year = int(year_match.group(1))
            self.calendar.set_confirmed_month(
                payload["month"], 1, year, payload["gregorian"],
                chat, "Administrator confirmed verified declaration",
                "verified official declaration",
            )
            row = self.db.initialization_status()
            if row:
                pair = f"1 {payload['month']} {year} AH / {payload['gregorian']}"
                self.db.update_initialization(
                    row["initialization_id"], status="CONFIRMED",
                    final_calendar_anchor=pair, administrator_review_status="CONFIRMED",
                    completion_at=datetime.now(LAGOS).isoformat(),
                    failure_reason=None)
            self.db.set_state("pending_initialization_confirmation", "")
            self.db.log_event("INFO", "calendar", "admin_confirm",
                              telegram_update_id=chat, result="CONFIRMED",
                              message=f"1 {payload['month']} {year} AH / {payload['gregorian']}")
            return "Calendar change confirmed and saved."
        if cmd == "/admin_cancel":
            self.db.set_state(f"pending_admin_action:{chat}", "")
            return "Calendar change cancelled."
        if cmd == "/admin_date" or cmd == "/admin_calendarstatus":
            current = self.calendar.current()
            if not current:
                return "Calendar has not been configured."
            return (
                "Current Calendar State\n\n"
                f"Hijri Date: {current['day']} {current['month']} {current['year']} AH\n"
                f"Gregorian Date: {datetime.now(LAGOS):%Y-%m-%d}\n"
                "Timezone: Africa/Lagos\n"
                f"Calendar Source: {current['source']}\n"
                f"Calendar Status: {current['status'].title()}\n"
                f"Next Month: {self.calendar.expected_next()['name']}"
            )
        if cmd == "/admin_monthend":
            decision = self.db.active_month_end_decision()
            if not decision:
                return "No month-end decision is awaiting review."
            return self._decision_text(decision, admin=True)
        if cmd == "/admin_status":
            current = self.calendar.current()
            counts = self.db.counts()
            try:
                db_healthy = "connected" if self.db.health_check() else "unavailable"
            except Exception:
                db_healthy = "unavailable"
            return (
                f"Hijri: {current or 'not configured'}\n"
                f"Subscribers: {counts}\n"
                f"Monitoring: {self.db.get_state('monitoring') or '0'}\n"
                f"PostgreSQL: {db_healthy}\n"
                f"Last RSS fetch: {self.db.get_state('last_rss_fetch') or 'never'}\n"
                f"Last declaration: {self.db.get_state('last_declaration_detected') or 'never'}\n"
                f"Last daily broadcast: {self.db.get_state('last_daily_broadcast') or 'never'}"
            )
        if cmd == "/admin_monitor_on":
            self.db.set_state("monitoring", "1")
            return "Monitoring enabled."
        if cmd == "/admin_monitor_off":
            self.db.set_state("monitoring", "0")
            return "Monitoring disabled."
        if cmd == "/admin_fetch":
            self.check_declarations(True)
            return "RSS check request processed. RSS is checked only on Hijri day 29."
        if cmd == "/admin_initcalendar":
            initialization_id = self.initialize_calendar(restart=True)
            self.run_calendar_initialization(force=True)
            return f"Calendar initialization started: {initialization_id}"
        if cmd == "/admin_retryinit":
            initialization_id = self.retry_calendar_initialization()
            self.run_calendar_initialization(force=True)
            return f"Calendar initialization resumed: {initialization_id}"
        if cmd == "/admin_cancelinit":
            return "Calendar initialization cancelled." if self.cancel_calendar_initialization() else "No initialization workflow found."
        if cmd == "/admin_initstatus":
            row = self.db.initialization_status()
            if not row:
                return "NOT_STARTED"
            return (
                f"State: {row['status']}\nAttempt: {row['attempt_number']}/{row['max_attempts']}\n"
                f"Last fetch: {row['last_attempt_at'] or 'never'}\n"
                f"Next retry: {row['next_retry_at'] or 'none'}\n"
                f"Last candidate: {row['last_candidate_post_id'] or 'none'} "
                f"(score {row['last_candidate_score'] or 0})\n"
                f"LLM: {row['llm_verification_status'] or 'not run'}\n"
                f"Anchor: {row['final_calendar_anchor'] or 'not confirmed'}\n"
                f"Failure: {row['failure_reason'] or 'none'}"
            )
        if cmd == "/admin_users":
            counts = self.db.counts()
            args = raw.split(maxsplit=1)
            users = self.db.search_users(args[1].strip() if len(args) == 2 else "", 20)
            lines = [f"Registered users: {counts['users']}", f"Announcement subscribers: {counts['announcements']}",
                     f"Daily Hijri subscribers: {counts['daily_hijri']}",
                     f"Fasting reminder subscribers: {counts['fasting_reminders']}", ""]
            for user in users:
                lines.append(
                    f"{user['user_id']} | @{user['username'] or '-'} | "
                    f"{user['display_name'] or '-'} | last: {user['last_interaction_at'] or '-'}")
            return "\n".join(lines)
        if cmd == "/admin_user":
            args = raw.split(maxsplit=1)
            if len(args) != 2:
                return "Use: /admin_user TELEGRAM_ID"
            users = self.db.search_users(args[1].strip(), 1)
            if not users:
                return "User not found."
            user = users[0]
            return (
                f"Telegram ID: {user['user_id']}\nUsername: @{user['username'] or '-'}\n"
                f"Name: {user['display_name'] or '-'}\nLanguage: {user['language_code'] or '-'}\n"
                f"Registered: {user['registered_at']}\nFirst interaction: {user['first_interaction_at']}\n"
                f"Last interaction: {user['last_interaction_at']}\n"
                f"Last command: {user['last_command'] or '-'}\n"
                f"Chat type: {user['last_known_chat_type'] or '-'}\n"
                f"Announcements: {user['announcements']}\nDaily: {user['daily_hijri']}\n"
                f"Fasting reminders: {user['fasting_reminders']}"
            )
        if cmd == "/admin_logs":
            rows = self.db.recent_events(20)
            if not rows:
                return "No structured application events recorded."
            return "\n".join(
                f"{row['created_at']} [{row['level']}] {row['component']}/{row['event_type']} "
                f"{row['result'] or '-'} {row['message'] or ''}"
                for row in rows)
        if cmd == "/admin_candidates":
            with self.db.lock:
                rows = self.db.conn.execute(
                    "SELECT post_id,title,url,published_at,score,matched,seen_at "
                    "FROM posts ORDER BY seen_at DESC LIMIT 20").fetchall()
            if not rows:
                return "No candidate posts have been stored."
            return "\n".join(
                f"{row['post_id']} score={row['score']} - {row['title'] or row['url'] or 'post'}"
                for row in rows)
        if cmd == "/admin_verifycandidate":
            args = raw.split(maxsplit=1)
            if len(args) != 2:
                return "Use: /admin_verifycandidate POST_ID"
            post_id = args[1].strip()
            with self.db.lock:
                row = self.db.conn.execute(
                    "SELECT * FROM posts WHERE post_id=?", (post_id,)).fetchone()
            if not row:
                return "Candidate post not found."
            row = dict(row)
            init_row = self.db.initialization_status()
            if not init_row:
                init_id = self.initialize_calendar(restart=True)
            else:
                init_id = init_row["initialization_id"]
            self.db.update_initialization(
                init_id, status="VERIFYING", last_candidate_post_id=post_id,
                llm_verification_status="ADMIN_REVERIFY_REQUESTED")
            self.db.log_event("INFO", "calendar", "candidate_reverification",
                              candidate_post_id=post_id, result="REQUESTED",
                              message="Administrator requested candidate re-verification.")
            return f"Re-verification requested for candidate {post_id}. Use /admin_initstatus for progress."
        if cmd == "/admin_test":
            args = raw.split(maxsplit=1)
            if len(args) == 1:
                self.telegram.send(chat, "Test message: Telegram delivery works.")
                return None
            reminder_id = args[1].strip().lower()
            reminders = load_reminders()
            reminder = reminder_by_id(reminder_id, reminders)
            if reminder is None:
                available = ", ".join(item.id for item in reminders)
                return f"Unknown reminder ID. Choose one of: {available}"
            event = f"test:{reminder_id}:{uuid.uuid4().hex}"
            if not self._send_once(
                    "worship_reminder", event, chat,
                    message(reminder_id, reminder.text),
                    recipient=f"Test delivery to chat {chat}"):
                return "Test reminder delivery failed; check the reminders dashboard."
            return None

        if cmd == "/admin_calendarhistory":
            rows = self.db.calendar_history()
            if not rows:
                return "No calendar corrections have been recorded."
            lines = ["Recent Calendar History"]
            for row in rows:
                lines.append(
                    f"{row['created_at']} - {row['previous_pair'] or 'unknown'} -> "
                    f"{row['new_pair']} (by {row['administrator_id'] or 'unknown'})"
                )
            return "\n".join(lines)

        if cmd == "/admin_setdate":
            args = raw.split(maxsplit=1)[1].strip() if " " in raw else ""
            gregorian_match = re.search(r"(20\d{2}-\d{2}-\d{2})", args)
            if not gregorian_match:
                return "Use: /admin_setdate 16 Jumada al-Thani 1448 2026-12-06"
            gregorian = gregorian_match.group(1)
            hijri_text = args[:gregorian_match.start()].strip()
            day, month, year = self._parse_hijri(hijri_text)
            payload = {
                "kind": "hijri_pair", "day": day, "month": month,
                "year": year, "gregorian": gregorian,
                "reason": "Administrator date correction",
            }
            previous = self.calendar.current()
            previous_text = (
                f"{previous['day']} {previous['month']} {previous['year']} AH"
                if previous else "not configured"
            )
            return self._pending(
                chat, payload,
                f"You are about to update the calendar:\n\nPrevious: {previous_text}\n"
                f"New: {day} {month} {year} AH / {gregorian}",
                chat,
            )

        if cmd == "/admin_sethijri":
            args = raw.split(maxsplit=1)[1].strip() if " " in raw else ""
            day, month, year = self._parse_hijri(args)
            gregorian = datetime.now(LAGOS).date().isoformat()
            payload = {
                "kind": "hijri_pair", "day": day, "month": month,
                "year": year, "gregorian": gregorian,
                "reason": "Administrator Hijri date correction",
            }
            return self._pending(
                chat, payload,
                f"New Hijri date: {day} {month} {year} AH\n"
                f"Gregorian anchor: {gregorian}",
                chat,
            )

        if cmd == "/admin_setgregorian":
            args = raw.split(maxsplit=1)[1].strip() if " " in raw else ""
            gregorian_match = re.search(r"(20\d{2}-\d{2}-\d{2})", args)
            if not gregorian_match:
                return "Use: /admin_setgregorian 2026-12-07"
            gregorian = gregorian_match.group(1)
            current = self.calendar.current()
            if not current:
                return "Configure the Hijri anchor first."
            payload = {
                "kind": "hijri_pair", "day": current["day"], "month": current["month"],
                "year": current["year"], "gregorian": gregorian,
                "reason": "Administrator Gregorian correction",
            }
            return self._pending(
                chat, payload,
                f"This changes the Gregorian anchor to {gregorian} "
                f"while retaining {current['day']} {current['month']} {current['year']} AH.",
                chat,
            )

        if cmd == "/admin_confirmmonth":
            args = raw.split(maxsplit=1)[1].strip() if " " in raw else ""
            parts = args.rsplit(" ", 1)
            if len(parts) != 2 or not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", parts[1]):
                return "Use: /admin_confirmmonth Rajab 1448 2026-12-07"
            gregorian = parts[1]
            match = re.search(r"(.+?)\s+(\d{4})$", parts[0])
            if not match:
                return "Use: /admin_confirmmonth Rajab 1448 2026-12-07"
            month = self.calendar.find_month(match.group(1).strip())
            year = int(match.group(2))
            payload = {
                "kind": "confirmed_month", "month": month,
                "year": year, "gregorian": gregorian,
                "reason": "Administrator month confirmation",
            }
            return self._pending(
                chat, payload,
                f"Confirm official month start:\n1 {month} {year} AH / {gregorian}",
                chat,
            )

        return None

    def tick(self, scheduler_only=False):
        if not scheduler_only:
            self.handle_commands()
        self.process_month_end()
        self.reminders()
        self.worship_reminders()
        self.daily_broadcasts()
        current = self.calendar.current()
        if not current or not current["valid"]:
            row = self.db.initialization_status()
            if row:
                next_retry = row["next_retry_at"]
                due = True
                if next_retry:
                    due = datetime.now(LAGOS) >= datetime.fromisoformat(next_retry)
                if row["status"] not in {"CONFIRMED", "CANCELLED", "FAILED_RETRY_LIMIT"} and (due or row["attempt_number"] == 0):
                    self.run_calendar_initialization()
            else:
                self.run_calendar_initialization()
        now = datetime.now(LAGOS)
        # An administrator may have changed this shared coordination flag.
        if now.hour >= int(os.getenv("MONITOR_START_HOUR", "22")) or self.db.get_state("monitoring", fresh=True) == "1":
            self.check_declarations()
