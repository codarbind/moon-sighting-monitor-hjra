import unittest
import os
import base64
import json
import io
import threading
import tempfile
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from hijri_calendar import HijriCalendar
from moon_months import get_next_month
from moon_scoring import score_tweet
from postgres_test_support import new_test_database
from web import ApplicationServer, make_handler
from service import MonitorService
from postgres_database import _PostgresConnection
from telegram_api import Telegram
from worship_reminders import due_reminders
from scheduler import run_all, run_job
from unittest.mock import Mock, patch
from http.server import BaseHTTPRequestHandler
from pathlib import Path

class Tests(unittest.TestCase):
 def setUp(self): self.db=new_test_database()
 def tearDown(self):self.db.conn.close()
 def test_alias_and_scoring(self):
  nxt=get_next_month("Shaban");self.assertEqual(nxt["name"],"Ramadan")
  r=score_tweet({"text":"The Sultan has declared tomorrow the first day of Ramadan after moon sighting."},nxt)
  self.assertTrue(r["eligible"]);self.assertGreaterEqual(r["score"],25)

 def test_state_cache_queries_once_then_returns_cached_value(self):
  before=self.db.state_cache_stats()["queries"]
  self.db.set_state("hijri_month","Shaban")
  self.db.invalidate_state_cache("hijri_month")
  self.assertEqual(self.db.get_state("hijri_month"),"Shaban")
  self.assertEqual(self.db.get_state("hijri_month"),"Shaban")
  self.assertEqual(self.db.state_cache_stats()["queries"] - before,1)

 def test_state_cache_updates_deletes_and_caches_missing_keys(self):
  before=self.db.state_cache_stats()["queries"]
  self.assertIsNone(self.db.get_state("does_not_exist"))
  self.assertIsNone(self.db.get_state("does_not_exist"))
  self.assertEqual(self.db.state_cache_stats()["queries"] - before,1)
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
  before=self.db.state_cache_stats()["queries"]
  now=datetime(2026,12,6,12,tzinfo=ZoneInfo("Africa/Lagos"))
  calendar.current(now)
  first=self.db.state_cache_stats()["queries"] - before
  calendar.current(now + timedelta(minutes=1))
  self.assertGreater(first,0)
  self.assertEqual(self.db.state_cache_stats()["queries"] - before,first)

 def test_fresh_state_read_raises_when_database_is_unavailable(self):
  self.db.set_state("hijri_month","Shaban")
  with patch.object(self.db.conn,"execute",side_effect=RuntimeError("database unavailable")):
   with self.assertRaises(RuntimeError):
    self.db.get_state("hijri_month",fresh=True)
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
  self.db.set_user(10,"timezone","Africa/Lagos")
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
  self.db.set_user(10,"location_onboarding_complete",1)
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
 def test_timezone_onboarding_guides_non_nigerian_users_to_google_iana_zone(self):
  service=MonitorService(db=self.db)
  self.db.upsert_user(55,55)
  prompt=service.command(55,"/start",False)
  self.assertIn("time zone helps us send reminders",prompt)
  self.assertEqual(
   [button["text"] for button in service._reply_markup(55,"/start")["inline_keyboard"][0]],
   ["Yes","No","Skip"])
  self.assertIn("Which city are you in?",service.command(
   55,"onboard:nigeria:no",False))
  self.assertIn("Which country is Nairobi in?",service.command(
   55,"Nairobi",False))
  search_prompt=service.command(55,"Kenya",False)
  self.assertIn("right local time",search_prompt)
  google_button=service._reply_markup(55,"Kenya")["inline_keyboard"][0][0]
  query=parse_qs(urlsplit(google_button["url"]).query)["q"][0]
  self.assertEqual(
   query,
   "what is the IANA timezone for Nairobi, Kenya, just the timezone identifier")
  self.assertIn("could not recognize",service.command(55,"Not/AZone",False))
  self.assertIn("Saved your location",service.command(
   55,"Africa/Nairobi",False))
  user=self.db.user(55)
  self.assertEqual(user["city"],"Nairobi")
  self.assertEqual(user["country"],"Kenya")
  self.assertEqual(user["timezone"],"Africa/Nairobi")
  self.assertEqual(user["location_onboarding_complete"],1)
 def test_nigerian_onboarding_uses_lagos_time_and_skip_keeps_existing_zone(self):
  service=MonitorService(db=self.db)
  self.db.upsert_user(56,56)
  service.command(56,"/start",False)
  service.command(56,"onboard:nigeria:yes",False)
  self.assertIn("Saved your location",service.command(56,"Abuja",False))
  self.assertEqual(self.db.user(56)["timezone"],"Africa/Lagos")
  self.assertEqual(self.db.user(56)["city"],"Abuja")
  self.db.upsert_user(57,57)
  self.db.set_user(57,"timezone","Europe/London")
  service.command(57,"/start",False)
  self.assertIn("keep your current time zone (Europe/London)",service.command(
   57,"onboard:nigeria:skip",False))
  self.assertEqual(self.db.user(57)["timezone"],"Europe/London")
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

 def test_telegram_http_error_includes_api_reason(self):
  body=json.dumps({
   "ok":False,
   "description":"Forbidden: bot was blocked by the user",
  }).encode()
  error=urllib.error.HTTPError(
   "https://api.telegram.org/bottest/sendMessage",
   403,"Forbidden",{},io.BytesIO(body))
  telegram=Telegram("test")
  with patch("telegram_api.urllib.request.urlopen",side_effect=error):
   with self.assertRaisesRegex(
    RuntimeError,"HTTP 403: Forbidden: bot was blocked by the user"):
    telegram._call("sendMessage",retries=1)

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
  self.db.set_user(10,"timezone","Africa/Lagos")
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
  delivery=self.db.conn.execute(
   "SELECT event_key,scheduled_at FROM deliveries WHERE kind='islamic_new_day'"
  ).fetchone()
  self.assertEqual(
   "islamic_new_day:2026-12-06:Africa/Lagos:1845",delivery["event_key"])
  self.assertEqual("2026-12-06T17:45:00+00:00",delivery["scheduled_at"])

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

 def test_worship_reminders_use_configured_timezone_and_retry_failures(self):
  os.environ["TELEGRAM_BOT_TOKEN"]="test"
  service=MonitorService(db=self.db)
  self.db.upsert_user(11,21)
  self.db.set_user(11,"worship_reminders",1)
  self.db.set_user(11,"prayer_reminders",1)
  self.db.set_user(11,"timezone","Africa/Lagos")
  # 13:01 in Lagos is 12:01 UTC.
  now=datetime(2026,12,7,12,1,tzinfo=ZoneInfo("UTC"))
  with patch.object(service.telegram,"send",side_effect=[RuntimeError("network"),{"ok":True}]) as send:
   service.worship_reminders(now)
   service.worship_reminders(now)
  self.assertEqual(send.call_count,2)
  self.assertFalse(self.db.claim_delivery(
   "worship_reminder","zuhr:2026-12-07:Africa/Lagos:1300",11))

 def test_reconciled_reminders_use_timezone_groups_and_cancel_removed_occurrences(self):
  service=MonitorService(db=self.db)
  service.calendar.set_anchor("Shaban","2026-12-06")
  self.db.upsert_user(10,20)
  self.db.set_user(10,"timezone","Europe/London")
  self.db.set_user(10,"worship_reminders",1)
  self.db.set_user(10,"prayer_reminders",1)
  self.db.set_user(10,"daily_hijri",1)
  self.db.set_user(10,"fasting_reminders",1)
  with tempfile.TemporaryDirectory() as directory:
   config_path=Path(directory)/"reminders.yaml"
   config_path.write_text(
    "reminders:\n"
    "  - id: subh\n"
    "    name: Subh reminder\n"
    "    category: prayer\n"
    "    preference: prayer_reminders\n"
    "    message: Subh reminder\n"
    "    schedules:\n"
    "      - time: '05:40'\n"
    "        timezones: [Europe/London]\n"
    "  - id: islamic_new_day\n"
    "    name: New Islamic day\n"
    "    category: daily_hijri\n"
    "    preference: daily_hijri\n"
    "    message: New Islamic day\n"
    "    schedules:\n"
    "      - time: '18:45'\n"
    "        timezones: [Europe/London]\n",
    encoding="utf-8")
   self.db.schedule_deliveries([
    ("worship_reminder","subh:2026-12-07:America/New_York:0540",10,
     "2026-12-07T10:40:00+00:00","Chat 10",'{"text":"old schedule"}'),
    ("islamic_new_day","islamic_new_day:2026-12-08:America/New_York:1845",10,
     "2026-12-07T17:45:00+00:00","Chat 10",'{"text":"old schedule"}'),
    ("daily_hijri","2026-12-07",10,
     "2026-12-07T05:00:00+00:00","Chat 10",'{"text":"old schedule"}'),
    ("reminder","Shaban:2026-12-06:13",10,
     "2026-12-07T17:30:00+00:00","Chat 10",'{"text":"old schedule"}'),
   ])
   now=datetime(2026,12,7,2,0,tzinfo=ZoneInfo("UTC"))
   with patch.dict(os.environ,{"WORSHIP_REMINDER_CONFIG":str(config_path)}):
    service.reconcile_notification_schedule(now)
   rows=self.db.conn.execute(
    "SELECT kind,event_key,scheduled_at,status FROM deliveries WHERE chat_id=10"
   ).fetchall()
   subh=next(row for row in rows
    if row["event_key"]=="subh:2026-12-07:Europe/London:0540")
   self.assertEqual(
    ("2026-12-07T05:40:00+00:00","scheduled"),
    (subh["scheduled_at"],subh["status"]))
   self.assertEqual("cancelled",next(
    row["status"] for row in rows
    if row["event_key"]=="subh:2026-12-07:America/New_York:0540"))
   self.assertEqual("cancelled",next(
    row["status"] for row in rows
    if row["event_key"]=="islamic_new_day:2026-12-08:America/New_York:1845"))
   self.assertEqual("cancelled",next(
    row["status"] for row in rows
    if row["event_key"]=="2026-12-07"))
   self.assertEqual("cancelled",next(
    row["status"] for row in rows
    if row["event_key"]=="Shaban:2026-12-06:13"))

 def test_daily_hijri_and_white_days_are_scheduled_in_recipient_timezone(self):
  service=MonitorService(db=self.db)
  service.calendar.set_anchor("Shaban","2026-12-06")
  self.db.upsert_user(10,20)
  self.db.set_user(10,"timezone","Europe/London")
  self.db.set_user(10,"daily_hijri",1)
  self.db.set_user(10,"fasting_reminders",1)
  self.db.set_user(10,"reminder_days","13,14")
  service.reconcile_notification_schedule(
   datetime(2026,12,17,0,0,tzinfo=ZoneInfo("UTC")))
  rows=self.db.conn.execute(
   "SELECT kind,event_key,scheduled_at FROM deliveries WHERE chat_id=10"
  ).fetchall()
  daily=next(row for row in rows if row["kind"]=="daily_hijri"
   and row["event_key"]=="2026-12-18:Europe/London")
  white_day=next(row for row in rows if row["kind"]=="reminder"
   and row["event_key"]=="Shaban:2026-12-06:13:Europe/London:2026-12-17")
  self.assertEqual("2026-12-18T06:00:00+00:00",daily["scheduled_at"])
  self.assertEqual("2026-12-17T18:30:00+00:00",white_day["scheduled_at"])
  self.assertEqual("Europe/London",service._notification_timezone(
   daily["kind"],daily["event_key"],ZoneInfo("Africa/Lagos")).key)
  self.assertEqual("Europe/London",service._notification_timezone(
   white_day["kind"],white_day["event_key"],ZoneInfo("Africa/Lagos")).key)

 def test_daily_notification_dashboard_tracks_lagos_schedule_and_timezone(self):
  with patch.dict(os.environ,{"TIMEZONE":"America/New_York","TELEGRAM_BOT_TOKEN":"test"}):
   service=MonitorService(db=self.db)
   service.calendar.set_anchor("Shaban","2026-12-06")
   self.db.upsert_user(10,20)
   self.db.set_user(10,"timezone","Africa/Lagos")
   now=datetime(2026,12,7,3,0,tzinfo=ZoneInfo("UTC"))
   report=service.daily_notification_report(now)
   subh=next(row for row in report["upcoming"] if row["type"]=="Subh")
   self.assertEqual(subh["scheduled_time"],"05:40:00")
   subh_payload=json.loads(subh["payload"])
   self.assertIn("Subh (Fajr) reminder",subh_payload["text"])
   for delivery in report["upcoming"]:
    payload=json.loads(delivery["payload"])
    self.assertIsInstance(payload.get("text"),str)
    self.assertTrue(payload["text"])
   self.assertEqual(report["date"],"2026-12-07")
   self.assertEqual(report["timezone"],"Africa/Lagos")
   with patch.object(service.telegram,"send",return_value={"ok":True}):
    self.assertTrue(service._send_once(
     "worship_reminder","subh:2026-12-07:Africa/Lagos:0540",10,"Subh",
     scheduled_at=datetime(2026,12,7,4,40,tzinfo=ZoneInfo("UTC")).isoformat()))
   with patch.object(service.telegram,"send",side_effect=RuntimeError("network")):
    self.assertFalse(service._send_once(
     "worship_reminder","zuhr:2026-12-07:Africa/Lagos:1300",10,"Zuhr",
     scheduled_at=datetime(2026,12,7,12,0,tzinfo=ZoneInfo("UTC")).isoformat()))
   report=service.daily_notification_report(now)
   self.assertEqual(report["statistics"]["successfully_sent"],1)
   self.assertEqual(report["statistics"]["failed"],1)
   self.assertGreater(report["statistics"]["pending"],0)
   self.assertEqual(report["statistics"]["intended_recipients"],1)
   self.assertEqual(report["statistics"]["successful_dispatch_rate"],0.5)
   failed_delivery=next(row for row in report["history"] if row["status"]=="failed")
   self.assertEqual("TELEGRAM_ERROR",failed_delivery["error_code"])
   self.assertIn("RuntimeError: network",failed_delivery["status_detail"])
   self.assertEqual("Zuhr",json.loads(failed_delivery["payload"])["text"])
   statuses={row["status"] for row in report["history"]}
   self.assertTrue({"sent","failed","skipped"}.issubset(statuses))
 def test_dashboard_reports_user_timezones_without_reminder_schedules(self):
  service=MonitorService(db=self.db)
  self.db.upsert_user(10,20)
  self.db.set_user(10,"timezone","Europe/London")
  report=service.daily_notification_report(
   datetime(2026,12,7,3,0,tzinfo=ZoneInfo("UTC")))
  london=next(item for item in report["missing_reminder_schedules"]
   if item["timezone"]=="Europe/London")
  self.assertEqual(london["users"],1)
  self.assertIn("Mark Attendance",london["reminders"])
 def test_lagos_mosque_reminders_and_attendance_answer_are_persisted(self):
  service=MonitorService(db=self.db)
  self.db.upsert_user(10,20)
  self.db.set_user(10,"timezone","Africa/Lagos")
  now=datetime(2026,12,18,8,0,tzinfo=ZoneInfo("UTC"))
  service.reconcile_notification_schedule(now)
  rows=self.db.conn.execute(
   "SELECT event_key,scheduled_at,payload FROM deliveries "
   "WHERE chat_id=? AND event_key LIKE 'mosque_%:2026-12-18:%'",
   (10,)).fetchall()
  early=next(row for row in rows if row["event_key"].startswith("mosque_early:"))
  question=next(row for row in rows if row["event_key"].startswith("mosque_attendance:"))
  self.assertEqual(early["scheduled_at"],"2026-12-18T11:30:00+00:00")
  self.assertIn("Mark Attendance",json.loads(early["payload"])["text"])
  with patch.object(service.telegram,"send",return_value={"ok":True}) as send:
   self.assertTrue(service._send_once(
    "worship_reminder","mosque_early:2026-12-19:Africa/Lagos:1230",
    10,"Mark Attendance",recipient="Test"))
   self.assertEqual(send.call_args.args,(10,"Mark Attendance"))
  self.assertEqual(question["scheduled_at"],"2026-12-18T14:00:00+00:00")
  buttons=json.loads(question["payload"])["reply_markup"]["inline_keyboard"][0]
  self.assertEqual([button["text"] for button in buttons],["Yes","No"])
  self.db.update_delivery_status(
   "worship_reminder",question["event_key"],10,"sent")
  self.assertIn("answer has been saved",service._record_mosque_attendance(
   10,20,"attendance:yes:2026-12-18"))
  self.assertIn("already been saved",service._record_mosque_attendance(
   10,20,"attendance:no:2026-12-18"))
  saved=self.db.conn.execute(
   "SELECT attended_before_imam FROM mosque_attendance "
   "WHERE user_id=? AND local_date=?",(20,"2026-12-18")).fetchone()
  self.assertEqual(saved["attended_before_imam"],1)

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
   self.assertEqual(
    "The delivery grace period elapsed before dispatch.",
    subh["status_detail"])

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
  self.db.upsert_user(1,2)
  self.db.set_user(1,"announcements",0)
  self.db.set_user(1,"khaf_thursday_reminders",0)
  self.db.schedule_deliveries([(
   "worship_reminder","old",1,"2026-12-07T10:00:00+00:00","Chat 1","{}")])
  self.db.conn.execute(
   "UPDATE deliveries SET status='sent',sent_at=? WHERE event_key='old'",
   ("2026-12-07T10:00:00+00:00",))
  self.db.init()
  user=self.db.user(1)
  self.assertEqual(user["announcements"],0)
  self.assertEqual(user["khaf_thursday_reminders"],0)
  delivery=self.db.conn.execute(
   "SELECT status,scheduled_at,attempt_count FROM deliveries "
   "WHERE event_key='old'").fetchone()
  self.assertEqual(
   (delivery["status"],delivery["scheduled_at"],delivery["attempt_count"]),
   ("sent","2026-12-07T10:00:00+00:00",0))
  versions={row["version"] for row in self.db.conn.execute(
   "SELECT version FROM schema_migrations")}
  self.assertIn(7,versions)
  self.assertIn(8,versions)
  self.assertIn(9,versions)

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
    ("127.0.0.1",0),make_handler(
     service,"/webhook",None,"dashboard-secret",
     lambda: {
      "run_scheduler_in_web":{"is_set":True,"value":"true"},
      "runner":{"name":"In-process web scheduler","running":True},
     }))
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
     dashboard=response.read()
     self.assertIn(b"Upcoming",dashboard)
     self.assertIn(b"Details / latest error",dashboard)
     self.assertIn(b"Next retry",dashboard)
     self.assertIn(b"Stored payload (JSON)",dashboard)
     self.assertIn(b"Scheduler runtime",dashboard)
     self.assertIn(b"In-process web runner",dashboard)
     self.assertIn(b"Missing reminder schedules",dashboard)
    request=urllib.request.Request(
     f"{base}/admin/api/reminders/today",
     headers={"Authorization":f"Basic {credentials}"})
    with urllib.request.urlopen(request) as response:
     report=json.loads(response.read())
     self.assertIn("statistics",report)
     self.assertIn("upcoming",report)
     self.assertIn("missing_reminder_schedules",report)
     self.assertEqual(
      report["runtime"]["run_scheduler_in_web"],
      {"is_set":True,"value":"true"})
     self.assertEqual(
      report["runtime"]["runner"],
      {"name":"In-process web scheduler","running":True})
   finally:
    server.shutdown()
    thread.join(timeout=2)
    server.server_close()


