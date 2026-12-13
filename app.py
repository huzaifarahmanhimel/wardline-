from pathlib import Path
import re
import math
import json
"""Wardline: hospital operations console with rule-based admin agents.

Run:  python app.py        then open http://127.0.0.1:5000
Reset demo data:  python db.py
"""
from collections import defaultdict
from datetime import date, datetime, timedelta

from flask import Flask, flash, jsonify, redirect, render_template, request, session, url_for

import ai

import db
from agents import AGENTS, CURRENCY, discharge, money, resolve
from db import PERMISSIONS, iso, now

import os

app = Flask(__name__, static_folder="public/static", static_url_path="/static")
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "change-me-locally")
db.init()


@app.before_request
def _ensure_db_and_login():
    # Vercel can clear /tmp between requests; rebuild the demo data if it vanished
    if not db.DB_PATH.exists():
        db.init()
    # Demo sign-in: every page needs a name first. The daily cron and static files don't.
    if request.endpoint in ("login", "static", "cron_run_agents", "cron_serial", "telegram_hook") or session.get("user") \
            or (request.endpoint or "").startswith("public."):
        return None
    return redirect(url_for("login", next=request.path))


@app.route("/login", methods=["GET", "POST"])
def login():
    """Demo login: any name and any password are accepted. Nothing is stored except the name."""
    error = None
    if request.method == "POST":
        name = " ".join(request.form.get("name", "").split())[:40]
        role = request.form.get("role") if request.form.get("role") in ROLES else ROLES[0]
        if not any(ch.isalpha() for ch in name):
            error = "Type your name to sign in, with at least one letter"
        elif not request.form.get("password"):
            error = "Type any password"
        else:
            session.clear()
            session["user"] = {"name": name, "role": role}
            con = db.connect()
            db.log(con, actor(), "signed in", "session", None, f"{name} signed in as {role}")
            con.commit()
            con.close()
            nxt = request.form.get("next") or ""
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("overview"))
    return render_template("login.html", roles=ROLES, error=error, next=request.args.get("next", ""))


@app.post("/role")
def switch_role():
    """Demo mode: change role without signing out, so every section can be shown."""
    user = session.get("user")
    role = request.form.get("role")
    if user and role in ROLES and role != user["role"]:
        con = db.connect()
        db.log(con, actor(), "switched role", "session", None, f"{user['name']}: {user['role']} to {role}")
        con.commit(); con.close()
        session["user"] = {**user, "role": role}
    return redirect(request.referrer or url_for("overview"))


@app.post("/logout")
def logout():
    if session.get("user"):
        con = db.connect()
        db.log(con, actor(), "signed out", "session", None, f"{session['user']['name']} signed out")
        con.commit()
        con.close()
    session.clear()
    return redirect(url_for("login"))
ROLES = ["Front desk", "Nurse manager", "Billing", "Admin"]
PAY_ROLES = {"Admin"}                 # salaries are for the Admin role only
AGR_ROLES = {"Admin", "Billing"}      # agreements: Admin and Billing


@app.before_request
def _admin_gate():
    ep = request.endpoint or ""
    user = session.get("user")
    if not user:
        return None
    if (ep.startswith("payroll") and user["role"] not in PAY_ROLES) or (ep.startswith("agr_") and user["role"] not in AGR_ROLES):
        need = "Admin" if ep.startswith("payroll") else "Admin or Billing"
        flash(f"This section is for the {need} role. You are signed in as {user['role']}. Switch role at the bottom of the sidebar.")
        return redirect(url_for("overview"))
    return None


def actor():
    """Who is doing this, as written in the audit log: staff:<name>."""
    user = session.get("user")
    return f"staff:{user['name']}" if user else "staff"


@app.template_filter("money")
def _money(n):
    return money(n or 0)


@app.template_filter("dt")
def _dt(s, fmt="%d %b, %H:%M"):
    if not s:
        return ""
    try:
        return datetime.fromisoformat(s).strftime(fmt)
    except ValueError:
        return s


@app.template_filter("fromjson")
def _fromjson(s):
    import json
    return json.loads(s or "{}")


@app.template_filter("initials")
def _initials(name):
    parts = [p for p in (name or "").replace("Dr.", "").split() if p]
    return "".join(p[0] for p in parts[:2]).upper()


