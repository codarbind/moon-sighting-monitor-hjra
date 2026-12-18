"""Loadable, timezone-aware schedules for worship reminders."""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from functools import lru_cache
from pathlib import Path
from typing import Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

LOG = logging.getLogger(__name__)
DEFAULT_CONFIG_PATH = Path(__file__).with_name("reminders.yaml")

PREFERENCE_BY_CATEGORY = {
    "prayer": "prayer_reminders",
    "special": "duha_tahajjud_reminders",
    "fasting": "sunnah_fasting_reminders",
    "khaf_thursday": "khaf_thursday_reminders",
    "khaf_friday": "khaf_friday_reminders",
    "baqarah": "baqarah_reminders",
    "daily_hijri": "daily_hijri",
}
VALID_PREFERENCES = set(PREFERENCE_BY_CATEGORY.values())


@dataclass(frozen=True)
class ReminderSchedule:
    at: time
    timezones: Tuple[str, ...]
    weekdays: Optional[Tuple[int, ...]] = None


@dataclass(frozen=True)
class Reminder:
    id: str
    name: str
    category: str
    text: str
    schedules: Tuple[ReminderSchedule, ...]
    preference: Optional[str]
    confirmable: bool = False
    attendance_prompt: bool = False
    every_n_days: Optional[int] = None
    interval_anchor: Optional[date] = None
    cutoff_after: Optional[str] = None


@lru_cache(maxsize=8)
def _parse_config(path: str, content: bytes) -> Tuple[Reminder, ...]:
    try:
        document = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid reminder YAML in {path}: {exc}") from exc
    if not isinstance(document, dict) or not isinstance(document.get("reminders"), list):
        raise ValueError(f"{path} must contain a top-level 'reminders' list")

    reminders = []
    seen_ids = set()
    for index, value in enumerate(document["reminders"]):
        where = f"{path}: reminders[{index}]"
        if not isinstance(value, dict):
            raise ValueError(f"{where} must be a mapping")
        name = value.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{where}.name must be a non-empty string")
        reminder_id = value.get("id")
        if reminder_id is None:
            reminder_id = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
        if not isinstance(reminder_id, str) or not re.fullmatch(
                r"[a-z0-9][a-z0-9_-]*", reminder_id):
            raise ValueError(f"{where}.id must contain lowercase letters, digits, '_' or '-'")
        if reminder_id in seen_ids:
            raise ValueError(f"{where}.id duplicates reminder '{reminder_id}'")
        seen_ids.add(reminder_id)

        category = value.get("category", "special")
        if not isinstance(category, str) or not category.strip():
            raise ValueError(f"{where}.category must be a non-empty string")
        text = value.get("message", name)
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{where}.message must be a non-empty string")
        preference = value.get("preference", PREFERENCE_BY_CATEGORY.get(category))
        if (preference is not None
                and (not isinstance(preference, str)
                     or preference not in VALID_PREFERENCES)):
            raise ValueError(
                f"{where}.preference must be one of {sorted(VALID_PREFERENCES)}")

        raw_schedules = value.get("schedules")
        if not isinstance(raw_schedules, list):
            raise ValueError(f"{where}.schedules must be a list")
        schedules = []
        seen_occurrences = {}
        for schedule_index, raw_schedule in enumerate(raw_schedules):
            schedule_where = f"{where}.schedules[{schedule_index}]"
            if not isinstance(raw_schedule, dict):
                raise ValueError(f"{schedule_where} must be a mapping")
            raw_time = raw_schedule.get("time")
            if not isinstance(raw_time, str) or not re.fullmatch(
                    r"(?:[01]\d|2[0-3]):[0-5]\d", raw_time):
                raise ValueError(f"{schedule_where}.time must use HH:MM 24-hour format")
            at = time.fromisoformat(raw_time)

            raw_timezones = raw_schedule.get("timezones")
            if not isinstance(raw_timezones, list) or not raw_timezones:
                raise ValueError(f"{schedule_where}.timezones must be a non-empty list")
            if any(not isinstance(zone, str) or not zone.strip()
                   for zone in raw_timezones):
                raise ValueError(f"{schedule_where}.timezones must contain IANA names")
            if len(set(raw_timezones)) != len(raw_timezones):
                raise ValueError(f"{schedule_where}.timezones contains duplicates")
            for zone_name in raw_timezones:
                try:
                    ZoneInfo(zone_name)
                except (ZoneInfoNotFoundError, ValueError) as exc:
                    raise ValueError(
                        f"{schedule_where} has unknown IANA timezone {zone_name!r}") from exc

            raw_weekdays = raw_schedule.get("weekdays")
            weekdays = None
            if raw_weekdays is not None:
                if (not isinstance(raw_weekdays, list)
                        or any(type(day) is not int or day < 0 or day > 6
                               for day in raw_weekdays)
                        or not raw_weekdays):
                    raise ValueError(
                        f"{schedule_where}.weekdays must be integers from 0 to 6")
                weekdays = tuple(sorted(set(raw_weekdays)))
            for zone_name in raw_timezones:
                occurrence = (at, zone_name)
                previous_days = seen_occurrences.setdefault(occurrence, [])
                if any(
                        weekdays is None or previous is None
                        or set(weekdays).intersection(previous)
                        for previous in previous_days):
                    raise ValueError(
                        f"{schedule_where} overlaps a time/timezone occurrence")
                previous_days.append(weekdays)
            schedules.append(ReminderSchedule(
                at=at, timezones=tuple(raw_timezones), weekdays=weekdays))

        interval = value.get("every_n_days")
        anchor = value.get("interval_anchor")
        if interval is not None:
            if type(interval) is not int or interval < 1:
                raise ValueError(f"{where}.every_n_days must be a positive integer")
            if anchor is None:
                anchor = "0001-01-01"
            if not isinstance(anchor, date):
                try:
                    anchor = date.fromisoformat(anchor)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"{where}.interval_anchor must be an ISO date") from exc
            elif isinstance(anchor, datetime):
                anchor = anchor.date()
        elif anchor is not None:
            raise ValueError(f"{where}.interval_anchor requires every_n_days")

        cutoff_after = value.get("cutoff_after")
        if cutoff_after is not None and not isinstance(cutoff_after, str):
            raise ValueError(f"{where}.cutoff_after must be a reminder id")
        confirmable = value.get("confirmable", False)
        if type(confirmable) is not bool:
            raise ValueError(f"{where}.confirmable must be true or false")
        attendance_prompt = value.get("attendance_prompt", False)
        if type(attendance_prompt) is not bool:
            raise ValueError(f"{where}.attendance_prompt must be true or false")
        reminders.append(Reminder(
            id=reminder_id,
            name=name.strip(),
            category=category.strip(),
            text=text,
            schedules=tuple(schedules),
            preference=preference,
            confirmable=confirmable,
            attendance_prompt=attendance_prompt,
            every_n_days=interval,
            interval_anchor=anchor,
            cutoff_after=cutoff_after,
        ))

    by_id = {reminder.id: reminder for reminder in reminders}
    for reminder in reminders:
        if reminder.cutoff_after and reminder.cutoff_after not in by_id:
            raise ValueError(
                f"Reminder {reminder.id!r} has unknown cutoff_after "
                f"{reminder.cutoff_after!r}")
    return tuple(reminders)


