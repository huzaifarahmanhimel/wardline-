"""Surge Radar: predicts when departments will be under pressure (dengue season, cold waves, heat, heavy rain),
warns the right doctors on Telegram, and proposes a playbook that a person approves.

How it decides, per department:
  1. Load: last 7 days of visits vs the usual (the 4 weeks before), and the same weeks last year.
  2. Forecast: the next 14 days, from this year's level shaped like last year's curve, by weekday.
  3. Weather and season: rules the hospital edits (rain + heat -> dengue risk for Medicine and Paediatrics, ...).
  4. Level: green, yellow, orange, red. Weather alone can only raise "watch"; the hospital's own numbers confirm.
It predicts load, never diagnoses anyone. Every action it proposes waits for a person, except opening extra
OPD slots after a doctor has said yes on Telegram."""
import json
import math
import random
import secrets
from datetime import date, datetime, timedelta

import db
from db import iso, now

BN = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")
CLINICS = ["Internal medicine", "Paediatrics", "Cardiology", "Orthopaedics", "General surgery", "Obstetrics"]
CLINIC_BN = {"Internal medicine": "মেডিসিন", "Orthopaedics": "অর্থোপেডিক্স", "Paediatrics": "শিশু বিভাগ",
             "Cardiology": "হৃদরোগ", "Obstetrics": "গাইনি", "General surgery": "সার্জারি"}
CLINIC_WARD = {"Internal medicine": "A", "General surgery": "B", "Orthopaedics": "B", "Paediatrics": "C", "Cardiology": "D"}
LEVELS = ["green", "yellow", "orange", "red"]
LEVEL_TXT = {"green": ("স্বাভাবিক", "Normal"), "yellow": ("নজরে রাখুন", "Watch"), "orange": ("সতর্ক", "Alert"), "red": ("ক্রাইসিস", "Crisis")}
DAYS_BN = ["সোম", "মঙ্গল", "বুধ", "বৃহস্পতি", "শুক্র", "শনি", "রবি"]
LOS_DAYS = 4             # average stay, for the bed projection
DHAKA = (23.81, 90.41)

# Rough Dhaka monthly normals (tmax, tmin, rain mm per day, humidity %), used only when live weather can't be fetched.
NORMALS = {1: (25, 13, 0.3, 70), 2: (28, 16, 0.8, 64), 3: (32, 20, 2, 60), 4: (34, 24, 5, 70), 5: (33, 25, 9, 76), 6: (32, 26, 12, 83),
           7: (31, 26, 12, 85), 8: (32, 26, 10, 84), 9: (32, 26, 10, 83), 10: (31, 23, 5, 78), 11: (29, 18, 1, 72), 12: (26, 14, 0.3, 71)}

# The hospital edits these on the Surge Radar page. kind: rain_heat | cold | heat | heavy_rain | season
DEFAULT_RULES = [
    {"id": "dengue", "kind": "rain_heat", "on": True, "rain_mm": 50, "tmax": 29, "humidity": 70, "lead": 10,
     "clinics": ["Internal medicine", "Paediatrics"], "bn": "ডেঙ্গু ঝুঁকি", "en": "Dengue risk",
     "why_bn": "গত ১৪ দিনে বৃষ্টি, গরম আর আর্দ্রতা মশা বাড়ার মতো", "why_en": "the last 14 days of rain, heat and humidity favour mosquitoes"},
    {"id": "cold", "kind": "cold", "on": True, "tmin": 12, "lead": 4, "clinics": ["Paediatrics", "Internal medicine", "Cardiology"],
     "bn": "শীতজনিত শ্বাসকষ্ট", "en": "Cold and breathing problems", "why_bn": "আগামী ৭ দিনে তাপমাত্রা অনেক নামবে",
     "why_en": "temperatures drop sharply in the next 7 days"},
    {"id": "heat", "kind": "heat", "on": True, "tmax": 36, "lead": 2, "clinics": ["Internal medicine"],
     "bn": "তাপপ্রবাহ", "en": "Heatwave", "why_bn": "আগামী কয়েকদিন খুব গরম", "why_en": "very hot days ahead"},
    {"id": "flood", "kind": "heavy_rain", "on": True, "rain_mm": 100, "lead": 5, "clinics": ["Internal medicine", "Paediatrics"],
     "bn": "পানিবাহিত রোগ", "en": "Waterborne illness", "why_bn": "৩ দিনে ভারী বৃষ্টি, জলাবদ্ধতার ঝুঁকি",
     "why_en": "heavy rain over 3 days, risk of waterlogging"},
    {"id": "dengue_season", "kind": "season", "on": True, "months": [6, 7, 8, 9, 10], "lead": 0,
     "clinics": ["Internal medicine", "Paediatrics"], "bn": "ডেঙ্গু মৌসুম", "en": "Dengue season",
     "why_bn": "জুন থেকে অক্টোবর ডেঙ্গুর মৌসুম", "why_en": "June to October is dengue season"},
    {"id": "winter", "kind": "season", "on": True, "months": [12, 1, 2], "lead": 0, "clinics": ["Paediatrics", "Internal medicine", "Cardiology"],
     "bn": "শীতের মৌসুম", "en": "Winter season", "why_bn": "ডিসেম্বর থেকে ফেব্রুয়ারি শ্বাসকষ্টের রোগী বাড়ে",
     "why_en": "December to February brings more breathing problems"},
]

