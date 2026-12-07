"""Configurable schedules and copy for optional worship reminders."""
from __future__ import annotations

import os
from datetime import datetime, time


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
    ("tahajjud_plan", "special", time(16, 0), None,
     "Tahajjud reminder\n\nPlan gently for Tahajjud tonight: rest with intention and ask Allah for the strength to rise in the last part of the night."),
    ("maghrib", "prayer", time(18, 30), None,
     "Maghrib reminder\n\nMaghrib is approaching. Prepare to meet the prayer on time. May Allah accept your salah."),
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


def message(reminder_id: str, default: str) -> str:
    """Allow deployment-specific wording without changing application code."""
    key = "WORSHIP_REMINDER_" + reminder_id.upper() + "_MESSAGE"
    return os.getenv(key, default).replace("\\n", "\n")


def due_reminders(local_now: datetime, grace_seconds: int):
    """Yield reminders whose local scheduled time is within the delivery grace period."""
    for reminder_id, category, at, weekday, default_message in REMINDERS:
        if weekday is not None and local_now.weekday() != weekday:
            continue
        scheduled = local_now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
        elapsed = (local_now - scheduled).total_seconds()
        if 0 <= elapsed <= grace_seconds:
            yield reminder_id, category, message(reminder_id, default_message)
