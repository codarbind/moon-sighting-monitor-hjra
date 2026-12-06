"""Hijri month names, transliterations, and Arabic aliases."""
MONTHS=[
 {"name":"Muharram","aliases":["muharram","muharam","محرم","محرّم"]},
 {"name":"Safar","aliases":["safar","safr","sofar","صفر"]},
 {"name":"Rabi al-Awwal","aliases":["rabi al-awwal","rabi ul-awwal","rabiul awwal","rabi al awal","rabi i","ربيع الأول","ربيع الاول"]},
 {"name":"Rabi al-Thani","aliases":["rabi al-thani","rabi al-akhir","rabi ul-thani","rabiul thani","rabi ii","ربيع الآخر","ربيع الاخر","ربيع الثاني"]},
 {"name":"Jumada al-Awwal","aliases":["jumada al-awwal","jumada al ula","jumadal ula","jumada i","جمادى الأولى","جمادى الاولى"]},
 {"name":"Jumada al-Thani","aliases":["jumada al-thani","jumada al-akhirah","jumadal akhirah","jumada ii","جمادى الآخرة","جمادى الاخرة","جمادى الثانية"]},
 {"name":"Rajab","aliases":["rajab","رجب"]},
 {"name":"Shaban","aliases":["shaban","sha'ban","shaaban","شعبان"]},
 {"name":"Ramadan","aliases":["ramadan","ramadhan","ramaḍān","رمضان"]},
 {"name":"Shawwal","aliases":["shawwal","shawal","شوال"]},
 {"name":"Dhul Qadah","aliases":["dhul qadah","dhul qa'dah","zul qidah","dhu al qidah","ذو القعدة"]},
 {"name":"Dhul Hijjah","aliases":["dhul hijjah","dhul hijja","zul hijjah","dhu al hijjah","ذو الحجة"]},]
def normalize(text:str)->str:
 import re,unicodedata
 text=unicodedata.normalize("NFKD",text).casefold();text="".join(c for c in text if not unicodedata.combining(c));text=text.replace("â€™","'").replace("â€˜","'");text=re.sub(r"[^a-z0-9\u0600-\u06ff\s']"," ",text);return re.sub(r"\s+"," ",text).strip()
def get_next_month(current_month:str)->dict:
 wanted=normalize(current_month)
 for i,month in enumerate(MONTHS):
  if any(normalize(x)==wanted for x in [month["name"],*month["aliases"]]):return MONTHS[(i+1)%len(MONTHS)]
 raise ValueError("Unknown Hijri month: %r. Use one of: %s"%(current_month,", ".join(x["name"] for x in MONTHS)))
