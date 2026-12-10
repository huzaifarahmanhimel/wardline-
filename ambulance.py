"""Ambulance dispatch. Patients ask from the website or Telegram with their location; staff see the fleet and the
nearest free ambulance, and dispatch it with one click; the driver gets the job on Telegram and taps through the steps;
the patient follows the ambulance on a live page; the emergency team is told before the ambulance arrives.

It sends and tracks ambulances. It never judges how ill anyone is; that is for the crew and the doctors.
Anyone in a life-threatening emergency is told to call 999 first, on every page."""
import math
import secrets
from datetime import datetime, timedelta

import db
from db import iso, now

HOSPITAL_AT = (23.7465, 90.3760)          # demo hospital in Dhanmondi; change to the real one
CITY_KMH = 18                              # average ambulance speed in Dhaka traffic
BN = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")

# a trip moves forward through these, one tap at a time
STEPS = ["new", "assigned", "en_route", "on_scene", "transporting", "arrived", "closed"]
STEP_TXT = {
    "new": ("অনুরোধ পেয়েছি", "Request received"),
    "assigned": ("অ্যাম্বুলেন্স ঠিক হয়েছে", "Ambulance assigned"),
    "en_route": ("অ্যাম্বুলেন্স রওনা দিয়েছে", "On the way"),
    "on_scene": ("অ্যাম্বুলেন্স পৌঁছে গেছে", "Arrived at you"),
    "transporting": ("হাসপাতালে আনা হচ্ছে", "Bringing you to hospital"),
    "arrived": ("হাসপাতালে পৌঁছেছে", "Reached hospital"),
    "closed": ("সম্পন্ন", "Completed"),
    "cancelled": ("বাতিল", "Cancelled"),
}
AMB_TXT = {"available": "Free", "dispatched": "Going to patient", "on_scene": "With patient", "transporting": "Bringing patient",
           "cleaning": "Cleaning", "offline": "Off duty"}
NEXT = {"assigned": "en_route", "en_route": "on_scene", "on_scene": "transporting", "transporting": "arrived"}
DRIVER_BTN = {"en_route": "🚑 রওনা দিলাম", "on_scene": "📍 রোগীর কাছে পৌঁছেছি", "transporting": "🏥 রোগী নিয়ে ফিরছি",
              "arrived": "✅ হাসপাতালে পৌঁছেছি"}
AMB_STATUS_FOR = {"assigned": "dispatched", "en_route": "dispatched", "on_scene": "on_scene", "transporting": "transporting", "arrived": "cleaning"}


def bn(x):
    return str(x).translate(BN)


def ensure(con):
    con.executescript("""
    CREATE TABLE IF NOT EXISTS ambulances (id INTEGER PRIMARY KEY, code TEXT, plate TEXT, kind TEXT, driver TEXT, driver_phone TEXT,
        status TEXT, lat REAL, lng REAL, seen_at TEXT, token TEXT, chat_id TEXT, status_at TEXT);
    CREATE TABLE IF NOT EXISTS amb_requests (id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT, phone TEXT, lat REAL, lng REAL,
        address TEXT, note TEXT, channel TEXT, chat_id TEXT, status TEXT, ambulance_id INTEGER, eta_min INTEGER, created_at TEXT,
        assigned_at TEXT, on_scene_at TEXT, arrived_at TEXT, closed_at TEXT, dispatcher TEXT, bed_request_id INTEGER, exc_id INTEGER);
    """)
    if not con.execute("SELECT 1 FROM ambulances LIMIT 1").fetchone():
        t = iso(now())
        fleet = [("AMB-1", "Dhaka Metro-Chha 11-2041", "ALS (with oxygen and monitor)", "Kamrul Hasan", "01711-405201", "available", 23.7465, 90.3760),
                 ("AMB-2", "Dhaka Metro-Chha 11-3187", "BLS (with oxygen)", "Jashim Uddin", "01819-552014", "available", 23.8041, 90.3668),
                 ("AMB-3", "Dhaka Metro-Chha 11-0956", "BLS (with oxygen)", "Rubel Mia", "01912-330187", "cleaning", 23.7470, 90.3765),
                 ("AMB-4", "Dhaka Metro-Chha 11-4412", "ALS (with oxygen and monitor)", "Nazmul Islam", "01556-219044", "offline", 23.7466, 90.3761)]
        for f in fleet:
            con.execute("INSERT INTO ambulances (code, plate, kind, driver, driver_phone, status, lat, lng, seen_at, token, status_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)", f + (t, secrets.token_hex(4), t))
        con.commit()


def km(a, b):
    """Straight-line distance in km between (lat, lng) pairs."""
    if None in (a[0], a[1], b[0], b[1]):
        return None
    r = 6371
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def eta(dist_km):
    """Minutes by road: straight line x 1.4 for Dhaka's roads, at city speed, plus a few minutes to set off."""
    if dist_km is None:
        return None
    return max(3, round(dist_km * 1.4 / CITY_KMH * 60 + 3))


