from __future__ import annotations
import logging,os
from datetime import datetime,timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from hijri_calendar import HijriCalendar
from moon_rss import fetch_recent_tweets
from moon_scoring import score_tweet
from moon_verifier import verify_tweet
from storage import Database
from telegram_api import Telegram
LAGOS=ZoneInfo("Africa/Lagos");LOG=logging.getLogger(__name__)
class MonitorService:
 def __init__(self,path:Path|None=None,db=None):
  self.db=db or Database(path);self.calendar=HijriCalendar(self.db);self.telegram=Telegram(os.getenv("TELEGRAM_BOT_TOKEN",""));self.admins={x.strip() for x in os.getenv("TELEGRAM_ADMIN_IDS","").split(",") if x.strip()}
 def _send_once(self,kind,event,chat,text):
  if not self.db.claim_delivery(kind,event,chat):return
  try:self.telegram.send(chat,text)
  except Exception as e:
   self.db.release_delivery(kind,event,chat)
   self.db.log("ERROR",str(e));LOG.warning("Telegram delivery: %s",e)
 def check_declarations(self,force=False):
  cur=self.calendar.current()
  if not cur or not cur["valid"]:return
  if not force and cur["day"] not in (29,30) and self.db.get_state("monitoring")!="1":return
  expected=self.calendar.expected_next();url=os.getenv("RSS_URL",f"https://fxtwitter.com/{os.getenv('X_HANDLE','moonsightingng').lstrip('@')}/feed.xml?count={os.getenv('RSS_LIMIT','10')}")
  try:posts=fetch_recent_tweets(url,int(os.getenv("RSS_LIMIT","10")))
  except Exception as e:self.db.log("ERROR",f"RSS: {e}");return
  for post in posts:
   scored=score_tweet(post,expected);self.db.save_post(post,scored)
   if not scored["eligible"] or scored["score"]<int(os.getenv("MIN_CANDIDATE_SCORE","15")) or self.db.declaration_exists(post["id"]):continue
   if not os.getenv("OPENROUTER_API_KEY"):continue # Do not auto-confirm based only on keywords.
   try:verified=verify_tweet(post,cur["month"],expected["name"],os.environ["OPENROUTER_API_KEY"],os.getenv("OPENROUTER_MODEL",""))
   except Exception as e:self.db.log("ERROR",f"OpenRouter: {e}");continue
   if not(verified["is_declaration"] and verified["is_official"] and verified["sighting_confirmed"] and not verified["requires_human_review"]):continue
   first=verified.get("explicit_start_date") or ((datetime.now(LAGOS).date()+timedelta(days=1)).isoformat() if verified.get("first_day_is_tomorrow") else None)
   self.db.save_declaration(post["id"],expected["name"],first,verified)
   if first:self.calendar.apply_declaration(expected["name"],first)
   msg=f"Official moon-sighting declaration\n\nHijri month: {expected['name']}\nFirst day: {first or 'see source'}\nSource: @{os.getenv('X_HANDLE','moonsightingng')}\n{post.get('link','')}\nChecked: {datetime.now(LAGOS):%Y-%m-%d %H:%M WAT}"
   for u in self.db.subscribers("announcement"):self._send_once("announcement",str(post["id"]),u["chat_id"],msg)
   self.db.set_state("monitoring","0");self.db.log("INFO",f"Verified declaration {post['id']}")
 def reminders(self):
  cur=self.calendar.current()
  if not cur or cur["day"] not in(13,14):return
  day=cur["day"];event=f"{cur['month']}:{cur['start_date']}:{day}"
  text="Reminder: The White Days fasting days are approaching. You can fast tomorrow, the 14th, and on the 15th of this Hijri month. May Allah accept your worship." if day==13 else "Reminder: Tomorrow is the 15th of the Hijri month, the final White Day fasting day. You can fast tomorrow if you wish. May Allah accept your worship."
  for u in self.db.subscribers("reminder"):
   if str(day) in u["reminder_days"].split(","):self._send_once("reminder",event,u["chat_id"],text)
 def handle_commands(self):
  if not self.telegram.token:return
  try:updates=self.telegram.updates(int(self.db.get_state("telegram_offset") or "0"))
  except Exception as e:self.db.log("ERROR",str(e));return
  for update in updates:
   self.db.set_state("telegram_offset",str(update["update_id"]+1));msg=update.get("message",{});cmd=msg.get("text","").split()[0].split("@")[0];chat=msg.get("chat",{}).get("id");uid=msg.get("from",{}).get("id")
   if not chat or not uid or not cmd.startswith("/"):continue
   self.db.upsert_user(chat,uid);response=self.command(chat,cmd,str(uid) in self.admins)
   if response:
    try:self.telegram.send(chat,response)
    except Exception as e:self.db.log("ERROR",str(e))
 def handle_webhook_update(self, update):
  update_id=update.get("update_id")
  if update_id is None:
    raise ValueError("update_id is required")
  if not self.db.claim_update(update_id):
    return False

  callback=update.get("callback_query")
  if callback:
    message=callback.get("message") or {}
    chat=message.get("chat",{}).get("id")
    uid=(callback.get("from") or {}).get("id")
    data=callback.get("data","")
    if chat and uid:
     self.db.upsert_user(chat,uid)
     response=self.command(chat,data,str(uid) in self.admins) if data.startswith("/") else None
     if response:
      try:self.telegram.send(chat,response)
      except Exception as e:self.db.log("ERROR",str(e))
    try:self.telegram.answer_callback_query(callback["id"])
    except Exception as e:self.db.log("ERROR",str(e))
    return True

  msg=update.get("message") or {}
  chat=msg.get("chat",{}).get("id")
  uid=(msg.get("from") or {}).get("id")
  text=(msg.get("text") or "").strip()
  if not chat or not uid or not text.startswith("/"):return True
  cmd=text.split()[0].split("@")[0]
  self.db.upsert_user(chat,uid)
  response=self.command(chat,cmd,str(uid) in self.admins)
  if response:
    try:self.telegram.send(chat,response)
    except Exception as e:self.db.log("ERROR",str(e))
  return True
 def command(self,chat,cmd,admin):
  basic={"/start":"Welcome. Use /subscribe for official moon announcements and /reminders_on for White Days reminders. /help lists commands.","/help":"/subscribe /unsubscribe /status /reminders_on /reminders_off /settings"}
  if cmd in basic:return basic[cmd]
  if cmd=="/subscribe":self.db.set_user(chat,"announcements",1);return "Moon-sighting announcements enabled."
  if cmd=="/unsubscribe":self.db.set_user(chat,"announcements",0);return "Moon-sighting announcements disabled."
  if cmd=="/reminders_on":self.db.set_user(chat,"reminders",1);return "White Days reminders enabled (both notices)."
  if cmd=="/reminders_off":self.db.set_user(chat,"reminders",0);return "White Days reminders disabled."
  if cmd=="/settings":return "Reminder options: /reminders_13, /reminders_14, /reminders_both."
  if cmd in {"/reminders_13","/reminders_14","/reminders_both"}:self.db.set_user(chat,"reminder_days",{"/reminders_13":"13","/reminders_14":"14","/reminders_both":"13,14"}[cmd]);return "Reminder preference saved."
  if cmd=="/status":
   u=self.db.user(chat);return f"Announcements: {'on' if u['announcements'] else 'off'}\nReminders: {'on' if u['reminders'] else 'off'} ({u['reminder_days']})"
  if not admin:return None
  cur=self.calendar.current()
  if cmd=="/admin_status":return f"Hijri: {cur or 'not configured'}\nSubscribers: {self.db.counts()}\nMonitoring: {self.db.get_state('monitoring') or '0'}"
  if cmd=="/admin_monitor_on":self.db.set_state("monitoring","1");return "Monitoring enabled."
  if cmd=="/admin_monitor_off":self.db.set_state("monitoring","0");return "Monitoring disabled."
  if cmd=="/admin_fetch":self.check_declarations(True);return "Timeline fetch completed."
  if cmd=="/admin_test":self.telegram.send(chat,"Test message: Telegram delivery works.");return None
  return None
 def tick(self,scheduler_only=False):
  if not scheduler_only:self.handle_commands()
  self.reminders();now=datetime.now(LAGOS)
  if now.hour>=int(os.getenv("MONITOR_START_HOUR","22")) or self.db.get_state("monitoring")=="1":self.check_declarations()
