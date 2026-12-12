"""Follow-up care: what a patient takes, when it runs out, the next doctor visit, and what is still to pay.

Wardline never decides a medicine, a dose or a duration. A clinician or nurse types the prescription in at
discharge or after a visit; this module only remembers it and reminds the patient:

  1. Dose reminders       at each time the clinician set, on Telegram with a "taken" button
  2. Running-out alerts   two days before a course ends, with a link to book the follow-up visit
  3. Follow-up visits     reminded before the date, staff told if the patient never came back
  4. Payment reminders    before a bill is due, when it is due, and staff told when it is a week late
  5. Pharmacy outlook     what today's courses will use in the next 14 days, so the store can order ahead
"""
import re
import secrets
from datetime import date, datetime, timedelta

import db
from db import iso, log, now, raise_exception, write

DUE_DAYS = 7                 # a patient bill is due this many days after it is made
DOSE_WINDOW_MIN = 45         # a dose reminder still goes out up to this long after its time
SLOTS = {"সকাল": "08:00", "দুপুর": "14:00", "রাত": "21:00", "morning": "08:00", "noon": "14:00", "night": "21:00"}
BN = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")


def bn(x):
    return str(x).translate(BN)


def taka(n):
    return "৳" + f"{int(n):,}"


SCHEMA = """
CREATE TABLE IF NOT EXISTS rx (
    id INTEGER PRIMARY KEY, patient_id INTEGER, drug TEXT, dose TEXT, times TEXT, days INTEGER, start_date TEXT,
    note TEXT, item_id INTEGER, status TEXT DEFAULT 'active', added_by TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS rx_events (
    id INTEGER PRIMARY KEY, rx_id INTEGER, patient_id INTEGER, kind TEXT, key TEXT, ts TEXT, UNIQUE(kind, key)
);
CREATE TABLE IF NOT EXISTS fu_visits (
    id INTEGER PRIMARY KEY, patient_id INTEGER, due_on TEXT, provider_id INTEGER, note TEXT,
    status TEXT DEFAULT 'open', added_by TEXT, created_at TEXT
);
"""


def ensure(con):
    con.executescript(SCHEMA)
    if "follow_code" not in {r[1] for r in con.execute("PRAGMA table_info(patients)")}:
        con.execute("ALTER TABLE patients ADD COLUMN follow_code TEXT")
    for r in con.execute("SELECT id FROM patients WHERE follow_code IS NULL").fetchall():
        con.execute("UPDATE patients SET follow_code=? WHERE id=?", (secrets.token_hex(4).upper(), r["id"]))


# ------------------------------------------------------------------ courses

def parse_times(s):
    out = []
    for t in re.split(r"[,\s]+", (s or "").strip()):
        t = SLOTS.get(t.lower(), SLOTS.get(t, t))
        m = re.match(r"^(\d{1,2}):(\d{2})$", t)
        if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
            out.append(f"{int(m.group(1)):02d}:{m.group(2)}")
    return sorted(set(out))


def per_dose(dose):
    """Units in one dose, from the clinician's own text ("2 tablets" -> 2). Defaults to 1."""
    m = re.match(r"^\s*(\d+)", dose or "")
    return int(m.group(1)) if m else 1


def last_day(r):
    return date.fromisoformat(r["start_date"]) + timedelta(days=max(1, r["days"]) - 1)


def days_left(r, today=None):
    today = today or date.today()
    return max(0, (last_day(r) - today).days + 1)


def label_time(t, B=True):
    h, m = int(t[:2]), t[3:]
    if not B:
        return f"{h % 12 or 12}:{m} {'am' if h < 12 else 'pm'}"
    part = "সকাল" if 4 <= h < 12 else "দুপুর" if 12 <= h < 16 else "বিকেল" if 16 <= h < 18 else "সন্ধ্যা" if 18 <= h < 20 else "রাত"
    return f"{part} {bn(h % 12 or 12)}:{bn(m)}"


