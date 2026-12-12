"""The patient side: a public booking page (/book) and a live status page for each booking (/s/<code>).
No login. Shows only doctors, departments and free slots; never another patient's details.
Bookings go into the same database, so they appear on the admin Appointments page at once."""
import re
import secrets
import sys
from datetime import date, datetime, timedelta

from flask import Blueprint, jsonify, redirect, render_template, request, session, url_for

import db
from db import iso, now

bp = Blueprint("public", __name__)
MAX_PER_DAY = 2          # bookings one phone number can make per day
BN = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")
DAYS_BN = ["সোম", "মঙ্গল", "বুধ", "বৃহস্পতি", "শুক্র", "শনি", "রবি"]
MONTHS_BN = ["জানু", "ফেব্রু", "মার্চ", "এপ্রিল", "মে", "জুন", "জুলাই", "আগস্ট", "সেপ্টে", "অক্টো", "নভে", "ডিসে"]
CLINIC_BN = {"Internal medicine": "মেডিসিন", "Orthopaedics": "অর্থোপেডিক্স (হাড়-জোড়া)", "Paediatrics": "শিশু বিভাগ",
             "Cardiology": "হৃদরোগ", "Obstetrics": "গাইনি ও প্রসূতি", "General surgery": "জেনারেল সার্জারি"}


@bp.context_processor
def _bot_name():
    try:
        return {"tg_bot": A().tg_bot_name() if A().tg_token() else None}
    except Exception:
        return {"tg_bot": None}


def A():
    """The main app module, whatever name it was loaded under."""
    return sys.modules.get("app") or sys.modules["__main__"]


def lang():
    if request.args.get("lang") in ("bn", "en"):
        session["plang"] = request.args["lang"]
    return session.get("plang", "bn")


def fmt_day(d, B, short=False):
    if B:
        return f"{DAYS_BN[d.weekday()]}, {str(d.day).translate(BN)} {MONTHS_BN[d.month - 1]}"
    return d.strftime("%a %d %b") if short else d.strftime("%A %d %B")


def fmt_time(t, B):
    h = t.strftime("%I:%M").lstrip("0")
    part = ("সকাল" if t.hour < 12 else "দুপুর" if t.hour < 15 else "বিকাল" if t.hour < 18 else "সন্ধ্যা") if B else ("am" if t.hour < 12 else "pm")
    return f"{part} {h.translate(BN)}" if B else f"{h} {part}"


def relday(d, B):
    if d == date.today():
        return "আজ" if B else "Today"
    if d == date.today() + timedelta(days=1):
        return "আগামীকাল" if B else "Tomorrow"
    return fmt_day(d, B, short=True)


def doctors(con):
    soon = iso(now() + timedelta(minutes=30))
    end = (date.today() + timedelta(days=7)).isoformat()
    out = []
    for p in con.execute("SELECT * FROM providers ORDER BY clinic"):
        free = con.execute("SELECT * FROM slots WHERE provider_id=? AND status='free' AND start>? AND date(start)<? ORDER BY start",
                           (p["id"], soon, end)).fetchall()
        out.append({"p": p, "next": datetime.fromisoformat(free[0]["start"]) if free else None, "free": len(free)})
    return out


_crowd_cache = {}