# What to stock up on when a rule fires (only items the hospital keeps in stock are ordered)
PLAYBOOK_STOCK = {
    "dengue": ["Normal saline 0.9% 1000 ml", "Paracetamol 500 mg tablet", "IV infusion set", "IV cannula 20G"],
    "dengue_season": ["Normal saline 0.9% 1000 ml", "Paracetamol 500 mg tablet", "IV infusion set"],
    "cold": ["Salbutamol nebuliser solution", "Nebuliser mask kit", "Oxygen face mask", "Paracetamol 500 mg tablet"],
    "winter": ["Salbutamol nebuliser solution", "Nebuliser mask kit", "Paracetamol 500 mg tablet"],
    "heat": ["Oral rehydration salt sachet", "Normal saline 0.9% 1000 ml", "Cholera saline 1000 ml"],
    "flood": ["Oral rehydration salt sachet", "Cholera saline 1000 ml", "Paediatric saline 0.45% 500 ml"],
}


def bn(x):
    return str(x).translate(BN)


# ------------------------------------------------------------------ tables and settings

def ensure(con):
    con.executescript("""
    CREATE TABLE IF NOT EXISTS daily_load (day TEXT, clinic TEXT, visits INTEGER, fever INTEGER, admissions INTEGER, source TEXT,
        PRIMARY KEY (day, clinic, source));
    CREATE TABLE IF NOT EXISTS weather_days (day TEXT PRIMARY KEY, tmax REAL, tmin REAL, rain REAL, humidity REAL, source TEXT, fetched_at TEXT);
    CREATE TABLE IF NOT EXISTS surge_alerts (id INTEGER PRIMARY KEY, clinic TEXT, level TEXT, reason TEXT, session_day TEXT,
        status TEXT, exc_id INTEGER, created_at TEXT, covered_by TEXT);
    CREATE TABLE IF NOT EXISTS doctor_links (provider_id INTEGER PRIMARY KEY, token TEXT, chat_id TEXT, linked_at TEXT);
    CREATE TABLE IF NOT EXISTS surge_replies (id INTEGER PRIMARY KEY, alert_id INTEGER, provider_id INTEGER, choice TEXT, at TEXT);
    """)


def get_setting(con, key, default):
    r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(r["value"]) if r else default


def put_setting(con, who, key, val):
    if con.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
        db.write(con, who, "UPDATE settings SET value=? WHERE key=?", (json.dumps(val), key))
    else:
        db.write(con, who, "INSERT INTO settings (key, value) VALUES (?,?)", (key, json.dumps(val)))


def rules(con):
    saved = {r["id"]: r for r in get_setting(con, "surge_rules", [])}
    return [{**d, **{k: v for k, v in saved.get(d["id"], {}).items() if k in d}} for d in DEFAULT_RULES]


def source(con):
    return get_setting(con, "surge_source", "demo")


# ------------------------------------------------------------------ demo history (clearly labelled as simulated)

def _season(clinic, d):
    """A plausible seasonal multiplier for one department on one day. Demo data only."""
    doy = d.timetuple().tm_yday
    bump = lambda centre, width, height: height * math.exp(-((min(abs(doy - centre), 365 - abs(doy - centre))) / width) ** 2)
    dengue = bump(255, 38, 1.0)                 # peak mid-September
    winter = bump(10, 32, 1.0)                  # peak early January
    summer = bump(135, 30, 1.0)                 # diarrhoea and heat, mid-May
    return {"Internal medicine": 1 + 1.1 * dengue + 0.25 * winter + 0.35 * summer,
            "Paediatrics": 1 + 0.6 * dengue + 0.8 * winter + 0.3 * summer,
            "Cardiology": 1 + 0.3 * winter,
            "Orthopaedics": 1.0, "General surgery": 1 + 0.08 * dengue, "Obstetrics": 1.0}[clinic], dengue


