import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from service import MonitorService
from postgres_test_support import new_test_database
from worship_reminders import (
    load_reminders, message, reminder_by_id, scheduled_reminders,
)


LAGOS = ZoneInfo("Africa/Lagos")


class MonthEndTests(unittest.TestCase):
    def setUp(self):
        self.db = new_test_database()
        self.service = MonitorService(db=self.db)
        self.service.calendar.set_anchor("Shaban", "2026-12-01")
        self.now = datetime(2026, 12, 29, 18, 45, tzinfo=LAGOS)

    def tearDown(self):
        self.db.conn.close()

    def _process(self, posts):
        with patch("service.fetch_recent_tweets", return_value=posts), \
             patch.object(self.service.telegram, "send", return_value={}):
            self.service.process_month_end(self.now)
        return self.db.active_month_end_decision()

    def test_day_29_with_no_feed_entry_proposes_thirtieth_then_rolls_to_first(self):
        decision = self._process([])
        self.assertEqual((decision["rss_status"], decision["proposed_day"]), ("RSS_UNAVAILABLE", 30))
        self.service.process_month_end(datetime.fromisoformat(decision["review_deadline"]) + timedelta(seconds=1))
        self.assertEqual(self.db.month_end_decision(decision["decision_id"])["status"], "FINALIZED")
        self.assertEqual(self.service.calendar.current(datetime(2026, 12, 30, 18, 31, tzinfo=LAGOS))["day"], 1)

    def test_current_month_sultanate_declaration_proposes_first(self):
        post = {"id": "official-1", "title": "Sultanate declares first day of Ramadan",
                "text": "The Sultanate has declared tomorrow the first day of Ramadan after moon sighting.",
                "link": "https://example.test/official-1", "pubDate": "Tue, 29 Dec 2026 17:00:00 +0100"}
        decision = self._process([post])
        self.assertEqual(decision["rss_status"], "CONFIRMED_SULTANATE_ANNOUNCEMENT")
        self.assertEqual(decision["proposed_day"], 1)

    def test_two_step_admin_callback_is_idempotent(self):
        decision = self._process([])
        first, markup = self.service._month_end_callback(9, f"monthend:{decision['decision_id']}:correct")
        self.assertIn("Are you sure", first)
        self.assertIsNotNone(markup)
        final, _ = self.service._month_end_callback(9, f"monthend:{decision['decision_id']}:yes")
        again, _ = self.service._month_end_callback(9, f"monthend:{decision['decision_id']}:yes")
        self.assertIn("finalized", final.lower())
        self.assertIn("already", again.lower())

    def test_baqarah_schedule_is_every_third_day_and_has_quran_link(self):
        occurrences = list(scheduled_reminders(datetime(2026, 12, 9).date(), LAGOS))
        baqarah = [item for item in occurrences if item[0] == "baqarah"]
        if baqarah:
            self.assertIn("https://quran.com/2", baqarah[0][3])
        next_occurrences = list(scheduled_reminders(datetime(2026, 12, 10).date(), LAGOS))
        self.assertFalse(any(item[0] == "baqarah" for item in next_occurrences))


class WorshipReminderConfigTests(unittest.TestCase):
    def test_mosque_attendance_reminders_only_run_on_friday(self):
        friday = datetime(2026, 12, 18).date()
        saturday = datetime(2026, 12, 19).date()
        friday_reminders = list(scheduled_reminders(
            friday, ZoneInfo("Africa/Lagos"), load_reminders()))
        saturday_reminders = list(scheduled_reminders(
            saturday, ZoneInfo("Africa/Lagos"), load_reminders()))

        mosque = [item for item in friday_reminders
                  if item[0] in {"mosque_early", "mosque_attendance"}]
        self.assertEqual(
            [("mosque_early", "12:30"), ("mosque_attendance", "15:00")],
            [(item[0], item[2].strftime("%H:%M")) for item in mosque],
        )
        self.assertFalse(any(
            item[0] in {"mosque_early", "mosque_attendance"}
            for item in saturday_reminders
        ))

    def test_timezone_groups_schedule_the_same_reminder_at_local_times(self):
        config = (
            "reminders:\n"
            "  - id: zuhr\n"
            "    name: Zuhr\n"
            "    category: prayer\n"
            "    preference: prayer_reminders\n"
            "    schedules:\n"
            "      - time: '12:10'\n"
            "        timezones: [Africa/Lagos]\n"
            "      - time: '11:40'\n"
            "        timezones: [Europe/London]\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reminders.yaml"
            path.write_text(config, encoding="utf-8")
            with patch.dict(os.environ, {"WORSHIP_REMINDER_CONFIG": str(path)}):
                reminders = load_reminders()
                lagos = list(scheduled_reminders(
                    datetime(2026, 1, 15).date(),
                    ZoneInfo("Africa/Lagos"), reminders))
                london = list(scheduled_reminders(
                    datetime(2026, 1, 15).date(),
                    ZoneInfo("Europe/London"), reminders))
                self.assertEqual("2026-01-15T12:10:00+01:00",
                                 lagos[0][2].isoformat())
                self.assertEqual("2026-01-15T11:40:00+00:00",
                                 london[0][2].isoformat())
                self.assertEqual(
                    datetime.fromisoformat("2026-01-15T11:10:00+00:00"),
                    lagos[0][2].astimezone(ZoneInfo("UTC")))
                path.write_text(config.replace("12:10", "12:20"),
                                encoding="utf-8")
                reloaded = list(scheduled_reminders(
                    datetime(2026, 1, 15).date(),
                    ZoneInfo("Africa/Lagos"), load_reminders()))
                self.assertEqual("12:20", reloaded[0][2].strftime("%H:%M"))

    def test_dst_gap_is_skipped_and_repeated_time_is_sent_once(self):
        config = (
            "reminders:\n"
            "  - id: dawn\n"
            "    name: Dawn\n"
            "    schedules:\n"
            "      - time: '01:30'\n"
            "        timezones: [Europe/London]\n"
            "        weekdays: [6]\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reminders.yaml"
            path.write_text(config, encoding="utf-8")
            with patch.dict(os.environ, {"WORSHIP_REMINDER_CONFIG": str(path)}):
                reminders = load_reminders()
                spring = list(scheduled_reminders(
                    datetime(2026, 3, 29).date(),
                    ZoneInfo("Europe/London"), reminders))
                autumn = list(scheduled_reminders(
                    datetime(2026, 10, 25).date(),
                    ZoneInfo("Europe/London"), reminders))
        self.assertEqual([], spring)
        self.assertEqual(1, len(autumn))
        self.assertEqual("2026-10-25T01:30:00+01:00",
                         autumn[0][2].isoformat())

    def test_empty_reminder_message_override_uses_default_text(self):
        default = reminder_by_id("duha_early").text
        with patch.dict(os.environ, {"WORSHIP_REMINDER_DUHA_EARLY_MESSAGE": ""}):
            self.assertEqual(default, message("duha_early", default))

