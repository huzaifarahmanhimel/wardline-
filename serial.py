"""Live serial tracker. Works out where each patient is in their doctor's line today, how fast the doctor
is actually seeing people, and sends Telegram updates when the patient's turn gets close.

Everything is computed from the appointments table. Nothing here is clinical: it only says who is next
and roughly when. Each update is sent once (serial_alerts keeps track) and logged to the patient's messages."""
from datetime import date, datetime, timedelta

import db
from db import iso, now

BN = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")
MISSED_AFTER = 90          # minutes past their time with no check-in: treated as not coming
DEFAULT_PACE = 15          # minutes per patient before the doctor has seen anyone today


def bn(x):
    return str(x).translate(BN)


def ensure(con):
    con.execute("CREATE TABLE IF NOT EXISTS serial_alerts (id INTEGER PRIMARY KEY, appointment_id INTEGER, stage TEXT, sent_at TEXT, "
                "UNIQUE(appointment_id, stage))")


def pace(con, provider_id, day=None):
    """Minutes per patient today, from the gaps between this doctor's finished visits. Falls back to the slot length."""
    day = day or date.today().isoformat()
    done = [datetime.fromisoformat(r["status_at"]) for r in con.execute(
        "SELECT status_at FROM appointments WHERE provider_id=? AND date(start)=? AND status IN ('completed','billed') "
        "AND status_at IS NOT NULL AND date(status_at)=? ORDER BY status_at", (provider_id, day, day))]
    gaps = sorted(m for m in ((b - a).total_seconds() / 60 for a, b in zip(done, done[1:])) if 3 <= m <= 60)
    if len(gaps) >= 2:
        return max(5, round(gaps[len(gaps) // 2])), "measured"
    s = [datetime.fromisoformat(r["start"]) for r in con.execute(
        "SELECT start FROM slots WHERE provider_id=? ORDER BY start LIMIT 2", (provider_id,))]
    if len(s) == 2 and 5 <= (s[1] - s[0]).total_seconds() / 60 <= 60:
        return int((s[1] - s[0]).total_seconds() // 60), "slot length"
    return DEFAULT_PACE, "default"


def line(con, provider_id):
    """Today's line for one doctor, in serial order. Each entry knows how many are ahead and its expected time."""
    t = now()
    today = date.today().isoformat()
    rows = [dict(r) for r in con.execute(
        "SELECT a.*, p.name, p.language FROM appointments a JOIN patients p ON p.id=a.patient_id "
        "WHERE a.provider_id=? AND date(a.start)=? AND a.status NOT IN ('cancelled') ORDER BY a.start, a.id", (provider_id, today))]
    mins, how = pace(con, provider_id)
    serial = 0
    ahead = 0
    out = []
    for r in rows:
        serial += 1
        r["serial"] = serial
        st = datetime.fromisoformat(r["start"])
        gone = r["status"] in ("completed", "billed", "no-show")
        missed = r["status"] == "booked" and st < t - timedelta(minutes=MISSED_AFTER)
        if gone or missed:
            continue
        r["ahead"] = ahead
        eta = max(st, t + timedelta(minutes=ahead * mins))
        r["eta"] = eta
        r["late_by"] = max(0, int((eta - st).total_seconds() // 60))
        out.append(r)
        ahead += 1
    return out, mins, how


def where(con, appt_id):
    """One patient's place in today's line, or None if they aren't in it."""
    a = con.execute("SELECT provider_id FROM appointments WHERE id=?", (appt_id,)).fetchone()
    if not a:
        return None
    rows, mins, how = line(con, a["provider_id"])
    me = next((r for r in rows if r["id"] == appt_id), None)
    if me:
        me["pace"], me["pace_how"] = mins, how
    return me


def board(con):
    """Per doctor: pace, how late they are running and how many are in line. For the staff screens."""
    out = {}
    for p in con.execute("SELECT id FROM providers"):
        rows, mins, how = line(con, p["id"])
        present = [r for r in rows if r["status"] == "checked in"]
        out[p["id"]] = {"pace": mins, "pace_how": how, "in_line": len(rows), "present": len(present),
                        "late_by": rows[0]["late_by"] if rows else 0}
    return out


# ------------------------------------------------------------------ messages

def text_for(stage, r, prov, room, B):
    eta = r["eta"].strftime("%H:%M")
    late = f" ডাক্তার প্রায় {bn(r['late_by'])} মিনিট দেরিতে চলছেন।" if B and r["late_by"] >= 15 else \
        (f" The doctor is running about {r['late_by']} minutes late." if r["late_by"] >= 15 else "")
    if stage == "checkin":
        return (f"চেক-ইন হয়েছে। আপনার সিরিয়াল নম্বর {bn(r['serial'])}, আপনার আগে {bn(r['ahead'])} জন। আনুমানিক {bn(eta)} এ ডাক পড়বে ({prov}, রুম {room})।{late} "
                f"আপনার পালা কাছে এলে এখানে জানিয়ে দেবো।") if B else \
               (f"You're checked in. Your serial number is {r['serial']}, with {r['ahead']} ahead of you. Expected around {eta} ({prov}, room {room}).{late} "
                f"I'll message you here when your turn is close.")
    if stage == "come" and r["ahead"] == 0:
        return (f"আপনার সিরিয়াল ({bn(r['serial'])}) এসে গেছে, আপনিই পরের জন। এখন হাসপাতালে চলে আসুন এবং রিসেপশনে চেক-ইন করুন ({prov}, রুম {room})।") if B else \
               (f"Your serial ({r['serial']}) is up next. Please come to the hospital now and check in at reception ({prov}, room {room}).")
    if stage == "come":
        return (f"আপনার সিরিয়াল ({bn(r['serial'])}) কাছে চলে এসেছে, আগে আর {bn(r['ahead'])} জন। আনুমানিক {bn(eta)} এ ডাক পড়বে। এখন হাসপাতালে চলে আসুন এবং রিসেপশনে চেক-ইন করুন।") if B else \
               (f"Your serial ({r['serial']}) is getting close: {r['ahead']} ahead of you, expected around {eta}. Please come to the hospital now and check in at reception.")
    if stage == "near":
        return (f"আপনার আগে আর {bn(r['ahead'])} জন। রুম {room} এর কাছে অপেক্ষা করুন, আনুমানিক {bn(eta)}।") if B else \
               (f"{r['ahead']} {'person' if r['ahead'] == 1 else 'people'} ahead of you now. Please wait near room {room}, around {eta}.")
    return (f"আপনি পরের জন। রুম {room} এ {prov} এর কাছে যাওয়ার জন্য তৈরি থাকুন।") if B else \
           (f"You're next. Please be ready to go in to {prov}, room {room}.")


def stage_of(r):
    if r["status"] == "checked in":
        if r["ahead"] == 0:
            return "next"
        if r["ahead"] <= 2:
            return "near"
        return None
    # booked, not here yet: nudge them when few are ahead and the time is close
    if r["ahead"] <= 3 and r["eta"] - now() <= timedelta(minutes=60):
        return "come"
    return None


def sweep(con, send, hospital_rooms=None):
    """Send any updates that are due across all doctors today. `send(chat_id, text)` delivers a Telegram message.
    Returns how many were sent. Safe to call often: each stage goes out once per visit."""
    ensure(con)
    chats = {}
    for c in con.execute("SELECT patient_id, ext_id FROM chat_sessions WHERE channel='telegram' AND patient_id IS NOT NULL"):
        chats.setdefault(c["patient_id"], []).append(c["ext_id"])
    if not chats:
        return 0
    sent = 0
    for p in con.execute("SELECT * FROM providers").fetchall():
        rows, mins, how = line(con, p["id"])
        for r in rows:
            if r["patient_id"] not in chats:
                continue
            stages = []
            if r["status"] == "checked in" and not _was_sent(con, r["id"], "checkin"):
                stages.append("checkin")
            s = stage_of(r)
            if s and not _was_sent(con, r["id"], s) and not (s == "near" and "checkin" in stages):
                stages.append(s)
            for st in stages[-1:]:   # one message per sweep is enough; the newest stage is the useful one
                B = (r.get("language") or "Bangla") != "English"
                msg = text_for(st, r, p["name"], p["room"], B)
                for chat in chats[r["patient_id"]]:
                    send(chat, msg)
                for s2 in stages:
                    if not _was_sent(con, r["id"], s2):
                        db.write(con, "comms", "INSERT INTO serial_alerts (appointment_id, stage, sent_at) VALUES (?,?,?)", (r["id"], s2, iso(now())))
                db.write(con, "comms", "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at, channel) VALUES (?,?,?,?,?,?,?,?)",
                         (r["patient_id"], "out", "serial update", msg, "sent", iso(now()), iso(now()), "telegram"))
                db.log(con, "comms", "serial update", "appointments", r["id"], f"{st}: serial {r['serial']}, {r['ahead']} ahead")
                sent += 1
    return sent


def _was_sent(con, appt_id, stage):
    return con.execute("SELECT 1 FROM serial_alerts WHERE appointment_id=? AND stage=?", (appt_id, stage)).fetchone() is not None