BASE = {"Internal medicine": 30, "Paediatrics": 20, "Cardiology": 13, "Orthopaedics": 14, "General surgery": 12, "Obstetrics": 11}
ADM_RATE = {"Internal medicine": .09, "Paediatrics": .1, "Cardiology": .08, "Orthopaedics": .05, "General surgery": .07, "Obstetrics": .06}


def seed_demo(con, days=730):
    """Two years of simulated daily visits, so the radar has a history to compare with. Marked source='demo'."""
    if con.execute("SELECT 1 FROM daily_load WHERE source='demo' LIMIT 1").fetchone():
        return
    rng = random.Random(20261210)
    today = date.today()
    rows = []
    for i in range(days, 0, -1):
        d = today - timedelta(days=i)
        wk = {4: .45, 5: .85}.get(d.weekday(), 1.0)          # Friday quiet, Saturday lighter
        for c in CLINICS:
            mult, dengue = _season(c, d)
            mu = BASE[c] * mult * wk * (1 + 0.04 * (d.year - today.year + 1))   # slow growth year on year
            v = max(0, int(rng.gauss(mu, mu ** 0.5)))
            fever = int(v * (0.12 + (0.45 * dengue if c in ("Internal medicine", "Paediatrics") else 0)))
            adm = sum(rng.random() < ADM_RATE[c] * (1 + 0.5 * dengue) for _ in range(v))
            rows.append((d.isoformat(), c, v, fever, adm, "demo"))
    con.executemany("INSERT OR REPLACE INTO daily_load (day, clinic, visits, fever, admissions, source) VALUES (?,?,?,?,?,?)", rows)
    con.commit()


def rollup_live(con, who="surge"):
    """Real counts from appointments, per department and day (used when the hospital switches to its own data)."""
    rows = con.execute("SELECT date(a.start) d, pr.clinic c, COUNT(*) v, "
                       "SUM(CASE WHEN lower(coalesce(a.note,'')) LIKE '%fever%' OR coalesce(a.note,'') LIKE '%জ্বর%' OR lower(coalesce(a.note,'')) LIKE '%jor%' THEN 1 ELSE 0 END) f "
                       "FROM appointments a JOIN providers pr ON pr.id=a.provider_id WHERE a.status NOT IN ('cancelled') "
                       "AND date(a.start)<date('now','localtime') GROUP BY d, c").fetchall()
    for r in rows:
        db.write(con, who, "DELETE FROM daily_load WHERE day=? AND clinic=? AND source='live'", (r["d"], r["c"]))
        db.write(con, who, "INSERT INTO daily_load (day, clinic, visits, fever, admissions, source) VALUES (?,?,?,?,?,?)",
                 (r["d"], r["c"], r["v"], r["f"] or 0, 0, "live"))
    return len(rows)


def series(con, clinic, src):
    q = "SELECT day, visits, fever, admissions FROM daily_load WHERE clinic=? AND source=? ORDER BY day"
    return {date.fromisoformat(r["day"]): r for r in con.execute(q, (clinic, src))}


# ------------------------------------------------------------------ weather

def fetch_weather(con, who="surge"):
    """Last 14 days and next 7 days for Dhaka from Open-Meteo (free, no key). Falls back to monthly normals."""
    import urllib.request
    url = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s&timezone=Asia%%2FDhaka&past_days=14&forecast_days=7"
           "&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,relative_humidity_2m_mean") % DHAKA
    try:
        with urllib.request.urlopen(url, timeout=6) as r:
            d = json.load(r)["daily"]
        for i, day in enumerate(d["time"]):
            hum = (d.get("relative_humidity_2m_mean") or [None] * len(d["time"]))[i]
            db.write(con, who, "DELETE FROM weather_days WHERE day=?", (day,))
            db.write(con, who, "INSERT INTO weather_days (day, tmax, tmin, rain, humidity, source, fetched_at) VALUES (?,?,?,?,?,?,?)",
                     (day, d["temperature_2m_max"][i], d["temperature_2m_min"][i], d["precipitation_sum"][i] or 0, hum, "live", iso(now())))
        return "live"
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning("weather fetch failed: %s", e)
        return "estimated"