class ReminderDeliveryCommandTests(unittest.TestCase):
 def test_admin_can_repeat_a_reminder_test_without_reusing_delivery_key(self):
  class RecordingDatabase:
   def __init__(self):
    self.delivery_keys=set()
    self.claims=[]
   def claim_delivery(self,kind,event,chat,scheduled_at=None,recipient="",payload=None):
    del scheduled_at,recipient,payload
    key=(kind,event,chat)
    if key in self.delivery_keys:
     return False
    self.delivery_keys.add(key)
    self.claims.append(key)
    return True
   def update_delivery_status(self,*args,**kwargs):
    del args,kwargs
   def log_event(self,*args,**kwargs):
    del args,kwargs

  service=MonitorService.__new__(MonitorService)
  service.db=RecordingDatabase()
  service.telegram=Mock()

  with patch.dict(os.environ,{"WORSHIP_REMINDER_DUHA_EARLY_MESSAGE":""}):
   self.assertIsNone(service.command(10,"/admin_test duha_early",True))
   self.assertIsNone(service.command(10,"/admin_test duha_early",True))

  first, second = service.db.claims
  self.assertNotEqual(first,second)
  self.assertTrue(first[1].startswith("test:duha_early:"))
  self.assertTrue(second[1].startswith("test:duha_early:"))
  calls=service.telegram.send.call_args_list
  self.assertEqual(len(calls),2)
  for call in calls:
   self.assertEqual(call.args[0],10)
   self.assertIn("Solatul Duha reminder",call.args[1])
   self.assertEqual(
    call.args[2]["inline_keyboard"][-1][0]["callback_data"],"quran_read")

 def test_non_admin_cannot_run_a_reminder_delivery_test(self):
  service=MonitorService.__new__(MonitorService)
  service._send_once=Mock()

  self.assertIsNone(service.command(10,"/admin_test duha_early",False))
  service._send_once.assert_not_called()


if __name__=="__main__":unittest.main()