def courses(con, pid, today=None):
    today = today or date.today()
    out = []
    for r in con.execute("SELECT * FROM rx WHERE patient_id=? ORDER BY (status='active') DESC, id DESC", (pid,)):
        d = dict(r)
        d["times_list"] = parse_times(r["times"])
        d["left"] = days_left(r, today)
        d["last"] = last_day(r)
        d["starts_later"] = date.fromisoformat(r["start_date"]) > today
        d["state"] = ("stopped" if r["status"] == "stopped" else "finished" if r["status"] == "finished" or d["left"] == 0
                      else "ending" if d["left"] <= 2 else "active")
        d["total_doses"] = len(d["times_list"]) * r["days"]
        out.append(d)
    return out


def add(con, actor, pid, drug, dose, times, days, note="", item_id=None, start=None):
    ts = parse_times(times)
    drug = (drug or "").strip()[:80]
    if not drug or not ts or days < 1 or days > 365:
        return None
    cur = write(con, actor, "INSERT INTO rx (patient_id, drug, dose, times, days, start_date, note, item_id, status, added_by, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (pid, drug, (dose or "").strip()[:60], ",".join(ts), int(days), start or date.today().isoformat(), (note or "").strip()[:120],
                 item_id, "active", actor, iso(now())))
    log(con, actor, "added medicine", "rx", cur.lastrowid, f"{drug}, {len(ts)}x a day for {days} days")
    return cur.lastrowid


def stop(con, actor, rid):
    r = con.execute("SELECT * FROM rx WHERE id=?", (rid,)).fetchone()
    if not r or r["status"] != "active":
        return False
    write(con, actor, "UPDATE rx SET status='stopped' WHERE id=?", (rid,))
    log(con, actor, "stopped medicine", "rx", rid, r["drug"])
    return True


def set_visit(con, actor, pid, due_on, provider_id=None, note=""):
    try:
        date.fromisoformat(due_on)
    except (TypeError, ValueError):
        return None
    cur = write(con, actor, "INSERT INTO fu_visits (patient_id, due_on, provider_id, note, status, added_by, created_at) VALUES (?,?,?,?,?,?,?)",
                (pid, due_on, provider_id, (note or "").strip()[:120], "open", actor, iso(now())))
    log(con, actor, "set follow-up visit", "fu_visits", cur.lastrowid, f"due {due_on}")
    return cur.lastrowid


def visits(con, pid=None):
    """Open follow-up visits, with their state refreshed from the appointment book."""
    q = "SELECT v.*, p.name pname, pr.name prov, pr.clinic FROM fu_visits v JOIN patients p ON p.id=v.patient_id LEFT JOIN providers pr ON pr.id=v.provider_id"
    rows = con.execute(q + (" WHERE v.patient_id=?" if pid else "") + " ORDER BY v.due_on", (pid,) if pid else ()).fetchall()
    out = []
    for v in rows:
        d = dict(v)
        if v["status"] in ("open", "booked"):
            appt = con.execute("SELECT start, status FROM appointments WHERE patient_id=? AND status IN ('booked','completed') "
                               "AND start>=? ORDER BY start LIMIT 1", (v["patient_id"], (v["created_at"] or "")[:10])).fetchone()
            if appt and appt["status"] == "completed":
                d["status"] = "done"
            elif appt:
                d["status"], d["appt"] = "booked", appt["start"]
        d["days_to"] = (date.fromisoformat(v["due_on"]) - date.today()).days
        out.append(d)
    return out


# ------------------------------------------------------------------ money

def dues(con, pid=None):
    """Bills with something still to pay, each with a due date."""
    out = []
    q = ("SELECT c.*, p.name pname, "
         "(SELECT COALESCE(SUM(amount),0) FROM payments y WHERE y.claim_id=c.id) paid FROM claims c JOIN patients p ON p.id=c.patient_id "
         "WHERE c.patient_share>0" + (" AND c.patient_id=?" if pid else ""))
    for c in con.execute(q, (pid,) if pid else ()):
        bal = c["patient_share"] - c["paid"]
        if bal <= 0:
            continue
        due = datetime.fromisoformat(c["created_at"]).date() + timedelta(days=DUE_DAYS)
        out.append({"claim": c["id"], "patient_id": c["patient_id"], "pname": c["pname"], "balance": bal, "due": due,
                    "days_to": (due - date.today()).days})
    return sorted(out, key=lambda d: d["due"])