def options(con, req):
    """Free ambulances, nearest first, with how far and how long."""
    out = []
    for a in con.execute("SELECT * FROM ambulances WHERE status='available'"):
        d = km((a["lat"], a["lng"]), (req["lat"], req["lng"]))
        out.append({"a": a, "km": d, "eta": eta(d)})
    return sorted(out, key=lambda x: (x["km"] is None, x["km"] or 0))


def new_code(con):
    while True:
        c = secrets.token_hex(3).upper()
        if not con.execute("SELECT 1 FROM amb_requests WHERE code=?", (c,)).fetchone():
            return c


def create(con, who, name, phone, lat, lng, address, note, channel, chat_id=None):
    code = new_code(con)
    cur = db.write(con, who, "INSERT INTO amb_requests (code, name, phone, lat, lng, address, note, channel, chat_id, status, created_at) "
                             "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (code, name, phone, lat, lng, address, note, channel, chat_id, "new", iso(now())))
    db.log(con, who, "ambulance request", "amb_requests", cur.lastrowid, f"{name or 'Caller'} {phone} via {channel}")
    return code


def dispatch(con, who, req_id, amb_id, hold_bed_ward=None):
    """Staff sent an ambulance. Tells the driver, the patient and the emergency team. Returns (ok, message)."""
    r = con.execute("SELECT * FROM amb_requests WHERE id=?", (req_id,)).fetchone()
    a = con.execute("SELECT * FROM ambulances WHERE id=?", (amb_id,)).fetchone()
    if not r or r["status"] != "new":
        return False, "That request has already been handled"
    if not a or a["status"] != "available":
        return False, "That ambulance is no longer free"
    m = eta(km((a["lat"], a["lng"]), (r["lat"], r["lng"])))
    if m is None:
        m = 20      # address only: a typical city trip until the driver shares a location
    db.write(con, who, "UPDATE amb_requests SET status='assigned', ambulance_id=?, eta_min=?, assigned_at=?, dispatcher=? WHERE id=?",
             (a["id"], m, iso(now()), who, r["id"]))
    db.write(con, who, "UPDATE ambulances SET status='dispatched', status_at=? WHERE id=?", (iso(now()), a["id"]))
    back = eta(km((r["lat"], r["lng"]), HOSPITAL_AT))
    reach = (m or 0) + 8 + (back or 0)
    exc = db.raise_exception(con, "ambulance", "incoming", f"Incoming by ambulance in about {reach} min: {r['name'] or 'caller'}",
                             f"{a['code']} ({a['kind']}) is going to {r['address'] or 'the shared location'}. "
                             f"Caller says: {r['note'] or 'nothing given'}. Phone {r['phone']}. Expected at the hospital in about {reach} minutes. "
                             f"Emergency team: get ready to receive. Approve when the patient has been handed over.", {"type": "ack"})
    db.write(con, who, "UPDATE amb_requests SET exc_id=? WHERE id=?", (exc, r["id"]))
    if hold_bed_ward:
        p = con.execute("SELECT id FROM patients WHERE replace(phone,'-','') LIKE ?", (f"%{(r['phone'] or '')[-10:]}",)).fetchone() if r["phone"] else None
        if p:
            cur = db.write(con, who, "INSERT INTO bed_requests (patient_id, ward_id, source, priority, status, created_at) VALUES (?,?,?,?,?,?)",
                           (p["id"], hold_bed_ward, "Ambulance", "urgent", "waiting", iso(now())))
            db.write(con, who, "UPDATE amb_requests SET bed_request_id=? WHERE id=?", (cur.lastrowid, r["id"]))
    db.log(con, who, "dispatched", "amb_requests", r["id"], f"{a['code']} to {r['name'] or 'caller'}, about {m} min away")
    return True, f"{a['code']} sent, about {m} min away"


def advance(con, who, req_id, to=None):
    """Move a trip to its next step (driver tap or staff click)."""
    r = con.execute("SELECT * FROM amb_requests WHERE id=?", (req_id,)).fetchone()
    if not r or r["status"] not in NEXT:
        return None
    to = to or NEXT[r["status"]]
    if to != NEXT[r["status"]]:
        return None
    col = {"on_scene": "on_scene_at", "arrived": "arrived_at"}.get(to)
    db.write(con, who, f"UPDATE amb_requests SET status=?{', ' + col + '=?' if col else ''} WHERE id=?",
             (to, iso(now()), r["id"]) if col else (to, r["id"]))
    db.write(con, who, "UPDATE ambulances SET status=?, status_at=? WHERE id=?", (AMB_STATUS_FOR[to], iso(now()), r["ambulance_id"]))
    if to == "arrived":
        db.write(con, who, "UPDATE ambulances SET lat=?, lng=?, seen_at=? WHERE id=?", (HOSPITAL_AT[0], HOSPITAL_AT[1], iso(now()), r["ambulance_id"]))
    db.log(con, who, to.replace("_", " "), "amb_requests", r["id"], STEP_TXT[to][1])
    return to


def ready(con, who, amb_id):
    """Cleaned and restocked: the ambulance is free again, and its last trip is closed."""
    db.write(con, who, "UPDATE ambulances SET status='available', status_at=? WHERE id=?", (iso(now()), amb_id))
    for r in con.execute("SELECT id FROM amb_requests WHERE ambulance_id=? AND status='arrived'", (amb_id,)):
        db.write(con, who, "UPDATE amb_requests SET status='closed', closed_at=? WHERE id=?", (iso(now()), r["id"]))
    db.log(con, who, "ready", "ambulances", amb_id, "Cleaned and back in service")


def cancel(con, who, req_id, why=""):
    r = con.execute("SELECT * FROM amb_requests WHERE id=?", (req_id,)).fetchone()
    if not r or r["status"] in ("arrived", "closed", "cancelled"):
        return False
    db.write(con, who, "UPDATE amb_requests SET status='cancelled', closed_at=? WHERE id=?", (iso(now()), r["id"]))
    if r["ambulance_id"]:
        db.write(con, who, "UPDATE ambulances SET status='available', status_at=? WHERE id=?", (iso(now()), r["ambulance_id"]))
    if r["exc_id"]:
        db.write(con, who, "UPDATE exceptions SET status='rejected', resolved_by=?, resolved_at=? WHERE id=? AND status='open'", (who, iso(now()), r["exc_id"]))
    db.log(con, who, "cancelled", "amb_requests", r["id"], why or "Ambulance request cancelled")
    return True


def live(con, code, B=True):
    """What the patient's tracking page shows."""
    r = con.execute("SELECT * FROM amb_requests WHERE code=?", (code.upper(),)).fetchone()
    if not r:
        return None
    a = con.execute("SELECT * FROM ambulances WHERE id=?", (r["ambulance_id"],)).fetchone() if r["ambulance_id"] else None
    d = dict(r)
    d["step"] = STEPS.index(r["status"]) if r["status"] in STEPS else -1
    d["step_txt"] = STEP_TXT.get(r["status"], ("", ""))[0 if B else 1]
    if a:
        d["amb"] = {"code": a["code"], "plate": a["plate"], "kind": a["kind"], "driver": a["driver"], "phone": a["driver_phone"],
                    "lat": a["lat"], "lng": a["lng"], "seen": a["seen_at"]}
        if r["status"] in ("assigned", "en_route"):
            dist = km((a["lat"], a["lng"]), (r["lat"], r["lng"]))
            d["km"] = round(dist, 1) if dist is not None else None
            d["eta"] = eta(dist)
            if d["eta"] is None and r["eta_min"] and r["assigned_at"]:
                gone = (now() - datetime.fromisoformat(r["assigned_at"])).total_seconds() / 60
                d["eta"] = max(2, round(r["eta_min"] - gone))
        elif r["status"] == "transporting":
            dist = km((a["lat"], a["lng"]), HOSPITAL_AT)
            d["km"] = round(dist, 1) if dist is not None else None
            d["eta"] = eta(dist)
    return d


def stats(con):
    day = now().strftime("%Y-%m-%d")
    rows = con.execute("SELECT * FROM amb_requests WHERE date(created_at)=?", (day,)).fetchall()
    mins = lambda a, b: (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60
    disp = [mins(r["created_at"], r["assigned_at"]) for r in rows if r["assigned_at"]]
    reach = [mins(r["created_at"], r["on_scene_at"]) for r in rows if r["on_scene_at"]]
    return {"today": len(rows), "open": sum(1 for r in rows if r["status"] not in ("closed", "cancelled", "arrived")),
            "dispatch": round(sum(disp) / len(disp), 1) if disp else None, "reach": round(sum(reach) / len(reach)) if reach else None,
            "free": con.execute("SELECT COUNT(*) FROM ambulances WHERE status='available'").fetchone()[0],
            "fleet": con.execute("SELECT COUNT(*) FROM ambulances WHERE status!='offline'").fetchone()[0]}


def check(con, who="ambulance"):
    """The agent's run: chase requests nobody has dispatched, and ambulances stuck in cleaning."""
    n = 0
    for r in con.execute("SELECT * FROM amb_requests WHERE status='new' AND created_at<=?", (iso(now() - timedelta(minutes=3)),)):
        db.raise_exception(con, who, "amb_waiting", f"Ambulance request waiting {int((now() - datetime.fromisoformat(r['created_at'])).total_seconds() // 60)}+ min: {r['name'] or r['phone']}",
                           f"No ambulance has been sent yet for {r['address'] or 'a shared location'} (phone {r['phone']}). Open the Ambulances page to dispatch, "
                           f"or call the patient and advise 999 if none is free.", {"type": "ack"})
        n += 1
    for a in con.execute("SELECT * FROM ambulances WHERE status='cleaning' AND status_at<=?", (iso(now() - timedelta(minutes=40)),)):
        db.raise_exception(con, who, "amb_cleaning", f"{a['code']} has been in cleaning over 40 min",
                           "Mark it ready on the Ambulances page once it's cleaned and restocked.", {"type": "ack"})
        n += 1
    s = stats(con)
    return f"{s['free']} of {s['fleet']} ambulances free, {s['open']} open trips, {n} reminders"