def weather(con):
    """21 days of weather around today: live where we have it, otherwise the month's normal."""
    today = date.today()
    have = {r["day"]: dict(r) for r in con.execute("SELECT * FROM weather_days WHERE day>=? AND day<=?",
                                                   ((today - timedelta(days=14)).isoformat(), (today + timedelta(days=6)).isoformat()))}
    out = []
    for i in range(-14, 7):
        d = today + timedelta(days=i)
        w = have.get(d.isoformat())
        if not w:
            tx, tn, rn, hu = NORMALS[d.month]
            w = {"day": d.isoformat(), "tmax": tx, "tmin": tn, "rain": rn, "humidity": hu, "source": "estimated"}
        w["d"] = d
        out.append(w)
    return out


def signals(con, wx=None):
    """Which weather and season rules are firing now."""
    wx = wx or weather(con)
    past = [w for w in wx if w["d"] < date.today()]
    ahead = [w for w in wx if w["d"] >= date.today()]
    avg = lambda xs: sum(xs) / len(xs) if xs else 0
    out = []
    for r in rules(con):
        if not r["on"]:
            continue
        k, hit, val = r["kind"], False, ""
        if k == "rain_heat":
            rain = sum(w["rain"] or 0 for w in past)
            tx = avg([w["tmax"] for w in past])
            hu = avg([w["humidity"] for w in past if w["humidity"] is not None]) or None
            hit = rain >= r["rain_mm"] and tx >= r["tmax"] and (hu is None or hu >= r["humidity"])
            val = f"{rain:.0f} mm, {tx:.0f}°C" + (f", {hu:.0f}%" if hu else "")
        elif k == "cold":
            tn = min(w["tmin"] for w in ahead)
            hit, val = tn <= r["tmin"], f"{tn:.0f}°C"
        elif k == "heat":
            tx = max(w["tmax"] for w in ahead)
            hit, val = tx >= r["tmax"], f"{tx:.0f}°C"
        elif k == "heavy_rain":
            r3 = max(sum((x["rain"] or 0) for x in wx[i:i + 3]) for i in range(len(wx) - 2))
            hit, val = r3 >= r["rain_mm"], f"{r3:.0f} mm"
        elif k == "season":
            hit, val = date.today().month in r["months"], ""
        if hit:
            out.append({**r, "value": val})
    return out


# ------------------------------------------------------------------ the forecast

