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
 def test_date_and_daily_preferences(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  service.calendar.set_anchor("Shaban","2026-02-17")
  self.assertIn("Shaban",service.command(10,"/date",False))
  service.command(10,"/daily_on",False)
  self.assertEqual(self.db.user(10)["daily_hijri"],1)
 def test_admin_calendar_confirmation(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  os.environ["TELEGRAM_ADMIN_IDS"]="20"
  service=MonitorService(db=self.db)
  pending=service.command(10,"/admin_sethijri 17 Rajab 1448",True)
  self.assertIn("confirm",pending.lower())
  confirmed=service.command(10,"/admin_confirm",True)
  self.assertEqual(confirmed,"Calendar change confirmed and saved.")
  current=service.calendar.current()
  self.assertEqual(current["month"],"Rajab")
 def test_admin_manual(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  manual=service.command(10,"/admin_help",True)
  self.assertIn("Administrator Manual",manual)
  self.assertIn("/admin_setdate",manual)
  self.assertIn("/admin_confirm",manual)
  combined_help=service.command(10,"/help",True)
  self.assertIn("Administrator Manual",combined_help)

 def test_user_profile_registration_and_update(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  update={"update_id":901,"message":{"text":"hello","chat":{"id":10,"type":"private"},
   "from":{"id":20,"username":"old_name","first_name":"Old","language_code":"en","is_bot":False}}}
  self.assertTrue(service.handle_webhook_update(update))
  update["update_id"]=902
  update["message"]["text"]="hello again"
  update["message"]["from"]["username"]="new_name"
  update["message"]["from"]["first_name"]="New"
  self.assertTrue(service.handle_webhook_update(update))
  user=self.db.user(10)
  self.assertEqual(user["user_id"],20)
  self.assertEqual(user["username"],"new_name")
  self.assertEqual(user["first_name"],"New")

 def test_no_anchor_date_query_is_safe_and_initialization_persists(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  os.environ["CALENDAR_AUTO_INITIALIZE"]="true"
  service=MonitorService(db=self.db)
  response=service.command(10,"/date",False)
  self.assertIn("currently being verified",response)
  row=self.db.initialization_status()
  self.assertIsNotNone(row)
  same=service.initialize_calendar()
  self.assertEqual(same,row["initialization_id"])

 def test_retry_limit_is_exact_and_cancellation_persists(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  os.environ["CALENDAR_AUTO_INITIALIZE"]="true"
  os.environ["CALENDAR_INIT_MAX_RETRIES"]="3"
  service=MonitorService(db=self.db)
  row_id=service.initialize_calendar(restart=True)
  row=self.db.initialization_status()
  self.assertEqual(row["max_attempts"],3)
  self.assertTrue(service.cancel_calendar_initialization())
  row=self.db.initialization_status()
  self.assertEqual(row["status"],"CANCELLED")

 def test_worship_reminders_respect_schedule_preferences_and_idempotency(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  self.db.upsert_user(10,20)
  for field in ("worship_reminders","sunnah_fasting_reminders","prayer_reminders","duha_tahajjud_reminders"):
   self.db.set_user(10,field,1)
  # 2026-12-06 is Sunday; 18:01 UTC is 19:01 in Africa/Lagos.
  now=datetime(2026,12,6,18,1,tzinfo=ZoneInfo("UTC"))
  with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
   service.worship_reminders(now)
   service.worship_reminders(now)
  self.assertEqual(send.call_count,1)
  self.assertIn("Tomorrow is Monday",send.call_args.args[1])
  self.db.set_user(10,"sunnah_fasting_reminders",0)
  with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
   service.worship_reminders(datetime(2026,12,9,18,1,tzinfo=ZoneInfo("UTC")))
  self.assertEqual(send.call_count,0)

 def test_worship_reminders_use_user_timezone_and_retry_failures(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  self.db.upsert_user(11,21)
  self.db.set_user(11,"worship_reminders",1)
  self.db.set_user(11,"prayer_reminders",1)
  self.db.set_user(11,"timezone","America/New_York")
  # 13:01 in New York (EST) is 18:01 UTC on this date.
  now=datetime(2026,12,7,18,1,tzinfo=ZoneInfo("UTC"))
  with patch.object(service.telegram,"send",side_effect=[RuntimeError("network"),{"ok":True}]) as send:
   service.worship_reminders(now)
   service.worship_reminders(now)
  self.assertEqual(send.call_count,2)
  self.assertTrue(self.db.claim_delivery("worship_reminder","zuhr:2026-12-07:America/New_York",11) is False)

 def test_worship_commands_and_timezone_validation(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  self.assertIn("not recognised",service.command(55,"/timezone nowhere",False))
  self.assertIn("saved",service.command(55,"/timezone Europe/London",False))
  self.assertIn("enabled",service.command(55,"/prayer_on",False))
  user=self.db.user(55)
  self.assertEqual(user["timezone"],"Europe/London")
  self.assertEqual(user["worship_reminders"],1)
  self.assertEqual(user["prayer_reminders"],1)
if __name__=="__main__":unittest.main()