# ------------------------------------------------------------------ pharmacy outlook

def outlook(con, horizon=14):
    """Per stocked medicine: what courses now running will use, against what is on the shelf."""
    need = {}
    soon_end = {}
    for r in con.execute("SELECT * FROM rx WHERE status='active' AND item_id IS NOT NULL"):
        left = days_left(r)
        if not left:
            continue
        per_day = len(parse_times(r["times"])) * per_dose(r["dose"])
        n = need.setdefault(r["item_id"], {"d7": 0, "d14": 0, "patients": set(), "refill": 0, "refill_units": 0})
        n["d7"] += per_day * min(left, 7)
        n["d14"] += per_day * min(left, horizon)
        n["patients"].add(r["patient_id"])
        if left <= 7:          # likely to come back for the same course
            n["refill"] += 1
            n["refill_units"] += per_day * r["days"]
    rows = []
    for iid, n in need.items():
        it = con.execute("SELECT * FROM inventory WHERE id=?", (iid,)).fetchone()
        if not it or it["on_hand"] is None:
            continue
        short = n["d14"] + n["refill_units"] > it["on_hand"]
        rows.append({"id": iid, "item": it["item"], "unit": it["unit"], "on_hand": it["on_hand"], "reorder_level": it["reorder_level"],
                     "d7": n["d7"], "d14": n["d14"], "patients": len(n["patients"]), "refills": n["refill"], "refill_units": n["refill_units"],
                     "short": short, "after": it["on_hand"] - n["d14"] - n["refill_units"]})
    return sorted(rows, key=lambda r: (not r["short"], r["after"]))


# ------------------------------------------------------------------ patient's own page

def me_url(con, pid, base=""):
    r = con.execute("SELECT follow_code FROM patients WHERE id=?", (pid,)).fetchone()
    return f"{base}/me/{r['follow_code']}" if r and r["follow_code"] else ""


def by_code(con, code):
    return con.execute("SELECT * FROM patients WHERE follow_code=?", ((code or "").upper(),)).fetchone()


def taken_today(con, rid, day=None):
    day = day or date.today().isoformat()
    return {r["key"].split(":")[2] for r in con.execute("SELECT key FROM rx_events WHERE kind='taken' AND rx_id=? AND key LIKE ?", (rid, f"{rid}:{day}:%"))}


def mark_taken(con, rid, day, hhmm):
    r = con.execute("SELECT * FROM rx WHERE id=?", (rid,)).fetchone()
    if not r:
        return False
    key = f"{rid}:{day}:{hhmm}"
    if con.execute("SELECT 1 FROM rx_events WHERE kind='taken' AND key=?", (key,)).fetchone():
        return True
    write(con, "followup", "INSERT INTO rx_events (rx_id, patient_id, kind, key, ts) VALUES (?,?,?,?,?)", (rid, r["patient_id"], "taken", key, iso(now())))
    return True


def today_plan(con, pid):
    """Every dose today for the patient's active courses, with whether it was ticked."""
    today = date.today()
    out = []
    for c in courses(con, pid):
        if c["state"] in ("stopped", "finished") or c["starts_later"]:
            continue
        got = taken_today(con, c["id"])
        for t in c["times_list"]:
            h, m = int(t[:2]), int(t[3:])
            due = datetime.combine(today, datetime.min.time()).replace(hour=h, minute=m)
            out.append({"rx": c["id"], "drug": c["drug"], "dose": c["dose"], "note": c["note"], "time": t, "taken": t.replace(":", "") in got,
                        "past": due < now(), "left": c["left"]})
    return sorted(out, key=lambda x: x["time"])


# ------------------------------------------------------------------ the sweep

def _chats(con):
    m = {}
    for c in con.execute("SELECT patient_id, ext_id FROM chat_sessions WHERE channel='telegram' AND patient_id IS NOT NULL"):
        m.setdefault(c["patient_id"], []).append(c["ext_id"])
    return m