def load_reminders() -> Tuple[Reminder, ...]:
    """Read the administrator-managed configuration, reloading when it changes."""
    configured_path = Path(os.getenv("WORSHIP_REMINDER_CONFIG", str(DEFAULT_CONFIG_PATH)))
    if not configured_path.is_absolute():
        configured_path = DEFAULT_CONFIG_PATH.parent / configured_path
    path = configured_path.resolve()
    return _parse_config(str(path), path.read_bytes())


def reminder_by_id(reminder_id: str, reminders=None) -> Optional[Reminder]:
    reminders = load_reminders() if reminders is None else reminders
    return next(
        (reminder for reminder in reminders
         if reminder.id == reminder_id),
        None,
    )


def message(reminder_id: str, default: str) -> str:
    """Allow deployment-specific wording without changing the schedule file."""
    key = "WORSHIP_REMINDER_" + reminder_id.upper() + "_MESSAGE"
    configured = os.getenv(key)
    if configured is None or not configured.strip():
        return default
    return configured.replace("\\n", "\n")


def _valid_local_occurrence(local_date: date, at: time, zone_name: str):
    zone = ZoneInfo(zone_name)
    wall_time = datetime.combine(local_date, at)
    scheduled = wall_time.replace(tzinfo=zone, fold=0)
    round_trip = scheduled.astimezone(timezone.utc).astimezone(zone)
    if round_trip.replace(tzinfo=None) != wall_time:
        LOG.warning(
            "Skipping reminder occurrence at nonexistent local time %s %s",
            wall_time.isoformat(), zone_name)
        return None
    return scheduled


def _matches_date(reminder: Reminder, local_date: date) -> bool:
    if reminder.every_n_days is not None:
        elapsed_days = (local_date - reminder.interval_anchor).days
        if elapsed_days < 0 or elapsed_days % reminder.every_n_days:
            return False
    return True


def scheduled_reminders(local_date, timezone_info, reminders=None):
    """Yield matching reminder occurrences for one date and recipient timezone."""
    zone_name = getattr(timezone_info, "key", None)
    if not zone_name:
        raise ValueError("A named IANA timezone is required to schedule reminders")
    reminders = load_reminders() if reminders is None else reminders
    for reminder in reminders:
        if not _matches_date(reminder, local_date):
            continue
        for schedule in reminder.schedules:
            if zone_name not in schedule.timezones:
                continue
            if schedule.weekdays is not None and local_date.weekday() not in schedule.weekdays:
                continue
            scheduled = _valid_local_occurrence(local_date, schedule.at, zone_name)
            if scheduled is not None:
                yield (
                    reminder.id,
                    reminder.category,
                    scheduled,
                    message(reminder.id, reminder.text),
                )


def due_reminders(local_now: datetime, grace_seconds: int, reminders=None):
    """Yield occurrences due within grace, measured on the UTC timeline."""
    reminders = tuple(load_reminders() if reminders is None else reminders)
    occurrences = list(scheduled_reminders(
        local_now.date(), local_now.tzinfo, reminders))
    by_id = {reminder.id: reminder for reminder in reminders}
    utc_now = local_now.astimezone(timezone.utc)
    for reminder_id, category, scheduled, text in occurrences:
        reminder = by_id[reminder_id]
        if reminder.cutoff_after:
            cutoff_times = [
                target_time.astimezone(timezone.utc)
                for target_id, _, target_time, _ in occurrences
                if target_id == reminder.cutoff_after
            ]
            if cutoff_times and utc_now >= min(cutoff_times):
                continue
        elapsed = (utc_now - scheduled.astimezone(timezone.utc)).total_seconds()
        if 0 <= elapsed <= grace_seconds:
            yield reminder_id, category, scheduled, text
