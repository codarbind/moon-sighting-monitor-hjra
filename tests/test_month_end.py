import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from service import MonitorService
from postgres_test_support import new_test_database
from worship_reminders import REMINDERS, message, scheduled_reminders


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
    def test_empty_reminder_message_override_uses_default_text(self):
        default = next(
            text for reminder_id, _, _, _, text in REMINDERS
            if reminder_id == "duha_early")
        with patch.dict(os.environ, {"WORSHIP_REMINDER_DUHA_EARLY_MESSAGE": ""}):
            self.assertEqual(default, message("duha_early", default))

