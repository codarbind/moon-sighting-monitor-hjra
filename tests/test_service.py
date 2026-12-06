import unittest
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from hijri_calendar import HijriCalendar
from moon_months import get_next_month
from moon_scoring import score_tweet
from storage import Database
from web import make_handler
from service import MonitorService
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler

class Tests(unittest.TestCase):
 def setUp(self): self.db=Database(":memory:")
 def tearDown(self):self.db.conn.close()
 def test_alias_and_scoring(self):
  nxt=get_next_month("Shaban");self.assertEqual(nxt["name"],"Ramadan")
  r=score_tweet({"text":"The Sultan has declared tomorrow the first day of Ramadan after moon sighting."},nxt)
  self.assertTrue(r["eligible"]);self.assertGreaterEqual(r["score"],25)
 def test_required_terms(self):self.assertFalse(score_tweet({"text":"Is tomorrow Ramadan?"},get_next_month("Shaban"))["eligible"])
 def test_day_29_and_anchor(self):
  c=HijriCalendar(self.db);c.set_anchor("Shaban","2026-02-17")
  d=c.current(datetime(2026,3,17,tzinfo=ZoneInfo("Africa/Lagos")));self.assertEqual(d["day"],29)
 def test_delivery_is_idempotent(self):self.assertTrue(self.db.claim_delivery("reminder","x",7));self.assertFalse(self.db.claim_delivery("reminder","x",7))
 def test_opt_preferences(self):
  self.db.upsert_user(1,2);self.db.set_user(1,"announcements",1);self.assertEqual(len(self.db.subscribers("announcement")),1);self.db.set_user(1,"announcements",0);self.assertEqual(len(self.db.subscribers("announcement")),0)
 def test_duplicate_webhook_update(self):
  self.assertTrue(self.db.claim_update(123))
  self.assertFalse(self.db.claim_update(123))
 def test_service_handles_message_and_duplicate(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
   update={"update_id":501,"message":{"text":"/subscribe","chat":{"id":10},"from":{"id":20}}}
   self.assertTrue(service.handle_webhook_update(update))
   self.assertFalse(service.handle_webhook_update(update))
   send.assert_called_once()
  self.assertEqual(self.db.user(10)["announcements"],1)
if __name__=="__main__":unittest.main()
