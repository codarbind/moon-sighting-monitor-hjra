"""Administrator-correctable Hijri anchor; deliberately no Gregorian approximation."""
import logging
from datetime import date,datetime,time,timedelta
from zoneinfo import ZoneInfo
from moon_months import get_next_month, normalize, MONTHS
LAGOS=ZoneInfo("Africa/Lagos")
MAGHRIB_TIME=time(18,30)
ISLAMIC_DAY_NOTIFICATION_TIME=time(18,45)
LOG=logging.getLogger(__name__)

class HijriCalendar:
 def __init__(self,db):self.db=db
 def _invalidate_future_occurrences(self):
  # Anchor changes can alter White Days and both Hijri date notifications.
  # Sent deliveries remain immutable; the schedule job recreates valid rows.
  if hasattr(self.db,"cancel_future_hijri_deliveries"):
   try:
    cancelled=self.db.cancel_future_hijri_deliveries()
    LOG.info("[notification-queue] Hijri invalidation cancelled=%d",cancelled)
   except Exception:
    LOG.exception("[notification-queue] Hijri invalidation failed")
    raise
  self.db.set_state("notification_schedule_dirty","1")
 def set_anchor(self,month,start_date,source="admin",invalidate=True):
  month=self.find_month(month)
  date.fromisoformat(start_date);get_next_month(month)
  self.db.set_state("hijri_month",month)
  self.db.set_state("hijri_start",start_date)
  self.db.set_state("hijri_source",source)
  self.db.set_state("calendar_status","confirmed")
  self.db.set_state("last_confirmed_at",datetime.now(LAGOS).isoformat())
  if invalidate:self._invalidate_future_occurrences()
 def find_month(self,name):
  wanted=normalize(str(name))
  for month in MONTHS:
   if wanted in {normalize(month["name"]),*(normalize(x) for x in month["aliases"])}:
    return month["name"]
  raise ValueError("Unknown Hijri month")
 def current(self,now=None,timezone=None):
  month,start=self.db.get_state("hijri_month"),self.db.get_state("hijri_start")
  if not month or not start:return None
  timezone=timezone or LAGOS
  local_now=now or datetime.now(timezone)
  if local_now.tzinfo is None:local_now=local_now.replace(tzinfo=timezone)
  else:local_now=local_now.astimezone(timezone)
  today=local_now.date()
  if local_now.time().replace(tzinfo=None)>=MAGHRIB_TIME:
   today+=timedelta(days=1)
  day=(today-date.fromisoformat(start)).days+1
  month_days=self.db.get_state("hijri_month_days")
  month_days=int(month_days) if month_days and month_days.isdigit() else None
  # A completed thirty-day month is deterministic: the following Maghrib is
  # day one of the next month.  Persist the new anchor so every caller (date
  # command, welcome text and schedulers) sees the same authoritative state.
  if month_days == 30 and day > 30:
   next_month=get_next_month(month)
   next_year=int(self.db.get_state("hijri_year") or 1447)
   if next_month["name"] == "Muharram": next_year += 1
   next_start=date.fromisoformat(start)+timedelta(days=30)
   self.set_anchor(next_month["name"],next_start.isoformat(),"completed 30-day month")
   self.db.set_state("hijri_year",str(next_year))
   self.db.set_state("hijri_month_days","")
   return self.current(now,timezone)
  needs_review=day>=30 and not month_days
  if month_days:
   needs_review=day>month_days
  if needs_review and self.db.get_state("calendar_status")!="uncertain":
   self.db.set_state("calendar_status","uncertain")
  return {
   "month":month,"day":day,"year":int(self.db.get_state("hijri_year") or 1447),
   "start_date":start,"today":today.isoformat(),
   "valid":1<=day<=((month_days or 30)),
   "needs_review":needs_review,
   "source":self.db.get_state("hijri_source") or "admin",
   "status":self.db.get_state("calendar_status") or "confirmed",
  }
 def expected_next(self):
  c=self.current();return get_next_month(c["month"]) if c else None
 def apply_declaration(self,month,first):
  previous_start=self.db.get_state("hijri_start")
  if previous_start:
   previous_start=date.fromisoformat(previous_start)
   next_start=date.fromisoformat(first)
   month_days=(next_start-previous_start).days
   if 29<=month_days<=30:
    self.db.set_state("hijri_month_days",str(month_days))
  self.set_anchor(month,first,"official declaration")
 def set_confirmed_month(self,month,day,year,gregorian,administrator_id=None,
                         reason="Official month confirmation",source="administrator"):
  month=self.find_month(month)
  date.fromisoformat(gregorian)
  if int(day)!=1:
   raise ValueError("Confirmed month start must be Hijri day 1")
  year=int(year)
  if year<1300 or year>1500:
   raise ValueError("Hijri year is out of range")
  previous=self.current()
  previous_pair=None
  if previous:
   previous_pair=f"{previous['day']} {previous['month']} {previous['year']} AH / {previous['today']}"
  previous_start=self.db.get_state("hijri_start")
  if previous_start:
   length=(date.fromisoformat(gregorian)-date.fromisoformat(previous_start)).days
   if 29<=length<=30:
    self.db.set_state("hijri_month_days",str(length))
  self.set_anchor(month,gregorian,source,invalidate=False)
  self.db.set_state("hijri_year",str(year))
  self.db.set_state("calendar_source",source)
  self.db.set_state("last_confirmed_by",str(administrator_id or ""))
  self.db.set_state("last_correction_reason",reason)
  self._invalidate_future_occurrences()
  new_pair=f"1 {month} {year} AH / {gregorian}"
  if hasattr(self.db,"add_calendar_audit"):
   self.db.add_calendar_audit(administrator_id,previous_pair,new_pair,reason,source,None)
 def set_hijri_pair(self,day,month,year,gregorian,administrator_id=None,
                    reason="Administrator correction",source="administrator"):
  month=self.find_month(month)
  gregorian=date.fromisoformat(gregorian)
  year=int(year);day=int(day)
  if day<1 or day>30:
   raise ValueError("Hijri day must be from 1 to 30")
  if year<1300 or year>1500:
   raise ValueError("Hijri year is out of range")
  start=gregorian-timedelta(days=day-1)
  previous=self.current()
  previous_pair=None
  if previous:
   previous_pair=f"{previous['day']} {previous['month']} {previous['year']} AH / {previous['today']}"
  self.db.set_state("hijri_month",month)
  self.db.set_state("hijri_start",start.isoformat())
  self.db.set_state("hijri_year",str(year))
  self.db.set_state("hijri_source",source)
  self.db.set_state("calendar_source",source)
  self.db.set_state("calendar_status","confirmed")
  self.db.set_state("last_confirmed_at",datetime.now(LAGOS).isoformat())
  self.db.set_state("last_confirmed_by",str(administrator_id or ""))
  self.db.set_state("last_correction_reason",reason)
  self._invalidate_future_occurrences()
  new_pair=f"{day} {month} {year} AH / {gregorian.isoformat()}"
  if hasattr(self.db,"add_calendar_audit"):
   self.db.add_calendar_audit(administrator_id,previous_pair,new_pair,reason,source,None)