def analyse(con):
    """Per department: level, how far above usual, 14-day forecast, beds, reasons. Cheap enough to run per request."""
    src = source(con)
    today = date.today()
    sig = signals(con)
    out = []
    for c in CLINICS:
        s = series(con, c, src)
        if len(s) < 35:
            out.append({"clinic": c, "level": "green", "enough": False, "signals": [x for x in sig if c in x["clinics"]]})
            continue
        val = lambda d: s[d]["visits"] if d in s else None
        mean = lambda ds: (sum(v for v in (val(d) for d in ds) if v is not None) / max(1, sum(1 for d in ds if val(d) is not None)))
        last7 = [today - timedelta(days=i) for i in range(1, 8)]
        prev28 = [today - timedelta(days=i) for i in range(8, 36)]
        recent, usual = mean(last7), mean(prev28)
        ly = lambda d: d - timedelta(days=364)                       # same weekday last year
        ly_recent = mean([ly(d) for d in last7])
        ly_usual = mean([ly(d) for d in prev28])
        # smooth this week's level with the usual level grown the way last year grew, so one noisy week can't swing the forecast
        trend = (ly_recent / ly_usual) if ly_usual else 1
        base_level = 0.6 * recent + 0.4 * usual * trend
        # weekday shape from the last 8 weeks
        wk = {}
        for i in range(1, 57):
            d = today - timedelta(days=i)
            if val(d) is not None:
                wk.setdefault(d.weekday(), []).append(val(d))
        wk_mean = {k: sum(v) / len(v) for k, v in wk.items()}
        overall = sum(wk_mean.values()) / len(wk_mean) if wk_mean else 1
        wkf = {k: (v / overall if overall else 1) for k, v in wk_mean.items()}
        fc = []
        for i in range(0, 14):
            d = today + timedelta(days=i)
            shape = 1.0
            if ly_recent:
                win = [ly(d + timedelta(days=j)) for j in range(-3, 4)]
                shape = max(.5, min(2.5, mean(win) / ly_recent))
            fc.append({"d": d, "v": base_level * shape * wkf.get(d.weekday(), 1)})
        next7 = sum(x["v"] for x in fc[:7]) / 7
        ratio_now = recent / usual if usual else 1
        ratio_next = next7 / usual if usual else 1
        ly_ratio = recent / ly_recent if ly_recent else None
        fever_share = (sum(s[d]["fever"] for d in last7 if d in s) / max(1, sum(s[d]["visits"] for d in last7 if d in s)))
        fever_usual = (sum(s[d]["fever"] for d in prev28 if d in s) / max(1, sum(s[d]["visits"] for d in prev28 if d in s)))
        score = max(ratio_now, ratio_next)
        # is the rise bigger than normal day-to-day noise? (visit counts vary like a Poisson count)
        z_now = (recent - usual) / math.sqrt(max(usual, 1) / 7)
        z_next = (next7 - usual) / math.sqrt(max(usual, 1) / 7)
        z = max(z_now, z_next)
        lvl = 3 if score >= 1.6 and z >= 3 else 2 if score >= 1.3 and z >= 2.5 else 1 if score >= 1.12 and z >= 1.5 else 0
        mine = [x for x in sig if c in x["clinics"]]
        if mine and score >= 1.05 and lvl < 2:
            lvl += 1                          # weather or season makes a rising trend more serious
        elif mine and lvl == 0:
            lvl = 1                           # weather alone: watch, not alarm
        # beds
        beds = None
        if c in CLINIC_WARD:
            w = con.execute("SELECT w.id, w.name, w.code, COUNT(b.id) cap, SUM(CASE WHEN b.status='occupied' THEN 1 ELSE 0 END) occ "
                            "FROM wards w JOIN beds b ON b.ward_id=w.id WHERE w.code=? GROUP BY w.id", (CLINIC_WARD[c],)).fetchone()
            if w:
                rate = (sum(s[d]["admissions"] for d in prev28 + last7 if d in s) / max(1, sum(s[d]["visits"] for d in prev28 + last7 if d in s)))
                share = 1 / sum(1 for k, v in CLINIC_WARD.items() if v == CLINIC_WARD[c])      # wards shared by two departments
                occ, full_in = float(w["occ"] or 0), None
                for i, x in enumerate(fc):
                    occ += x["v"] * rate * share - occ / LOS_DAYS
                    if occ >= w["cap"] and full_in is None:
                        full_in = i + 1
                beds = {"ward": w["name"], "code": w["code"], "cap": w["cap"], "occ": w["occ"] or 0, "full_in": full_in, "peak": min(w["cap"], round(occ))}
        hist = [{"d": today - timedelta(days=i), "v": val(today - timedelta(days=i))} for i in range(60, 0, -1)]
        out.append({"clinic": c, "level": LEVELS[lvl], "lvl": lvl, "enough": True, "recent": recent, "usual": usual, "z": z,
                    "ratio_now": ratio_now, "ratio_next": ratio_next, "ly_ratio": ly_ratio, "fever_share": fever_share,
                    "fever_usual": fever_usual, "forecast": fc, "hist": hist, "beds": beds, "signals": mine,
                    "peak_day": max(fc, key=lambda x: x["v"])["d"]})
    return sorted(out, key=lambda x: (-x.get("lvl", 0), -x.get("ratio_next", 0)))


def reason(a, B):
    """One plain sentence on why a department has its level."""
    parts = []
    pct = lambda r: round((r - 1) * 100)
    if a.get("enough"):
        if a["ratio_now"] >= 1.05:
            parts.append(f"গত ৭ দিনে রোগী স্বাভাবিকের চেয়ে {bn(pct(a['ratio_now']))}% বেশি" if B else f"visits are {pct(a['ratio_now'])}% above usual this week")
        if a["ratio_next"] >= 1.1:
            parts.append(f"আগামী ৭ দিনে আরও {bn(pct(a['ratio_next']))}% বাড়তে পারে" if B else f"the next 7 days may run {pct(a['ratio_next'])}% above usual")
        if a["fever_share"] >= max(.25, a["fever_usual"] * 1.4):
            parts.append(f"জ্বরের রোগী {bn(round(a['fever_share'] * 100))}%" if B else f"{round(a['fever_share'] * 100)}% of visits are for fever")
        if a["beds"] and a["beds"]["full_in"]:
            parts.append(f"{a['beds']['ward']} ওয়ার্ড প্রায় {bn(a['beds']['full_in'])} দিনে ভর্তি হতে পারে" if B
                         else f"{a['beds']['ward']} ward could be full in about {a['beds']['full_in']} days")
    for s in a["signals"]:
        parts.append(f"{s['bn']}: {s['why_bn']}" if B else f"{s['en']}: {s['why_en']}")
    if not parts:
        return "সবকিছু স্বাভাবিক।" if B else "Everything looks normal."
    return ("; ".join(parts) + "।") if B else ("; ".join(parts) + ".")


