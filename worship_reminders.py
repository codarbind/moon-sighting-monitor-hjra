"""Configurable schedules and copy for optional worship reminders."""
from __future__ import annotations

import os
from datetime import datetime, time
from hijri_calendar import ISLAMIC_DAY_NOTIFICATION_TIME, MAGHRIB_TIME


# weekday uses Python's convention: Monday=0, Sunday=6.
REMINDERS = (
    ("subh", "prayer", time(5, 40), None,
     "Subh (Fajr) reminder\n\nBefore the fard, 2 rak'ahs Sunnah mu'akkadah are emphasized; any additional voluntary prayer is optional nawafil. May Allah fill your morning with light and barakah."),
    ("duha_early", "special", time(9, 0), None,
     "Solatul Duha reminder\n\nA gentle reminder to observe Solatul Duha if you are able. May Allah accept your voluntary worship."),
    ("duha_late", "special", time(11, 0), None,
     "Solatul Duha reminder\n\nIf you missed the earlier reminder, there is still time for Solatul Duha. May Allah make it easy for you."),
    ("zuhr", "prayer", time(13, 0), None,
     "Zuhr reminder\n\nBefore the fard, 4 rak'ahs Sunnah mu'akkadah are emphasized; 2 rak'ahs after are Sunnah mu'akkadah. Extra prayer is optional nawafil. May Allah grant us presence of heart in our salah."),
    ("asr", "prayer", time(15, 40), None,
     "Asr reminder\n\n4 rak'ahs before Asr are a recommended, non-emphasized Sunnah; there is no regular Sunnah after it. Any nawafil remain optional. May Allah help us guard our prayers."),
    ("tabaraka", "special", time(21, 10), None,
     "Surah Al-Mulk (Tabaraka) reminder\n\nTake a few moments tonight to read Surah Al-Mulk. May Allah make the Qur'an a light and protection for you."),
    ("tahajjud_plan", "special", time(21, 30), None,
     "Tahajjud reminder\n\nPrepare for Tahajjud tonight with the intention to rise and observe this blessed prayer. May Allah make it easy for you."),
    ("maghrib", "prayer", MAGHRIB_TIME, None,
     "Maghrib reminder\n\nAfter the fard, 2 rak'ahs Sunnah mu'akkadah are emphasized. Brief voluntary prayer before the fard is optional and must not delay it. May Allah accept your salah."),
    ("islamic_new_day", "daily_hijri", ISLAMIC_DAY_NOTIFICATION_TIME, None,
     "The new Islamic day has begun after Maghrib."),
    ("isha", "prayer", time(19, 40), None,
     "Isha reminder\n\n2 rak'ahs Sunnah mu'akkadah after the fard are emphasized; any further voluntary prayer is optional nawafil. End the day with remembrance, gratitude, and hope in Allah's mercy."),
    ("baqarah", "baqarah", time(20, 15), None,
     "Suratul Baqarah reminder\n\nSet aside time to read Suratul Baqarah today. May Allah fill your home with the Qur'an's blessing. https://quran.com/2"),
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
    configured = os.getenv(key)
    if configured is None or not configured.strip():
        return default
    return configured.replace("\\n", "\n")


def scheduled_reminders(local_date, timezone_info=None):
    """Yield the recurring reminder occurrences configured for a local date."""
    for reminder_id, category, at, weekday, default_message in REMINDERS:
        if weekday is not None and local_date.weekday() != weekday:
            continue
        if reminder_id == "baqarah" and local_date.toordinal() % 3:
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