def _asset_version():
    """A short tag that changes with every deploy. On Vercel the static files aren't bundled with the function,
    so use the deploy's commit; locally hash the files. Never fail: a missing tag must not take the site down."""
    sha = os.environ.get("VERCEL_GIT_COMMIT_SHA") or os.environ.get("VERCEL_DEPLOYMENT_ID")
    if sha:
        return sha[:8]
    try:
        import hashlib
        folder = Path(__file__).parent / "public" / "static"
        return hashlib.md5(b"".join((folder / f).read_bytes() for f in ("style.css", "voice.js"))).hexdigest()[:8]
    except Exception:
        return str(int(datetime.now().timestamp()) // 3600)


ASSET_V = _asset_version()


@app.context_processor
def _asset_version_ctx():
    # new file contents → new URL, so browsers never mix a fresh page with an old stylesheet
    return {"asset_v": ASSET_V}


@app.template_filter("todate")
def _todate(s):
    try:
        return date.fromisoformat(s[:10]) if s else None
    except ValueError:
        return None


@app.template_filter("ago")
def _ago(s):
    d = now() - datetime.fromisoformat(s)
    m = int(d.total_seconds() // 60)
    if m < 1:
        return "just now"
    if m < 60:
        return f"{m} min ago"
    if m < 1440:
        return f"{m // 60} h ago"
    return f"{m // 1440} d ago"


# Sidebar: grouped by the job, and trimmed to the pages each role uses. Every other page stays one tap away under "Other pages".
FD, NM, BL, AD = "Front desk", "Nurse manager", "Billing", "Admin"
NAV = [
    (None, [("overview", "Overview", "grid", (), "*"), ("exceptions", "Needs a person", "alert", (), "*")]),
    ("Patients", [("patients", "Patients", "user", ("patient",), (FD, NM, BL)),
                  ("schedule", "Appointments", "calendar", (), (FD, NM)),
                  ("messages", "Patient messages", "message", (), (FD, NM)),
                  ("followups", "Follow-up care", "clock", (), (FD, NM, BL)),
                  ("ambulances", "Ambulances", "ambulance", (), (FD, NM))]),
    ("Wards and stock", [("beds", "Beds", "bed", (), (FD, NM)),
                         ("staffing", "Doctors and staff", "stetho", (), (NM,)),
                         ("supplies", "Supplies", "package", (), (NM, BL))]),
    ("Money", [("billing", "Billing", "receipt", (), (BL,)),
               ("packages", "Billing packages", "package", (), (BL,))]),
    ("Administration", [("payroll_page", "People and payroll", "users", ("payroll_run",), (AD,)),
                        ("agr_list", "Agreements", "file", ("agr_view", "agr_new"), (BL,))]),
    ("Oversight", [("chief_page", "Chief agent", "radar", (), (NM,)),
                   ("surge_page", "Surge Radar", "radar", (), (NM,)),
                   ("agents_page", "Agents and permissions", "shield", (), ()),
                   ("impact", "Impact", "sparkle", (), (BL,)),
                   ("audit", "Audit log", "file", (), ())]),
]
ROLE_HINT = {FD: "Visits, beds and patient messages", NM: "Beds, staff, stock and follow-up",
             BL: "Bills, packages and agreements", AD: "Every page"}


def nav_for(role):
    """Split the menu into the role's own pages (grouped) and the rest."""
    mine, rest = [], []
    for title, items in NAV:
        keep = []
        for ep, label, icon, also, roles in items:
            it = {"ep": ep, "label": label, "icon": icon, "match": (ep,) + also}
            if role == AD or roles == "*" or role in roles:
                keep.append(it)
            else:
                rest.append(it)
        if keep:
            mine.append((title, keep))
    return mine, rest


@app.context_processor
def _globals():
    con = db.connect()
    open_exc = con.execute("SELECT COUNT(*) c FROM exceptions WHERE status='open'").fetchone()["c"]
    try:
        nav_amb = con.execute("SELECT COUNT(*) FROM amb_requests WHERE status='new'").fetchone()[0]
    except Exception:
        nav_amb = 0
    counts = {"exceptions": open_exc, "ambulances": nav_amb}
    try:
        counts["messages"] = con.execute("SELECT COUNT(DISTINCT patient_id) FROM messages WHERE direction='in' AND status IN ('new','with front desk','with nurse')").fetchone()[0]
        counts["beds"] = con.execute("SELECT COUNT(*) FROM bed_requests WHERE status='waiting'").fetchone()[0]
        counts["supplies"] = con.execute("SELECT COUNT(*) FROM inventory WHERE on_hand < reorder_level").fetchone()[0]
    except Exception:
        pass
    con.close()
    role = (session.get("user") or {}).get("role")
    nav_mine, nav_rest = nav_for(role)
    return {"open_exceptions": open_exc, "nav_amb": nav_amb, "today": date.today(), "currency": CURRENCY, "agents": AGENTS,
            "ai_status": ai.status(), "on_vercel": db.ON_VERCEL, "user": session.get("user"),
            "can_pay": (session.get("user") or {}).get("role") in PAY_ROLES, "can_agr": (session.get("user") or {}).get("role") in AGR_ROLES, "roles": ROLES,
            "nav_mine": nav_mine, "nav_rest": nav_rest, "nav_counts": counts, "role_hint": ROLE_HINT}


def back(default="overview"):
    return redirect(request.form.get("next") or request.referrer or url_for(default))


def last_log_id(con):
    return con.execute("SELECT COALESCE(MAX(id), 0) FROM audit_log").fetchone()[0]


def run_agent(con, key, **kw):
    try:
        msg = AGENTS[key].run(con, **kw)
        con.commit()
        return f"{AGENTS[key].name}: {msg}"
    except db.PermissionDenied as e:
        con.commit()
        return f"Blocked: {e}"


def bed_board(con):
    wards = con.execute("SELECT * FROM wards").fetchall()
    pending = {r["admission_id"]: r["t"] for r in con.execute(
        "SELECT admission_id, SUM(qty*price) t FROM patient_items WHERE claim_id IS NULL AND admission_id IS NOT NULL GROUP BY admission_id")}
    rates = {w["id"]: w["day_rate"] for w in wards}
    beds = con.execute("SELECT b.*, p.name pname, p.mrn, p.id pid, p.payer, p.coverage_pct, p.coverage_status, p.phone, "
                       "a.id adm_id, a.expected_discharge, a.admitted_at "
                       "FROM beds b LEFT JOIN patients p ON p.id=b.patient_id "
                       "LEFT JOIN admissions a ON a.bed_id=b.id AND a.status='admitted' ORDER BY b.label").fetchall()
    today = date.today()
    by_ward = defaultdict(list)
    for b in beds:
        b = dict(b)
        if b["status"] == "occupied" and b["admitted_at"]:
            b["day"] = (today - datetime.fromisoformat(b["admitted_at"]).date()).days + 1
            b["due"] = bool(b["expected_discharge"] and b["expected_discharge"] <= today.isoformat())
            b["long"] = b["day"] >= 6
            nights = max(1, b["day"] - 1)
            b["bill_so_far"] = nights * (rates[b["ward_id"]] + 1200) + 800 + (pending.get(b["adm_id"]) or 0)
        if b["status"] in ("cleaning", "blocked") and b.get("status_since"):
            b["mins"] = int((now() - datetime.fromisoformat(b["status_since"])).total_seconds() // 60)
        by_ward[b["ward_id"]].append(b)
    out = []
    for w in wards:
        bs = by_ward[w["id"]]
        out.append({"ward": w, "beds": bs,
                    "occupied": sum(b["status"] == "occupied" for b in bs),
                    "free": sum(b["status"] == "available" for b in bs),
                    "due": sum(bool(b.get("due")) for b in bs),
                    "cleaning": sum(b["status"] == "cleaning" for b in bs)})
    return out


# ------------------------------------------------------------------ pages

@app.route("/")
def overview():
    con = db.connect()
    today_d = date.today()
    t = today_d.isoformat()
    counts = {r["status"]: r["c"] for r in con.execute("SELECT status, COUNT(*) c FROM beds GROUP BY status")}
    total_beds = sum(counts.values())

    # last 7 days of outpatient visits for the chart
    week = []
    for i in range(6, -1, -1):
        d = today_d - timedelta(days=i)
        n = con.execute("SELECT COUNT(*) c FROM appointments WHERE date(start)=? AND status NOT IN ('cancelled')",
                        (d.isoformat(),)).fetchone()["c"]
        week.append({"day": d, "n": n})
    top = max(w["n"] for w in week) or 1
    scale = max(10, -(-top // 10) * 10)  # round up to the next 10
    for w in week:
        w["h"] = round(w["n"] / scale * 100, 1)

    visits_today = week[-1]["n"]
    prev_week = con.execute("SELECT COUNT(*) c FROM appointments WHERE date(start) BETWEEN ? AND ? AND status NOT IN ('cancelled')",
                            ((today_d - timedelta(days=13)).isoformat(), (today_d - timedelta(days=7)).isoformat())).fetchone()["c"]
    busiest = max(week, key=lambda w: w["n"])
    week_stats = {"total": sum(w["n"] for w in week), "avg": round(sum(w["n"] for w in week) / 7), "busiest": busiest,
                  "prev": prev_week, "change": round((sum(w["n"] for w in week) - prev_week) / prev_week * 100) if prev_week else None}
    stats = {
        "occupied": counts.get("occupied", 0), "total_beds": total_beds,
        "occupancy": round(counts.get("occupied", 0) / total_beds * 100) if total_beds else 0,
        "free": counts.get("available", 0), "cleaning": counts.get("cleaning", 0),
        "discharges_today": con.execute("SELECT COUNT(*) c FROM admissions WHERE status='admitted' AND expected_discharge<=?", (t,)).fetchone()["c"],
        "visits_today": visits_today, "visits_delta": visits_today - week[-2]["n"],
        "low_stock": con.execute("SELECT COUNT(*) c FROM inventory WHERE on_hand<reorder_level").fetchone()["c"],
        "pending_po": con.execute("SELECT COUNT(*) c FROM purchase_orders WHERE status='pending approval'").fetchone()["c"],
        "waiting": con.execute("SELECT COUNT(*) c FROM bed_requests WHERE status='waiting'").fetchone()["c"],
    }

    # appointment board
    appts = con.execute("SELECT a.*, p.name pname, p.mrn, pr.clinic, pr.room, pr.name prov FROM appointments a "
                        "JOIN patients p ON p.id=a.patient_id JOIN providers pr ON pr.id=a.provider_id "
                        "WHERE date(a.start)=? AND a.status NOT IN ('cancelled','no-show') ORDER BY a.start", (t,)).fetchall()
    board_cols = [("Booked", "booked", [a for a in appts if a["status"] == "booked"]),
                  ("Checked in", "checked", [a for a in appts if a["status"] == "checked in"]),
                  ("Seen", "seen", [a for a in appts if a["status"] in ("completed", "billed")])]

    # clinic availability: today's load per doctor and the next slot anyone can book
    clinics = []
    for p in con.execute("SELECT * FROM providers"):
        day = {r["status"]: r["c"] for r in con.execute(
            "SELECT a.status, COUNT(*) c FROM appointments a WHERE a.provider_id=? AND date(a.start)=? "
            "AND a.status NOT IN ('cancelled') GROUP BY a.status", (p["id"], t))}
        slots_today = con.execute("SELECT COUNT(*) c FROM slots WHERE provider_id=? AND date(start)=?", (p["id"], t)).fetchone()["c"]
        nxt = con.execute("SELECT * FROM slots WHERE provider_id=? AND status='free' AND start>? ORDER BY start LIMIT 1",
                          (p["id"], iso(now()))).fetchone()
        left = con.execute("SELECT COUNT(*) c FROM slots WHERE provider_id=? AND date(start)=? AND status='free' AND start>?",
                           (p["id"], t, iso(now()))).fetchone()["c"]
        seen = day.get("completed", 0) + day.get("billed", 0)
        waiting = day.get("checked in", 0)
        booked = day.get("booked", 0)
        total = max(slots_today, 1)
        clinics.append({"p": p, "waiting": waiting, "seen": seen, "booked": booked, "left": left, "no": day.get("no-show", 0),
                        "next": nxt["start"] if nxt else None, "next_slot": nxt["id"] if nxt else None, "slots": slots_today,
                        "bar": [round(seen / total * 100, 1), round(waiting / total * 100, 1), round(booked / total * 100, 1)]})

    import serial
    sb = serial.board(con)
    for c in clinics:
        c["line"] = sb.get(c["p"]["id"], {})
    exceptions = con.execute("SELECT * FROM exceptions WHERE status='open' ORDER BY created_at DESC LIMIT 5").fetchall()
    activity = con.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 8").fetchall()
    board = bed_board(con)
    todo = do_next(con, stats, board)
    open_exc = con.execute("SELECT COUNT(*) c FROM exceptions WHERE status='open'").fetchone()["c"]
    con.close()
    hour = now().hour
    greet = "Good morning" if hour < 12 else "Good afternoon" if hour < 17 else "Good evening"
    return render_template("overview.html", stats=stats, exceptions=exceptions, activity=activity, board=board,
                           week=week, scale=scale, board_cols=board_cols, clinics=clinics, todo=todo, week_stats=week_stats,
                           greet=greet, open_exc=open_exc)


def do_next(con, stats, board):
    """One list of what needs doing across the whole hospital, most urgent first. Each item links to the fix."""
    t = date.today().isoformat()
    items = []

    def add(level, icon, title, sub, label, link):
        items.append({"level": level, "icon": icon, "title": title, "sub": sub, "label": label, "link": link})

    n = con.execute("SELECT COUNT(*) c FROM exceptions WHERE status='open'").fetchone()["c"]
    if n:
        add(0, "alert", f"{n} {'decision' if n == 1 else 'decisions'} waiting for a person", "Agents stopped and asked for sign-off",
            "Review", url_for("exceptions"))
    nurse = con.execute("SELECT COUNT(DISTINCT patient_id) c FROM messages WHERE direction='in' AND status='with nurse'").fetchone()["c"]
    if nurse:
        add(0, "message", f"{nurse} {'patient needs' if nurse == 1 else 'patients need'} a nurse call back", "They asked about symptoms or medicines",
            "Open", url_for("messages", f="nurse"))
    if stats["waiting"]:
        add(1, "bed", f"{stats['waiting']} {'patient' if stats['waiting'] == 1 else 'patients'} waiting for a bed",
            f"{stats['free']} free now, {stats['cleaning']} being cleaned", "Place them", url_for("beds") + "#waiting")
    waiting = waiting_now(con)
    if waiting and waiting[0]["wait"] >= 20:
        w = waiting[0]
        add(1, "clock", f"{w['name']} has waited {w['wait']} min", f"{len(waiting)} in the waiting room · {w['prov']}",
            "Waiting room", url_for("schedule") + "#waitroom")
    if stats["discharges_today"]:
        add(2, "logout", f"{stats['discharges_today']} {'patient is' if stats['discharges_today'] == 1 else 'patients are'} due out today",
            "Discharge to free beds and close bills", "See who", url_for("beds", f="due"))
    st = roster_state(con)
    if not st["has_roster"]:
        add(1, "users", "No nurse roster for this week yet", "The staffing agent can build it from occupancy and leave",
            "Build roster", url_for("staffing"))
    elif st["gaps"]:
        g = st["gaps"][0]
        add(1 if g["day"] <= (date.today() + timedelta(days=1)).isoformat() else 2, "users",
            f"{st['totals']['gaps']} nurse {'shift' if st['totals']['gaps'] == 1 else 'shifts'} uncovered this week",
            f"First: {g['wname']} {g['kind']}, {datetime.fromisoformat(g['day']):%a %d %b}", "Find cover", url_for("staffing") + "#gaps")
    need = con.execute("SELECT COUNT(DISTINCT patient_id) c FROM messages WHERE direction='in' AND status IN ('new','with front desk')").fetchone()["c"]
    if need:
        add(2, "message", f"{need} {'message needs' if need == 1 else 'messages need'} a reply", "No safe automatic answer",
            "Reply", url_for("messages", f="needs"))
    stock = stock_state(con)
    if stock["totals"]["low"] or stock["totals"]["soon"]:
        first = stock["items"][0]
        add(1 if stock["totals"]["low"] else 2, "package",
            f"{stock['totals']['low']} {'supply' if stock['totals']['low'] == 1 else 'supplies'} below reorder point" if stock["totals"]["low"]
            else f"{stock['totals']['soon']} supplies run out within 10 days",
            f"{first['item']}: {first['days'] if first['days'] is not None else 0} days left", "Order", url_for("supplies", f="need" if stock["totals"]["low"] else "soon"))
    if stats["pending_po"]:
        add(1, "receipt", f"{stats['pending_po']} {'order needs' if stats['pending_po'] == 1 else 'orders need'} sign-off",
            "Controlled drugs or over the limit", "Approve", url_for("supplies") + "#orders")
    missed = con.execute("SELECT COUNT(*) c FROM appointments WHERE date(start)=? AND status='booked' AND start < ?",
                         (t, iso(now() - timedelta(minutes=90)))).fetchone()["c"]
    if missed:
        add(3, "calendar", f"{missed} {'visit' if missed == 1 else 'visits'} today never checked in", "More than 90 minutes past their time",
            "Tidy up", url_for("schedule", f="missed"))
    items.sort(key=lambda i: i["level"])
    return items


@app.route("/schedule")
def schedule():
    con = db.connect()
    day = request.args.get("date") or date.today().isoformat()
    d = date.fromisoformat(day)
    is_today = d == date.today()
    t_now = now()
    providers = con.execute("SELECT * FROM providers").fetchall()
    appts = con.execute("SELECT a.*, p.name pname, p.mrn, p.phone, p.payer, p.id pid FROM appointments a JOIN patients p ON p.id=a.patient_id "
                        "WHERE date(a.start)=? AND a.status!='cancelled' ORDER BY a.start", (day,)).fetchall()
    visits = {r["patient_id"]: r["c"] for r in con.execute(
        "SELECT patient_id, COUNT(*) c FROM appointments WHERE status IN ('completed','billed') GROUP BY patient_id")}
    slots = con.execute("SELECT * FROM slots WHERE date(start)=? ORDER BY start", (day,)).fetchall()
    later_free = con.execute("SELECT s.*, pr.name prov FROM slots s JOIN providers pr ON pr.id=s.provider_id "
                             "WHERE s.status='free' AND s.start > ? AND date(s.start) <= ? ORDER BY s.start",
                             (iso(t_now), (d + timedelta(days=7)).isoformat())).fetchall()
    by_slot = {a["slot_id"]: a for a in appts}
    timeline = defaultdict(list)
    for s in slots:
        a = by_slot.get(s["id"])
        st = datetime.fromisoformat(s["start"])
        row = {"slot": s, "t": st, "past": is_today and st < t_now - timedelta(minutes=20)}
        if a:
            a = dict(a)
            a["visits"] = visits.get(a["patient_id"], 0)
            a["late"] = is_today and a["status"] == "booked" and t_now - timedelta(minutes=90) <= st < t_now - timedelta(minutes=15)
            a["missed"] = (d < date.today() or is_today) and a["status"] == "booked" and st < t_now - timedelta(minutes=90)
            if a["status"] == "checked in" and a.get("status_at"):
                a["wait"] = int((t_now - datetime.fromisoformat(a["status_at"])).total_seconds() // 60)
            row["a"] = a
        elif s["status"] != "free":
            continue
        timeline[s["provider_id"]].append(row)
    # the next slot that is not over yet, per doctor, gets a "now" marker
    if is_today:
        for pid, rows in timeline.items():
            for r in rows:
                if r["t"] + timedelta(minutes=20) > t_now:
                    r["now"] = True
                    break
    every = [r["a"] for rows in timeline.values() for r in rows if r.get("a")]
    waiting = sorted([a for a in every if a["status"] == "checked in"], key=lambda a: -a.get("wait", 0))
    prov_name = {p["id"]: p["name"] for p in providers}
    for a in waiting:
        a["prov"] = prov_name[a["provider_id"]]
    totals = {"booked": len(every), "waiting": len(waiting), "longest": waiting[0]["wait"] if waiting and "wait" in waiting[0] else 0,
              "seen": sum(a["status"] in ("completed", "billed") for a in every),
              "noshow": sum(a["status"] == "no-show" for a in every),
              "late": sum(bool(a.get("late")) for a in every),
              "missed": sum(bool(a.get("missed")) for a in every),
              "open": sum(1 for rows in timeline.values() for r in rows if not r.get("a") and not r["past"])}
    patients = con.execute("SELECT id, name, mrn, phone FROM patients ORDER BY name").fetchall()
    import serial
    lines = serial.board(con) if is_today else {}
    strip = []
    for i in range(-3, 4):
        x = d + timedelta(days=i)
        n = con.execute("SELECT COUNT(*) c FROM appointments WHERE date(start)=? AND status!='cancelled'", (x.isoformat(),)).fetchone()["c"]
        strip.append({"day": x, "n": n})
    # grid: one row per slot time, one column per doctor; a long gap between times shows as a break
    times = sorted({r["t"].strftime("%H:%M") for rows in timeline.values() for r in rows} |
                   {datetime.fromisoformat(s["start"]).strftime("%H:%M") for s in slots})
    cells = {p["id"]: {r["t"].strftime("%H:%M"): r for r in timeline.get(p["id"], [])} for p in providers}
    grid = []
    for i, tm in enumerate(times):
        if i:
            gap = (datetime.strptime(tm, "%H:%M") - datetime.strptime(times[i - 1], "%H:%M")).total_seconds() / 60
            if gap >= 45:
                grid.append({"brk": True, "label": f"Break, {times[i - 1]} to {tm}" if gap < 120 else "Break"})
        grid.append({"t": tm, "now": any(c.get(tm, {}).get("now") for c in cells.values())})
    first_now = next((g["t"] for g in grid if g.get("now")), None)
    with_doc = sum(1 for p in providers if any((r.get("a") or {}).get("status") == "checked in" for r in timeline.get(p["id"], [])))
    con.close()
    return render_template("schedule.html", day=d, today=date.today(), is_today=is_today, strip=strip, providers=providers,
                           grid=grid, cells=cells, first_now=first_now, with_doc=with_doc,
                           timeline=timeline, waiting=waiting, totals=totals, later_free=later_free,
                           patients=[dict(p) for p in patients], lines=lines,
                           prev=(d - timedelta(days=1)).isoformat(), nxt=(d + timedelta(days=1)).isoformat())


def book_exact_slot(con, who, patient_id, slot_id, note="", quiet=False):
    """Book a slot a person picked. Same confirmation SMS and symptom check as the agent."""
    from agents import is_clinical
    s = con.execute("SELECT s.*, pr.name prov, pr.room FROM slots s JOIN providers pr ON pr.id=s.provider_id WHERE s.id=? AND s.status='free'",
                    (slot_id,)).fetchone()
    p = con.execute("SELECT * FROM patients WHERE id=?", (patient_id,)).fetchone()
    if not s or not p:
        return None, "That slot was just taken. Pick another"
    db.write(con, who, "UPDATE slots SET status='booked' WHERE id=?", (slot_id,))
    cur = db.write(con, who, "INSERT INTO appointments (patient_id, provider_id, slot_id, start, status, note, created_by, created_at) "
                             "VALUES (?,?,?,?,?,?,?,?)", (patient_id, s["provider_id"], slot_id, s["start"], "booked", note, who, iso(now())))
    when = datetime.fromisoformat(s["start"])
    if not quiet:
        db.write(con, who, "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at) VALUES (?,?,?,?,?,?,?)",
                 (patient_id, "out", "confirmation", f"Your visit with {s['prov']} is booked for {when:%a %d %b, %H:%M} in {s['room']}. "
                  "Reply R to reschedule.", "queued", iso(now()), iso(now())))
    db.log(con, who, "booked", "appointments", cur.lastrowid, f"{p['name']} with {s['prov']} at {when:%d %b %H:%M}")
    if is_clinical(note):
        db.raise_exception(con, who, "clinical_note", f"Booking note for {p['name']} mentions symptoms",
                           f"Note: \"{note}\". A nurse should check whether this needs a sooner or different visit.", {"type": "ack"})
    return cur.lastrowid, f"Booked {p['name']} with {s['prov']} at {when:%a %d %b, %H:%M}. Confirmation SMS queued"


@app.post("/slots/<int:slot_id>/book")
def book_slot(slot_id):
    con = db.connect()
    _, msg = book_exact_slot(con, actor(), request.form.get("patient_id", type=int), slot_id, request.form.get("note", "").strip())
    con.commit()
    con.close()
    flash(msg)
    return back("schedule")


@app.post("/schedule/missed")
def mark_missed():
    """Mark every booked visit more than 90 minutes past its time as a no-show, for one day."""
    day = request.form.get("day") or date.today().isoformat()
    cutoff = iso(now() - timedelta(minutes=90))
    con = db.connect()
    rows = con.execute("SELECT id FROM appointments WHERE date(start)=? AND status='booked' AND start < ?", (day, cutoff)).fetchall()
    for r in rows:
        db.write(con, actor(), "UPDATE appointments SET status='no-show' WHERE id=?", (r["id"],))
    if rows:
        db.log(con, actor(), "no-show", "appointments", None, f"{len(rows)} visits on {day} marked no-show")
    con.commit()
    con.close()
    flash(f"{len(rows)} visits marked no-show" if rows else "No missed visits to mark")
    return redirect(url_for("schedule", date=day))


def move_appointment(con, who, aid, slot_id, notify=True):
    """Move a booked visit to a free slot and open the old one. Returns (ok, message)."""
    a = con.execute("SELECT a.*, p.name pname FROM appointments a JOIN patients p ON p.id=a.patient_id WHERE a.id=? AND a.status='booked'",
                    (aid,)).fetchone()
    s = con.execute("SELECT s.*, pr.name prov, pr.room FROM slots s JOIN providers pr ON pr.id=s.provider_id WHERE s.id=? AND s.status='free'",
                    (slot_id,)).fetchone()
    if not a or not s:
        return False, "Pick a free slot to move to"
    db.write(con, who, "UPDATE slots SET status='free' WHERE id=?", (a["slot_id"],))
    db.write(con, who, "UPDATE slots SET status='booked' WHERE id=?", (s["id"],))
    db.write(con, who, "UPDATE appointments SET slot_id=?, start=?, provider_id=?, reminded=0 WHERE id=?", (s["id"], s["start"], s["provider_id"], aid))
    when = datetime.fromisoformat(s["start"])
    if notify:
        db.write(con, who, "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at) VALUES (?,?,?,?,?,?,?)",
                 (a["patient_id"], "out", "confirmation", f"Your visit has moved to {when:%a %d %b, %H:%M} with {s['prov']} in {s['room']}.",
                  "queued", iso(now()), iso(now())))
    db.log(con, who, "rescheduled", "appointments", aid, f"{a['pname']} to {when:%d %b %H:%M} with {s['prov']}")
    return True, f"{a['pname']} moved to {when:%a %d %b, %H:%M} with {s['prov']}. The patient gets an SMS"


@app.post("/appointments/<int:aid>/move")
def appointment_move(aid):
    con = db.connect()
    slot_id = request.form.get("slot_id", type=int)
    ok, msg = move_appointment(con, actor(), aid, slot_id)
    day = con.execute("SELECT start FROM slots WHERE id=?", (slot_id,)).fetchone() if ok else None
    con.commit()
    con.close()
    flash(msg)
    return redirect(url_for("schedule", date=day["start"][:10])) if day else back("schedule")


@app.post("/schedule/book")
def book():
    con = db.connect()
    _, msg = AGENTS["scheduling"].book(con, int(request.form["patient_id"]), int(request.form["provider_id"]),
                                       request.form["day"], request.form.get("note", "").strip())
    con.commit()
    con.close()
    flash(f"Scheduling: {msg}")
    return back("schedule")


@app.post("/schedule/suggest")
def suggest_clinic():
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        return jsonify({"error": "Type a reason first"}), 400
    con = db.connect()
    out = AGENTS["scheduling"].suggest(con, reason)
    db.log(con, "scheduling", "suggested", "providers", out["provider_id"], f"{out['clinic']} ({out['source']})")
    con.commit()
    con.close()
    return jsonify(out)


@app.post("/appointments/<int:aid>/<action>")
def appointment_action(aid, action):
    con = db.connect()
    a = con.execute("SELECT * FROM appointments WHERE id=?", (aid,)).fetchone()
    if a and action in ("checkin", "complete", "cancel", "noshow"):
        status = {"checkin": "checked in", "complete": "completed", "cancel": "cancelled", "noshow": "no-show"}[action]
        db.write(con, actor(), "UPDATE appointments SET status=? WHERE id=?", (status, aid))
        if action == "cancel":
            db.write(con, actor(), "UPDATE slots SET status='free' WHERE id=?", (a["slot_id"],))
        db.log(con, actor(), status, "appointments", aid, "")
        if action == "complete":
            AGENTS["billing"].run(con)  # the visit bill, with the clinic package and any extras, is made right away
        con.commit()
        p = con.execute("SELECT name FROM patients WHERE id=?", (a["patient_id"],)).fetchone()
        flash(f"{p['name']}: {status}" + (". Bill created automatically" if action == "complete" else ". Slot is open again" if action == "cancel" else ""))
    con.close()
    return back("schedule")


def serial_sweep():
    """Send any serial updates that became due. Runs after every change on the site, so no background job is needed."""
    import serial
    import followup
    con = db.connect()
    try:
        n = 0
        if tg_token():
            n = serial.sweep(con, lambda chat, text: tg_send(chat, {"text": text}))
        c = followup.run(con, send=(lambda chat, text, kb=None: tg_send_kb(chat, text, kb)) if tg_token() else None, base=site_url())
        con.commit()
        return n + c["dose"] + c["low"] + c["visit"] + c["pay"]
    except Exception:
        app.logger.exception("serial sweep")
        con.rollback()
        return 0
    finally:
        con.close()


@app.after_request
def _serial_after(resp):
    if request.method == "POST" and request.endpoint not in (None, "static", "login") and resp.status_code < 400:
        serial_sweep()
    return resp


def _chart(points, w, h, lo, hi, pad=4, left=None):
    """SVG path for a list of numbers (None = gap) scaled into w x h."""
    if hi <= lo:
        hi = lo + 1
    left = pad if left is None else left
    n = max(1, len(points) - 1)
    out, pen = [], "M"
    for i, v in enumerate(points):
        if v is None:
            pen = "M"
            continue
        x = left + (w - left - pad) * i / n
        y = h - pad - (h - 2 * pad) * (v - lo) / (hi - lo)
        out.append(f"{pen}{x:.1f},{y:.1f}")
        pen = "L"
    return " ".join(out)


@app.route("/surge")
def surge_page():
    import surge
    con = db.connect()
    res = surge.analyse(con)
    sel = next((a for a in res if a["clinic"] == request.args.get("d")), res[0])
    wx = surge.weather(con)
    sig = surge.signals(con, wx)
    # charts
    for a in res:
        if not a.get("enough"):
            continue
        hist = [x["v"] for x in a["hist"][-28:]]
        fc = [x["v"] for x in a["forecast"]]
        vals = [v for v in hist + fc if v is not None] + [a["usual"]]
        lo, hi = 0, max(vals) * 1.1
        a["spark_hist"] = _chart(hist + [None] * len(fc), 220, 48, lo, hi)
        a["spark_fc"] = _chart([None] * (len(hist) - 1) + [hist[-1]] + fc, 220, 48, lo, hi)
    if sel.get("enough"):
        hist = [x["v"] for x in sel["hist"]]
        fc = [x["v"] for x in sel["forecast"]]
        vals = [v for v in hist + fc if v is not None] + [sel["usual"]]
        hi = max(vals) * 1.15
        W, H = 720, 240
        L = 36
        sel["big_hist"] = _chart(hist + [None] * len(fc), W, H, 0, hi, 12, L)
        sel["big_fc"] = _chart([None] * (len(hist) - 1) + [hist[-1]] + fc, W, H, 0, hi, 12, L)
        y_usual = H - 12 - (H - 24) * sel["usual"] / hi
        sel["usual_y"] = round(y_usual, 1)
        total = len(hist) + len(fc) - 1
        sel["today_x"] = round(L + (W - L - 12) * (len(hist) - 1) / total, 1)
        sel["ticks"] = [{"x": round(L + (W - L - 12) * i / total, 1), "label": (sel["hist"] + sel["forecast"])[i]["d"].strftime("%d %b")}
                        for i in range(0, total + 1, 14)]
        sel["ymax"] = round(hi)
        sel["grid"] = [{"y": round(H - 12 - (H - 24) * f, 1), "v": round(hi * f)} for f in (0.25, 0.5, 0.75)]
    alerts = [dict(r) for r in con.execute("SELECT * FROM surge_alerts ORDER BY id DESC LIMIT 8")]
    for al in alerts:
        al["replies"] = [dict(r) for r in con.execute("SELECT r.*, p.name FROM surge_replies r JOIN providers p ON p.id=r.provider_id WHERE alert_id=? ORDER BY r.id",
                                                     (al["id"],))]
        al["doctors"] = [dict(r) for r in con.execute("SELECT id, name FROM providers WHERE clinic=?", (al["clinic"],))]
    docs = []
    for p in con.execute("SELECT * FROM providers ORDER BY clinic"):
        link = surge.doctor_link(con, p["id"], actor())
        docs.append({"p": p, "linked": bool(link["chat_id"]), "token": link["token"], "at": link["linked_at"]})
    con.commit()
    bot = tg_bot_name() if tg_token() else None
    rl = surge.rules(con)
    src = surge.source(con)
    con.close()
    return render_template("surge.html", res=res, sel=sel, wx=wx, sig=sig, alerts=alerts, docs=docs, bot=bot, rules=rl, src=src,
                           CLINICS=surge.CLINICS, LEVEL_TXT=surge.LEVEL_TXT, reason=surge.reason, today=date.today())


@app.post("/surge/rules")
def surge_rules():
    import surge
    con = db.connect()
    out = []
    f = request.form
    for r in surge.DEFAULT_RULES:
        k = r["id"]
        x = {"id": k, "on": bool(f.get(f"{k}_on")), "clinics": [c for c in surge.CLINICS if f.get(f"{k}_c_{c}")]}
        for fld, lo, hi in (("rain_mm", 0, 1000), ("tmax", 0, 50), ("tmin", -5, 40), ("humidity", 0, 100), ("lead", 0, 30)):
            if fld in r:
                try:
                    x[fld] = min(hi, max(lo, float(f.get(f"{k}_{fld}"))))
                except (TypeError, ValueError):
                    x[fld] = r[fld]
        out.append(x)
    surge.put_setting(con, actor(), "surge_rules", out)
    db.log(con, actor(), "updated", "settings", None, "Surge Radar rules")
    con.commit()
    con.close()
    flash("Rules saved. Press Check now to apply them")
    return redirect(url_for("surge_page") + "#rules")


@app.post("/surge/source")
def surge_source():
    import surge
    con = db.connect()
    new = "live" if surge.source(con) == "demo" else "demo"
    surge.put_setting(con, actor(), "surge_source", new)
    if new == "live":
        surge.rollup_live(con, "staff")
    db.log(con, actor(), "updated", "settings", None, f"Surge Radar now uses {'real appointment data' if new == 'live' else 'demo history'}")
    con.commit()
    con.close()
    flash("Using your real appointment data" if new == "live" else "Using the demo history")
    return redirect(url_for("surge_page"))


@app.post("/surge/alert/<int:aid>/cover")
def surge_cover(aid):
    """A doctor agreed by phone or in person: open the evening session on their behalf."""
    import surge
    con = db.connect()
    pid = request.form.get("pid", type=int)
    day = request.form.get("day") or ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or not pid:
        con.close()
        flash("Pick a doctor and a day")
        return redirect(url_for("surge_page"))
    n = surge.record_reply(con, aid, pid, day, actor())
    con.commit()
    con.close()
    flash(f"Evening session opened: {n} slots")
    return redirect(url_for("surge_page") + "#alerts")


@app.route("/ambulances")
def ambulances():
    import ambulance
    con = db.connect()
    reqs = [dict(r) for r in con.execute("SELECT * FROM amb_requests WHERE status NOT IN ('closed','cancelled') ORDER BY "
                                          "CASE status WHEN 'new' THEN 0 ELSE 1 END, id DESC")]
    for r in reqs:
        r["opts"] = ambulance.options(con, r) if r["status"] == "new" else []
        r["amb"] = con.execute("SELECT * FROM ambulances WHERE id=?", (r["ambulance_id"],)).fetchone() if r["ambulance_id"] else None
        r["age"] = int((now() - datetime.fromisoformat(r["created_at"])).total_seconds() // 60)
        r["step"] = ambulance.STEPS.index(r["status"]) if r["status"] in ambulance.STEPS else 0
    fleet = [dict(a) for a in con.execute("SELECT * FROM ambulances ORDER BY code")]
    for a in fleet:
        a["seen_min"] = int((now() - datetime.fromisoformat(a["seen_at"])).total_seconds() // 60) if a["seen_at"] else None
        a["for_min"] = int((now() - datetime.fromisoformat(a["status_at"])).total_seconds() // 60) if a["status_at"] else None
    past = con.execute("SELECT r.*, a.code acode FROM amb_requests r LEFT JOIN ambulances a ON a.id=r.ambulance_id "
                       "WHERE r.status IN ('closed','cancelled') ORDER BY r.id DESC LIMIT 8").fetchall()
    wards = con.execute("SELECT id, name, code FROM wards ORDER BY code").fetchall()
    st = ambulance.stats(con)
    con.close()
    return render_template("ambulances.html", reqs=reqs, fleet=fleet, past=past, wards=wards, st=st, bot=tg_bot_name() if tg_token() else None,
                           STEPS=ambulance.STEPS[:6], STEP_TXT=ambulance.STEP_TXT, AMB_TXT=ambulance.AMB_TXT, NEXT=ambulance.NEXT)


@app.post("/ambulances/request")
def ambulance_new():
    import ambulance
    from bot import norm_phone
    f = request.form
    nums = [float(x) for x in re.findall(r"-?\d{1,3}\.\d+", f.get("where") or "")]
    lat, lng = (nums[0], nums[1]) if len(nums) >= 2 else (None, None)
    address = re.sub(r"https?://\S+", "", f.get("where") or "").strip()[:200]
    phone = norm_phone(f.get("phone") or "")
    if not phone or (lat is None and len(address) < 4):
        flash("Add a mobile number and where the patient is")
        return redirect(url_for("ambulances"))
    con = db.connect()
    code = ambulance.create(con, actor(), (f.get("name") or "").strip()[:60], phone, lat, lng, address, (f.get("note") or "").strip()[:200], "phone call")
    con.commit()
    con.close()
    flash(f"Request {code} added. Pick an ambulance below")
    return redirect(url_for("ambulances"))


@app.post("/ambulances/<int:rid>/dispatch")
def ambulance_dispatch(rid):
    import ambulance
    con = db.connect()
    ok, msg = ambulance.dispatch(con, actor(), rid, request.form.get("amb", type=int), request.form.get("ward", type=int))
    con.commit()
    sent = ok and amb_driver_job(con, rid)
    con.close()
    if ok:
        amb_tell_patient(rid)
    flash(msg + (". The driver got the job on Telegram" if sent else ". Call the driver: they're not on Telegram yet" if ok else ""))
    return redirect(url_for("ambulances"))


@app.post("/ambulances/<int:rid>/step")
def ambulance_step(rid):
    import ambulance
    con = db.connect()
    done = ambulance.advance(con, actor(), rid)
    con.commit()
    con.close()
    if done:
        amb_tell_patient(rid)
    flash(ambulance.STEP_TXT[done][1] if done else "That step was already done")
    return redirect(url_for("ambulances"))


@app.post("/ambulances/<int:rid>/cancel")
def ambulance_cancel_staff(rid):
    import ambulance
    con = db.connect()
    ok = ambulance.cancel(con, actor(), rid, request.form.get("why") or "Cancelled by staff")
    con.commit()
    con.close()
    flash("Request cancelled" if ok else "It can't be cancelled now")
    return redirect(url_for("ambulances"))


@app.post("/ambulances/fleet/<int:aid>/<what>")
def ambulance_fleet(aid, what):
    import ambulance
    con = db.connect()
    a = con.execute("SELECT * FROM ambulances WHERE id=?", (aid,)).fetchone()
    if a and what == "ready" and a["status"] in ("cleaning", "offline"):
        ambulance.ready(con, actor(), aid)
        flash(f"{a['code']} is free")
    elif a and what == "off" and a["status"] in ("available", "cleaning"):
        db.write(con, actor(), "UPDATE ambulances SET status='offline', status_at=? WHERE id=?", (iso(now()), aid))
        db.log(con, actor(), "off duty", "ambulances", aid, a["code"])
        flash(f"{a['code']} is off duty")
    con.commit()
    con.close()
    return redirect(url_for("ambulances"))


@app.route("/impact", methods=["GET", "POST"])
def impact():
    """Agent impact: the work the agents did, turned into staff hours and money with the hospital's own estimates."""
    import roi
    con = db.connect()
    if request.method == "POST":
        def num(v, lo, hi, d):
            try:
                return min(hi, max(lo, float(v)))
            except (TypeError, ValueError):
                return d
        cur = roi.settings(con)
        mins = {k: num(request.form.get("m_" + k), 0, 600, cur["minutes"][k]) for k, *_ in roi.TASKS}
        rate = num(request.form.get("rate"), 0, 100000, cur["rate"])
        roi.save(con, actor(), mins, rate)
        con.commit()
        con.close()
        flash("Estimates saved")
        return redirect(url_for("impact", days=request.form.get("days", 7)))
    days = 30 if request.args.get("days") == "30" else 7
    r = roi.report(con, days)
    con.close()
    return render_template("impact.html", r=r)


@app.route("/cron/serial")
def cron_serial():
    """Optional: a free pinger (like cron-job.org) can call this every few minutes so 'come now' messages go out
    even when no one is clicking. Protected by CRON_SECRET."""
    secret = os.environ.get("CRON_SECRET")
    if not secret or request.headers.get("Authorization") != f"Bearer {secret}" and request.args.get("key") != secret:
        return jsonify({"error": "unauthorized"}), 401
    return jsonify(sent=serial_sweep())


# ------------------------------------------------------------------ follow-up care

@app.route("/followups")
def followups():
    import followup
    con = db.connect()
    followup.ensure(con)
    st = followup.summary(con)
    ending = []
    for r in con.execute("SELECT r.*, p.name pname, p.phone FROM rx r JOIN patients p ON p.id=r.patient_id WHERE r.status='active'"):
        left = followup.days_left(r)
        if 0 < left <= 7:
            ending.append(dict(r, left=left, last=followup.last_day(r)))
    ending.sort(key=lambda r: r["left"])
    vis = [v for v in followup.visits(con) if v["status"] in ("open", "booked")]
    dues = followup.dues(con)
    out = followup.outlook(con)
    log_rows = con.execute("SELECT m.*, p.name pname FROM messages m JOIN patients p ON p.id=m.patient_id WHERE m.kind IN "
                           "('dose reminder','medicine running out','medicine ended','follow-up visit','payment reminder') ORDER BY m.id DESC LIMIT 12").fetchall()
    con.close()
    return render_template("followups.html", st=st, ending=ending, vis=vis, dues=dues, outlook=out, log_rows=log_rows)


@app.post("/followups/run")
def followups_run():
    n = serial_sweep()
    flash(f"{n} reminders sent" if n else "Nothing is due right now")
    return back("followups")


@app.post("/patients/<int:pid>/rx")
def rx_add(pid):
    import followup
    f = request.form
    times = ",".join(f.getlist("slot")) + "," + (f.get("custom") or "")
    item = f.get("item_id", type=int)
    drug = (f.get("drug") or "").strip()
    con = db.connect()
    if item and not drug:
        it = con.execute("SELECT item FROM inventory WHERE id=?", (item,)).fetchone()
        drug = it["item"] if it else ""
    rid = followup.add(con, actor(), pid, drug, f.get("dose"), times, f.get("days", type=int) or 0, f.get("note"), item or None)
    if rid and f.get("visit_on"):
        followup.set_visit(con, actor(), pid, f.get("visit_on"), f.get("provider_id", type=int) or None, f.get("visit_note") or "")
    con.commit()
    con.close()
    flash("Medicine added. The patient gets reminders at the times you set" if rid else "Add the medicine, at least one time, and the number of days")
    return redirect(url_for("patient", pid=pid) + "#care")


@app.post("/rx/<int:rid>/stop")
def rx_stop(rid):
    import followup
    con = db.connect()
    r = con.execute("SELECT patient_id FROM rx WHERE id=?", (rid,)).fetchone()
    ok = followup.stop(con, actor(), rid)
    con.commit()
    con.close()
    flash("Stopped. No more reminders for it" if ok else "Already stopped")
    return redirect(url_for("patient", pid=r["patient_id"]) + "#care") if r else redirect(url_for("followups"))


@app.post("/patients/<int:pid>/visit")
def fu_visit_add(pid):
    import followup
    con = db.connect()
    vid = followup.set_visit(con, actor(), pid, request.form.get("due_on"), request.form.get("provider_id", type=int) or None, request.form.get("note"))
    con.commit()
    con.close()
    flash("Follow-up visit set. The patient is reminded two days before" if vid else "Pick a date")
    return redirect(url_for("patient", pid=pid) + "#care")


@app.post("/visits/<int:vid>/close")
def fu_visit_close(vid):
    con = db.connect()
    v = con.execute("SELECT patient_id FROM fu_visits WHERE id=?", (vid,)).fetchone()
    db.write(con, actor(), "UPDATE fu_visits SET status='cancelled' WHERE id=?", (vid,))
    con.commit()
    con.close()
    return redirect(url_for("patient", pid=v["patient_id"]) + "#care") if v else redirect(url_for("followups"))


# ------------------------------------------------------------------ administration: payroll

def _money_int(v):
    try:
        return int(float((v or "0").replace(",", "")))
    except ValueError:
        return 0


@app.route("/payroll")
def payroll_page():
    import payroll
    con = db.connect()
    payroll.ensure(con)
    people = con.execute("SELECT * FROM pay_profiles ORDER BY active DESC, role, name").fetchall()
    runs = con.execute("SELECT * FROM pay_runs ORDER BY month DESC").fetchall()
    months, y, m = [], date.today().year, date.today().month
    for _ in range(4):
        months.append(f"{y}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    st = payroll.summary(con)
    R = payroll.rules(con)
    con.close()
    return render_template("payroll.html", people=people, runs=runs, months=months, st=st, R=R, last=payroll.last_month())


@app.post("/payroll/rules")
def payroll_rules():
    import payroll
    f = request.form
    con = db.connect()
    payroll.save_rules(con, actor(), f.get("std", type=int) or 22, f.get("hours", type=int) or 8, f.get("mult", type=float) or 1.5, f.get("leave", type=int) or 0)
    con.commit()
    con.close()
    flash("Pay rules saved. They apply to the next draft")
    return redirect(url_for("payroll_page"))


@app.post("/payroll/employee")
def payroll_add():
    import payroll
    f = request.form
    con = db.connect()
    ok = payroll.add_employee(con, actor(), f.get("name"), f.get("role"), _money_int(f.get("base")), _money_int(f.get("allowance")), _money_int(f.get("deduct")))
    con.commit()
    con.close()
    flash("Employee added to payroll" if ok else "Add a name and a monthly base salary")
    return redirect(url_for("payroll_page"))


@app.post("/payroll/profile/<int:pid>")
def payroll_profile(pid):
    import payroll
    f = request.form
    con = db.connect()
    payroll.save_profile(con, actor(), pid, _money_int(f.get("base")), _money_int(f.get("allowance")), _money_int(f.get("deduct")))
    con.commit()
    con.close()
    flash("Saved. It applies to the next draft")
    return redirect(url_for("payroll_page") + f"#p{pid}")


@app.post("/payroll/profile/<int:pid>/toggle")
def payroll_toggle(pid):
    import payroll
    con = db.connect()
    on = payroll.toggle(con, actor(), pid)
    con.commit()
    con.close()
    flash("Back on payroll" if on else "Taken off payroll from the next draft")
    return redirect(url_for("payroll_page"))


@app.post("/payroll/prepare")
def payroll_prepare():
    import payroll
    month = request.form.get("month") or ""
    con = db.connect()
    rid = payroll.prepare(con, actor(), month) if re.fullmatch(r"\d{4}-\d{2}", month) else None
    con.commit()
    con.close()
    if not rid:
        flash("That month is already approved or paid, so it cannot be rebuilt")
        return redirect(url_for("payroll_page"))
    return redirect(url_for("payroll_run", rid=rid))


@app.route("/payroll/run/<int:rid>")
def payroll_run(rid):
    import payroll
    con = db.connect()
    run = con.execute("SELECT * FROM pay_runs WHERE id=?", (rid,)).fetchone()
    if not run:
        con.close()
        return redirect(url_for("payroll_page"))
    lines = con.execute("SELECT * FROM pay_lines WHERE run_id=? ORDER BY role, name", (rid,)).fetchall()
    tot = {k: sum(l[k] for l in lines) for k in ("base", "allowance", "ot_pay", "leave_cut", "deduct", "gross", "net")}
    R = payroll.rules(con)
    con.close()
    return render_template("payroll_run.html", run=run, lines=lines, tot=tot, R=R, label=datetime.strptime(run["month"], "%Y-%m").strftime("%B %Y"))


@app.post("/payroll/run/<int:rid>/<any(approve, paid):step>")
def payroll_step(rid, step):
    import payroll
    con = db.connect()
    ok = payroll.approve(con, actor(), rid) if step == "approve" else payroll.mark_paid(con, actor(), rid)
    if ok and step == "approve":
        for e in con.execute("SELECT * FROM exceptions WHERE kind='payroll_approval' AND status='open'").fetchall():
            if json.loads(e["action"] or "{}").get("run_id") == rid:
                db.write(con, actor(), "UPDATE exceptions SET status='approved', resolved_by=?, resolved_at=? WHERE id=?", (actor(), iso(now()), e["id"]))
    con.commit()
    con.close()
    flash(("Approved. Now pay the salaries yourself, then mark it paid" if step == "approve" else "Recorded as paid") if ok else "That step was already done")
    return redirect(url_for("payroll_run", rid=rid))


@app.route("/payroll/slip/<int:lid>")
def payroll_slip(lid):
    import payroll
    con = db.connect()
    l = con.execute("SELECT l.*, r.month, r.status, r.paid_at FROM pay_lines l JOIN pay_runs r ON r.id=l.run_id WHERE l.id=?", (lid,)).fetchone()
    R = payroll.rules(con)
    con.close()
    if not l:
        return redirect(url_for("payroll_page"))
    return render_template("print_payslip.html", l=l, R=R, hospital=HOSPITAL, label=datetime.strptime(l["month"], "%Y-%m").strftime("%B %Y"))


# ------------------------------------------------------------------ administration: agreements

@app.route("/agreements")
def agr_list():
    import mou
    con = db.connect()
    items = mou.listing(con)
    st = mou.summary(con)
    con.close()
    return render_template("agreements.html", items=items, st=st)


@app.route("/agreements/new", methods=["GET", "POST"])
def agr_new():
    import mou
    if request.method == "POST":
        f = request.form
        con = db.connect()
        kind = f.get("kind") if f.get("kind") in mou.KINDS else "Other"
        title, body = (f.get("title") or "").strip(), (f.get("body") or "").strip()
        if not body:
            t, body = mou.template(kind, HOSPITAL["name"], f.get("party"), f.get("start"), f.get("end"))
            title = title or f"{t}: {f.get('party')}"
        aid = mou.create(con, actor(), title, kind, f.get("party"), f.get("contact"), f.get("start"), f.get("end"), body)
        con.commit()
        con.close()
        if aid:
            return redirect(url_for("agr_view", aid=aid))
        flash("Add a title, the other party, the text, and an end date that is after the start")
    tpl = {k: {"title": v[0], "body": v[1]} for k, v in mou.TEMPLATES.items()}
    return render_template("agreement_new.html", kinds=mou.KINDS, tpl=tpl, hospital=HOSPITAL["name"], f=request.form)


@app.route("/agreements/<int:aid>")
def agr_view(aid):
    import mou
    con = db.connect()
    a = con.execute("SELECT * FROM agreements WHERE id=?", (aid,)).fetchone()
    if not a:
        con.close()
        return redirect(url_for("agr_list"))
    d = mou.view(con, a)
    con.close()
    return render_template("agreement.html", a=d, link=site_url() + url_for("public.sign", token=a["token"]), me=session.get("user"))


@app.post("/agreements/<int:aid>/edit")
def agr_edit(aid):
    import mou
    f = request.form
    con = db.connect()
    ok = mou.edit(con, actor(), aid, f.get("title"), f.get("party"), f.get("contact"), f.get("start"), f.get("end"), f.get("body"))
    con.commit()
    con.close()
    flash("Saved" if ok else "Nobody can change the text once someone has signed. Cancel it and make a new one")
    return redirect(url_for("agr_view", aid=aid))


@app.post("/agreements/<int:aid>/sign")
def agr_sign(aid):
    import mou
    f = request.form
    if not f.get("authorised"):
        flash("Tick the box to confirm you may sign for the hospital")
        return redirect(url_for("agr_view", aid=aid))
    con = db.connect()
    err = mou.sign(con, actor(), aid, "hospital", f.get("name"), f.get("title"), f.get("method"), f.get("sig"), request.remote_addr or "")
    con.commit()
    con.close()
    flash(err or "Signed for the hospital. Now send the link to the other party")
    return redirect(url_for("agr_view", aid=aid))


@app.post("/agreements/<int:aid>/cancel")
def agr_cancel(aid):
    import mou
    con = db.connect()
    ok = mou.cancel(con, actor(), aid)
    con.commit()
    con.close()
    flash("Cancelled" if ok else "A signed agreement cannot be cancelled here")
    return redirect(url_for("agr_view", aid=aid))


@app.route("/agreements/<int:aid>/print")
def agr_print(aid):
    import mou
    con = db.connect()
    a = con.execute("SELECT * FROM agreements WHERE id=?", (aid,)).fetchone()
    d = mou.view(con, a) if a else None
    con.close()
    if not d:
        return redirect(url_for("agr_list"))
    return render_template("print_agreement.html", a=d, hospital=HOSPITAL)


@app.route("/beds")
def beds():
    con = db.connect()
    board = bed_board(con)
    requests_ = con.execute("SELECT r.*, p.name pname, p.mrn, w.name wname, w.code wcode FROM bed_requests r JOIN patients p ON p.id=r.patient_id "
                            "JOIN wards w ON w.id=r.ward_id WHERE r.status='waiting' "
                            "ORDER BY CASE r.priority WHEN 'urgent' THEN 0 ELSE 1 END, r.created_at").fetchall()
    wards = con.execute("SELECT * FROM wards").fetchall()
    patients = con.execute("SELECT id, name, mrn FROM patients WHERE id NOT IN (SELECT patient_id FROM beds WHERE patient_id IS NOT NULL) "
                           "AND id NOT IN (SELECT patient_id FROM bed_requests WHERE status='waiting') ORDER BY name").fetchall()
    con.close()
    free_beds = [b for w in board for b in w["beds"] if b["status"] == "available"]
    totals = {k: sum(w[k] for w in board) for k in ("free", "due", "cleaning", "occupied")}
    totals["beds"] = sum(len(w["beds"]) for w in board)
    totals["waiting"] = len(requests_)
    totals["tonight"] = totals["free"] + totals["due"] + totals["cleaning"] - totals["waiting"]
    cleaning = [b.get("mins") or 0 for w in board for b in w["beds"] if b["status"] == "cleaning"]
    totals["clean_longest"] = max(cleaning) if cleaning else 0
    going = [dict(b, wname=w["ward"]["name"]) for w in board for b in w["beds"] if b.get("due")]
    return render_template("beds.html", board=board, requests=requests_, wards=wards, patients=patients,
                           free_beds=free_beds, totals=totals, going=going, now_t=now())


@app.post("/beds/assign")
def bed_assign():
    """A person places a waiting patient in a bed they picked on the board."""
    con = db.connect()
    r = con.execute("SELECT r.*, p.name pname FROM bed_requests r JOIN patients p ON p.id=r.patient_id WHERE r.id=? AND r.status='waiting'",
                    (request.form.get("request_id", type=int),)).fetchone()
    bed = con.execute("SELECT * FROM beds WHERE id=? AND status='available'", (request.form.get("bed_id", type=int),)).fetchone()
    if not r or not bed:
        con.close()
        flash("That bed or request is no longer free. The board has been refreshed")
        return redirect(url_for("beds"))
    db.write(con, actor(), "UPDATE beds SET status='occupied', patient_id=? WHERE id=?", (r["patient_id"], bed["id"]))
    db.write(con, actor(), "INSERT INTO admissions (patient_id, bed_id, admitted_at, expected_discharge, status) VALUES (?,?,?,?,?)",
             (r["patient_id"], bed["id"], iso(now()), (date.today() + timedelta(days=3)).isoformat(), "admitted"))
    db.write(con, actor(), "UPDATE bed_requests SET status='placed' WHERE id=?", (r["id"],))
    db.log(con, actor(), "assigned", "beds", bed["id"], f"{r['pname']} to {bed['label']} ({r['priority']})")
    con.commit()
    con.close()
    flash(f"{r['pname']} admitted to bed {bed['label']}")
    return redirect(url_for("beds") + f"#bed-{bed['id']}")


@app.post("/beds/move")
def bed_move():
    """Move an admitted patient to another free bed. The old bed goes to cleaning."""
    con = db.connect()
    a = con.execute("SELECT a.*, p.name pname, b.label old FROM admissions a JOIN patients p ON p.id=a.patient_id "
                    "JOIN beds b ON b.id=a.bed_id WHERE a.id=? AND a.status='admitted'", (request.form.get("adm_id", type=int),)).fetchone()
    bed = con.execute("SELECT * FROM beds WHERE id=? AND status='available'", (request.form.get("bed_id", type=int),)).fetchone()
    if not a or not bed:
        con.close()
        flash("Pick a free bed to move to")
        return redirect(url_for("beds"))
    db.write(con, actor(), "UPDATE beds SET status='cleaning', patient_id=NULL WHERE id=?", (a["bed_id"],))
    db.write(con, actor(), "UPDATE beds SET status='occupied', patient_id=? WHERE id=?", (a["patient_id"], bed["id"]))
    db.write(con, actor(), "UPDATE admissions SET bed_id=? WHERE id=?", (bed["id"], a["id"]))
    db.log(con, actor(), "moved", "beds", bed["id"], f"{a['pname']} from {a['old']} to {bed['label']}")
    con.commit()
    con.close()
    flash(f"{a['pname']} moved from {a['old']} to {bed['label']}. {a['old']} sent for cleaning")
    return redirect(url_for("beds") + f"#bed-{bed['id']}")


@app.post("/beds/<int:bed_id>/service")
def bed_service(bed_id):
    """Take a free bed out of service, or bring it back."""
    con = db.connect()
    b = con.execute("SELECT * FROM beds WHERE id=? AND status IN ('available','blocked')", (bed_id,)).fetchone()
    if b:
        new = "blocked" if b["status"] == "available" else "available"
        db.write(con, actor(), "UPDATE beds SET status=? WHERE id=?", (new, bed_id))
        db.log(con, actor(), "out of service" if new == "blocked" else "back in service", "beds", bed_id, b["label"])
        con.commit()
        flash(f"Bed {b['label']} " + ("taken out of service" if new == "blocked" else "back in service"))
    con.close()
    return redirect(url_for("beds") + f"#bed-{bed_id}")


@app.post("/beds/request")
def bed_request():
    con = db.connect()
    db.write(con, actor(), "INSERT INTO bed_requests (patient_id, ward_id, source, priority, status, created_at) VALUES (?,?,?,?,?,?)",
             (int(request.form["patient_id"]), int(request.form["ward_id"]), request.form["source"],
              request.form["priority"], "waiting", iso(now())))
    db.log(con, actor(), "requested", "bed_requests", None, "New bed request")
    con.commit()
    con.close()
    flash("Bed request added. Run the bed agent to place it")
    return back("beds")


@app.post("/beds/<int:bed_id>/clean")
def bed_clean(bed_id):
    con = db.connect()
    AGENTS["beds"].mark_clean(con, bed_id, actor())
    con.commit()
    con.close()
    flash("Bed marked ready")
    return back("beds")


@app.post("/admissions/<int:adm_id>/discharge")
def do_discharge(adm_id):
    con = db.connect()
    msg = discharge(con, adm_id, actor())
    con.commit()
    con.close()
    flash(msg)
    return back("beds")


def roster_state(con):
    """Everything the staffing page needs, computed live so a manual change shows up at once."""
    start = date.today()
    days = [start + timedelta(days=i) for i in range(7)]
    dk = [d.isoformat() for d in days]
    wards = con.execute("SELECT * FROM wards").fetchall()
    staff = con.execute("SELECT s.*, w.code wcode, w.name wname FROM staff s JOIN wards w ON w.id=s.ward_id "
                        "ORDER BY s.ward_id, s.role DESC, s.name").fetchall()
    rows = con.execute("SELECT * FROM shifts WHERE day BETWEEN ? AND ?", (dk[0], dk[-1])).fetchall()
    prev_night = {r["staff_id"] for r in con.execute(
        "SELECT staff_id FROM shifts WHERE day=? AND kind='night'", ((start - timedelta(days=1)).isoformat(),))}
    shifts = {(r["staff_id"], r["day"]): {"kind": r["kind"], "ward": r["ward_id"]} for r in rows}
    leave = {(r["staff_id"], r["day"]) for r in con.execute("SELECT * FROM leave WHERE day BETWEEN ? AND ?", (dk[0], dk[-1]))}
    occ = {r["ward_id"]: r["c"] for r in con.execute("SELECT ward_id, COUNT(*) c FROM beds WHERE status='occupied' GROUP BY ward_id")}
    count = defaultdict(int)
    for (sid, _), v in shifts.items():
        count[sid] += 1
    wcode = {w["id"]: w["code"] for w in wards}

    def warnings(s, ds, kind):
        """Rules a nurse would break by working this shift. Staff can still override."""
        out = []
        i = dk.index(ds)
        if (s["id"], ds) in leave:
            out.append("On leave that day")
        mine = shifts.get((s["id"], ds))
        extra = 0 if mine else 1
        if count[s["id"]] + extra > s["max_shifts"]:
            out.append(f"Over the {s['max_shifts']}-shift weekly cap")
        before = shifts.get((s["id"], dk[i - 1])) if i else ({"kind": "night"} if s["id"] in prev_night else None)
        if kind == "day" and before and before["kind"] == "night":
            out.append("Worked the night before, needs rest")
        after = shifts.get((s["id"], dk[i + 1])) if i < 6 else None
        if kind == "night" and after and after["kind"] == "day":
            out.append("Has a day shift the next morning")
        return out

    cover = []
    gaps = []
    for w in wards:
        need = max(1, math.ceil(occ.get(w["id"], 0) / w["nurse_ratio"]))
        row = {"ward": w, "need": need, "cells": []}
        for d, ds in zip(days, dk):
            cell = {}
            for kind in ("day", "night"):
                on = [s for s in staff if shifts.get((s["id"], ds), {}).get("kind") == kind and shifts[(s["id"], ds)]["ward"] == w["id"]]
                cell[kind] = {"have": len(on), "names": [s["name"] for s in on]}
                if len(on) < need:
                    free = [s for s in staff if (s["id"], ds) not in shifts]
                    cands = []
                    for s in free:
                        warn = warnings(s, ds, kind)
                        cands.append({"id": s["id"], "name": s["name"], "role": s["role"], "ward": s["wcode"],
                                      "home": s["ward_id"] == w["id"], "load": count[s["id"]], "cap": s["max_shifts"], "warn": warn})
                    cands.sort(key=lambda c: (bool(c["warn"]), not c["home"], c["load"]))
                    gaps.append({"key": f"{w['id']}-{ds}-{kind}", "ward_id": w["id"], "wname": w["name"], "wcode": w["code"],
                                 "day": ds, "kind": kind, "need": need, "have": len(on), "short": need - len(on),
                                 "ratio": w["nurse_ratio"], "occ": occ.get(w["id"], 0), "cands": cands[:8]})
            row["cells"].append(cell)
        cover.append(row)

    cells = {}
    for s in staff:
        for ds in dk:
            sh = shifts.get((s["id"], ds))
            cells[f"{s['id']}|{ds}"] = {"kind": sh["kind"] if sh else ("leave" if (s["id"], ds) in leave else "off"),
                                         "away": wcode.get(sh["ward"]) if sh and sh["ward"] != s["ward_id"] else None,
                                         "warn": {k: warnings(s, ds, k) for k in ("day", "night")}}
    slots = sum(r["need"] * 14 for r in cover)
    covered = sum(min(r["need"], c[k]["have"]) for r in cover for c in r["cells"] for k in ("day", "night"))
    today = dk[0]
    totals = {"pct": round(covered / slots * 100) if slots else 100, "gaps": sum(g["short"] for g in gaps),
              "on_day": sum(1 for s in staff if shifts.get((s["id"], today), {}).get("kind") == "day"),
              "on_night": sum(1 for s in staff if shifts.get((s["id"], today), {}).get("kind") == "night"),
              "leave": len({sid for sid, _ in leave}), "capped": sum(1 for s in staff if count[s["id"]] >= s["max_shifts"])}
    by_ward = defaultdict(list)
    for s in staff:
        by_ward[s["ward_id"]].append(s)
    return dict(days=days, dk=dk, wards=wards, staff=staff, staff_js=[dict(s) for s in staff], by_ward=by_ward, cells=cells, count=count,
                cover=cover, gaps=gaps, totals=totals, has_roster=bool(rows))


def settle_gaps(con, who):
    """Close shortfall exceptions whose shift is now fully covered."""
    st = roster_state(con)
    open_keys = {g["key"] for g in st["gaps"]}
    closed = 0
    for e in con.execute("SELECT * FROM exceptions WHERE kind='shortfall' AND status='open'").fetchall():
        gap = json.loads(e["action"] or "{}").get("gap")
        if gap and f"{gap[0]}-{gap[1]}-{gap[2]}" not in open_keys:
            db.write(con, who, "UPDATE exceptions SET status='approved', resolved_by=?, resolved_at=? WHERE id=?", (who, iso(now()), e["id"]))
            closed += 1
    return closed


@app.route("/staffing")
def staffing():
    con = db.connect()
    st = roster_state(con)
    people = staff_directory(con)
    con.close()
    return render_template("staffing.html", people=people, **st)


def staff_directory(con):
    """Doctors and nurses as cards: who is on duty right now, their load today and this week. No ratings: Wardline has none."""
    t_now = now()
    today = date.today()
    t, h = today.isoformat(), t_now.hour
    active = {"day", "morning"} if 7 <= h < 15 else {"day", "evening"} if 15 <= h < 19 else {"night", "evening"} if 19 <= h < 23 else {"night"}
    night_day = (today - timedelta(days=1)).isoformat() if h < 7 else t
    week = [(today + timedelta(days=i)).isoformat() for i in range(7)]
    out = []
    for p in con.execute("SELECT * FROM providers ORDER BY name"):
        sl = con.execute("SELECT MIN(start) a, MAX(start) b, COUNT(*) n FROM slots WHERE provider_id=? AND date(start)=?", (p["id"], t)).fetchone()
        day = {r["status"]: r["c"] for r in con.execute("SELECT status, COUNT(*) c FROM appointments WHERE provider_id=? AND date(start)=? "
                                                         "AND status!='cancelled' GROUP BY status", (p["id"], t))}
        on = bool(sl["n"]) and datetime.fromisoformat(sl["a"]) - timedelta(minutes=30) <= t_now <= datetime.fromisoformat(sl["b"]) + timedelta(minutes=45)
        out.append({"kind": "doctor", "id": p["id"], "name": p["name"], "dept": p["clinic"], "role": "Doctor", "room": p["room"],
                    "status": "on" if on else ("later" if sl["n"] and t_now < datetime.fromisoformat(sl["a"]) else "off"),
                    "m": [(con.execute("SELECT COUNT(DISTINCT patient_id) FROM appointments WHERE provider_id=? AND status IN ('completed','billed')", (p["id"],)).fetchone()[0], "Patients"),
                          (sum(day.values()), "Today"), (day.get("checked in", 0), "Waiting")],
                    "link": url_for("schedule", doc=p["id"])})
    wards = {w["id"]: w for w in con.execute("SELECT * FROM wards")}
    for s in con.execute("SELECT * FROM staff ORDER BY name"):
        leave = con.execute("SELECT 1 FROM leave WHERE staff_id=? AND day=?", (s["id"], t)).fetchone()
        now_shift = con.execute("SELECT kind, ward_id FROM shifts WHERE staff_id=? AND ((day=? AND kind IN (%s)) OR (day=? AND kind='night'))"
                                % ",".join("?" * len(active)), (s["id"], t, *active, night_day)).fetchone()
        today_shift = con.execute("SELECT kind FROM shifts WHERE staff_id=? AND day=?", (s["id"], t)).fetchone()
        n_week = con.execute(f"SELECT COUNT(*) FROM shifts WHERE staff_id=? AND day IN ({','.join('?' * 7)})", (s["id"], *week)).fetchone()[0]
        w = wards.get(now_shift["ward_id"] if now_shift else s["ward_id"]) or wards.get(s["ward_id"])
        out.append({"kind": "nurse", "id": s["id"], "name": s["name"], "dept": w["name"] if w else "Nursing", "role": s["role"],
                    "status": "leave" if leave else ("on" if now_shift else "off"),
                    "m": [(n_week, "Shifts, 7 d"), ((today_shift["kind"].capitalize() if today_shift else "None"), "Today"), ((w["code"] if w else "–"), "Ward")],
                    "link": url_for("staffing") + "#roster"})
    return out


@app.post("/shifts/set")
def shift_set():
    """Staff set one nurse's day to day, night, off or leave. Rules are warnings, not blocks."""
    sid = request.form.get("staff_id", type=int)
    ds = request.form.get("day", "")
    kind = request.form.get("kind")
    ward = request.form.get("ward_id", type=int)
    con = db.connect()
    s = con.execute("SELECT * FROM staff WHERE id=?", (sid,)).fetchone()
    if not s or kind not in ("day", "night", "off", "leave"):
        con.close()
        flash("Could not change that shift")
        return redirect(url_for("staffing"))
    who = actor()
    db.write(con, who, "DELETE FROM shifts WHERE staff_id=? AND day=?", (sid, ds))
    db.write(con, who, "DELETE FROM leave WHERE staff_id=? AND day=?", (sid, ds))
    if kind in ("day", "night"):
        db.write(con, who, "INSERT INTO shifts (staff_id, ward_id, day, kind) VALUES (?,?,?,?)", (sid, ward or s["ward_id"], ds, kind))
    elif kind == "leave":
        db.write(con, who, "INSERT INTO leave (staff_id, day) VALUES (?,?)", (sid, ds))
    w = con.execute("SELECT name FROM wards WHERE id=?", (ward or s["ward_id"],)).fetchone()
    label = {"day": f"day shift in {w['name']}", "night": f"night shift in {w['name']}", "off": "off", "leave": "on leave"}[kind]
    db.log(con, who, "rostered", "shifts", sid, f"{s['name']} {label} on {ds}")
    closed = settle_gaps(con, who)
    con.commit()
    con.close()
    day_txt = datetime.fromisoformat(ds).strftime("%a %d %b")
    flash(f"{s['name']} is now {label} on {day_txt}" + (f". {closed} gap closed" if closed == 1 else f". {closed} gaps closed" if closed else ""))
    return redirect(request.form.get("next") or url_for("staffing"))


def stock_state(con):
    """Stock levels plus how fast each item is used, from the last 14 days of movements."""
    since = iso(now() - timedelta(days=14))
    used = {r["item_id"]: r["u"] for r in con.execute(
        "SELECT item_id, -SUM(delta) u FROM stock_moves WHERE delta < 0 AND ts >= ? GROUP BY item_id", (since,))}
    spark = defaultdict(lambda: [0] * 14)
    for r in con.execute("SELECT item_id, ts, -delta u FROM stock_moves WHERE delta < 0 AND ts >= ?", (since,)):
        i = (date.today() - datetime.fromisoformat(r["ts"]).date()).days
        if 0 <= i < 14:
            spark[r["item_id"]][13 - i] += r["u"]
    incoming = {r["item_id"]: r["q"] for r in con.execute(
        "SELECT item_id, SUM(qty) q FROM purchase_orders WHERE status IN ('ordered','pending approval') GROUP BY item_id")}
    items = []
    for it in con.execute("SELECT * FROM inventory WHERE on_hand IS NOT NULL ORDER BY item").fetchall():
        i = dict(it)
        i["daily"] = round((used.get(it["id"]) or 0) / 14, 1)
        i["days"] = int(it["on_hand"] / i["daily"]) if i["daily"] else None
        i["incoming"] = incoming.get(it["id"], 0)
        i["spark"] = spark[it["id"]]
        if it["on_hand"] == 0:
            i["state"] = "out"
        elif it["on_hand"] < it["reorder_level"]:
            i["state"] = "low"
        elif i["days"] is not None and i["days"] <= 10:
            i["state"] = "soon"
        else:
            i["state"] = "ok"
        i["runs_out"] = (date.today() + timedelta(days=i["days"])) if i["days"] is not None else None
        items.append(i)
    rank = {"out": 0, "low": 1, "soon": 2, "ok": 3}
    items.sort(key=lambda i: (rank[i["state"]], i["days"] if i["days"] is not None else 9999))
    pos = con.execute("SELECT po.*, i.item, i.unit, i.supplier, i.controlled FROM purchase_orders po JOIN inventory i ON i.id=po.item_id "
                      "ORDER BY CASE po.status WHEN 'pending approval' THEN 0 WHEN 'ordered' THEN 1 ELSE 2 END, po.id DESC LIMIT 30").fetchall()
    totals = {"low": sum(i["state"] in ("out", "low") for i in items),
              "soon": sum(i["state"] == "soon" for i in items),
              "waiting": sum(p["status"] == "pending approval" for p in pos),
              "ordered": sum(p["status"] == "ordered" for p in pos),
              "value": sum(i["on_hand"] * (i["unit_cost"] or 0) for i in items)}
    cats = sorted({i["category"] for i in items})
    return dict(items=items, pos=pos, totals=totals, cats=cats)


@app.route("/supplies")
def supplies():
    con = db.connect()
    st = stock_state(con)
    st["wards"] = con.execute("SELECT * FROM wards").fetchall()
    st["moves"] = {}
    for r in con.execute("SELECT * FROM stock_moves WHERE ts >= ? ORDER BY ts DESC, id DESC", (iso(now() - timedelta(days=7)),)):
        lst = st["moves"].setdefault(r["item_id"], [])
        if len(lst) < 6:
            lst.append({"delta": r["delta"], "balance": r["balance"], "ts": r["ts"]})
    con.close()
    return render_template("supplies.html", **st)


@app.post("/supplies/<int:item_id>/use")
def use_stock(item_id):
    con = db.connect()
    it = con.execute("SELECT * FROM inventory WHERE id=?", (item_id,)).fetchone()
    qty = max(1, request.form.get("qty", 1, type=int) or 1)
    ward = con.execute("SELECT name FROM wards WHERE id=?", (request.form.get("ward_id", type=int),)).fetchone()
    to = ward["name"] if ward else "ward"
    if not it or it["on_hand"] is None:
        con.close()
        return back("supplies")
    if qty > it["on_hand"]:
        con.close()
        flash(f"Only {it['on_hand']} {it['unit']} of {it['item']} left. Nothing issued")
        return back("supplies")
    db.write(con, actor(), "UPDATE inventory SET on_hand=on_hand-? WHERE id=?", (qty, item_id))
    db.log(con, actor(), "issued", "inventory", item_id, f"{qty} {it['unit']} of {it['item']} to {to}")
    con.commit()
    con.close()
    left = it["on_hand"] - qty
    flash(f"Issued {qty} {it['unit']} of {it['item']} to {to}. {left} left" + (", below reorder point" if left < it["reorder_level"] else ""))
    return back("supplies")


@app.post("/supplies/<int:item_id>/order")
def order_stock(item_id):
    """Staff place an order by hand. Controlled drugs and big orders still need sign-off."""
    con = db.connect()
    it = con.execute("SELECT * FROM inventory WHERE id=?", (item_id,)).fetchone()
    qty = max(1, request.form.get("qty", type=int) or it["reorder_qty"])
    total = qty * it["unit_cost"]
    limit = AGENTS["inventory"].APPROVAL_LIMIT
    needs_ok = bool(it["controlled"]) or total > limit
    who = actor()
    cur = db.write(con, who, "INSERT INTO purchase_orders (item_id, qty, total, status, created_by, created_at) VALUES (?,?,?,?,?,?)",
                   (item_id, qty, total, "pending approval" if needs_ok else "ordered", who, iso(now())))
    if needs_ok:
        why = "controlled drug" if it["controlled"] else f"over the {money(limit)} auto-approve limit"
        db.raise_exception(con, who, "po_approval", f"Approve order: {qty} × {it['item']}",
                           f"{money(total)} from {it['supplier']}. Needs sign-off because it is a {why}. On hand {it['on_hand']}.",
                           {"type": "po", "po_id": cur.lastrowid})
    db.log(con, who, "drafted" if needs_ok else "ordered", "purchase_orders", cur.lastrowid, f"{qty} × {it['item']} ({money(total)})")
    con.commit()
    con.close()
    flash(f"Order for {qty} {it['unit']} of {it['item']} " + ("is waiting for sign-off" if needs_ok else f"placed with {it['supplier']}"))
    return back("supplies")


@app.post("/supplies/<int:item_id>/count")
def count_stock(item_id):
    """Stock take: set on_hand to what was physically counted."""
    con = db.connect()
    it = con.execute("SELECT * FROM inventory WHERE id=?", (item_id,)).fetchone()
    n = request.form.get("counted", type=int)
    if it and n is not None and n >= 0 and n != it["on_hand"]:
        db.write(con, actor(), "UPDATE inventory SET on_hand=? WHERE id=?", (n, item_id))
        diff = n - it["on_hand"]
        db.log(con, actor(), "counted", "inventory", item_id, f"{it['item']}: system {it['on_hand']}, counted {n} ({diff:+d})")
        con.commit()
        flash(f"{it['item']} corrected to {n} ({diff:+d} against the system)")
    else:
        flash("Count matches the system, nothing changed")
    con.close()
    return back("supplies")


@app.post("/po/<int:po_id>/<any(approve, reject):decision>")
def decide_po(po_id, decision):
    con = db.connect()
    exc = next((e for e in con.execute("SELECT * FROM exceptions WHERE kind='po_approval' AND status='open'").fetchall()
                if json.loads(e["action"] or "{}").get("po_id") == po_id), None)
    if exc:
        msg = resolve(con, exc["id"], decision, actor())
    else:
        po = con.execute("SELECT * FROM purchase_orders WHERE id=? AND status='pending approval'", (po_id,)).fetchone()
        msg = "Order already decided"
        if po:
            db.write(con, actor(), "UPDATE purchase_orders SET status=? WHERE id=?", ("ordered" if decision == "approve" else "rejected", po_id))
            db.log(con, actor(), "approved" if decision == "approve" else "rejected", "purchase_orders", po_id, "")
            msg = "Order " + ("approved" if decision == "approve" else "rejected")
    con.commit()
    con.close()
    flash(msg)
    return back("supplies")


@app.post("/po/<int:po_id>/receive")
def receive_po(po_id):
    con = db.connect()
    po = con.execute("SELECT * FROM purchase_orders WHERE id=? AND status='ordered'", (po_id,)).fetchone()
    if po:
        db.write(con, actor(), "UPDATE inventory SET on_hand=on_hand+? WHERE id=?", (po["qty"], po["item_id"]))
        db.write(con, actor(), "UPDATE purchase_orders SET status='received' WHERE id=?", (po_id,))
        db.log(con, actor(), "received", "purchase_orders", po_id, f"{po['qty']} received")
        con.commit()
        flash("Delivery received and stock updated")
    con.close()
    return back("supplies")


@app.route("/packages")
def packages():
    con = db.connect()
    rows = con.execute("SELECT k.*, i.item, i.category, i.unit, i.price FROM packages k JOIN inventory i ON i.id=k.item_id "
                       "ORDER BY k.scope, CASE k.trigger WHEN 'admission' THEN 0 WHEN 'daily' THEN 1 ELSE 2 END, i.item").fetchall()
    wards = {f"ward:{w['code']}": f"{w['code']} · {w['name']}" for w in con.execute("SELECT * FROM wards")}
    clinics = {f"clinic:{c['clinic']}": c["clinic"] for c in con.execute("SELECT DISTINCT clinic FROM providers")}
    catalog = con.execute("SELECT * FROM inventory WHERE price IS NOT NULL AND category != 'Medicine' ORDER BY category, item").fetchall()
    con.close()
    groups = {}
    for r in rows:
        groups.setdefault(r["scope"], {}).setdefault(r["trigger"], []).append(r)
    scopes = list(wards.items()) + list(clinics.items())
    return render_template("packages.html", groups=groups, scopes=scopes, catalog=catalog)


@app.post("/packages/add")
def package_add():
    con = db.connect()
    scope, trig = request.form.get("scope", ""), request.form.get("trigger", "")
    item = con.execute("SELECT * FROM inventory WHERE id=? AND price IS NOT NULL", (request.form.get("item_id", type=int),)).fetchone()
    qty = request.form.get("qty", type=int) or 0
    ok_trig = ("admission", "daily") if scope.startswith("ward:") else ("visit",)
    if item and 1 <= qty <= 100 and trig in ok_trig:
        db.write(con, actor(), "INSERT INTO packages (scope, trigger, item_id, qty) VALUES (?,?,?,?)", (scope, trig, item["id"], qty))
        db.log(con, actor(), "package added", "packages", None, f"{scope} {trig}: {qty} × {item['item']}")
        con.commit()
        flash(f"Added {qty} × {item['item']} to the {trig} package")
    else:
        flash("Pick an item, a quantity from 1 to 100, and when it applies")
    con.close()
    return redirect(url_for("packages") + "#" + scope.replace(":", "-").replace(" ", "-"))


@app.post("/packages/<int:kid>/<action>")
def package_change(kid, action):
    con = db.connect()
    k = con.execute("SELECT k.*, i.item FROM packages k JOIN inventory i ON i.id=k.item_id WHERE k.id=?", (kid,)).fetchone()
    if k and action == "remove":
        db.write(con, actor(), "DELETE FROM packages WHERE id=?", (kid,))
        db.log(con, actor(), "package removed", "packages", kid, f"{k['scope']} {k['trigger']}: {k['item']}")
    elif k and action == "qty":
        q = request.form.get("qty", type=int) or 0
        if 1 <= q <= 100:
            db.write(con, actor(), "UPDATE packages SET qty=? WHERE id=?", (q, kid))
            db.log(con, actor(), "package changed", "packages", kid, f"{k['scope']} {k['trigger']}: {k['item']} now {q}")
    con.commit()
    con.close()
    return redirect(url_for("packages") + ("#" + k["scope"].replace(":", "-").replace(" ", "-") if k else ""))


@app.route("/billing")
def billing():
    con = db.connect()
    rows = con.execute("SELECT c.*, p.name pname, p.mrn, p.id pid, "
                       "(SELECT COALESCE(SUM(amount),0) FROM payments y WHERE y.claim_id=c.id) paid, "
                       "(SELECT method FROM payments y WHERE y.claim_id=c.id ORDER BY y.id DESC LIMIT 1) method, "
                       "(SELECT source FROM charges h WHERE h.claim_id=c.id ORDER BY h.id LIMIT 1) src, "
                       "(SELECT source_id FROM charges h WHERE h.claim_id=c.id ORDER BY h.id LIMIT 1) src_id "
                       "FROM claims c JOIN patients p ON p.id=c.patient_id ORDER BY c.id DESC").fetchall()
    pending_adm = con.execute("SELECT COUNT(*) c FROM admissions WHERE status='discharged' AND billed=0").fetchone()["c"]
    pending_opd = con.execute("SELECT COUNT(*) c FROM appointments WHERE status='completed'").fetchone()["c"]
    t = date.today().isoformat()
    claims, details = [], {}
    for r in rows:
        c = dict(r)
        c["balance"] = max(0, c["patient_share"] - c["paid"])
        if c["src"] == "admission":
            s = con.execute("SELECT b.label, a.status FROM admissions a JOIN beds b ON b.id=a.bed_id WHERE a.id=?", (c["src_id"],)).fetchone()
            c["kind"], c["prefix"] = "admitted", "IP"
            c["sub"] = ("Final bill" if s and s["status"] == "discharged" else "Stay bill") + (f" · bed {s['label']}" if s else "")
        elif c["src"] == "pharmacy":
            c["kind"], c["prefix"], c["sub"] = "pharmacy", "PH", "Pharmacy and services"
        else:
            s = con.execute("SELECT pr.name FROM appointments a JOIN providers pr ON pr.id=a.provider_id WHERE a.id=?", (c["src_id"],)).fetchone()
            c["kind"], c["prefix"], c["sub"] = "outpatient", "OP", "Outpatient visit" + (f" · {s['name']}" if s else "")
        if c["balance"] == 0 and c["patient_share"] > 0:
            c["state"], c["tone"] = "Paid" + (f" · {c['method']}" if c["method"] else ""), "ok"
        elif c["paid"]:
            c["state"], c["tone"] = "Part paid", "warn"
        elif c["patient_share"] == 0 and c["payer_share"] > 0:
            c["state"], c["tone"] = "With insurer", ""
        else:
            c["state"], c["tone"] = "Due", "warn"
        c["today"] = (c["created_at"] or "")[:10] == t
        claims.append(c)
    for c in claims[:80]:
        details[c["id"]] = bill_detail(con, c["id"])
    paid_today = con.execute("SELECT COALESCE(SUM(amount),0) s, GROUP_CONCAT(DISTINCT method) m FROM payments WHERE date(created_at)=?", (t,)).fetchone()
    stats = {"billed_today": sum(c["total"] for c in claims if c["today"]), "bills_today": sum(c["today"] for c in claims),
             "billed": sum(c["total"] for c in claims), "collected_today": paid_today["s"], "methods_today": paid_today["m"],
             "collected": sum(c["paid"] for c in claims),
             "due": sum(c["balance"] for c in claims), "due_n": sum(1 for c in claims if c["balance"] > 0),
             "insurer": sum(c["payer_share"] for c in claims if c["status"] == "submitted"),
             "insurer_n": sum(1 for c in claims if c["status"] == "submitted" and c["payer_share"] > 0)}
    counts = {"all": len(claims), "outpatient": sum(c["kind"] == "outpatient" for c in claims), "admitted": sum(c["kind"] == "admitted" for c in claims),
              "pharmacy": sum(c["kind"] == "pharmacy" for c in claims), "insurer": sum(c["payer_share"] > 0 for c in claims),
              "due": stats["due_n"]}
    con.close()
    first = next((c["id"] for c in claims if c["balance"] > 0), claims[0]["id"] if claims else None)
    return render_template("billing.html", claims=claims, details=details, stats=stats, counts=counts, first=first,
                           pending=pending_adm + pending_opd, methods=PAY_METHODS, age=age)


# ------------------------------------------------------------------ patients and bills

PAY_METHODS = ["Cash", "bKash", "Nagad", "Card", "Bank transfer"]
HOSPITAL = {"name": "Wardline General Hospital", "address": "House 12, Road 4, Dhanmondi, Dhaka 1205",
            "phone": "+880 2-5815 0000"}  # demo details, change to the real hospital's


def amount_words(n):
    """Whole taka in English words, the way Bangladeshi receipts write it (lakh and crore)."""
    ones = ["", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
            "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
    tens = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]

    def two(x):
        return ones[x] if x < 20 else (tens[x // 10] + ("-" + ones[x % 10] if x % 10 else ""))

    def three(x):
        h, r = divmod(x, 100)
        return " ".join(p for p in [ones[h] + " hundred" if h else "", two(r) if r else ""] if p)

    n = int(round(n or 0))
    if n == 0:
        return "Zero taka only"
    parts = []
    for size, label in ((10_000_000, "crore"), (100_000, "lakh"), (1000, "thousand")):
        q, n = divmod(n, size)
        if q:
            parts.append(f"{three(q) if q < 1000 else amount_words(q)[:-10].lower()} {label}")
    if n:
        parts.append(three(n))
    text = " ".join(parts)
    return text[0].upper() + text[1:] + " taka only"


def age(dob):
    """Age in whole years, or None when the birth date isn't recorded (for example, registered by the chatbot)."""
    try:
        d = date.fromisoformat(dob[:10])
    except (TypeError, ValueError):
        return None
    t = date.today()
    return t.year - d.year - ((t.month, t.day) < (d.month, d.day))


def bill_detail(con, cid):
    c = con.execute("SELECT * FROM claims WHERE id=?", (cid,)).fetchone()
    if not c:
        return None
    p = con.execute("SELECT * FROM patients WHERE id=?", (c["patient_id"],)).fetchone()
    lines = [dict(r, line_total=r["qty"] * r["amount"], category=r["category"] or "Charges") for r in
             con.execute("SELECT * FROM charges WHERE claim_id=? ORDER BY id", (cid,))]
    groups = []
    for l in lines:
        if not groups or groups[-1]["name"] != l["category"]:
            groups.append({"name": l["category"], "lines": [], "subtotal": 0})
        groups[-1]["lines"].append(l)
        groups[-1]["subtotal"] += l["line_total"]
    pays = con.execute("SELECT * FROM payments WHERE claim_id=? ORDER BY id", (cid,)).fetchall()
    paid = sum(x["amount"] for x in pays)
    source = None
    if lines:
        first = lines[0]
        if first["source"] == "pharmacy":
            source = {"kind": "Pharmacy and services", "start": c["created_at"]}
        elif first["source"] == "admission":
            source = con.execute("SELECT a.*, b.label bed, w.name ward FROM admissions a JOIN beds b ON b.id=a.bed_id "
                                 "JOIN wards w ON w.id=b.ward_id WHERE a.id=?", (first["source_id"],)).fetchone()
            source = dict(source, kind="Inpatient stay") if source else None
        else:
            source = con.execute("SELECT a.*, pr.name prov, pr.clinic, pr.room FROM appointments a "
                                 "JOIN providers pr ON pr.id=a.provider_id WHERE a.id=?", (first["source_id"],)).fetchone()
            source = dict(source, kind="Outpatient visit") if source else None
    balance = max(0, c["patient_share"] - paid)
    return {"c": c, "p": p, "lines": lines, "groups": groups, "pays": pays, "paid": paid, "balance": balance, "source": source,
            "pct": round(c["payer_share"] / c["total"] * 100) if c["total"] else 0,
            "state": "Paid" if balance == 0 and c["patient_share"] > 0 else ("Part paid" if paid else "Unpaid")}


def patient_status(con, p):
    bed = con.execute("SELECT b.label, w.name ward FROM beds b JOIN wards w ON w.id=b.ward_id WHERE b.patient_id=?", (p["id"],)).fetchone()
    if bed:
        return {"key": "admitted", "label": f"Admitted · {bed['label']}", "ward": bed["ward"]}
    waiting = con.execute("SELECT 1 FROM bed_requests WHERE patient_id=? AND status='waiting'", (p["id"],)).fetchone()
    if waiting:
        return {"key": "waiting", "label": "Waiting for a bed"}
    nxt = con.execute("SELECT start FROM appointments WHERE patient_id=? AND status IN ('booked','checked in') AND start>=? "
                      "ORDER BY start LIMIT 1", (p["id"], iso(now() - timedelta(hours=2)))).fetchone()
    if nxt:
        return {"key": "visit", "label": f"Visit {datetime.fromisoformat(nxt['start']):%a %d %b, %H:%M}"}
    return {"key": "none", "label": "No upcoming visit"}


def cover_days(p):
    if not p["coverage_until"]:
        return None
    return (date.fromisoformat(p["coverage_until"]) - date.today()).days


@app.route("/patients")
def patients():
    con = db.connect()
    q = (request.args.get("q") or "").strip()
    view = request.args.get("view", "all")
    sql = ("SELECT p.*, (SELECT COUNT(*) FROM claims c WHERE c.patient_id=p.id) bills, "
           "(SELECT COALESCE(SUM(c.patient_share),0) FROM claims c WHERE c.patient_id=p.id) - "
           "(SELECT COALESCE(SUM(y.amount),0) FROM payments y WHERE y.patient_id=p.id) balance, "
           "(SELECT b.label FROM beds b WHERE b.patient_id=p.id) bed, "
           "(SELECT MIN(a.start) FROM appointments a WHERE a.patient_id=p.id AND a.status='booked' AND a.start>=?) next_visit "
           "FROM patients p")
    args = [iso(now())]
    if q:
        sql += " WHERE p.name LIKE ? OR p.mrn LIKE ? OR p.phone LIKE ? OR p.district LIKE ?"
        args += [f"%{q}%"] * 4
    rows = [dict(r, cover_days=cover_days(r)) for r in con.execute(sql + " ORDER BY (bed IS NULL), p.name", args)]
    con.close()
    counts = {"all": len(rows), "admitted": sum(1 for r in rows if r["bed"]),
              "due": sum(1 for r in rows if r["balance"] > 0),
              "cover": sum(1 for r in rows if r["cover_days"] is not None and r["cover_days"] <= 30)}
    if view == "admitted":
        rows = [r for r in rows if r["bed"]]
    elif view == "due":
        rows = [r for r in rows if r["balance"] > 0]
    elif view == "cover":
        rows = sorted([r for r in rows if r["cover_days"] is not None and r["cover_days"] <= 30], key=lambda r: r["cover_days"])
    return render_template("patients.html", rows=rows, q=q, view=view, counts=counts)


@app.route("/patients/mrn/<mrn>")
def patient_by_mrn(mrn):
    con = db.connect()
    p = con.execute("SELECT id FROM patients WHERE mrn=?", (mrn,)).fetchone()
    con.close()
    return redirect(url_for("patient", pid=p["id"])) if p else redirect(url_for("patients", q=mrn))


def journey(con, p, bills, pays):
    """Every admin touchpoint for this patient, newest first."""
    ev = [{"t": p["registered_at"] + " 09:00", "kind": "start", "title": "Registered at the hospital", "sub": f"Record {p['mrn']}"}]
    for a in con.execute("SELECT a.*, pr.clinic, pr.name prov FROM appointments a JOIN providers pr ON pr.id=a.provider_id "
                         "WHERE a.patient_id=?", (p["id"],)):
        state = {"booked": "Booked", "checked in": "Checked in", "completed": "Seen", "billed": "Seen",
                 "no-show": "Missed", "cancelled": "Cancelled"}.get(a["status"], a["status"])
        ev.append({"t": a["start"], "kind": "miss" if a["status"] == "no-show" else "visit",
                   "title": f"{a['clinic']} visit · {state}", "sub": a["prov"], "future": a["start"] > iso(now())})
    for s in con.execute("SELECT a.*, b.label bed, w.name ward FROM admissions a JOIN beds b ON b.id=a.bed_id "
                         "JOIN wards w ON w.id=b.ward_id WHERE a.patient_id=?", (p["id"],)):
        ev.append({"t": s["admitted_at"], "kind": "stay", "title": f"Admitted to {s['ward']}", "sub": f"Bed {s['bed']}"})
        if s["discharged_at"]:
            ev.append({"t": s["discharged_at"], "kind": "stay", "title": "Discharged", "sub": "Bed sent for cleaning"})
    for b in bills:
        ev.append({"t": b["c"]["created_at"], "kind": "bill", "title": f"Bill CL-{b['c']['id']:04d} · {money(b['c']['total'])}",
                   "sub": f"Insurer {money(b['c']['payer_share'])}, patient {money(b['c']['patient_share'])}"})
    for y in pays:
        ev.append({"t": y["created_at"], "kind": "pay", "title": f"Paid {money(y['amount'])}", "sub": f"{y['method']} · RC-{y['id']:04d}"})
    for m in con.execute("SELECT * FROM messages WHERE patient_id=? AND (direction='in' OR kind IN ('discharge pack','AI reply','reply','survey'))",
                         (p["id"],)):
        if m["direction"] == "in":
            ev.append({"t": m["created_at"], "kind": "msg", "title": "Sent a message", "sub": m["body"][:70]})
        else:
            ev.append({"t": m["send_at"] or m["created_at"], "kind": "msg", "title": m["kind"].capitalize(), "sub": m["body"][:70],
                       "future": (m["send_at"] or "") > iso(now())})
    ev.sort(key=lambda e: e["t"], reverse=True)
    return ev


def next_actions(con, p, totals, status, stay):
    """What a staff member should do next for this patient, most urgent first."""
    acts = []
    if totals["balance"] > 0:
        acts.append({"tone": "bad", "title": f"Collect {money(totals['balance'])}", "sub": "Balance due on bills below", "href": "#bills"})
    days = cover_days(p)
    if p["coverage_status"] == "expired":
        acts.append({"tone": "bad", "title": "Insurance expired", "sub": "Ask to renew, or bill the patient directly"})
    elif days is not None and days <= 30:
        acts.append({"tone": "warn", "title": f"Cover ends in {days} days", "sub": f"Remind about renewing {p['payer']}"})
    if stay and stay["status"] == "admitted" and stay["expected_discharge"] <= date.today().isoformat():
        acts.append({"tone": "accent", "title": "Due out today", "sub": "Discharge needs clinician sign-off on the Beds page", "href": url_for("beds")})
    nxt = con.execute("SELECT a.*, pr.clinic FROM appointments a JOIN providers pr ON pr.id=a.provider_id WHERE a.patient_id=? "
                      "AND a.status='booked' AND a.start>=? ORDER BY a.start LIMIT 1", (p["id"], iso(now()))).fetchone()
    if nxt and nxt["start"] <= iso(now() + timedelta(hours=48)):
        acts.append({"tone": "ok" if nxt["reminded"] else "warn",
                     "title": f"{nxt['clinic']} {datetime.fromisoformat(nxt['start']):%a %H:%M}",
                     "sub": "Reminder sent" if nxt["reminded"] else "Reminder not sent yet, run Scheduling"})
    open_items = con.execute("SELECT COUNT(*) c FROM exceptions WHERE status='open' AND summary LIKE ?", (f"%{p['name']}%",)).fetchone()["c"]
    if open_items:
        acts.append({"tone": "warn", "title": f"{open_items} {'item needs' if open_items == 1 else 'items need'} a person",
                     "sub": "Open in Needs a person", "href": url_for("exceptions")})
    if not p["emergency_phone"]:
        acts.append({"tone": "warn", "title": "No emergency contact", "sub": "Add one before the next visit", "href": url_for("patient_edit", pid=p["id"])})
    return acts


def reliability(con, pid):
    rows = con.execute("SELECT status FROM appointments WHERE patient_id=? AND start<?", (pid, iso(now()))).fetchall()
    kept = sum(r["status"] in ("completed", "billed", "checked in") for r in rows)
    missed = sum(r["status"] == "no-show" for r in rows)
    total = kept + missed
    return {"kept": kept, "missed": missed, "pct": round(kept / total * 100) if total else None}


def spend_breakdown(bills):
    groups = {}
    for b in bills:
        for l in b["lines"]:
            groups[l["category"]] = groups.get(l["category"], 0) + l["line_total"]
    total = sum(groups.values()) or 1
    top = sorted(groups.items(), key=lambda x: -x[1])
    if len(top) > 5:  # keep the bar readable: top four, the rest together
        top = top[:4] + [("Other", sum(v for _, v in top[4:]))]
    return [{"name": k, "amount": v, "pct": round(v / total * 100, 1)} for k, v in top]


def qr_svg(url):
    try:
        import segno
        return segno.make(url, error="m").svg_inline(scale=3, dark="#141415", light="#ffffff", border=2)
    except Exception:
        return ""


@app.route("/patients/<int:pid>")
def patient(pid):
    con = db.connect()
    p = con.execute("SELECT * FROM patients WHERE id=?", (pid,)).fetchone()
    if not p:
        con.close()
        flash("Patient not found")
        return redirect(url_for("patients"))
    stay = con.execute("SELECT a.*, b.label bed, w.name ward FROM admissions a JOIN beds b ON b.id=a.bed_id "
                       "JOIN wards w ON w.id=b.ward_id WHERE a.patient_id=? ORDER BY a.id DESC LIMIT 1", (pid,)).fetchone()
    bills = [bill_detail(con, r["id"]) for r in con.execute("SELECT id FROM claims WHERE patient_id=? ORDER BY id DESC", (pid,))]
    pays = con.execute("SELECT y.*, 'CL-' || printf('%04d', y.claim_id) bill FROM payments y WHERE y.patient_id=? ORDER BY y.id DESC", (pid,)).fetchall()
    msgs = con.execute("SELECT * FROM messages WHERE patient_id=? ORDER BY id DESC LIMIT 8", (pid,)).fetchall()
    totals = {"billed": sum(b["c"]["total"] for b in bills), "insurer": sum(b["c"]["payer_share"] for b in bills),
              "paid": sum(b["paid"] for b in bills), "balance": sum(b["balance"] for b in bills)}
    status = patient_status(con, p)
    pending = con.execute("SELECT * FROM patient_items WHERE patient_id=? AND claim_id IS NULL ORDER BY id DESC", (pid,)).fetchall()
    catalog = con.execute("SELECT * FROM inventory WHERE price IS NOT NULL ORDER BY CASE category WHEN 'Medicine' THEN 0 "
                          "WHEN 'IV fluid' THEN 1 WHEN 'Consumable' THEN 2 WHEN 'Test' THEN 3 ELSE 4 END, item").fetchall()
    ctx = dict(pending=pending, catalog=catalog, pending_total=sum(i["qty"] * i["price"] for i in pending),
               on_stay=bool(stay and stay["status"] == "admitted"), p=p, age=age(p["dob"]), stay=stay, bills=bills, pays=pays, msgs=msgs, totals=totals, methods=PAY_METHODS,
               status=status, journey=journey(con, p, bills, pays), actions=next_actions(con, p, totals, status, stay),
               rel=reliability(con, pid), spend=spend_breakdown(bills), cover=cover_days(p),
               qr=qr_svg(url_for("patient", pid=pid, _external=True)),
               member_years=round((date.today() - date.fromisoformat((p["registered_at"] or date.today().isoformat())[:10])).days / 365, 1))
    import followup
    ctx.update(care=followup.courses(con, pid), care_visits=[v for v in followup.visits(con, pid) if v["status"] in ("open", "booked", "done")][:4],
               care_dues=followup.dues(con, pid), care_plan=followup.today_plan(con, pid), care_url=followup.me_url(con, pid, ""),
               meds=con.execute("SELECT * FROM inventory WHERE category='Medicine' ORDER BY item").fetchall(),
               providers=con.execute("SELECT id, name, clinic FROM providers ORDER BY clinic").fetchall())
    con.close()
    return render_template("patient.html", **ctx)


PROFILE_FIELDS = ["dob", "phone", "gender", "district", "address", "language", "channel", "emergency_name", "emergency_relation",
                  "emergency_phone", "admin_note"]


@app.route("/patients/<int:pid>/edit", methods=["GET", "POST"])
def patient_edit(pid):
    con = db.connect()
    p = con.execute("SELECT * FROM patients WHERE id=?", (pid,)).fetchone()
    if not p:
        con.close()
        return redirect(url_for("patients"))
    if request.method == "POST":
        vals = {f: " ".join((request.form.get(f) or "").split())[:160] or None for f in PROFILE_FIELDS}
        if "dob" in vals and vals["dob"]:
            try:
                if not date(1900, 1, 1) <= date.fromisoformat(vals["dob"]) <= date.today():
                    raise ValueError
            except ValueError:
                vals["dob"] = p["dob"]
        changed = [f.replace("_", " ") for f in PROFILE_FIELDS if (vals[f] or None) != (p[f] or None)]
        db.write(con, actor(), "UPDATE patients SET " + ", ".join(f"{f}=?" for f in PROFILE_FIELDS) + " WHERE id=?",
                 [vals[f] for f in PROFILE_FIELDS] + [pid])
        if changed:
            db.log(con, actor(), "updated profile", "patients", pid, f"{p['name']}: {', '.join(changed)}")
        con.commit()
        con.close()
        flash("Profile saved" if changed else "Nothing changed")
        return redirect(url_for("patient", pid=pid))
    con.close()
    return render_template("patient_edit.html", p=p, relations=db.RELATIONS, districts=sorted(set(db.DISTRICTS)), today_iso=date.today().isoformat())


@app.route("/patients/<int:pid>/card")
def patient_card(pid):
    con = db.connect()
    p = con.execute("SELECT * FROM patients WHERE id=?", (pid,)).fetchone()
    con.close()
    if not p:
        return redirect(url_for("patients"))
    return render_template("print_card.html", p=p, age=age(p["dob"]), hospital=HOSPITAL,
                           qr=qr_svg(url_for("patient", pid=pid, _external=True)))


@app.post("/patients/<int:pid>/issue")
def issue_item(pid):
    """Staff record a medicine, fluid, consumable or service given to the patient. Billing prices it."""
    con = db.connect()
    it = con.execute("SELECT * FROM inventory WHERE id=? AND price IS NOT NULL", (request.form.get("item_id", type=int),)).fetchone()
    qty = request.form.get("qty", type=int) or 0
    if not it or qty < 1 or qty > 500:
        con.close()
        flash("Pick an item and a quantity between 1 and 500")
        return redirect(url_for("patient", pid=pid) + "#items")
    if it["on_hand"] is not None and qty > it["on_hand"]:
        con.close()
        flash(f"Only {it['on_hand']} {it['unit']} of {it['item']} in stock")
        return redirect(url_for("patient", pid=pid) + "#items")
    stay = con.execute("SELECT a.id FROM admissions a WHERE a.patient_id=? AND a.status='admitted'", (pid,)).fetchone()
    if it["on_hand"] is not None:
        db.write(con, actor(), "UPDATE inventory SET on_hand=on_hand-? WHERE id=?", (qty, it["id"]))
    db.write(con, actor(), "INSERT INTO patient_items (patient_id, item_id, name, category, unit, qty, price, admission_id, issued_by, issued_at) "
                           "VALUES (?,?,?,?,?,?,?,?,?,?)",
             (pid, it["id"], it["item"], it["category"], it["unit"], qty, it["price"], stay["id"] if stay else None, actor(), iso(now())))
    name = con.execute("SELECT name FROM patients WHERE id=?", (pid,)).fetchone()["name"]
    db.log(con, actor(), "issued", "patient_items", pid, f"{qty} {it['unit']} {it['item']} to {name} ({money(qty * it['price'])})")
    con.commit()
    con.close()
    flash(f"Added {qty} × {it['item']} ({money(qty * it['price'])}) to the patient's account")
    return redirect(url_for("patient", pid=pid) + "#items")


@app.post("/patient-items/<int:iid>/remove")
def remove_item(iid):
    """Undo a wrong entry before it is billed: the stock goes back."""
    con = db.connect()
    r = con.execute("SELECT * FROM patient_items WHERE id=? AND claim_id IS NULL", (iid,)).fetchone()
    if r:
        it = con.execute("SELECT on_hand FROM inventory WHERE id=?", (r["item_id"],)).fetchone()
        if it and it["on_hand"] is not None:
            db.write(con, actor(), "UPDATE inventory SET on_hand=on_hand+? WHERE id=?", (r["qty"], r["item_id"]))
        db.write(con, actor(), "DELETE FROM patient_items WHERE id=?", (iid,))
        db.log(con, actor(), "removed item", "patient_items", r["patient_id"], f"{r['qty']} {r['unit']} {r['name']} returned to stock")
        con.commit()
        flash(f"Removed {r['name']}, stock returned")
    con.close()
    return redirect((url_for("patient", pid=r["patient_id"]) if r else url_for("patients")) + "#items")


@app.post("/patients/<int:pid>/bill-items")
def bill_items(pid):
    con = db.connect()
    cid = AGENTS["billing"].bill_items_now(con, pid)
    con.commit()
    con.close()
    flash("Pharmacy bill created" if cid else "Nothing to bill")
    return redirect(url_for("patient", pid=pid) + "#bills")


@app.post("/bills/<int:cid>/pay")
def pay_bill(cid):
    con = db.connect()
    b = bill_detail(con, cid)
    try:
        amount = int(float(request.form.get("amount", 0)))
    except ValueError:
        amount = 0
    method = request.form.get("method") if request.form.get("method") in PAY_METHODS else "Cash"
    if not b:
        con.close()
        return redirect(url_for("billing"))
    if amount <= 0 or amount > b["balance"]:
        con.close()
        flash(f"Enter an amount between {money(1)} and {money(b['balance'])}")
        return back("billing")
    cur = db.write(con, actor(), "INSERT INTO payments (claim_id, patient_id, amount, method, reference, received_by, created_at) "
                                 "VALUES (?,?,?,?,?,?,?)",
                   (cid, b["p"]["id"], amount, method, (request.form.get("reference") or "").strip()[:40],
                    session.get("user", {}).get("name", "Staff"), iso(now())))
    db.log(con, actor(), "received payment", "claims", cid, f"{money(amount)} by {method} from {b['p']['name']}")
    con.commit()
    con.close()
    flash({"lines": [f"Payment of {money(amount)} received from {b['p']['name']}"], "count": 1,
           "href": url_for("receipt", pay_id=cur.lastrowid), "label": "Print receipt"})
    return back("billing")


@app.route("/bills/<int:cid>")
def bill_sheet(cid):
    con = db.connect()
    b = bill_detail(con, cid)
    con.close()
    if not b:
        return redirect(url_for("billing"))
    return render_template("print_bill.html", b=b, hospital=HOSPITAL, words=amount_words)


@app.route("/payments/<int:pay_id>/receipt")
def receipt(pay_id):
    con = db.connect()
    y = con.execute("SELECT * FROM payments WHERE id=?", (pay_id,)).fetchone()
    if not y:
        con.close()
        return redirect(url_for("billing"))
    b = bill_detail(con, y["claim_id"])
    paid_before = sum(x["amount"] for x in b["pays"] if x["id"] < pay_id)
    con.close()
    return render_template("print_receipt.html", y=y, b=b, hospital=HOSPITAL, words=amount_words,
                           balance_after=max(0, b["c"]["patient_share"] - paid_before - y["amount"]))


@app.route("/patients/<int:pid>/statement")
def statement(pid):
    con = db.connect()
    p = con.execute("SELECT * FROM patients WHERE id=?", (pid,)).fetchone()
    if not p:
        con.close()
        return redirect(url_for("patients"))
    bills = [bill_detail(con, r["id"]) for r in con.execute("SELECT id FROM claims WHERE patient_id=? ORDER BY id", (pid,))]
    con.close()
    totals = {"billed": sum(b["c"]["total"] for b in bills), "insurer": sum(b["c"]["payer_share"] for b in bills),
              "share": sum(b["c"]["patient_share"] for b in bills), "paid": sum(b["paid"] for b in bills),
              "balance": sum(b["balance"] for b in bills)}
    return render_template("print_statement.html", p=p, age=age(p["dob"]), bills=bills, totals=totals,
                           hospital=HOSPITAL, words=amount_words)


OPEN_IN = ("new", "with front desk", "with nurse")


@app.route("/messages")
def messages():
    con = db.connect()
    rows = con.execute("SELECT m.*, p.name pname, p.mrn, p.phone FROM messages m JOIN patients p ON p.id=m.patient_id "
                       "ORDER BY COALESCE(m.send_at, m.created_at), m.id").fetchall()
    threads = {}
    for m in rows:
        t = threads.setdefault(m["patient_id"], {"pid": m["patient_id"], "name": m["pname"], "mrn": m["mrn"], "phone": m["phone"], "msgs": []})
        t["msgs"].append(dict(m))
    today = date.today().isoformat()
    for t in threads.values():
        last = t["msgs"][-1]
        t["last"] = last
        t["at"] = last["send_at"] or last["created_at"]
        open_in = [m for m in t["msgs"] if m["direction"] == "in" and m["status"] in OPEN_IN]
        t["nurse"] = any(m["status"] == "with nurse" for m in open_in)
        t["needs"] = bool(open_in) and not t["nurse"]
        t["new"] = any(m["status"] == "new" for m in open_in)
        t["queued"] = sum(m["direction"] == "out" and m["status"] in ("queued", "scheduled") for m in t["msgs"])
        t["msgs"] = t["msgs"][-30:]
        if open_in:
            t["waiting_min"] = int((now() - datetime.fromisoformat(open_in[0]["created_at"])).total_seconds() // 60)
    order = sorted(threads.values(), key=lambda t: (not (t["needs"] or t["nurse"]), t["at"]), reverse=False)
    urgent = [t for t in order if t["needs"] or t["nurse"]]
    rest = sorted([t for t in order if not (t["needs"] or t["nurse"])], key=lambda t: t["at"], reverse=True)
    threads_list = urgent + rest[:80]
    totals = {"needs": sum(t["needs"] for t in threads.values()), "nurse": sum(t["nurse"] for t in threads.values()),
              "queued": sum(m["direction"] == "out" and m["status"] in ("queued", "scheduled") for m in rows),
              "sent_today": sum(m["direction"] == "out" and m["status"] == "sent" and (m["send_at"] or "")[:10] == today for m in rows),
              "auto": sum(m["direction"] == "in" and m["status"] in ("answered", "answered by bot") and (m["created_at"] or "")[:10] == today for m in rows)}
    patients = con.execute("SELECT id, name, mrn, phone FROM patients ORDER BY name").fetchall()
    con.close()
    from agents import CommsAgent
    quick = [r for _, r in CommsAgent.ADMIN_REPLIES] + ["Thank you. A member of our team will call you back shortly."]
    con = db.connect()
    chats = {}
    for r in con.execute("SELECT patient_id, channel, bot_paused FROM chat_sessions WHERE patient_id IS NOT NULL"):
        c = chats.setdefault(r["patient_id"], {"channels": set(), "paused": True})
        c["channels"].add(r["channel"])
        c["paused"] = c["paused"] and bool(r["bot_paused"])
    bot_today = con.execute("SELECT COUNT(*) c FROM appointments WHERE created_by='scheduling' AND date(created_at)=? "
                            "AND patient_id IN (SELECT patient_id FROM chat_sessions)", (date.today().isoformat(),)).fetchone()["c"]
    con.close()
    tg = {"token": bool(tg_token()), "name": tg_bot_name() if tg_token() else None, "status": tg_status()}
    chat_url = f"https://t.me/{tg['name']}" if tg["name"] else None
    return render_template("messages.html", threads=threads_list, totals=totals, patients=[dict(p) for p in patients],
                           quick=quick, open_pid=request.args.get("p", type=int), chats=chats, chat_url=chat_url,
                           chat_qr=qr_svg(chat_url) if chat_url else "", tg=tg, bot_today=bot_today)


def close_thread(con, who, pid):
    """Mark open questions from a patient as handled and clear their alerts."""
    ids = [r["id"] for r in con.execute(f"SELECT id FROM messages WHERE patient_id=? AND direction='in' AND status IN ({','.join('?' * len(OPEN_IN))})",
                                        (pid, *OPEN_IN))]
    for mid in ids:
        db.write(con, who, "UPDATE messages SET status='handled by staff' WHERE id=?", (mid,))
    for e in con.execute("SELECT * FROM exceptions WHERE status='open' AND kind IN ('clinical_message','unmatched_message')").fetchall():
        if json.loads(e["action"] or "{}").get("message_id") in ids:
            db.write(con, who, "UPDATE exceptions SET status='approved', resolved_by=?, resolved_at=? WHERE id=?", (who, iso(now()), e["id"]))
    return len(ids)


def send_staff_reply(con, who, pid, body):
    """Store a staff reply, deliver it on Telegram if that's where the patient chats, close their open questions."""
    p = con.execute("SELECT name FROM patients WHERE id=?", (pid,)).fetchone()
    chats = con.execute("SELECT * FROM chat_sessions WHERE patient_id=? ORDER BY updated_at DESC", (pid,)).fetchall()
    ch = chats[0]["channel"] if chats else "sms"
    db.write(con, who, "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at, channel) VALUES (?,?,?,?,?,?,?,?)",
             (pid, "out", "staff reply", body, "sent", iso(now()), iso(now()), ch))
    for c in chats:
        if c["channel"] == "telegram" and tg_token():
            tg_send(c["ext_id"], {"text": body})
    n = close_thread(con, who, pid)
    db.log(con, who, "replied", "messages", pid, f"To {p['name']}: {body[:80]}")
    return n


@app.post("/messages/<int:pid>/reply")
def message_reply(pid):
    body = (request.form.get("body") or "").strip()
    con = db.connect()
    p = con.execute("SELECT name FROM patients WHERE id=?", (pid,)).fetchone()
    if not body or not p:
        con.close()
        flash("Write a reply first")
        return redirect(url_for("messages", p=pid))
    who = actor()
    n = send_staff_reply(con, who, pid, body)
    con.commit()
    con.close()
    flash(f"Reply sent to {p['name']}" + (f". {n} open {'question' if n == 1 else 'questions'} closed" if n else ""))
    return redirect(url_for("messages", p=pid))


@app.post("/messages/<int:pid>/handled")
def message_handled(pid):
    """For when the answer happened elsewhere, like a nurse calling the patient back."""
    con = db.connect()
    n = close_thread(con, actor(), pid)
    p = con.execute("SELECT name FROM patients WHERE id=?", (pid,)).fetchone()
    db.log(con, actor(), "handled", "messages", pid, f"{p['name']}: answered outside the inbox")
    con.commit()
    con.close()
    flash(f"{p['name']} marked as handled")
    return redirect(url_for("messages", p=pid))


@app.post("/messages/<int:pid>/draft")
def message_draft(pid):
    """Draft a reply to the latest open question. Never drafts for clinical questions."""
    from agents import CommsAgent, is_clinical
    con = db.connect()
    m = con.execute(f"SELECT * FROM messages WHERE patient_id=? AND direction='in' AND status IN ({','.join('?' * len(OPEN_IN))}) "
                    "ORDER BY id DESC LIMIT 1", (pid, *OPEN_IN)).fetchone() or \
        con.execute("SELECT * FROM messages WHERE patient_id=? AND direction='in' ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
    con.close()
    if not m:
        return jsonify(error="No question from this patient to reply to")
    if is_clinical(m["body"]) or m["status"] == "with nurse":
        return jsonify(error="This is about symptoms or medicines. A nurse should answer it, so no draft is offered")
    read = ai.read_message(m["body"])
    if read and read["intent"] == "clinical":
        return jsonify(error="AI reads this as a clinical question. A nurse should answer it")
    if read and read["reply"] and read["intent"] != "other" and not is_clinical(read["reply"]):
        return jsonify(draft=read["reply"], source="ai")
    rule = next((r for keys, r in CommsAgent.ADMIN_REPLIES if any(k in m["body"].lower() for k in keys)), None)
    if rule:
        return jsonify(draft=rule, source="rules")
    return jsonify(error="No safe draft for this one. Write the reply yourself")


@app.post("/messages/inbound")
def inbound():
    """Log a message that came by SMS or phone. The messages agent reads it straight away."""
    pid = int(request.form["patient_id"])
    con = db.connect()
    db.write(con, actor(), "INSERT INTO messages (patient_id, direction, kind, body, status, created_at) VALUES (?,?,?,?,?,?)",
             (pid, "in", "patient message", request.form["body"].strip(), "new", iso(now())))
    result = AGENTS["comms"].run(con)
    con.commit()
    st = con.execute("SELECT status FROM messages WHERE patient_id=? AND direction='in' ORDER BY id DESC LIMIT 1", (pid,)).fetchone()["status"]
    con.close()
    flash({"answered": "Message logged and answered automatically",
           "with nurse": "Message logged. It is about symptoms or medicines, so it went to the nurse station",
           "with front desk": "Message logged. No safe automatic reply, so it needs a person"}.get(st, "Message logged"))
    return redirect(url_for("messages", p=pid))


@app.post("/messages/<int:pid>/send")
def message_send(pid):
    """Start a new message to a patient."""
    return message_reply(pid)


def voice_briefing(con):
    """Today's to-do list in plain words, Bangla and English, most urgent first: (bangla, english, short chip)."""
    t = date.today().isoformat()
    q = lambda sql, *p: con.execute(sql, p).fetchone()[0]
    out = []
    n = q("SELECT COUNT(*) FROM amb_requests WHERE status='new'")
    if n:
        out.append((f"{bn_num(n)}টা অ্যাম্বুলেন্স অনুরোধে এখনো কাউকে পাঠানো হয়নি", f"{n} ambulance requests are waiting to be sent", f"{n} ambulance"))
    try:
        import surge
        hot = [a for a in surge.analyse(con) if a.get("lvl", 0) >= 2]
        if hot:
            names_bn = ", ".join(surge.CLINIC_BN[a["clinic"]] for a in hot)
            names_en = ", ".join(a["clinic"] for a in hot)
            out.append((f"রোগীর চাপ বাড়ছে: {names_bn}। বিস্তারিত Surge Radar এ", f"Patient load is rising in {names_en}. See Surge Radar", "surge alert"))
    except Exception:
        pass
    n = q("SELECT COUNT(*) FROM exceptions WHERE status='open'")
    if n:
        out.append((f"{bn_num(n)}টা সিদ্ধান্ত আপনার অনুমোদনের অপেক্ষায়", f"{n} decisions are waiting for sign-off", f"{n} to sign off"))
    n = q("SELECT COUNT(DISTINCT patient_id) FROM messages WHERE direction='in' AND status='with nurse'")
    if n:
        out.append((f"{bn_num(n)} জন রোগীকে নার্সের ফোন করতে হবে", f"{n} patients need a nurse to call back", f"{n} nurse calls"))
    n = q("SELECT COUNT(*) FROM bed_requests WHERE status='waiting'")
    if n:
        free = q("SELECT COUNT(*) FROM beds WHERE status='available'")
        out.append((f"{bn_num(n)} জন বেডের অপেক্ষায়, খালি আছে {bn_num(free)}টা", f"{n} patients are waiting for a bed, {free} free", f"{n} need beds"))
    w = waiting_now(con)
    if w and w[0]["wait"] >= 20:
        out.append((f"{w[0]['name']} {bn_num(w[0]['wait'])} মিনিট ধরে অপেক্ষা করছেন", f"{w[0]['name']} has waited {w[0]['wait']} minutes", f"{w[0]['wait']} min wait"))
    n = q("SELECT COUNT(*) FROM admissions WHERE status='admitted' AND expected_discharge<=?", t)
    if n:
        out.append((f"আজ {bn_num(n)} জনের ছুটি হওয়ার কথা", f"{n} patients are due out today", f"{n} due out"))
    st = roster_state(con)
    if st["has_roster"] and st["totals"]["gaps"]:
        out.append((f"এই সপ্তাহে {bn_num(st['totals']['gaps'])}টা নার্স শিফট খালি", f"{st['totals']['gaps']} nurse shifts are uncovered this week", "shift gaps"))
    elif not st["has_roster"]:
        out.append(("এই সপ্তাহের নার্স রোস্টার এখনো বানানো হয়নি", "This week's nurse roster isn't built yet", "no roster"))
    n = q("SELECT COUNT(DISTINCT patient_id) FROM messages WHERE direction='in' AND status IN ('new','with front desk')")
    if n:
        out.append((f"{bn_num(n)}টা মেসেজের রিপ্লাই বাকি", f"{n} messages need a reply", f"{n} replies"))
    s = stock_state(con)["totals"]
    if s["low"]:
        out.append((f"{bn_num(s['low'])}টা জিনিস অর্ডার করতে হবে", f"{s['low']} supplies are below the reorder point", f"{s['low']} to reorder"))
    n = q("SELECT COUNT(*) FROM purchase_orders WHERE status='pending approval'")
    if n:
        out.append((f"{bn_num(n)}টা অর্ডার অনুমোদনের অপেক্ষায়", f"{n} orders need approval", f"{n} orders"))
    n = q("SELECT COUNT(*) FROM appointments WHERE date(start)=? AND status='booked' AND start < ?", t, iso(now() - timedelta(minutes=90)))
    if n:
        out.append((f"আজ {bn_num(n)} জন রোগী আসেননি, no-show মার্ক করা বাকি", f"{n} visits today never checked in", f"{n} missed"))
    return out


def bn_num(n):
    return str(n).translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))


def waiting_now(con):
    rows = con.execute("SELECT a.*, p.name, pr.name prov FROM appointments a JOIN patients p ON p.id=a.patient_id "
                       "JOIN providers pr ON pr.id=a.provider_id WHERE date(a.start)=? AND a.status='checked in'",
                       (date.today().isoformat(),)).fetchall()
    out = [{"name": r["name"], "prov": r["prov"],
            "wait": int((now() - datetime.fromisoformat(r["status_at"] or r["start"])).total_seconds() // 60)} for r in rows]
    return sorted(out, key=lambda w: -w["wait"])


@app.post("/voice")
def voice_ask():
    """One voice (or typed) question in, one answer out. Numbers always come from the database."""
    import voice
    from agents import is_clinical
    text = (request.form.get("text") or "").strip()
    audio = request.files.get("audio")
    if audio and not text:
        if not ai.enabled():
            return jsonify(error="Voice needs the free Groq key (GROQ_API_KEY). You can still type a question below.")
        data = audio.read()
        if len(data) < 1500:
            return jsonify(error="That was too short. Hold the mic while you speak.")
        mime = (audio.mimetype or "audio/webm").split(";")[0]
        ext = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "mp4", "audio/mpeg": "mp3", "audio/wav": "wav", "audio/x-m4a": "m4a"}.get(mime, "webm")
        text = ai.transcribe(data, f"voice.{ext}", mime)
        if text is None:
            return jsonify(error=f"Couldn't hear that: {ai.last_error or 'speech service unavailable'}. Try again or type it.")
        if not text.strip():
            return jsonify(error="I didn't hear any words. Try again a little closer to the mic.")
    if not text:
        return jsonify(error="Say or type a question")
    try:
        prev = json.loads(request.form.get("prev") or "null")
    except ValueError:
        prev = None
    page = (request.form.get("page") or "")[:40]
    page_key = next((k for k in ("beds", "supplies", "messages", "schedule", "staffing") if page.startswith("/" + k)), None)
    # fast path: simple questions and screen filters the keyword rules are sure about skip the AI call
    rule = voice.rule_parse(text, is_clinical, prev, page_key)
    FAST = {"beds_free", "waiting_room", "nurses_on", "stock_days", "messages_pending", "open_page", "show", "clinical", "run_agent", "place_beds", "place_one",
            "appointments_today", "briefing", "patient_info", "impact", "surge", "ambulance", "followups"}
    if rule["command"] in FAST:
        cmd, source = rule, "rules"
    else:
        cmd = ai.parse_voice(text, prev, page)
        source = "ai" if cmd else "rules"
        if not cmd or cmd["command"] == "unknown":
            if not cmd or rule["command"] != "unknown":
                cmd, source = rule, "rules"
    if is_clinical(text) and cmd["command"] not in voice.ACTIONS and cmd["command"] != "show":
        cmd = {"command": "clinical", "args": {}, "lang": cmd["lang"]}
    con = db.connect()
    H = {"bed_board": bed_board, "roster_state": roster_state, "stock_state": stock_state, "bill_detail": bill_detail,
         "url_for": url_for, "run_agent": run_agent, "AGENTS": AGENTS, "schedule_today": waiting_now, "briefing": voice_briefing}
    try:
        out = voice.answer(con, cmd, H)
    except Exception as e:  # never let a voice question break the page
        app.logger.exception("voice")
        out = {"lang": cmd["lang"], "command": "error",
               "text": "দুঃখিত, উত্তর বের করতে সমস্যা হয়েছে।" if cmd["lang"] == "bn" else "Sorry, something went wrong working that out."}
    if out.get("confirm"):
        token = os.urandom(6).hex()
        session["voice_pending"] = {"id": token, **out["confirm"], "lang": out["lang"]}
        out["confirm"] = {"id": token, "text": out["confirm"]["text"], "tap": bool(out["confirm"].get("tap"))}
    out["ctx"] = {"command": cmd["command"], "args": cmd.get("args") or {}, "lang": out.get("lang")}
    db.log(con, actor(), "voice", "voice", None, f'"{text[:90]}" → {out["command"]}')
    con.commit()
    con.close()
    out.update(heard=text, source=source)
    return jsonify(out)


# ------------------------------------------------------------------ patient chatbot: web chat page and Telegram

def site_url():
    """The public address patients can open (production on Vercel, else this request's host)."""
    prod = (os.environ.get("TELEGRAM_PUBLIC_URL") or os.environ.get("VERCEL_PROJECT_PRODUCTION_URL") or "").strip().rstrip("/")
    if prod:
        return prod if prod.startswith("http") else "https://" + prod
    try:
        return request.host_url.rstrip("/")
    except RuntimeError:
        return ""


def bot_run(con, channel, ext_id, text):
    import bot
    return bot.run(con, channel, ext_id, text, dict(HOSPITAL, site=site_url()),
                   lambda c, who, pid, sid, note, quiet=False: book_exact_slot(c, who, pid, sid, note, quiet=quiet),
                   lambda c, who, aid, sid: move_appointment(c, who, aid, sid, notify=False))


TG_API = "https://api.telegram.org/bot{token}/{method}"
_tg_name = {}


def tg_token():
    return (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()


def tg_secret():
    import hashlib
    return os.environ.get("TELEGRAM_WEBHOOK_SECRET") or hashlib.sha256(("wardline" + tg_token()).encode()).hexdigest()[:32]


def tg_call(method, payload, timeout=8):
    import urllib.request
    req = urllib.request.Request(TG_API.format(token=tg_token(), method=method), data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception as e:
        app.logger.warning("telegram %s failed: %s", method, e)
        return {"ok": False, "description": str(e)}


def tg_send(chat_id, reply):
    if reply.get("location"):
        markup = {"keyboard": [[{"text": "📍 আমার লোকেশন পাঠান / Send my location", "request_location": True}]],
                  "resize_keyboard": True, "one_time_keyboard": True}
        return tg_call("sendMessage", {"chat_id": chat_id, "text": reply["text"], "reply_markup": markup})
    if reply.get("contact"):
        label = "আমার নম্বর শেয়ার করুন" if re.search(r"[\u0980-\u09FF]", reply["text"]) else "Share my phone number"
        markup = {"keyboard": [[{"text": label, "request_contact": True}]], "resize_keyboard": True, "one_time_keyboard": True}
    elif reply.get("buttons"):
        rows, row = [], []
        for b in reply["buttons"]:
            row.append({"text": b})
            if len(row) == (3 if all(len(x) <= 3 for x in reply["buttons"]) else 1):
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        markup = {"keyboard": rows, "resize_keyboard": True, "one_time_keyboard": True}
    else:
        markup = {"remove_keyboard": True}
    return tg_call("sendMessage", {"chat_id": chat_id, "text": reply["text"], "reply_markup": markup})


_tg_updates_ok = {}


def tg_allow_buttons():
    """Doctors answer surge alerts with buttons. Older setups only asked Telegram for text messages, so widen that once."""
    tok = tg_token()
    if not tok or _tg_updates_ok.get(tok):
        return
    info = tg_call("getWebhookInfo", {}, timeout=4).get("result") or {}
    allowed = info.get("allowed_updates") or []
    if info.get("url") and allowed and not {"callback_query", "edited_message"} <= set(allowed):
        tg_call("setWebhook", {"url": info["url"], "secret_token": tg_secret(),
                               "allowed_updates": ["message", "edited_message", "callback_query"]}, timeout=5)
    _tg_updates_ok[tok] = True


def tg_send_kb(chat_id, text, keyboard=None):
    tg_allow_buttons()
    payload = {"chat_id": chat_id, "text": text}
    if keyboard:
        payload["reply_markup"] = keyboard
    return tg_call("sendMessage", payload)


def tg_hook_url():
    """Always point Telegram at the public production address. Per-deployment Vercel links are locked behind a login."""
    prod = (os.environ.get("TELEGRAM_PUBLIC_URL") or os.environ.get("VERCEL_PROJECT_PRODUCTION_URL") or "").strip().rstrip("/")
    if prod:
        if not prod.startswith("http"):
            prod = "https://" + prod
        return prod + url_for("telegram_hook")
    return url_for("telegram_hook", _external=True, _scheme="https")


def tg_status():
    """What Telegram itself says about the connection, for the Messages page. Never breaks the page."""
    try:
        return _tg_status()
    except Exception as e:
        app.logger.warning("telegram status: %s", e)
        return {"state": "off", "text": "Couldn't ask Telegram for the connection status just now."}


def _tg_status():
    if not tg_token():
        return None
    info = tg_call("getWebhookInfo", {}, timeout=4)
    if not info.get("ok"):
        return {"state": "bad", "text": "Telegram rejected the token. Check TELEGRAM_BOT_TOKEN in Vercel: " + str(info.get("description", ""))[:120]}
    r = info.get("result") or {}
    want = tg_hook_url()
    if not r.get("url"):
        return {"state": "off", "text": "Not connected yet. Press Connect Telegram."}
    if r.get("url") != want:
        return {"state": "off", "text": f"Connected to an old address ({r['url'][:60]}). Press Reconnect Telegram."}
    if r.get("last_error_message"):
        when = datetime.fromtimestamp(r.get("last_error_date", 0)).strftime("%H:%M")
        hint = " Vercel Deployment Protection is blocking Telegram: turn it off for production, or set TELEGRAM_PUBLIC_URL." if "401" in r["last_error_message"] or "403" in r["last_error_message"] else ""
        return {"state": "bad", "text": f"Telegram couldn't reach the site at {when}: {r['last_error_message']}.{hint} {r.get('pending_update_count', 0)} messages waiting."}
    return {"state": "ok", "text": f"Connected. Telegram is delivering messages to {want}."}


def tg_bot_name():
    if tg_token() and tg_token() not in _tg_name:
        r = tg_call("getMe", {}, timeout=4)
        if r.get("ok"):
            _tg_name[tg_token()] = r["result"]["username"]
    return _tg_name.get(tg_token())


@app.post("/telegram/hook")
def telegram_hook():
    if not tg_token() or request.headers.get("X-Telegram-Bot-Api-Secret-Token") != tg_secret():
        return ("forbidden", 403)
    up = request.get_json(silent=True) or {}
    if up.get("callback_query"):
        if (up["callback_query"].get("data") or "").startswith("am"):
            return amb_button(up["callback_query"])
        if (up["callback_query"].get("data") or "").startswith("rx:"):
            return rx_button(up["callback_query"])
        return surge_button(up["callback_query"])
    if up.get("edited_message"):          # a driver's live location moving
        em = up["edited_message"]
        if em.get("location"):
            amb_driver_location(em["chat"]["id"], em["location"])
        return jsonify(ok=True)
    msg = up.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id or (msg.get("chat") or {}).get("type") != "private":
        return jsonify(ok=True)
    if msg.get("location"):
        if not amb_driver_location(chat_id, msg["location"]):
            amb_patient_location(chat_id, msg["location"])
        return jsonify(ok=True)
    text = msg.get("text") or ((msg.get("contact") or {}).get("phone_number")) or ""
    if msg.get("contact"):
        amb_patient_phone(chat_id, msg["contact"].get("phone_number"))
    if amb_driver_chat(chat_id, text) or surge_doctor_chat(chat_id, text):
        return jsonify(ok=True)
    if AMB_WORDS.search(text or ""):
        tg_send(chat_id, {"text": "🚑 অ্যাম্বুলেন্স পাঠাতে নিচের বাটনে চেপে আপনার লোকেশন শেয়ার করুন।\n"
                                  "জীবন-মৃত্যুর জরুরি অবস্থায় (অজ্ঞান, শ্বাস নিতে না পারা, প্রচুর রক্তপাত) আগে ৯৯৯ এ কল করুন।\n\n"
                                  "To send an ambulance, tap the button below to share your location. In a life-threatening emergency, call 999 first.",
                          "location": True})
        return jsonify(ok=True)
    if not text:
        tg_send(chat_id, {"text": "Please send text. লেখা পাঠান।"})
        return jsonify(ok=True)
    con = db.connect()
    try:
        replies = bot_run(con, "telegram", str(chat_id), text[:500])
        con.commit()
    except Exception:
        app.logger.exception("telegram bot")
        con.rollback()
        replies = [{"text": "Sorry, something went wrong. Please try again, or call " + HOSPITAL["phone"]}]
    con.close()
    for r in replies:
        tg_send(chat_id, r)
    return jsonify(ok=True)


AMB_WORDS = re.compile(r"(ambulance|অ্যাম্বুলেন্স|এম্বুলেন্স|অ্যাম্বুলেন্স|ambulence|amblance|/start amb)", re.I)


def amb_driver_job(con, req_id):
    """Send the assigned driver the job: who, where, and the first step button."""
    import ambulance
    r = con.execute("SELECT r.*, a.chat_id drv FROM amb_requests r JOIN ambulances a ON a.id=r.ambulance_id WHERE r.id=?", (req_id,)).fetchone()
    if not r or not r["drv"] or not tg_token():
        return False
    tg_allow_buttons()
    text = (f"🚑 নতুন কাজ ({r['code']})\nরোগী: {r['name'] or 'নাম দেননি'}\nফোন: {r['phone'] or 'নেই'}\n"
            f"ঠিকানা: {r['address'] or 'লোকেশন নিচে'}\nকী হয়েছে: {r['note'] or 'বলেননি'}\n"
            + (f"ম্যাপ: https://maps.google.com/?q={r['lat']},{r['lng']}\n" if r["lat"] else "")
            + "\nরওনা দিলে নিচের বাটন চাপুন। রাস্তায় থাকার সময় টেলিগ্রামে 'Share Live Location' চালু রাখলে রোগী আপনাকে মানচিত্রে দেখতে পাবেন।")
    tg_call("sendMessage", {"chat_id": r["drv"], "text": text,
                            "reply_markup": {"inline_keyboard": [[{"text": ambulance.DRIVER_BTN["en_route"], "callback_data": f"am:{r['id']}:en_route"}]]}})
    if r["lat"]:
        tg_call("sendLocation", {"chat_id": r["drv"], "latitude": r["lat"], "longitude": r["lng"]}, timeout=4)
    return True


def amb_tell_patient(req_id):
    """Telegram callers get each step as a message too."""
    import ambulance
    if not tg_token():
        return
    con = db.connect()
    try:
        r = con.execute("SELECT r.*, a.code acode, a.driver, a.driver_phone FROM amb_requests r LEFT JOIN ambulances a ON a.id=r.ambulance_id "
                        "WHERE r.id=?", (req_id,)).fetchone()
        if not r or not r["chat_id"]:
            return
        msg = {"assigned": f"🚑 {r['acode']} আপনার কাছে আসছে, আনুমানিক {serial_bn(r['eta_min'] or '')} মিনিট। ড্রাইভার {r['driver']}, {r['driver_phone']}।",
               "en_route": "🚑 অ্যাম্বুলেন্স রওনা দিয়েছে।", "on_scene": "📍 অ্যাম্বুলেন্স আপনার কাছে পৌঁছে গেছে।",
               "transporting": "🏥 হাসপাতালের পথে। ইমার্জেন্সি টিম তৈরি আছে।"}.get(r["status"])
        if msg:
            tg_send(r["chat_id"], {"text": msg + f"\nলাইভ: {site_url()}/a/{r['code']}"})
    finally:
        con.close()


def amb_driver_chat(chat_id, text):
    """Drivers' chats: linking with /start drv_TOKEN, and anything they type later. Returns True if handled."""
    import ambulance
    con = db.connect()
    try:
        m = re.match(r"^/start\s+drv_([a-f0-9]{8})$", text or "")
        if m:
            a = con.execute("SELECT * FROM ambulances WHERE token=?", (m.group(1),)).fetchone()
            if a:
                db.write(con, "ambulance", "UPDATE ambulances SET chat_id=? WHERE id=?", (str(chat_id), a["id"]))
                db.log(con, "ambulance", "linked driver", "ambulances", a["id"], f"{a['driver']} connected Telegram for {a['code']}")
                con.commit()
                tg_allow_buttons()
            tg_send(chat_id, {"text": f"আপনি {a['driver']}, {a['code']} ({a['plate']}) এর ড্রাইভার হিসেবে যুক্ত হয়েছেন। নতুন কাজ এলে এখানে পাবেন।\n"
                                      f"কাজের সময় টেলিগ্রামে 📎 → Location → Share Live Location চালু রাখুন।" if a
                                      else "এই লিংকটা আর কাজ করছে না। অ্যাডমিনের কাছ থেকে নতুন লিংক নিন।"})
            return True
        a = con.execute("SELECT * FROM ambulances WHERE chat_id=?", (str(chat_id),)).fetchone()
        if a:
            r = con.execute("SELECT * FROM amb_requests WHERE ambulance_id=? AND status IN ('assigned','en_route','on_scene','transporting') "
                            "ORDER BY id DESC LIMIT 1", (a["id"],)).fetchone()
            tg_send(chat_id, {"text": (f"এখনকার কাজ {r['code']}: {ambulance.STEP_TXT[r['status']][0]}। পরের ধাপের বাটন আগের মেসেজে আছে।" if r
                                       else f"{a['code']} এখন: {ambulance.AMB_TXT.get(a['status'], a['status'])}। নতুন কাজ এলে এখানে জানাবো।")})
            return True
        return False
    finally:
        con.close()


def amb_driver_location(chat_id, loc):
    """A driver shared (or is sharing live) their location: move their ambulance on the map. True if it was a driver."""
    con = db.connect()
    try:
        a = con.execute("SELECT id FROM ambulances WHERE chat_id=?", (str(chat_id),)).fetchone()
        if not a:
            return False
        db.write(con, "ambulance", "UPDATE ambulances SET lat=?, lng=?, seen_at=? WHERE id=?",
                 (loc.get("latitude"), loc.get("longitude"), iso(now()), a["id"]))
        con.commit()
        return True
    finally:
        con.close()


def amb_patient_location(chat_id, loc):
    """A patient sent their location to the bot: open an ambulance request and send back the tracking link."""
    import ambulance
    con = db.connect()
    try:
        recent = con.execute("SELECT code FROM amb_requests WHERE chat_id=? AND status IN ('new','assigned','en_route') AND created_at>=?",
                             (str(chat_id), iso(now() - timedelta(minutes=60)))).fetchone()
        if recent:
            tg_send(chat_id, {"text": f"আপনার অনুরোধ আগেই পেয়েছি। লাইভ দেখুন: {site_url()}/a/{recent['code']}"})
            return
        s = con.execute("SELECT patient_id FROM chat_sessions WHERE channel='telegram' AND ext_id=?", (str(chat_id),)).fetchone()
        p = con.execute("SELECT * FROM patients WHERE id=?", (s["patient_id"],)).fetchone() if s and s["patient_id"] else None
        code = ambulance.create(con, "comms", p["name"] if p else "", p["phone"] if p else "", loc.get("latitude"), loc.get("longitude"),
                                "", "Requested on Telegram", "telegram", str(chat_id))
        con.commit()
        tg_send(chat_id, {"text": f"🚑 অনুরোধ পেয়েছি। টিম এখনই সবচেয়ে কাছের অ্যাম্বুলেন্স ঠিক করছে।\nলাইভ দেখুন: {site_url()}/a/{code}\n"
                                  + ("" if p else "ড্রাইভার যেন ফোন করতে পারেন, নিচের বাটনে চেপে আপনার নম্বর পাঠান।\n")
                                  + "অবস্থা খারাপ হলে ৯৯৯ এ কল করুন।", "contact": not p})
    finally:
        con.close()


def amb_patient_phone(chat_id, phone):
    """The patient shared their number after an ambulance request: add it so the driver can call."""
    from bot import norm_phone
    ph = norm_phone(phone or "")
    if not ph:
        return
    con = db.connect()
    try:
        r = con.execute("SELECT id FROM amb_requests WHERE chat_id=? AND (phone IS NULL OR phone='') AND created_at>=? ORDER BY id DESC LIMIT 1",
                        (str(chat_id), iso(now() - timedelta(minutes=60)))).fetchone()
        if r:
            db.write(con, "comms", "UPDATE amb_requests SET phone=? WHERE id=?", (ph, r["id"]))
            con.commit()
    finally:
        con.close()


def amb_button(cq):
    """A driver tapped a step button."""
    import ambulance
    chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
    m = re.match(r"^am:(\d+):(en_route|on_scene|transporting|arrived)$", cq.get("data") or "")
    r2 = re.match(r"^amr:(\d+)$", cq.get("data") or "")
    answer, nxt, edit, tell = "", None, "", None
    con = db.connect()
    try:
        a = con.execute("SELECT * FROM ambulances WHERE chat_id=?", (str(chat_id),)).fetchone()
        if a and r2 and int(r2.group(1)) == a["id"]:
            ambulance.ready(con, f"staff:{a['driver']}", a["id"])
            answer, edit = "ধন্যবাদ! আবার খালি দেখাচ্ছে।", "🧽 পরিষ্কার শেষ, অ্যাম্বুলেন্স আবার খালি।"
        elif a and m:
            r = con.execute("SELECT * FROM amb_requests WHERE id=? AND ambulance_id=?", (int(m.group(1)), a["id"])).fetchone()
            done = ambulance.advance(con, f"staff:{a['driver']}", r["id"], m.group(2)) if r else None
            if done:
                answer, edit = "ঠিক আছে", "✅ " + ambulance.STEP_TXT[done][0]
                tell = r["id"]
                nxt = ambulance.NEXT.get(done)
                if done == "on_scene" and r["exc_id"]:
                    db.write(con, "ambulance", "UPDATE exceptions SET detail=detail || ? WHERE id=?",
                             (f" Update {now():%H:%M}: the ambulance is with the patient.", r["exc_id"]))
                if done == "transporting" and r["exc_id"]:
                    m2 = ambulance.eta(ambulance.km((a["lat"], a["lng"]), ambulance.HOSPITAL_AT))
                    db.write(con, "ambulance", "UPDATE exceptions SET detail=detail || ? WHERE id=?",
                             (f" Update {now():%H:%M}: on the way to the hospital, about {m2} min.", r["exc_id"]))
            else:
                answer = "এই ধাপ আগেই হয়ে গেছে।"
        else:
            answer = "এই কাজটা আপনার না, বা আর চালু নেই।"
        con.commit()
    except Exception:
        app.logger.exception("ambulance button")
        con.rollback()
        answer = "কিছু একটা সমস্যা হয়েছে, আবার চেষ্টা করুন।"
    finally:
        con.close()
    tg_call("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": answer[:190]}, timeout=4)
    if edit and chat_id:
        old = (cq.get("message") or {}).get("text") or ""
        kb = ({"inline_keyboard": [[{"text": ambulance.DRIVER_BTN[nxt], "callback_data": f"am:{m.group(1)}:{nxt}"}]]} if nxt else
              {"inline_keyboard": [[{"text": "🧽 পরিষ্কার শেষ, আবার খালি", "callback_data": f"amr:{a['id']}"}]]} if (m and m.group(2) == "arrived") else None)
        payload = {"chat_id": chat_id, "message_id": cq["message"]["message_id"], "text": (old + "\n" + edit)[:4000]}
        if kb:
            payload["reply_markup"] = kb
        tg_call("editMessageText", payload, timeout=4)
    if tell:
        amb_tell_patient(tell)
    return jsonify(ok=True)


def surge_doctor_chat(chat_id, text):
    """Doctors' chats: linking with /start dr_TOKEN, and anything they type later. Returns True if handled."""
    import surge
    con = db.connect()
    try:
        m = re.match(r"^/start\s+dr_([a-f0-9]{8})$", text or "")
        if m:
            d = surge.link_doctor(con, m.group(1), chat_id)
            con.commit()
            tg_send(chat_id, {"text": f"আপনি {d['name']} ({surge.CLINIC_BN.get(d['clinic'], d['clinic'])}) হিসেবে যুক্ত হয়েছেন। "
                                      f"আপনার বিভাগে রোগীর চাপ বাড়ার সম্ভাবনা দেখলে এখানে জানাবো, আর রবিবার সকালে সপ্তাহের পূর্বাভাস পাঠাবো।\n\n"
                                      f"You're connected as {d['name']}. You'll get surge alerts for your department here, and a weekly forecast on Sundays."}
                    if d else {"text": "এই লিংকটা আর কাজ করছে না। হাসপাতালের অ্যাডমিনের কাছ থেকে নতুন লিংক নিন। / This link is no longer valid."})
            tg_allow_buttons()
            return True
        d = surge.doctor_of_chat(con, chat_id)
        if d:
            summary = surge.summary(con, True)
            tg_send(chat_id, {"text": "এই চ্যাটে শুধু রোগীর চাপের সতর্কতা আসে। এখনকার অবস্থা: " + summary})
            return True
        return False
    finally:
        con.close()


def rx_button(cq):
    """A patient tapped "taken" under a dose reminder."""
    import followup
    data = cq.get("data") or ""
    chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
    m = re.match(r"^rx:(\d+):(\d{8}):(\d{4})$", data)
    answer, edit = "এই রিমাইন্ডার আর চালু নেই।", ""
    con = db.connect()
    try:
        r = con.execute("SELECT * FROM rx WHERE id=?", (int(m.group(1)),)).fetchone() if m else None
        own = r and chat_id and con.execute("SELECT 1 FROM chat_sessions WHERE channel='telegram' AND ext_id=? AND patient_id=?",
                                            (str(chat_id), r["patient_id"])).fetchone()
        if own:
            d = m.group(2)
            followup.mark_taken(con, r["id"], f"{d[:4]}-{d[4:6]}-{d[6:]}", m.group(3))
            answer, edit = "ঠিক আছে, ধন্যবাদ!", "✅ খেয়েছেন"
        con.commit()
    except Exception:
        app.logger.exception("rx button")
        con.rollback()
    finally:
        con.close()
    tg_call("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": answer[:190]}, timeout=4)
    if edit and chat_id:
        old = (cq.get("message") or {}).get("text") or ""
        tg_call("editMessageText", {"chat_id": chat_id, "message_id": cq["message"]["message_id"], "text": (old + "\n\n" + edit)[:4000]}, timeout=4)
    return jsonify(ok=True)


def surge_button(cq):
    """A doctor tapped a button under a surge alert."""
    import surge
    data = cq.get("data") or ""
    chat_id = ((cq.get("message") or {}).get("chat") or {}).get("id")
    m = re.match(r"^sg:(\d+):(no|\d{4}-\d{2}-\d{2})$", data)
    answer, edit = "", ""
    con = db.connect()
    try:
        d = surge.doctor_of_chat(con, chat_id) if chat_id else None
        al = con.execute("SELECT * FROM surge_alerts WHERE id=?", (int(m.group(1)),)).fetchone() if m else None
        if not d or not al:
            answer = "এই সতর্কতা আর চালু নেই।"
        elif con.execute("SELECT 1 FROM surge_replies WHERE alert_id=? AND provider_id=?", (al["id"], d["provider_id"])).fetchone():
            answer = "আপনার উত্তর আগেই পেয়েছি, ধন্যবাদ।"
        elif m.group(2) != "no" and al["status"] == "covered":
            surge.record_reply(con, al["id"], d["provider_id"], "no", f"staff:{d['name']}")
            answer = "ধন্যবাদ! অন্য একজন ডাক্তার ইতিমধ্যে সেশনটা নিয়েছেন।"
            edit = "✅ অন্য একজন ডাক্তার সেশনটা নিয়েছেন। ধন্যবাদ।"
        else:
            n = surge.record_reply(con, al["id"], d["provider_id"], m.group(2), f"staff:{d['name']}")
            if m.group(2) == "no":
                answer, edit = "ঠিক আছে, জানিয়ে দিলাম।", "❌ আপনি জানিয়েছেন পারবেন না। অ্যাডমিনকে জানানো হয়েছে।"
            else:
                day = date.fromisoformat(m.group(2))
                answer = "ধন্যবাদ! স্লট খোলা হয়েছে।"
                edit = (f"✅ ধন্যবাদ, ডাক্তার! {surge.DAYS_BN[day.weekday()]}বার {serial_bn(day.day)} তারিখ সন্ধ্যা ৫টা-৮টা বাড়তি OPD সেশনের {serial_bn(n)}টা স্লট খোলা হয়েছে। "
                        f"রোগীরা এখন অনলাইনে আর টেলিগ্রামে বুক করতে পারবেন।")
        con.commit()
    except Exception:
        app.logger.exception("surge button")
        con.rollback()
        answer = "কিছু একটা সমস্যা হয়েছে, আবার চেষ্টা করুন।"
    finally:
        con.close()
    tg_call("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": answer[:190]}, timeout=4)
    if edit and chat_id:
        old = (cq.get("message") or {}).get("text") or ""
        tg_call("editMessageText", {"chat_id": chat_id, "message_id": cq["message"]["message_id"], "text": (old + "\n\n" + edit)[:4000]}, timeout=4)
    return jsonify(ok=True)


@app.template_filter("bnnum")
def _bnnum(v):
    return str(v).translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))


def serial_bn(n):
    return str(n).translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))


@app.post("/telegram/setup")
def telegram_setup():
    """Point the Telegram bot at this site. Needs TELEGRAM_BOT_TOKEN and a public https address (Vercel)."""
    if not tg_token():
        flash("Add TELEGRAM_BOT_TOKEN in Vercel first, then redeploy")
        return redirect(url_for("messages"))
    url = tg_hook_url()
    r = tg_call("setWebhook", {"url": url, "secret_token": tg_secret(), "allowed_updates": ["message", "edited_message", "callback_query"], "drop_pending_updates": False})
    name = tg_bot_name()
    flash(f"Telegram connected to {url}. Patients can message @{name}" if r.get("ok") and name else f"Telegram said: {r.get('description', 'no answer')}")
    return redirect(url_for("messages"))


@app.post("/messages/<int:pid>/bot")
def message_bot_toggle(pid):
    """Staff take a chat over (the bot goes quiet) or hand it back."""
    con = db.connect()
    rows = con.execute("SELECT * FROM chat_sessions WHERE patient_id=?", (pid,)).fetchall()
    paused = 0 if rows and all(r["bot_paused"] for r in rows) else 1
    for r in rows:
        db.write(con, actor(), "UPDATE chat_sessions SET bot_paused=? WHERE id=?", (paused, r["id"]))
    p = con.execute("SELECT name FROM patients WHERE id=?", (pid,)).fetchone()
    db.log(con, actor(), "took over chat" if paused else "handed chat back to bot", "chat_sessions", pid, p["name"])
    con.commit()
    con.close()
    flash(f"You're handling {p['name']}'s chat. The bot stays quiet" if paused else f"The bot is answering {p['name']} again")
    return redirect(url_for("messages", p=pid))


@app.post("/voice/confirm")
def voice_confirm():
    """Yes or no to an action the voice assistant proposed. Only the latest proposal from this browser can run."""
    import voice
    pend = session.get("voice_pending")
    yes = request.form.get("yes") == "1"
    if not pend or pend.get("id") != request.form.get("id"):
        return jsonify(text="That request has expired. Please ask again.", lang="en")
    B = pend.get("lang") == "bn"
    if yes and pend.get("tap") and request.form.get("via") != "tap":   # money and approvals: a spoken yes is not enough
        return jsonify(text="এটার জন্য স্ক্রিনে Yes ট্যাপ করতে হবে।" if B else "This one needs a tap on Yes.", lang=pend.get("lang"), needs_tap=True)
    session.pop("voice_pending", None)
    if not yes:
        return jsonify(text="ঠিক আছে, কিছু করা হয়নি।" if B else "Okay, nothing was changed.", lang=pend.get("lang"), done=False)
    con = db.connect()
    H = {"url_for": url_for, "run_agent": run_agent, "AGENTS": AGENTS, "money": money, "resolve": resolve, "bill_detail": bill_detail,
         "book_slot": lambda c, who, pid, sid, note: book_exact_slot(c, who, pid, sid, note),
         "move_appointment": lambda c, who, aid, sid: move_appointment(c, who, aid, sid), "settle_gaps": settle_gaps,
         "close_thread": close_thread, "send_reply": send_staff_reply}
    try:
        ok, en, bn_, link = voice.execute(con, pend["action"], pend["params"], actor(), H)
        db.log(con, actor(), "voice action", "voice", None, f"{pend['action']}: {en[:90]}")
        con.commit()
    except Exception:
        app.logger.exception("voice action")
        con.rollback()
        ok, en, bn_, link = False, "Sorry, that didn't work. Nothing was changed.", "দুঃখিত, কাজটা হয়নি। কিছু বদলানো হয়নি।", None
    con.close()
    return jsonify(text=bn_ if B else en, lang=pend.get("lang"), done=ok, link=link, reload=ok)


@app.route("/exceptions")
def exceptions():
    con = db.connect()
    status = request.args.get("status", "open")
    rows = con.execute("SELECT * FROM exceptions WHERE status=? ORDER BY id DESC" if status == "open"
                       else "SELECT * FROM exceptions WHERE status!='open' ORDER BY resolved_at DESC LIMIT 50",
                       (status,) if status == "open" else ()).fetchall()
    con.close()
    return render_template("exceptions.html", rows=rows, status=status)


@app.post("/exceptions/<int:eid>/<decision>")
def exception_resolve(eid, decision):
    con = db.connect()
    msg = resolve(con, eid, "approve" if decision == "approve" else "reject", actor())
    con.commit()
    con.close()
    flash(msg)
    return back("exceptions")


@app.route("/log")
def audit():
    con = db.connect()
    who = request.args.get("actor")
    since = request.args.get("since", type=int)
    where, args = [], []
    if who == "staff":
        where.append("(actor = 'staff' OR actor LIKE 'staff:%')")
    elif who:
        where.append("actor=?"); args.append(who)
    if since is not None:
        where.append("id>?"); args.append(since)
    q = "SELECT * FROM audit_log" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT 500"
    rows = con.execute(q, args).fetchall()
    con.close()
    return render_template("log.html", rows=rows, actor=who, since=since)


@app.route("/agents")
def agents_page():
    con = db.connect()
    last = {r["actor"]: r for r in con.execute(
        "SELECT actor, MAX(ts) ts, COUNT(*) n FROM audit_log GROUP BY actor")}
    open_by = {r["agent"]: r["c"] for r in con.execute("SELECT agent, COUNT(*) c FROM exceptions WHERE status='open' GROUP BY agent")}
    today = {r["actor"]: r["c"] for r in con.execute("SELECT actor, COUNT(*) c FROM audit_log WHERE ts >= ? GROUP BY actor", (date.today().isoformat(),))}
    con.close()
    import chief
    recent = {k for k, r in last.items() if r["ts"] and now() - datetime.fromisoformat(r["ts"]) < timedelta(minutes=15)}
    return render_template("agents.html", perms=PERMISSIONS, last=last, open_by=open_by, today_n=today, recent=recent, groups=chief.GROUPS)


@app.get("/chief")
def chief_page():
    import chief
    con = db.connect()
    p = chief.plan(con, AGENTS)
    con.close()
    return render_template("chief.html", plan=p, snap=p["snapshot"], groups=chief.GROUPS, ai_on=ai.enabled(),
                           names={k: a.name for k, a in AGENTS.items()})


@app.post("/chief/plan")
def chief_plan():
    import chief
    con = db.connect()
    p = chief.plan(con, AGENTS)
    db.log(con, "chief", "planned run", "agents", None,
           f"for {actor().replace('staff:', '')}: " + " > ".join(s["key"] for s in p["steps"]))
    con.commit(); con.close()
    session["chief_run"] = [s["key"] for s in p["steps"]]
    return jsonify(p)


@app.post("/chief/step/<key>")
def chief_step(key):
    import chief
    if key not in AGENTS or key not in session.get("chief_run", []):
        return jsonify({"key": key, "status": "blocked", "msg": "Not in the current plan", "flags": []}), 400
    con = db.connect()
    r = chief.run_step(con, AGENTS, key, run_agent)
    con.close()
    done = session.get("chief_done", []) + [r]
    session["chief_done"] = done[-12:]
    return jsonify(r)


@app.post("/chief/finish")
def chief_finish():
    import chief
    con = db.connect()
    found = chief.conflicts(con, actor())
    done = session.pop("chief_done", [])
    chief.log_run(con, actor(), done, found)
    session.pop("chief_run", None)
    n = con.execute("SELECT COUNT(*) FROM exceptions WHERE status='open'").fetchone()[0]
    brief = None
    if ai.enabled():
        brief = ai.chief_brief({"hospital": chief.snapshot(con), "conflicts": [_agents.scrub(con, c) for c in found],
                                "agents": [{"agent": AGENTS[d["key"]].name, "result": d["status"],
                                            "said": _agents.scrub(con, d["msg"])[:200],
                                            "needs_a_person": [_agents.scrub(con, f) for f in d.get("flags", [])]} for d in done]})
    con.close()
    return jsonify({"conflicts": found, "open_exc": n, "brief": brief})


@app.post("/agents/<key>/run")
def agent_run(key):
    if key != "all" and key not in AGENTS:
        return back()
    con = db.connect()
    start = last_log_id(con)
    keys = list(AGENTS) if key == "all" else [key]
    lines = [run_agent(con, k) for k in keys]
    done = last_log_id(con) - start
    con.close()
    flash({"lines": lines, "count": done,
           "href": url_for("audit", since=start, **({} if key == "all" else {"actor": key}))})
    return back()


@app.get("/api/cron/run-agents")
def cron_run_agents():
    """Called once a day by Vercel Cron (see vercel.json). Protected by CRON_SECRET."""
    secret = os.environ.get("CRON_SECRET")
    if not secret or request.headers.get("Authorization") != f"Bearer {secret}":
        return jsonify({"error": "unauthorized"}), 401
    con = db.connect()
    results = {}
    for k, agent in AGENTS.items():
        try:
            results[k] = agent.run(con)
            con.commit()
        except Exception as e:  # keep going so one agent can't block the rest
            results[k] = f"failed: {type(e).__name__}"
    con.close()
    return jsonify(results)


@app.post("/reset")
def reset():
    db.init(reset=True)
    flash("Demo data reset")
    return redirect(url_for("overview"))


# surge alerts go to doctors on Telegram
import agents as _agents  # noqa: E402
_agents.SURGE_SEND = lambda chat, text, kb=None: tg_send_kb(chat, text, kb) if tg_token() else None
_agents.FOLLOW_SEND = lambda chat, text, kb=None: tg_send_kb(chat, text, kb) if tg_token() else None
_agents.FOLLOW_BASE = lambda: site_url()
_agents.CURRENT_ROLE = lambda: (session.get("user") or {}).get("role")
import bot as _bot  # noqa: E402
_bot.BASE_URL = lambda: site_url()

# the patient side: public booking page and live status pages (no login)
from patient_site import bp as public_bp  # noqa: E402
app.register_blueprint(public_bp)


if __name__ == "__main__":
    app.run(debug=True)