# ------------------------------------------------------------------ doctors on Telegram

def doctor_link(con, provider_id, who="staff"):
    r = con.execute("SELECT * FROM doctor_links WHERE provider_id=?", (provider_id,)).fetchone()
    if r:
        return dict(r)
    tok = secrets.token_hex(4)
    db.write(con, who, "INSERT INTO doctor_links (provider_id, token) VALUES (?,?)", (provider_id, tok))
    return {"provider_id": provider_id, "token": tok, "chat_id": None, "linked_at": None}


def link_doctor(con, token, chat_id):
    r = con.execute("SELECT d.*, p.name, p.clinic FROM doctor_links d JOIN providers p ON p.id=d.provider_id WHERE d.token=?", (token,)).fetchone()
    if not r:
        return None
    db.write(con, "surge", "UPDATE doctor_links SET chat_id=?, linked_at=? WHERE provider_id=?", (str(chat_id), iso(now()), r["provider_id"]))
    db.log(con, "surge", "linked doctor", "doctor_links", r["provider_id"], f"{r['name']} connected Telegram for surge alerts")
    return r


def doctor_of_chat(con, chat_id):
    return con.execute("SELECT d.*, p.name, p.clinic FROM doctor_links d JOIN providers p ON p.id=d.provider_id WHERE d.chat_id=?",
                       (str(chat_id),)).fetchone()


def next_session_day(after=None):
    d = (after or date.today()) + timedelta(days=1)
    while d.weekday() == 4:   # not Friday
        d += timedelta(days=1)
    return d


def alert_text(a, alert_id, day, B=True):
    lv = LEVEL_TXT[a["level"]][0 if B else 1]
    icon = {"orange": "🟠", "red": "🔴"}.get(a["level"], "🟡")
    head = f"{icon} {lv}: {CLINIC_BN[a['clinic']] if B else a['clinic']}"
    why = reason(a, B)
    beds = ""
    if a.get("beds"):
        b = a["beds"]
        beds = (f"\nএখন {b['ward']} ওয়ার্ডে {bn(b['cap'])}টার মধ্যে {bn(b['occ'])}টা বেড ভর্তি।" if B
                else f"\n{b['ward']} ward has {b['occ']} of {b['cap']} beds in use now.")
    d2 = next_session_day(day)
    ask = (f"\n\nআপনি কি বাড়তি একটা সন্ধ্যার OPD সেশন (৫টা-৮টা) করতে পারবেন?" if B
           else "\n\nCan you take an extra evening OPD session (5 to 8 pm)?")
    note = "\n(এটা সম্ভাবনা, নিশ্চিত না। সিদ্ধান্ত আপনার।)" if B else "\n(This is a likelihood, not a certainty. Your call.)"
    text = f"{head}\n{why}{beds}{ask}{note}"
    lab = lambda d: (f"✅ {DAYS_BN[d.weekday()]}বার সন্ধ্যা ({bn(d.day)} তারিখ)" if B else f"✅ {d:%a %d} evening")
    kb = {"inline_keyboard": [[{"text": lab(day), "callback_data": f"sg:{alert_id}:{day.isoformat()}"}],
                              [{"text": lab(d2), "callback_data": f"sg:{alert_id}:{d2.isoformat()}"}],
                              [{"text": "❌ পারবো না" if B else "❌ Can't", "callback_data": f"sg:{alert_id}:no"}]]}
    return text, kb