def _claim(con, kind, key, rid, pid):
    """Remember that a reminder went out. False if it already had, so nothing is ever sent twice."""
    if con.execute("SELECT 1 FROM rx_events WHERE kind=? AND key=?", (kind, key)).fetchone():
        return False
    write(con, "followup", "INSERT INTO rx_events (rx_id, patient_id, kind, key, ts) VALUES (?,?,?,?,?)", (rid, pid, kind, key, iso(now())))
    return True


def run(con, send=None, base=""):
    """Send everything that has become due. Safe to call often. `send(chat_id, text, keyboard_or_None)` delivers on Telegram."""
    ensure(con)
    age_demo_bills(con)
    chats = _chats(con)
    today, tnow = date.today(), now()
    counts = {"dose": 0, "low": 0, "end": 0, "visit": 0, "pay": 0, "flag": 0}

    def tell(pid, kind, text, keyboard=None):
        sent_tg = False
        if send and pid in chats:
            for ch in chats[pid]:
                send(ch, text, keyboard)
            sent_tg = True
        write(con, "followup", "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at, channel) VALUES (?,?,?,?,?,?,?,?)",
              (pid, "out", kind, text, "sent" if sent_tg else "queued", iso(tnow), iso(tnow), "telegram" if sent_tg else "sms"))

    pat = {p["id"]: p for p in con.execute("SELECT * FROM patients")}

    def B(pid):
        return (pat.get(pid) or {"language": "Bangla"})["language"] != "English" if pid in pat else True

    def link(pid, B_):
        u = me_url(con, pid, base)
        return f"\n{'আমার ওষুধ ও পেমেন্ট' if B_ else 'My medicines and payments'}: {u}" if u and base else ""

    # 1. dose reminders and 2. running out
    for r in con.execute("SELECT * FROM rx WHERE status='active'").fetchall():
        pid, left, b = r["patient_id"], days_left(r), B(r["patient_id"])
        start = date.fromisoformat(r["start_date"])
        if start > today:
            continue
        if left == 0:
            write(con, "followup", "UPDATE rx SET status='finished' WHERE id=?", (r["id"],))
            if _claim(con, "end", f"{r['id']}", r["id"], pid):
                tell(pid, "medicine ended",
                     (f"আপনার {r['drug']} এর কোর্স শেষ হয়েছে। ডাক্তারকে দেখান বা ফার্মেসিতে জানান।" if b else
                      f"Your {r['drug']} course has finished. Please see your doctor or ask the pharmacy.") + link(pid, b))
                log(con, "followup", "course ended", "rx", r["id"], f"{r['drug']} for {pat[pid]['name']}")
                counts["end"] += 1
            continue
        for t in parse_times(r["times"]):
            due = datetime.combine(today, datetime.min.time()).replace(hour=int(t[:2]), minute=int(t[3:]))
            if due <= tnow < due + timedelta(minutes=DOSE_WINDOW_MIN) and _claim(con, "dose", f"{r['id']}:{today.isoformat()}:{t.replace(':', '')}", r["id"], pid):
                what = f"{r['drug']}" + (f", {r['dose']}" if r["dose"] else "") + (f" ({r['note']})" if r["note"] else "")
                text = (f"💊 এখন {label_time(t)} এর ওষুধের সময়: {what}" if b else f"💊 It's {label_time(t, False)}, time for: {what}")
                kb = [[{"text": "✅ খেয়েছি" if b else "✅ Taken", "callback_data": f"rx:{r['id']}:{today.strftime('%Y%m%d')}:{t.replace(':', '')}"}]]
                tell(pid, "dose reminder", text, kb)
                counts["dose"] += 1
        if left <= 2 and _claim(con, "low", f"{r['id']}", r["id"], pid):
            book = f"\n{'ফলো-আপ সিরিয়াল' if b else 'Book your follow-up'}: {base}/book" if base else ""
            tell(pid, "medicine running out",
                 (f"💊 আপনার {r['drug']} আর {bn(left)} দিনের মতো আছে। শেষ হওয়ার আগে ডাক্তারের সাথে দেখা করুন বা ফার্মেসিতে জানান।" if b else
                  f"💊 Your {r['drug']} will run out in {left} day{'s' if left != 1 else ''}. Please see your doctor or tell the pharmacy before it does.") + book + link(pid, b))
            log(con, "followup", "running-out alert", "rx", r["id"], f"{r['drug']}, {left} days left, {pat[pid]['name']}")
            counts["low"] += 1

    # 3. follow-up visits
    for v in visits(con):
        pid, b = v["patient_id"], B(v["patient_id"])
        if v["status"] in ("done", "cancelled"):
            if v["status"] == "done":
                write(con, "followup", "UPDATE fu_visits SET status='done' WHERE id=?", (v["id"],))
            continue
        if v["status"] == "booked":
            continue
        if 0 <= v["days_to"] <= 2 and _claim(con, "visit", f"{v['id']}:soon", None, pid):
            on = date.fromisoformat(v["due_on"])
            tell(pid, "follow-up visit",
                 (f"🩺 ডাক্তারের সাথে আপনার ফলো-আপ দেখা {bn(on.strftime('%d %b'))} এর মধ্যে। সিরিয়াল নিন: {base}/book" if b else
                  f"🩺 Your follow-up with the doctor is due by {on:%d %b}. Book a serial: {base}/book") + link(pid, b))
            counts["visit"] += 1
        if v["days_to"] < -1 and _claim(con, "visit", f"{v['id']}:missed", None, pid):
            raise_exception(con, "followup", "followup_missed", f"{v['pname']} has not booked the follow-up visit",
                            f"Due {v['due_on']}{(' (' + v['note'] + ')') if v['note'] else ''}. No booking found. Please call {pat[pid]['phone']}.", {"type": "ack"})
            counts["flag"] += 1

    # 4. payments
    for d in dues(con):
        pid, b = d["patient_id"], B(d["patient_id"])
        stage = "late2" if d["days_to"] <= -7 else "late" if d["days_to"] < 0 else "soon" if d["days_to"] <= 2 else None
        if not stage or not _claim(con, "pay", f"{d['claim']}:{stage}", None, pid):
            continue
        if stage == "late2":
            raise_exception(con, "followup", "overdue_bill", f"{d['pname']}: {taka(d['balance'])} is a week overdue",
                            f"Bill CL-{d['claim']:04d} was due {d['due']:%d %b}. Reminders already sent. A person should call {pat[pid]['phone']}.", {"type": "ack"})
            counts["flag"] += 1
            continue
        due_txt = (f"{bn(d['due'].strftime('%d %b'))}" if b else f"{d['due']:%d %b}")
        text = {"soon": (f"💳 আপনার {taka(d['balance'])} টাকা বকেয়া, {due_txt} এর মধ্যে দিতে হবে। কাউন্টারে বা বিকাশে দিতে পারবেন।" if b else
                         f"💳 You have {taka(d['balance'])} to pay by {due_txt}. You can pay at the counter or by bKash."),
                "late": (f"💳 আপনার {taka(d['balance'])} টাকা বকেয়ার সময় পেরিয়ে গেছে ({due_txt})। অনুগ্রহ করে কাউন্টারে বা বিকাশে দিন।" if b else
                         f"💳 Your payment of {taka(d['balance'])} was due on {due_txt}. Please pay at the counter or by bKash.")}[stage]
        tell(pid, "payment reminder", text + link(pid, b))
        counts["pay"] += 1

    # 5. pharmacy outlook: tell a person when courses now running will need more than the shelf holds
    short = [r for r in outlook(con) if r["short"]]
    ids = []
    for r in short:
        open_po = con.execute("SELECT 1 FROM purchase_orders WHERE item_id=? AND status IN ('pending approval','ordered')", (r["id"],)).fetchone()
        if not open_po:
            ids.append(r["id"])
    if ids:
        names = ", ".join(r["item"] for r in short if r["id"] in ids)
        raise_exception(con, "followup", "refill_outlook", f"Refills will need more stock: {len(ids)} item{'s' if len(ids) != 1 else ''}",
                        f"Courses now running, and the patients due back for the same course, need more than is on the shelf: {names}. "
                        "Approve to order the usual quantity of each.", {"type": "surge_stock", "items": ids})
        counts["flag"] += 1
    return counts


