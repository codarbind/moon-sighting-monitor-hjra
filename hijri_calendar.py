"""Administrator-correctable Hijri anchor; deliberately no Gregorian approximation."""
from datetime import date,datetime
from zoneinfo import ZoneInfo
from moon_months import get_next_month
LAGOS=ZoneInfo("Africa/Lagos")
class HijriCalendar:
 def __init__(self,db):self.db=db
 def set_anchor(self,month,start_date,source="admin"):
  date.fromisoformat(start_date);get_next_month(month);self.db.set_state("hijri_month",month);self.db.set_state("hijri_start",start_date);self.db.set_state("hijri_source",source)
 def current(self,now=None):
  month,start=self.db.get_state("hijri_month"),self.db.get_state("hijri_start")
  if not month or not start:return None
  today=(now or datetime.now(LAGOS)).astimezone(LAGOS).date();day=(today-date.fromisoformat(start)).days+1
  return {"month":month,"day":day,"start_date":start,"today":today.isoformat(),"valid":1<=day<=30,"source":self.db.get_state("hijri_source") or "admin"}
 def expected_next(self):
  c=self.current();return get_next_month(c["month"]) if c else None
 def apply_declaration(self,month,first):self.set_anchor(month,first,"official declaration")