def open_session(con, alert_id, provider_id, day, who):
    """A doctor said yes: open 5-8 pm OPD slots that day. Returns how many slots were opened."""
    p = con.execute("SELECT * FROM providers WHERE id=?", (provider_id,)).fetchone()
    step = 20
    first = con.execute("SELECT start FROM slots WHERE provider_id=? ORDER BY start LIMIT 2", (provider_id,)).fetchall()
    if len(first) == 2:
        step = max(10, min(30, int((datetime.fromisoformat(first[1]["start"]) - datetime.fromisoformat(first[0]["start"])).total_seconds() // 60)))
    n = 0
    t = datetime.combine(date.fromisoformat(day), datetime.min.time()) + timedelta(hours=17)
    end = t + timedelta(hours=3)
    while t < end:
        if not con.execute("SELECT 1 FROM slots WHERE provider_id=? AND start=?", (provider_id, t.strftime("%Y-%m-%d %H:%M"))).fetchone():
            db.write(con, "scheduling", "INSERT INTO slots (provider_id, start, status) VALUES (?,?,?)", (provider_id, t.strftime("%Y-%m-%d %H:%M"), "free"))
            n += 1
        t += timedelta(minutes=step)
    al = con.execute("SELECT * FROM surge_alerts WHERE id=?", (alert_id,)).fetchone()
    db.write(con, "surge", "UPDATE surge_alerts SET status='covered', covered_by=? WHERE id=?", (f"{p['name']} {day} 17:00-20:00", alert_id))
    if al and al["exc_id"]:
        e = con.execute("SELECT status FROM exceptions WHERE id=?", (al["exc_id"],)).fetchone()
        if e and e["status"] == "open":
            db.write(con, "surge", "UPDATE exceptions SET status='approved', resolved_by=?, resolved_at=? WHERE id=?", (who, iso(now()), al["exc_id"]))
    db.log(con, who, "extra session", "slots", provider_id, f"{p['name']}: {n} evening slots opened on {day} for a {al['clinic'] if al else ''} surge")
    return n


def record_reply(con, alert_id, provider_id, choice, who):
    db.write(con, "surge", "INSERT INTO surge_replies (alert_id, provider_id, choice, at) VALUES (?,?,?,?)", (alert_id, provider_id, choice, iso(now())))
    if choice != "no":
        return open_session(con, alert_id, provider_id, choice, who)
    al = con.execute("SELECT * FROM surge_alerts WHERE id=?", (alert_id,)).fetchone()
    docs = [r["id"] for r in con.execute("SELECT id FROM providers WHERE clinic=?", (al["clinic"],))]
    said_no = {r["provider_id"] for r in con.execute("SELECT provider_id FROM surge_replies WHERE alert_id=? AND choice='no'", (alert_id,))}
    if set(docs) <= said_no:
        db.write(con, "surge", "UPDATE surge_alerts SET status='uncovered' WHERE id=?", (alert_id,))
        if al["exc_id"]:
            db.write(con, "surge", "UPDATE exceptions SET detail=detail || ? WHERE id=?",
                     (" Every doctor in this department said they can't. Consider a locum or moving a doctor from a quieter department.", al["exc_id"]))
    db.log(con, who, "declined session", "surge_alerts", alert_id, "Doctor can't take an extra session")
    return 0


# ------------------------------------------------------------------ the agent run

def run(con, send=None, stock_lookup=None, who="surge"):
    """Daily: refresh data and weather, work out levels, raise alerts for orange and red departments,
    message their doctors, and put the playbook on Needs a person. `send(chat_id, text, keyboard)` delivers to Telegram."""
    ensure(con)
    seed_demo(con)
    if source(con) == "live":
        rollup_live(con, who)
    wsrc = fetch_weather(con, who)
    res = analyse(con)
    raised, messaged = 0, 0
    for a in res:
        if a.get("lvl", 0) < 2:
            continue
        recent = con.execute("SELECT level FROM surge_alerts WHERE clinic=? AND created_at>=? ORDER BY id DESC LIMIT 1",
                             (a["clinic"], iso(now() - timedelta(days=3)))).fetchone()
        if recent and LEVELS.index(recent["level"]) >= a["lvl"]:
            continue                                      # already warned about this, and it hasn't got worse
        day = next_session_day()
        why_en = reason(a, False)
        cur = db.write(con, who, "INSERT INTO surge_alerts (clinic, level, reason, session_day, status, created_at) VALUES (?,?,?,?,?,?)",
                       (a["clinic"], a["level"], why_en, day.isoformat(), "asked", iso(now())))
        aid = cur.lastrowid
        exc = db.raise_exception(con, who, "surge", f"{LEVEL_TXT[a['level']][1]}: {a['clinic']} is under pressure",
                                 f"{why_en[0].upper() + why_en[1:]} The doctors were asked on Telegram for an extra evening session; "
                                 f"the slots open by themselves when one says yes. Approve once the department is covered.",
                                 {"type": "ack", "surge_alert": aid})
        db.write(con, who, "UPDATE surge_alerts SET exc_id=? WHERE id=?", (exc, aid))
        # playbook: stock
        items = []
        for s in a["signals"]:
            items += PLAYBOOK_STOCK.get(s["id"], [])
        items = list(dict.fromkeys(items))
        if items:
            have = [r for r in con.execute("SELECT * FROM inventory WHERE item IN (%s) AND on_hand IS NOT NULL" % ",".join("?" * len(items)), items)]
            if have:
                db.raise_exception(con, who, "surge_stock", f"Stock up for {a['clinic']}: {', '.join(r['item'].split(' ')[0] for r in have)}",
                                   "Order the usual reorder quantity of: " + "; ".join(f"{r['item']} (on hand {r['on_hand']}, order {r['reorder_qty']})" for r in have)
                                   + ". Approve to place the orders.", {"type": "surge_stock", "items": [r["id"] for r in have]})
        if a.get("beds") and a["beds"]["full_in"] and a["beds"]["full_in"] <= 7:
            db.raise_exception(con, who, "surge_beds", f"{a['beds']['ward']} ward may be full in {a['beds']['full_in']} days",
                               "Consider an extra night nurse on this ward, chasing due discharges early, and which non-urgent admissions "
                               "could wait. These are suggestions for the ward manager and doctors to decide.", {"type": "ack"})
        if a["lvl"] >= 3:
            db.raise_exception(con, who, "surge_ambulance", f"Crisis in {a['clinic']}: keep an extra ambulance on duty",
                               "Consider bringing an off-duty ambulance and driver on standby for the next few days. Ambulances page.", {"type": "ack"})
        raised += 1
        if send:
            for d in con.execute("SELECT d.*, p.id pid FROM providers p JOIN doctor_links d ON d.provider_id=p.id WHERE p.clinic=? AND d.chat_id IS NOT NULL",
                                 (a["clinic"],)):
                text, kb = alert_text(a, aid, day, True)
                send(d["chat_id"], text, kb)
                messaged += 1
        db.log(con, who, "surge alert", "surge_alerts", aid, f"{a['clinic']} {a['level']}: {why_en}")
    # Sunday: the week ahead for every connected doctor
    if send and date.today().weekday() == 6 and get_setting(con, "surge_weekly", "") != date.today().isoformat():
        for d in con.execute("SELECT d.chat_id, p.clinic FROM doctor_links d JOIN providers p ON p.id=d.provider_id WHERE d.chat_id IS NOT NULL"):
            a = next((x for x in res if x["clinic"] == d["clinic"]), None)
            if a:
                lv = LEVEL_TXT[a["level"]][0]
                send(d["chat_id"], f"📅 এই সপ্তাহের পূর্বাভাস, {CLINIC_BN[a['clinic']]}: {lv}।\n{reason(a, True)}", None)
                messaged += 1
        put_setting(con, who, "surge_weekly", date.today().isoformat())
    levels = ", ".join(f"{a['clinic']} {a['level']}" for a in res if a.get("lvl", 0) >= 1) or "all normal"
    return f"{levels}. {raised} new alerts, {messaged} doctor messages. Weather: {wsrc}"


def summary(con, B=True):
    """One or two sentences for the voice assistant and the daily update."""
    res = analyse(con)
    hot = [a for a in res if a.get("lvl", 0) >= 2]
    watch = [a for a in res if a.get("lvl", 0) == 1]
    if not hot and not watch:
        return "সব বিভাগে রোগীর চাপ স্বাভাবিক।" if B else "Patient load is normal in every department."
    out = []
    for a in hot:
        out.append((f"{CLINIC_BN[a['clinic']]} {LEVEL_TXT[a['level']][0]}: {reason(a, True)}") if B else
                   (f"{a['clinic']} is on {LEVEL_TXT[a['level']][1].lower()}: {reason(a, False)}"))
    if watch:
        names = ", ".join(CLINIC_BN[a["clinic"]] if B else a["clinic"] for a in watch)
        out.append(f"নজরে রাখুন: {names}।" if B else f"Watch: {names}.")
    return " ".join(out)
