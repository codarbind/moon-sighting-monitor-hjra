"""Configurable schedules and copy for optional worship reminders."""
from __future__ import annotations

import os
from datetime import datetime, time
from hijri_calendar import ISLAMIC_DAY_NOTIFICATION_TIME, MAGHRIB_TIME


# weekday uses Python's convention: Monday=0, Sunday=6.
REMINDERS = (
    ("subh", "prayer", time(5, 40), None,
     "Subh (Fajr) reminder\n\nPrepare for Subh prayer with calmness and make time for its Sunnah. May Allah fill your morning with light and barakah."),
    ("duha_early", "special", time(9, 0), None,
     "Solatul Duha reminder\n\nA gentle reminder to observe Solatul Duha if you are able. May Allah accept your voluntary worship."),
    ("duha_late", "special", time(11, 0), None,
     "Solatul Duha reminder\n\nIf you missed the earlier reminder, there is still time for Solatul Duha. May Allah make it easy for you."),
    ("zuhr", "prayer", time(13, 0), None,
     "Zuhr reminder\n\nPrepare early for Zuhr prayer and its Nawafil. May Allah grant us presence of heart in our salah."),
    ("asr", "prayer", time(15, 40), None,
     "Asr reminder\n\nPrepare early for Asr prayer. May Allah help us guard our prayers at their proper times."),
    ("tabaraka", "special", time(21, 10), None,
     "Surah Al-Mulk (Tabaraka) reminder\n\nTake a few moments tonight to read Surah Al-Mulk. May Allah make the Qur'an a light and protection for you."),
    ("tahajjud_plan", "special", time(21, 30), None,
     "Tahajjud reminder\n\nPrepare for Tahajjud tonight with the intention to rise and observe this blessed prayer. May Allah make it easy for you."),
    ("maghrib", "prayer", MAGHRIB_TIME, None,
     "Maghrib reminder\n\nMaghrib is approaching. Prepare to meet the prayer on time. May Allah accept your salah."),
    ("islamic_new_day", "daily_hijri", ISLAMIC_DAY_NOTIFICATION_TIME, None,
     "The new Islamic day has begun after Maghrib."),
    ("isha", "prayer", time(19, 40), None,
     "Isha reminder\n\nPrepare for Isha prayer. End the day with remembrance, gratitude, and hope in Allah's mercy."),
    ("monday_fast", "fasting", time(19, 0), 6,
     "Sunnah fasting reminder\n\nTomorrow is Monday. If you intend to observe the voluntary fast, renew your intention and prepare for suhoor. May Allah accept it from you."),
    ("thursday_fast", "fasting", time(19, 0), 2,
     "Sunnah fasting reminder\n\nTomorrow is Thursday. If you intend to observe the voluntary fast, renew your intention and prepare for suhoor. May Allah accept it from you."),
    ("khaf_thursday", "khaf_thursday", time(19, 30), 3,
     "A gentle reminder to read Surah Al-Kahf (Khaf) in preparation for Friday."),
    ("khaf_friday", "khaf_friday", time(17, 20), 4,
     "A gentle reminder to read Surah Al-Kahf (Khaf) today."),
)
REMINDER_CUTOFFS = {"tabaraka": "tahajjud_plan"}


def message(reminder_id: str, default: str) -> str:
    """Allow deployment-specific wording without changing application code."""
    key = "WORSHIP_REMINDER_" + reminder_id.upper() + "_MESSAGE"
    return os.getenv(key, default).replace("\\n", "\n")


def scheduled_reminders(local_date, timezone_info=None):
    """Yield the recurring reminder occurrences configured for a local date."""
    for reminder_id, category, at, weekday, default_message in REMINDERS:
        if weekday is not None and local_date.weekday() != weekday:
            continue
        scheduled = datetime.combine(local_date, at)
        if timezone_info is not None:
            scheduled = scheduled.replace(tzinfo=timezone_info)
        yield reminder_id, category, scheduled, message(reminder_id, default_message)


def due_reminders(local_now: datetime, grace_seconds: int):
    """Yield reminders whose local scheduled time is within the delivery grace period."""
    for reminder_id, category, scheduled, text in scheduled_reminders(
            local_now.date(), local_now.tzinfo):
        cutoff_id = REMINDER_CUTOFFS.get(reminder_id)
        if cutoff_id:
            cutoff_time = next(
                scheduled_time for candidate_id, _, scheduled_time, _, _ in REMINDERS
                if candidate_id == cutoff_id)
            if local_now.time().replace(tzinfo=None) >= cutoff_time:
                continue
        elapsed = (local_now - scheduled).total_seconds()
        if 0 <= elapsed <= grace_seconds:
            yield reminder_id, category, text
