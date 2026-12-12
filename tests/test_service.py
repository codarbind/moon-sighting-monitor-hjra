import unittest
import os
import base64
import json
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from hijri_calendar import HijriCalendar
from moon_months import get_next_month
from moon_scoring import score_tweet
from storage import Database
from web import ApplicationServer, make_handler
from service import MonitorService
from postgres_database import _PostgresConnection
from telegram_api import Telegram
from worship_reminders import due_reminders
from scheduler import run_all, run_job
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler

class Tests(unittest.TestCase):
 def setUp(self): self.db=Database(":memory:")
 def tearDown(self):self.db.conn.close()
 def test_alias_and_scoring(self):
  nxt=get_next_month("Shaban");self.assertEqual(nxt["name"],"Ramadan")
  r=score_tweet({"text":"The Sultan has declared tomorrow the first day of Ramadan after moon sighting."},nxt)
  self.assertTrue(r["eligible"]);self.assertGreaterEqual(r["score"],25)

 def test_state_cache_queries_once_then_returns_cached_value(self):
  queries=[]
  self.db.conn.set_trace_callback(queries.append)
  self.db.set_state("hijri_month","Shaban")
  # Simulate the first lookup in a newly started process without relying on a
  # filesystem database in this restricted test environment.
  self.db.invalidate_state_cache("hijri_month")
  self.assertEqual(self.db.get_state("hijri_month"),"Shaban")
  self.assertEqual(self.db.get_state("hijri_month"),"Shaban")
  self.assertEqual(sum("SELECT value FROM state" in q for q in queries),1)

 def test_state_cache_updates_deletes_and_caches_missing_keys(self):
  queries=[];self.db.conn.set_trace_callback(queries.append)
  self.assertIsNone(self.db.get_state("does_not_exist"))
  self.assertIsNone(self.db.get_state("does_not_exist"))
  self.assertEqual(sum("SELECT value FROM state" in q for q in queries),1)
  self.db.set_state("state_key","old")
  self.assertEqual(self.db.get_state("state_key"),"old")
  self.db.set_state("state_key","new")
  self.assertEqual(self.db.get_state("state_key"),"new")
  self.db.delete_state("state_key")
  self.assertIsNone(self.db.get_state("state_key"))
  self.assertGreaterEqual(self.db.state_cache_stats()["invalidations"],1)

 def test_state_cache_fresh_read_bypasses_cache_and_updates_it(self):
  self.db.set_state("hijri_month","Shaban")
  self.assertEqual(self.db.get_state("hijri_month"),"Shaban")
  # Simulate an external writer without updating this instance's cache.
  with self.db.conn:
   self.db.conn.execute("UPDATE state SET value='Ramadan' WHERE key='hijri_month'")
  self.assertEqual(self.db.get_state("hijri_month"),"Shaban")
  self.assertEqual(self.db.get_state("hijri_month",fresh=True),"Ramadan")
  self.assertEqual(self.db.get_state("hijri_month"),"Ramadan")
  self.assertEqual(self.db.state_cache_stats()["fresh_reads"],1)

 def test_state_cache_is_thread_safe_for_a_cold_key(self):
  self.db.set_state("hijri_year","1448")
  self.db.invalidate_state_cache("hijri_year")
  results=[];threads=[]
  for _ in range(12):
   thread=threading.Thread(target=lambda: results.append(self.db.get_state("hijri_year")))
   threads.append(thread);thread.start()
  for thread in threads:thread.join()
  self.assertEqual(results,["1448"]*12)
  self.assertEqual(self.db.state_cache_stats()["queries"],1)

 def test_calendar_reads_do_not_repeat_state_queries_on_each_tick(self):
  calendar=HijriCalendar(self.db)
  calendar.set_anchor("Shaban","2026-12-06")
  self.db.set_state("hijri_year","1447")
  self.db.invalidate_state_cache()
  queries=[];self.db.conn.set_trace_callback(queries.append)
  now=datetime(2026,12,6,12,tzinfo=ZoneInfo("Africa/Lagos"))
  calendar.current(now)
  first=sum("SELECT value FROM state" in q for q in queries)
  calendar.current(now + timedelta(minutes=1))
  self.assertEqual(first,6)
  self.assertEqual(sum("SELECT value FROM state" in q for q in queries),6)

 def test_fresh_state_read_raises_when_database_is_unavailable(self):
  database=Database(":memory:")
  database.set_state("hijri_month","Shaban")
  database.conn.close()
  with self.assertRaises(sqlite3.ProgrammingError):
   database.get_state("hijri_month",fresh=True)
 def test_required_terms(self):self.assertFalse(score_tweet({"text":"Is tomorrow Ramadan?"},get_next_month("Shaban"))["eligible"])
 def test_day_29_and_anchor(self):
  c=HijriCalendar(self.db);c.set_anchor("Shaban","2026-02-17")
  d=c.current(datetime(2026,3,17,tzinfo=ZoneInfo("Africa/Lagos")));self.assertEqual(d["day"],29)
 def test_hijri_date_changes_at_maghrib_and_not_midnight(self):
  calendar=HijriCalendar(self.db);calendar.set_anchor("Shaban","2026-12-06")
  timezone=ZoneInfo("Africa/Lagos")
  before=calendar.current(datetime(2026,12,6,18,29,tzinfo=timezone),timezone)
  after=calendar.current(datetime(2026,12,6,18,30,tzinfo=timezone),timezone)
  midnight=calendar.current(datetime(2026,12,7,0,1,tzinfo=timezone),timezone)
  next_maghrib=calendar.current(datetime(2026,12,7,18,30,tzinfo=timezone),timezone)
  self.assertEqual((before["day"],before["today"]),(1,"2026-12-06"))
  self.assertEqual((after["day"],after["today"]),(2,"2026-12-07"))
  self.assertEqual((midnight["day"],midnight["today"]),(2,"2026-12-07"))
  self.assertEqual((next_maghrib["day"],next_maghrib["today"]),(3,"2026-12-08"))
 def test_day_29_declaration_window_survives_maghrib_transition(self):
  service=MonitorService(db=self.db)
  service.calendar.set_anchor("Shaban","2026-12-01")
  after_maghrib=datetime(2026,12,29,22,0,tzinfo=ZoneInfo("Africa/Lagos"))
  self.assertEqual(service.calendar.current(after_maghrib)["day"],30)
  self.assertEqual(service._declaration_calendar_date(after_maghrib)["day"],29)
 def test_delivery_is_idempotent(self):self.assertTrue(self.db.claim_delivery("reminder","x",7));self.assertFalse(self.db.claim_delivery("reminder","x",7))
 def test_scheduler_lease_prevents_duplicate_and_recovers_after_expiry(self):
  now="2026-12-10T10:00:00+00:00"
  self.assertTrue(self.db.claim_scheduler_lock("notifications","first","2026-12-10T10:05:00+00:00",now))
  self.assertFalse(self.db.claim_scheduler_lock("notifications","second","2026-12-10T10:06:00+00:00",now))
  self.assertTrue(self.db.claim_scheduler_lock("notifications","second","2026-12-10T10:06:00+00:00","2026-12-10T10:05:01+00:00"))
 def test_scheduler_job_isolated_and_idempotent_paths_are_called(self):
  class FakeService:
   def __init__(self,db):self.db=db;self.calls=[]
   def reminders(self,now):self.calls.append("reminders")
   def worship_reminders(self,now):self.calls.append("worship")
   def daily_broadcasts_at(self,now):self.calls.append("daily")
  service=FakeService(self.db)
  now=datetime(2026,12,10,10,tzinfo=ZoneInfo("UTC"))
  self.assertTrue(run_job(service,"notifications",now))
  self.assertEqual(service.calls,["reminders","worship","daily"])
  service.reminders=lambda now: (_ for _ in ()).throw(RuntimeError("reminder failure"))
  self.assertTrue(run_job(service,"notifications",now))
  self.assertIn("worship",service.calls[3:])
  # run_all continues after an unrelated job failure.
  service.process_month_end=lambda now: (_ for _ in ()).throw(RuntimeError("boom"))
  service._sync_daily_notification_schedule=lambda now: None
  service.run_calendar_initialization=lambda: None
  service.check_declarations=lambda: None
  results=run_all(service,now)
  self.assertIsNone(results["month-end"])
  self.assertIn("notifications",results)
 def test_opt_preferences(self):
  self.db.upsert_user(1,2);self.db.set_user(1,"announcements",1);self.assertEqual(len(self.db.subscribers("announcement")),1);self.db.set_user(1,"announcements",0);self.assertEqual(len(self.db.subscribers("announcement")),0)
 def test_duplicate_webhook_update(self):
  self.assertTrue(self.db.claim_update(123))
  self.assertFalse(self.db.claim_update(123))
 def test_postgres_connection_reconnects_after_lost_connection(self):
  class FakeOperationalError(Exception):
   pass

  class LostConnection:
   closed=False
   def execute(self, query, params=None):
    raise FakeOperationalError("SSL connection has been closed unexpectedly")

  class ReconnectedConnection:
   closed=False
   def execute(self, query, params=None):
    return "reconnected"

  lost=LostConnection()
  replacement=ReconnectedConnection()
  wrapper=_PostgresConnection(
   lost,
   psycopg=SimpleNamespace(OperationalError=FakeOperationalError),
   database_url="postgresql://test",
   row_factory=None,
  )
  wrapper.reconnect=lambda: setattr(wrapper, "raw", replacement)
  self.assertEqual(wrapper.execute("SELECT 1"), "reconnected")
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
 def test_date_command_uses_maghrib_and_user_timezone(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  service.calendar.set_anchor("Shaban","2026-12-06")
  self.db.upsert_user(10,20)
  self.db.set_user(10,"timezone","America/New_York")
  timezone=ZoneInfo("America/New_York")
  with patch("service.datetime") as mocked_datetime:
   mocked_datetime.now.return_value=datetime(2026,12,6,18,29,tzinfo=timezone)
   before=service.command(10,"/date",False)
   mocked_datetime.now.return_value=datetime(2026,12,6,18,30,tzinfo=timezone)
   after=service.command(10,"/date",False)
  self.assertIn("Hijri: 1 Shaban",before)
  self.assertIn("Gregorian: Sunday, 06 December 2026",before)
  self.assertIn("Hijri: 2 Shaban",after)
  self.assertIn("Gregorian: Monday, 07 December 2026",after)
  self.assertIn("Timezone: America/New_York",after)
 def test_welcome_includes_current_hijri_and_gregorian_dates_in_user_timezone(self):
  service=MonitorService(db=self.db)
  service.calendar.set_anchor("Shaban","2026-12-06")
  self.db.upsert_user(10,20)
  self.db.set_user(10,"timezone","Africa/Lagos")
  timezone=ZoneInfo("Africa/Lagos")
  with patch("service.datetime") as mocked_datetime:
   mocked_datetime.now.return_value=datetime(2026,12,6,18,29,tzinfo=timezone)
   before=service.command(10,"/start",False)
   mocked_datetime.now.return_value=datetime(2026,12,6,18,30,tzinfo=timezone)
   after=service.command(10,"/start",False)
  self.assertIn("Sunday, 06 December 2026 (1 Shaban 1447 AH)",before)
  self.assertIn("Monday, 07 December 2026 (2 Shaban 1447 AH)",after)
  self.assertIn("Welcome to the Hijri Calendar & Moon-Sighting Reminder Bot.",after)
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
  self.assertIn("awaiting verification",response)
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

 def test_calendar_initialization_only_fetches_when_hijri_day_is_29(self):
  with patch.dict(os.environ,{"HIJRI_DAY":"28","CALENDAR_INIT_MAX_RETRIES":"2"}):
   service=MonitorService(db=self.db)
   with patch.object(service.calendar,"current",return_value=None), \
    patch("service.fetch_recent_tweets",return_value=[]) as fetch:
    service.run_calendar_initialization(force=True)
    fetch.assert_not_called()
    with patch.dict(os.environ,{"HIJRI_DAY":"29"}):
     service.run_calendar_initialization(force=True)
    fetch.assert_called_once()

 def test_declaration_rss_is_limited_to_day_29_and_stops_after_retry_limit(self):
  with patch.dict(os.environ,{"RSS_MAX_ATTEMPTS":"2","RSS_RETRY_INTERVAL_MINUTES":"15",
   "TELEGRAM_ADMIN_IDS":"900"}):
   service=MonitorService(db=self.db)
   current={"day":29,"valid":True,"month":"Shaban","year":1448,
    "start_date":"2026-12-07"}
   with patch.object(service.calendar,"current",return_value=current), \
    patch("service.fetch_recent_tweets",return_value=[]) as fetch, \
    patch.object(service.telegram,"send",return_value={"ok":True}) as send:
    service.check_declarations()
    service.check_declarations()
    self.assertEqual(fetch.call_count,1)
    state_key=service._rss_attempt_state_key(current)
    self.db.set_state(state_key+":next_retry_at","2000-01-01T00:00:00+00:00")
    service.check_declarations()
    service.check_declarations()
   self.assertEqual(fetch.call_count,2)
   send.assert_called_once()
   self.assertEqual(self.db.get_state(state_key+":status"),"EXHAUSTED")
   self.assertEqual(self.db.get_state(state_key+":attempts"),"2")
   self.db.set_state("monitoring","1")
   for day in (28,30):
    with patch.object(service.calendar,"current",return_value={**current,"day":day}), \
     patch("service.fetch_recent_tweets") as fetch:
     service.check_declarations()
    fetch.assert_not_called()

 def test_telegram_messages_use_safe_html_parse_mode(self):
  telegram=Telegram("test")
  with patch.object(telegram,"_call",return_value={"ok":True}) as call:
   telegram.send(10,"Title\n\nBody with <value> & details")
  payload=call.call_args.args[1]
  self.assertEqual(payload["parse_mode"],"HTML")
  self.assertIn("<b>Title</b>",payload["text"])
  self.assertIn("Body with &lt;value&gt; &amp; details",payload["text"])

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
 def test_tabaraka_and_tahajjud_run_at_separate_local_times(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  self.db.upsert_user(10,20)
  timezone=ZoneInfo("Africa/Lagos")
  tabaraka_due=list(due_reminders(datetime(2026,12,7,21,10,tzinfo=timezone),900))
  tahajjud_due=list(due_reminders(datetime(2026,12,7,21,30,tzinfo=timezone),900))
  self.assertIn("tabaraka",[reminder[0] for reminder in tabaraka_due])
  self.assertNotIn("tahajjud_plan",[reminder[0] for reminder in tabaraka_due])
  self.assertNotIn("tabaraka",[reminder[0] for reminder in tahajjud_due])
  delayed_tabaraka=list(due_reminders(
   datetime(2026,12,7,21,30,tzinfo=timezone),3600))
  self.assertNotIn("tabaraka",[reminder[0] for reminder in delayed_tabaraka])
  self.assertIn("tahajjud_plan",[reminder[0] for reminder in tahajjud_due])
  for local_time, reminder_id, phrase in (
   (datetime(2026,12,7,21,10,tzinfo=timezone),"tabaraka","Surah Al-Mulk"),
   (datetime(2026,12,7,21,30,tzinfo=timezone),"tahajjud_plan","observe this blessed prayer"),
  ):
   with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
    service.worship_reminders(local_time.astimezone(ZoneInfo("UTC")))
    service.worship_reminders(local_time.astimezone(ZoneInfo("UTC")))
   send.assert_called_once()
   self.assertIn(phrase,send.call_args.args[1])
   self.assertEqual(
    send.call_args.args[2]["inline_keyboard"][-1][0]["callback_data"],
    "quran_read")

 def test_new_islamic_day_notification_is_after_maghrib_and_idempotent(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  service.calendar.set_anchor("Shaban","2026-12-06")
  self.db.upsert_user(10,20)
  self.db.set_user(10,"worship_reminders",0)
  before=datetime(2026,12,6,17,44,tzinfo=ZoneInfo("UTC"))
  due=datetime(2026,12,6,17,45,tzinfo=ZoneInfo("UTC"))
  with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
   service.worship_reminders(before)
   self.assertEqual(send.call_count,0)
   service.worship_reminders(due)
   service.worship_reminders(due)
  send.assert_called_once()
  self.assertIn("2 Shaban 1447 AH",send.call_args.args[1])
  self.assertIn("Monday, 07 December 2026",send.call_args.args[1])
  self.assertEqual(send.call_args.args[2]["inline_keyboard"][0][0]["callback_data"],
   "quran_read")

 def test_quran_button_is_added_to_all_reminder_delivery_kinds(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
   for kind in ("reminder","worship_reminder","islamic_new_day"):
    service._send_once(kind,kind,10,"A reminder")
  self.assertEqual(send.call_count,3)
  for call in send.call_args_list:
   self.assertEqual(
    call.args[2]["inline_keyboard"][-1][0]["callback_data"],
    "quran_read")

 def test_quran_confirmation_callback_is_acknowledged_without_command_dispatch(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  update={"update_id":1301,"callback_query":{"id":"quran-1",
   "data":"quran_read","message":{"chat":{"id":10,"type":"private"}},
   "from":{"id":20}}}
  with patch.object(service.telegram,"answer_callback_query") as answer, \
   patch.object(service.telegram,"send") as send, \
   patch.object(service,"command") as command:
   self.assertTrue(service.handle_webhook_update(update))
  answer.assert_called_once_with(
   "quran-1","Alhamdulillah! May Allah bless your recitation.")
  send.assert_not_called()
  command.assert_not_called()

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

 def test_daily_notification_dashboard_tracks_schedule_dispatch_and_timezone(self):
  with patch.dict(os.environ,{"TIMEZONE":"Africa/Lagos","TELEGRAM_BOT_TOKEN":"test"}):
   service=MonitorService(db=self.db)
   service.calendar.set_anchor("Shaban","2026-12-06")
   self.db.upsert_user(10,20)
   self.db.set_user(10,"timezone","America/New_York")
   now=datetime(2026,12,7,6,0,tzinfo=ZoneInfo("UTC"))
   report=service.daily_notification_report(now)
   subh=next(row for row in report["upcoming"] if row["type"]=="Subh")
   self.assertEqual(subh["scheduled_time"],"11:40:00")
   self.assertEqual(report["date"],"2026-12-07")
   self.assertEqual(report["timezone"],"Africa/Lagos")
   with patch.object(service.telegram,"send",return_value={"ok":True}):
    self.assertTrue(service._send_once(
     "worship_reminder","subh:2026-12-07:America/New_York",10,"Subh",
     scheduled_at=datetime(2026,12,7,10,40,tzinfo=ZoneInfo("UTC")).isoformat()))
   with patch.object(service.telegram,"send",side_effect=RuntimeError("network")):
    self.assertFalse(service._send_once(
     "worship_reminder","zuhr:2026-12-07:America/New_York",10,"Zuhr",
     scheduled_at=datetime(2026,12,7,18,0,tzinfo=ZoneInfo("UTC")).isoformat()))
   report=service.daily_notification_report(now)
   self.assertEqual(report["statistics"]["successfully_sent"],1)
   self.assertEqual(report["statistics"]["failed"],1)
   self.assertGreater(report["statistics"]["pending"],0)
   self.assertEqual(report["statistics"]["intended_recipients"],1)
   self.assertEqual(report["statistics"]["successful_dispatch_rate"],0.5)
   statuses={row["status"] for row in report["history"]}
   self.assertTrue({"sent","failed","skipped"}.issubset(statuses))

 def test_daily_notification_dashboard_marks_removed_schedules_skipped(self):
  with patch.dict(os.environ,{"TIMEZONE":"Africa/Lagos"}):
   service=MonitorService(db=self.db)
   self.db.upsert_user(10,20)
   self.db.set_user(10,"daily_hijri",0)
   self.db.set_user(10,"fasting_reminders",0)
   self.db.set_user(10,"worship_reminders",1)
   self.db.set_user(10,"prayer_reminders",1)
   now=datetime(2026,12,7,4,0,tzinfo=ZoneInfo("UTC"))
   service.daily_notification_report(now)
   self.db.set_user(10,"prayer_reminders",0)
   report=service.daily_notification_report(
    now+timedelta(seconds=16))
   self.assertGreater(report["statistics"]["skipped"],0)
   self.assertTrue(all(
    row["status"]=="skipped" for row in report["history"]
    if row["type"] in {"Subh","Zuhr","Asr","Maghrib","Isha"}))

 def test_daily_notification_dashboard_marks_expired_reminders_skipped(self):
  with patch.dict(os.environ,{"TIMEZONE":"Africa/Lagos",
   "WORSHIP_REMINDER_GRACE_SECONDS":"900"}):
   service=MonitorService(db=self.db)
   self.db.upsert_user(10,20)
   self.db.set_user(10,"daily_hijri",0)
   self.db.set_user(10,"fasting_reminders",0)
   now=datetime(2026,12,7,5,56,tzinfo=ZoneInfo("Africa/Lagos"))
   report=service.daily_notification_report(now)
   subh=next(row for row in report["history"] if row["type"]=="Subh")
   self.assertEqual(subh["status"],"skipped")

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

 def test_new_user_preferences_default_on_without_resetting_existing_values(self):
  update={"message":{"chat":{"id":100,"type":"private"},
   "from":{"id":200,"username":"new-user"}}}
  self.db.register_telegram_update(update)
  fields=("announcements","reminders","daily_hijri","fasting_reminders",
   "worship_reminders","sunnah_fasting_reminders","prayer_reminders",
   "duha_tahajjud_reminders","khaf_thursday_reminders",
   "khaf_friday_reminders","moon_sighting_subscription")
  user=self.db.user(100)
  self.assertTrue(all(user[field] == 1 for field in fields))
  self.assertEqual(user["reminder_days"],"13,14")
  self.db.set_user(100,"announcements",0)
  self.db.set_user(100,"khaf_thursday_reminders",0)
  update["message"]["from"]["username"]="updated"
  self.db.register_telegram_update(update)
  user=self.db.user(100)
  self.assertEqual(user["announcements"],0)
  self.assertEqual(user["khaf_thursday_reminders"],0)

 def test_reminder_toggle_callback_persists_and_returns_reverse_shortcut(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  self.db.upsert_user(10,20)
  update={"update_id":1001,"callback_query":{"id":"callback-1",
   "data":"toggle:khaf_thursday_reminders:0",
   "message":{"chat":{"id":10,"type":"private"}},"from":{"id":20}}}
  with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
   self.assertTrue(service.handle_webhook_update(update))
   self.assertEqual(self.db.user(10)["khaf_thursday_reminders"],0)
   self.assertIn("turned off",send.call_args.args[1])
   self.assertEqual(send.call_args.args[2]["inline_keyboard"][0][0]["callback_data"],
    "toggle:khaf_thursday_reminders:1")
   update["update_id"]=1002
   update["callback_query"]["id"]="callback-2"
   update["callback_query"]["data"]="toggle:khaf_thursday_reminders:1"
   self.assertTrue(service.handle_webhook_update(update))
   self.assertEqual(self.db.user(10)["khaf_thursday_reminders"],1)
   self.assertIn("turned on",send.call_args.args[1])
   self.assertEqual(send.call_args.args[2]["inline_keyboard"][0][0]["callback_data"],
    "toggle:khaf_thursday_reminders:0")

 def test_polling_callback_toggles_the_saved_preference(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  update={"update_id":1003,"callback_query":{"id":"callback-poll",
   "data":"toggle:khaf_friday_reminders:0",
   "message":{"chat":{"id":10,"type":"private"}},"from":{"id":20}}}
  with patch.object(service.telegram,"updates",return_value=[update]), \
   patch.object(service.telegram,"send",return_value={"ok":True}) as send, \
   patch.object(service.telegram,"answer_callback_query") as answer:
   service.handle_commands()
  self.assertEqual(self.db.user(10)["khaf_friday_reminders"],0)
  self.assertEqual(send.call_args.args[2]["inline_keyboard"][0][0]["callback_data"],
   "toggle:khaf_friday_reminders:1")
  answer.assert_called_once_with("callback-poll")

 def test_settings_shortcuts_match_saved_values_and_target_each_setting(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  self.db.upsert_user(10,20)
  self.db.set_user(10,"daily_hijri",0)
  self.db.set_user(10,"khaf_friday_reminders",0)
  self.db.set_user(10,"reminder_days","14")
  text=service.command(10,"/settings",False)
  markup=service._reply_markup(10,"/settings")
  buttons=[row[0] for row in markup["inline_keyboard"]]
  self.assertIn("Daily Hijri Date: OFF",text)
  self.assertIn("Khaf Friday: OFF",text)
  expected={
   "Daily Hijri Date: Turn On":"toggle:daily_hijri:1",
   "Khaf Friday: Turn On":"toggle:khaf_friday_reminders:1",
   "13th Reminder: Turn On":"toggle:reminder_day_13:1",
   "14th Reminder: Turn Off":"toggle:reminder_day_14:0",
  }
  for title,callback_data in expected.items():
   button=next(item for item in buttons if item["text"]==title)
   self.assertEqual(button["callback_data"],callback_data)
  service.command(10,"toggle:daily_hijri:1",False)
  self.assertEqual(self.db.user(10)["daily_hijri"],1)
  status_markup=service._reply_markup(10,"/status")
  self.assertEqual(status_markup["inline_keyboard"][0][0]["text"],
   "Daily Hijri Date: Turn Off")

 def test_schema_migration_preserves_existing_preferences(self):
  with tempfile.TemporaryDirectory() as directory:
   path=Path(directory)/"legacy.sqlite3"
   legacy=sqlite3.connect(path)
   legacy.execute("""CREATE TABLE users(
    chat_id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL DEFAULT 0,
    announcements INTEGER NOT NULL DEFAULT 0,reminders INTEGER NOT NULL DEFAULT 0,
    reminder_days TEXT NOT NULL DEFAULT '13,14',daily_hijri INTEGER NOT NULL DEFAULT 0,
    fasting_reminders INTEGER NOT NULL DEFAULT 0,worship_reminders INTEGER NOT NULL DEFAULT 0,
    sunnah_fasting_reminders INTEGER NOT NULL DEFAULT 0,prayer_reminders INTEGER NOT NULL DEFAULT 0,
    duha_tahajjud_reminders INTEGER NOT NULL DEFAULT 0,timezone TEXT NOT NULL DEFAULT 'Africa/Lagos',
    language TEXT NOT NULL DEFAULT 'en',registered_at TEXT NOT NULL DEFAULT '')""")
   legacy.execute("""CREATE TABLE deliveries(
    kind TEXT NOT NULL DEFAULT '',event_key TEXT NOT NULL DEFAULT '',
    chat_id INTEGER NOT NULL DEFAULT 0,sent_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(kind,event_key,chat_id))""")
   legacy.execute(
    "INSERT INTO deliveries(kind,event_key,chat_id,sent_at) VALUES('worship_reminder','old',1,?)",
    ("2026-12-07T10:00:00+00:00",))
   legacy.execute(
    "INSERT INTO users(chat_id,user_id,announcements,reminders,fasting_reminders) "
    "VALUES(1,2,0,0,0)")
   legacy.commit()
   legacy.close()
   migrated=Database(path)
   user=migrated.user(1)
   self.assertEqual(user["announcements"],0)
   self.assertEqual(user["fasting_reminders"],0)
   self.assertEqual(user["khaf_thursday_reminders"],0)
   delivery=migrated.conn.execute(
    "SELECT status,scheduled_at,attempt_count FROM deliveries "
    "WHERE event_key='old'").fetchone()
   self.assertEqual(tuple(delivery),("sent","",1))
   versions={row["version"] for row in migrated.conn.execute(
    "SELECT version FROM schema_migrations")}
   self.assertIn(4,versions)
   migrated.conn.close()

 def test_disabled_khaf_reminder_is_skipped_then_resumes_without_duplicates(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  self.db.upsert_user(10,20)
  self.db.set_user(10,"khaf_friday_reminders",0)
  now=datetime(2026,12,11,16,21,tzinfo=ZoneInfo("UTC"))
  with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
   service.worship_reminders(now)
   self.assertEqual(send.call_count,0)
   self.db.set_user(10,"khaf_friday_reminders",1)
   service.worship_reminders(now)
   service.worship_reminders(now)
  self.assertEqual(send.call_count,1)
  self.assertIn("Surah Al-Kahf",send.call_args.args[1])

 def test_khaf_thursday_reminder_runs_at_local_schedule(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  self.db.upsert_user(10,20)
  now=datetime(2026,12,10,18,31,tzinfo=ZoneInfo("UTC"))
  with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
   service.worship_reminders(now)
   service.worship_reminders(now)
  self.assertEqual(send.call_count,1)
  self.assertIn("preparation for Friday",send.call_args.args[1])

 def test_duha_completion_button_records_confirmation_for_user(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  self.db.upsert_user(10,20)
  self.db.set_user(10,"worship_reminders",1)
  self.db.set_user(10,"duha_tahajjud_reminders",1)
  now=datetime(2026,12,7,10,1,tzinfo=ZoneInfo("UTC"))
  with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
   service.worship_reminders(now)
  markup=send.call_args.args[2]
  self.assertEqual(
   markup["inline_keyboard"][0][0]["callback_data"],
   "done:duha_late:2026-12-07")
  update={"update_id":1201,"callback_query":{"id":"done-1",
   "data":"done:duha_late:2026-12-07",
   "message":{"chat":{"id":10,"type":"private"}},"from":{"id":20}}}
  with patch.object(service.telegram,"answer_callback_query") as answer:
   self.assertTrue(service.handle_webhook_update(update))
  answer.assert_called_once_with("done-1","Your completion has been recorded.")
  self.assertTrue(self.db.reminder_completion_exists(20,"duha_late","2026-12-07"))

 def test_health_endpoint_returns_200_json(self):
  server=ApplicationServer(("127.0.0.1",0),make_handler(None,"/webhook",None))
  thread=threading.Thread(target=server.serve_forever,daemon=True)
  thread.start()
  try:
   with urllib.request.urlopen(
    f"http://127.0.0.1:{server.server_address[1]}/health") as response:
    self.assertEqual(response.status,200)
    self.assertEqual(json.loads(response.read()),{"status":"ok"})
  finally:
   server.shutdown()
   thread.join(timeout=2)
   server.server_close()
 def test_admin_notification_dashboard_requires_authentication_and_serves_report(self):
  with patch.dict(os.environ,{"TIMEZONE":"Africa/Lagos"}):
   service=MonitorService(db=self.db)
   server=ApplicationServer(
    ("127.0.0.1",0),make_handler(service,"/webhook",None,"dashboard-secret"))
   thread=threading.Thread(target=server.serve_forever,daemon=True)
   thread.start()
   base=f"http://127.0.0.1:{server.server_address[1]}"
   try:
    with self.assertRaises(urllib.error.HTTPError) as unauthorized:
     urllib.request.urlopen(f"{base}/admin/reminders")
    self.assertEqual(unauthorized.exception.code,401)
    credentials=base64.b64encode(b"admin:dashboard-secret").decode("ascii")
    request=urllib.request.Request(
     f"{base}/admin/reminders",headers={"Authorization":f"Basic {credentials}"})
    with urllib.request.urlopen(request) as response:
     self.assertEqual(response.status,200)
     self.assertIn(b"Upcoming",response.read())
    request=urllib.request.Request(
     f"{base}/admin/api/reminders/today",
     headers={"Authorization":f"Basic {credentials}"})
    with urllib.request.urlopen(request) as response:
     report=json.loads(response.read())
     self.assertIn("statistics",report)
     self.assertIn("upcoming",report)
   finally:
    server.shutdown()
    thread.join(timeout=2)
    server.server_close()
if __name__=="__main__":unittest.main()