def summary(con):
    ensure(con)
    ac = [dict(r) for r in con.execute("SELECT * FROM rx WHERE status='active'")]
    ending = [r for r in ac if 0 < days_left(r) <= 2]
    sent = con.execute("SELECT COUNT(*) c FROM rx_events WHERE kind='dose' AND substr(ts,1,10)=?", (date.today().isoformat(),)).fetchone()["c"]
    took = con.execute("SELECT COUNT(*) c FROM rx_events WHERE kind='taken' AND substr(ts,1,10)=?", (date.today().isoformat(),)).fetchone()["c"]
    vs = [v for v in visits(con) if v["status"] == "open"]
    ds = dues(con)
    return {"active": len(ac), "patients": len({r["patient_id"] for r in ac}), "ending": len(ending),
            "doses_sent": sent, "doses_taken": took, "visits_open": len(vs), "visits_late": sum(1 for v in vs if v["days_to"] < 0),
            "dues": len(ds), "dues_total": sum(d["balance"] for d in ds), "dues_late": sum(1 for d in ds if d["days_to"] < 0),
            "short": sum(1 for r in outlook(con) if r["short"])}


# ------------------------------------------------------------------ demo data

def seed_demo(con):
    """A few courses so the pages are not empty. They start relative to today, so some end soon. Real entries come from staff."""
    ensure(con)
    if con.execute("SELECT COUNT(*) FROM rx").fetchone()[0]:
        return
    meds = {r["item"].split()[0]: r for r in con.execute("SELECT * FROM inventory WHERE category='Medicine' AND unit IN ('tablet','capsule')")}
    pids = [r["id"] for r in con.execute("SELECT id FROM patients ORDER BY id LIMIT 12")]
    free = [r["id"] for r in con.execute("SELECT id FROM patients p WHERE NOT EXISTS (SELECT 1 FROM appointments a WHERE a.patient_id=p.id "
                                         "AND a.status IN ('booked','completed') AND a.start>=?) ORDER BY id LIMIT 6", ((date.today() - timedelta(days=10)).isoformat(),))]
    if len(pids) < 8 or not meds:
        return
    today = date.today()
    plan = [("Amoxicillin", "1 capsule", "08:00,14:00,21:00", 7, -5, "after food"), ("Omeprazole", "1 capsule", "08:00", 14, -6, "before breakfast"),
            ("Paracetamol", "1 tablet", "08:00,14:00,21:00", 5, -1, ""), ("Azithromycin", "1 tablet", "21:00", 5, -4, ""),
            ("Omeprazole", "1 capsule", "08:00", 30, -3, "before breakfast"), ("Amoxicillin", "1 capsule", "08:00,21:00", 10, -9, "after food"),
            ("Paracetamol", "1 tablet", "14:00,21:00", 3, -2, "")]
    for i, (drug, dose, times, days, off, note) in enumerate(plan):
        it = meds.get(drug)
        if it:
            add(con, "staff:demo", pids[i], it["item"], dose, times, days, note, it["id"], (today + timedelta(days=off)).isoformat())
    for pid, off, note in zip(free, (2, -3, 9), ("Review after the antibiotic course", "Check the wound", "")):
        set_visit(con, "staff:demo", pid, (today + timedelta(days=off)).isoformat(), None, note)


def age_demo_bills(con):
    """Demo only: once the billing agent has made bills, make three of them a week late, just late and due soon, once."""
    if con.execute("SELECT 1 FROM settings WHERE key='fu_demo_bills'").fetchone():
        return
    if not con.execute("SELECT 1 FROM audit_log WHERE action='seeded' AND detail='Demo data created'").fetchone():
        return
    unpaid = con.execute("SELECT c.id FROM claims c WHERE c.patient_share>0 AND c.patient_share > "
                         "(SELECT COALESCE(SUM(amount),0) FROM payments y WHERE y.claim_id=c.id) ORDER BY c.id LIMIT 3").fetchall()
    if not unpaid:
        return
    for k, r in zip((15, 9, 6), unpaid):
        con.execute("UPDATE claims SET created_at=? WHERE id=?", (iso(now() - timedelta(days=k)), r["id"]))
    con.execute("INSERT INTO settings (key, value) VALUES ('fu_demo_bills', '1')")