def crowd(B):
    """Departments on Alert or Crisis, for a short 'busy right now' note. Load only, never medical advice. Cached 10 minutes."""
    import surge
    key = (B, now().strftime("%Y-%m-%d %H") + str(now().minute // 10))
    if key not in _crowd_cache:
        _crowd_cache.clear()
        con = db.connect()
        try:
            hot = [a["clinic"] for a in surge.analyse(con) if a.get("lvl", 0) >= 2]
        except Exception:
            hot = []
        con.close()
        _crowd_cache[key] = [CLINIC_BN.get(c, c) if B else c for c in hot]
    return _crowd_cache[key]


def serial_no(con, a):
    """Serial number for the day: place among that doctor's visits that day, in time order."""
    return con.execute("SELECT COUNT(*) FROM appointments WHERE provider_id=? AND date(start)=date(?) AND status!='cancelled' "
                       "AND (start<? OR (start=? AND id<=?))", (a["provider_id"], a["start"], a["start"], a["start"], a["id"])).fetchone()[0]


# ------------------------------------------------------------------ pages

@bp.route("/book")
def book():
    B = lang() == "bn"
    con = db.connect()
    docs = doctors(con)
    need = (request.args.get("need") or "").strip()[:200]
    pick = None
    if need:
        pick = A().AGENTS["scheduling"].suggest(con, need)
    con.close()
    bot = A().tg_bot_name() if A().tg_token() else None
    busy = crowd(B)
    return render_template("patient/book.html", B=B, docs=docs, need=need, pick=pick, hospital=A().HOSPITAL, bot=bot, busy=busy,
                           relday=relday, fmt_time=fmt_time, clinic_bn=CLINIC_BN)


@bp.route("/book/<int:pid>")
def book_doctor(pid):
    B = lang() == "bn"
    con = db.connect()
    p = con.execute("SELECT * FROM providers WHERE id=?", (pid,)).fetchone()
    if not p:
        con.close()
        return redirect(url_for("public.book"))
    soon = iso(now() + timedelta(minutes=30))
    end = (date.today() + timedelta(days=7)).isoformat()
    days = {}
    for s in con.execute("SELECT * FROM slots WHERE provider_id=? AND status='free' AND start>? AND date(start)<? ORDER BY start", (pid, soon, end)):
        t = datetime.fromisoformat(s["start"])
        days.setdefault(t.date(), []).append({"id": s["id"], "t": t})
    con.close()
    day_list = sorted(days)
    want = request.args.get("day")
    sel = next((d for d in day_list if d.isoformat() == want), day_list[0] if day_list else None)
    return render_template("patient/doctor.html", B=B, p=p, days=day_list, sel=sel, slots=days.get(sel, []), hospital=A().HOSPITAL,
                           need=(request.args.get("need") or "")[:200], err=request.args.get("err"), slot=request.args.get("slot", type=int),
                           relday=relday, fmt_time=fmt_time, fmt_day=fmt_day, clinic_bn=CLINIC_BN)


@bp.post("/book/<int:pid>")
def book_submit(pid):
    from bot import norm_phone
    B = lang() == "bn"
    f = request.form
    slot_id = f.get("slot", type=int)
    name = " ".join((f.get("name") or "").split())[:60]
    phone = norm_phone(f.get("phone") or "")
    reason = (f.get("reason") or "").strip()[:200]
    back = lambda err: redirect(url_for("public.book_doctor", pid=pid, err=err, slot=slot_id, day=f.get("day"), need=reason))
    if not slot_id:
        return back("slot")
    if len(name) < 3 or not any(ch.isalpha() for ch in name):
        return back("name")
    if not phone:
        return back("phone")
    con = db.connect()
    try:
        s = con.execute("SELECT * FROM slots WHERE id=? AND provider_id=?", (slot_id, pid)).fetchone()
        if not s or s["status"] != "free" or s["start"] <= iso(now()):
            return back("taken")
        # spam guard: a phone number can book a few times a day, and only once per doctor per day
        p = con.execute("SELECT * FROM patients WHERE replace(phone,'-','') LIKE ? ORDER BY id LIMIT 1", (f"%{phone[-10:]}",)).fetchone()
        if p:
            n = con.execute("SELECT COUNT(*) FROM appointments WHERE patient_id=? AND created_by='scheduling' AND note LIKE 'Booked online%' "
                            "AND date(created_at)=?", (p["id"], date.today().isoformat())).fetchone()[0]
            if n >= MAX_PER_DAY:
                return back("limit")
            same = con.execute("SELECT code FROM appointments WHERE patient_id=? AND provider_id=? AND date(start)=date(?) AND status IN ('booked','checked in')",
                               (p["id"], pid, s["start"])).fetchone()
            if same:
                return back("dup")
        new = not p
        if new:
            mrn = str(int(con.execute("SELECT MAX(CAST(mrn AS INTEGER)) FROM patients").fetchone()[0] or 204000) + 1)
            cur = db.write(con, "comms", "INSERT INTO patients (mrn, name, phone, payer, coverage_status, coverage_pct, language, channel, registered_at, admin_note) "
                                         "VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (mrn, name.title(), phone, "Self pay", "none", 0, "Bangla" if B else "English", "Website", iso(now()),
                            "Registered on the booking website. Check ID and details at first visit."))
            db.log(con, "comms", "registered", "patients", cur.lastrowid, f"{name.title()} ({mrn}) registered on the booking website")
            p = con.execute("SELECT * FROM patients WHERE id=?", (cur.lastrowid,)).fetchone()
        aid, _ = A().book_exact_slot(con, "scheduling", p["id"], slot_id, ("Booked online. " + reason).strip(), quiet=True)
        if not aid:
            con.rollback()
            return back("taken")
        code = secrets.token_hex(3).upper()
        db.write(con, "scheduling", "UPDATE appointments SET code=? WHERE id=?", (code, aid))
        pr = con.execute("SELECT * FROM providers WHERE id=?", (pid,)).fetchone()
        when = datetime.fromisoformat(s["start"])
        db.write(con, "scheduling", "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at) VALUES (?,?,?,?,?,?,?)",
                 (p["id"], "out", "confirmation", f"Booked online: {pr['name']} ({pr['clinic']}), {when:%a %d %b, %H:%M}, room {pr['room']}. "
                  f"Booking code {code}. Live status: /s/{code}", "queued", iso(now()), iso(now())))
        if new:
            db.raise_exception(con, "comms", "new_patient", f"New patient {p['name']} booked on the website",
                               f"{p['name']} (MRN {p['mrn']}, phone {phone}) registered on the booking website and booked {pr['name']} "
                               f"({pr['clinic']}) for {when:%a %d %b, %H:%M}. Reason: {reason or 'not given'}. Check their ID and details when they arrive.",
                               {"type": "ack"})
        con.commit()
        return redirect(url_for("public.status", code=code, new=1))
    finally:
        con.close()


def status_data(con, code, B):
    import serial
    a = con.execute("SELECT a.*, pr.name prov, pr.clinic, pr.room FROM appointments a JOIN providers pr ON pr.id=a.provider_id WHERE a.code=?",
                    (code.upper(),)).fetchone()
    if not a:
        return None
    t = datetime.fromisoformat(a["start"])
    d = {"code": a["code"], "prov": a["prov"], "clinic": CLINIC_BN.get(a["clinic"], a["clinic"]) if B else a["clinic"], "room": a["room"],
         "day": relday(t.date(), B), "date": fmt_day(t.date(), B), "time": fmt_time(t, B), "serial": serial_no(con, a),
         "state": {"booked": "booked", "checked in": "here", "completed": "done", "billed": "done", "cancelled": "cancelled",
                   "no-show": "missed"}.get(a["status"], "booked"),
         "today": t.date() == date.today(), "can_cancel": a["status"] == "booked" and t > now()}
    if d["today"] and a["status"] in ("booked", "checked in"):
        live = serial.where(con, a["id"])
        if live:
            d.update(ahead=live["ahead"], eta=fmt_time(live["eta"], B), late=live["late_by"], pace=live["pace"])
    if B:
        d["serial_bn"] = str(d["serial"]).translate(BN)
        if "ahead" in d:
            d["ahead_bn"] = str(d["ahead"]).translate(BN)
            d["late_bn"] = str(d["late"]).translate(BN)
    return d


@bp.route("/s/<code>")
def status(code):
    B = lang() == "bn"
    con = db.connect()
    d = status_data(con, code, B)
    bot = A().tg_bot_name() if A().tg_token() else None
    con.close()
    return render_template("patient/status.html", B=B, d=d, code=code.upper(), new=request.args.get("new"), hospital=A().HOSPITAL, bot=bot)


@bp.route("/s/<code>.json")
def status_json(code):
    con = db.connect()
    d = status_data(con, code, lang() == "bn")
    con.close()
    return jsonify(d or {"state": "unknown"})


@bp.post("/s/<code>/cancel")
def status_cancel(code):
    con = db.connect()
    a = con.execute("SELECT * FROM appointments WHERE code=?", (code.upper(),)).fetchone()
    if a and a["status"] == "booked" and a["start"] > iso(now()):
        db.write(con, "scheduling", "UPDATE appointments SET status='cancelled' WHERE id=?", (a["id"],))
        db.write(con, "scheduling", "UPDATE slots SET status='free' WHERE id=?", (a["slot_id"],))
        db.log(con, "scheduling", "cancelled", "appointments", a["id"], "Cancelled by the patient on the booking website")
        con.commit()
    con.close()
    return redirect(url_for("public.status", code=code.upper()))


@bp.route("/find", methods=["GET", "POST"])
def find():
    """Lost the link? Phone number + booking code opens it again."""
    B = lang() == "bn"
    err = None
    if request.method == "POST":
        code = (request.form.get("code") or "").strip().upper()
        from bot import norm_phone
        phone = norm_phone(request.form.get("phone") or "")
        con = db.connect()
        ok = phone and con.execute("SELECT 1 FROM appointments a JOIN patients p ON p.id=a.patient_id WHERE a.code=? AND replace(p.phone,'-','') LIKE ?",
                                   (code, f"%{phone[-10:]}")).fetchone()
        con.close()
        if ok:
            return redirect(url_for("public.status", code=code))
        err = True
    return render_template("patient/find.html", B=B, err=err, hospital=A().HOSPITAL)


# ------------------------------------------------------------------ ambulance

def _float(v):
    try:
        x = float(v)
        return x if -180 <= x <= 180 else None
    except (TypeError, ValueError):
        return None


@bp.route("/ambulance", methods=["GET", "POST"])
def ambulance_request():
    import ambulance
    from bot import norm_phone
    B = lang() == "bn"
    err = None
    if request.method == "POST":
        f = request.form
        phone = norm_phone(f.get("phone") or "")
        lat, lng = _float(f.get("lat")), _float(f.get("lng"))
        address = " ".join((f.get("address") or "").split())[:200]
        name = " ".join((f.get("name") or "").split())[:60]
        note = " ".join((f.get("note") or "").split())[:200]
        if not phone:
            err = "phone"
        elif lat is None and len(address) < 4:
            err = "where"
        else:
            con = db.connect()
            recent = con.execute("SELECT COUNT(*) FROM amb_requests WHERE phone=? AND created_at>=?",
                                 (phone, iso(now() - timedelta(hours=1)))).fetchone()[0]
            if recent >= 3:
                con.close()
                err = "limit"
            else:
                code = ambulance.create(con, "comms", name, phone, lat, lng, address, note, "website")
                con.commit()
                con.close()
                return redirect(url_for("public.ambulance_track", code=code, new=1))
    return render_template("patient/ambulance.html", B=B, err=err, f=request.form, hospital=A().HOSPITAL)


@bp.route("/a/<code>")
def ambulance_track(code):
    import ambulance
    B = lang() == "bn"
    con = db.connect()
    d = ambulance.live(con, code, B)
    con.close()
    return render_template("patient/ambulance_track.html", B=B, d=d, code=code.upper(), new=request.args.get("new"),
                           hospital=A().HOSPITAL, steps=ambulance.STEPS[:6], step_txt=ambulance.STEP_TXT, H=ambulance.HOSPITAL_AT)


@bp.route("/a/<code>.json")
def ambulance_json(code):
    import ambulance
    con = db.connect()
    d = ambulance.live(con, code, lang() == "bn")
    con.close()
    if not d:
        return jsonify({"status": "unknown"})
    return jsonify({k: d.get(k) for k in ("status", "eta", "km")} | {"amb": (d.get("amb") or {}).get("seen")})


@bp.post("/a/<code>/cancel")
def ambulance_cancel(code):
    import ambulance
    con = db.connect()
    r = con.execute("SELECT * FROM amb_requests WHERE code=?", (code.upper(),)).fetchone()
    if r and r["status"] in ("new", "assigned", "en_route"):
        ambulance.cancel(con, "ambulance", r["id"], "Cancelled by the caller on the website")
        con.commit()
    con.close()
    return redirect(url_for("public.ambulance_track", code=code.upper()))


# ------------------------------------------------------------------ my medicines, visit and payments

def _me_view(code):
    import followup
    con = db.connect()
    followup.ensure(con)
    p = followup.by_code(con, code)
    if not p:
        con.close()
        return None
    pid = p["id"]
    v = dict(p=p, plan=followup.today_plan(con, pid), care=[c for c in followup.courses(con, pid) if c["state"] in ("active", "ending")],
             visits=[x for x in followup.visits(con, pid) if x["status"] in ("open", "booked")], dues=followup.dues(con, pid), code=code.upper())
    con.close()
    return v


@bp.route("/me/<code>")
def me(code):
    B = lang() == "bn"
    d = _me_view(code)
    return render_template("patient/me.html", B=B, d=d, hospital=A().HOSPITAL, followup=__import__("followup"))


@bp.post("/me/<code>/taken")
def me_taken(code):
    import followup
    con = db.connect()
    p = followup.by_code(con, code)
    rid, hhmm = request.form.get("rx", type=int), (request.form.get("t") or "").replace(":", "")
    if p and rid and re.fullmatch(r"\d{4}", hhmm) and con.execute("SELECT 1 FROM rx WHERE id=? AND patient_id=?", (rid, p["id"])).fetchone():
        followup.mark_taken(con, rid, date.today().isoformat(), hhmm)
        con.commit()
    con.close()
    return redirect(url_for("public.me", code=code) + "#today")


# ------------------------------------------------------------------ signing an agreement from a link

@bp.route("/sign/<token>", methods=["GET", "POST"])
def sign(token):
    import mou
    con = db.connect()
    mou.ensure(con)
    a = mou.by_token(con, token)
    err = done = None
    if a and request.method == "POST":
        f = request.form
        if not f.get("agree"):
            err = "Tick the box to confirm you have read and agree to the agreement."
        else:
            err = mou.sign(con, "party:" + (f.get("name") or "signatory")[:40], a["id"], "party", f.get("name"), f.get("title"), f.get("method"), f.get("sig"),
                           request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip())
            if not err:
                con.commit()
                done = True
    d = mou.view(con, con.execute("SELECT * FROM agreements WHERE id=?", (a["id"],)).fetchone()) if a else None
    con.close()
    return render_template("patient/sign.html", a=d, err=err, done=done, hospital=A().HOSPITAL, token=token)
