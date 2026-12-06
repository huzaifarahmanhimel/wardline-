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
    if request.endpoint in ("login", "static", "cron_run_agents") or session.get("user"):
        return None
    return redirect(url_for("login", next=request.path))


@app.route("/login", methods=["GET", "POST"])
def login():
    """Demo login: any name and any password are accepted. Nothing is stored except the name."""
    error = None
    if request.method == "POST":
        name = " ".join(request.form.get("name", "").split())[:40]
        role = request.form.get("role") if request.form.get("role") in ROLES else ROLES[0]
        if not name:
            error = "Type your name to sign in"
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


@app.template_filter("todate")
def _todate(s):
    return date.fromisoformat(s[:10])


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


@app.context_processor
def _globals():
    con = db.connect()
    open_exc = con.execute("SELECT COUNT(*) c FROM exceptions WHERE status='open'").fetchone()["c"]
    con.close()
    return {"open_exceptions": open_exc, "today": date.today(), "currency": CURRENCY, "agents": AGENTS,
            "ai_status": ai.status(), "on_vercel": db.ON_VERCEL, "user": session.get("user")}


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
    beds = con.execute("SELECT b.*, p.name pname, p.mrn, a.id adm_id, a.expected_discharge, a.admitted_at "
                       "FROM beds b LEFT JOIN patients p ON p.id=b.patient_id "
                       "LEFT JOIN admissions a ON a.bed_id=b.id AND a.status='admitted' ORDER BY b.label").fetchall()
    by_ward = defaultdict(list)
    for b in beds:
        by_ward[b["ward_id"]].append(b)
    out = []
    for w in wards:
        bs = by_ward[w["id"]]
        out.append({"ward": w, "beds": bs,
                    "occupied": sum(b["status"] == "occupied" for b in bs),
                    "free": sum(b["status"] == "available" for b in bs)})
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

    # clinic availability
    clinics = []
    for p in con.execute("SELECT * FROM providers"):
        with_pt = con.execute("SELECT COUNT(*) c FROM appointments WHERE provider_id=? AND date(start)=? AND status='checked in'",
                              (p["id"], t)).fetchone()["c"]
        nxt = con.execute("SELECT start FROM slots WHERE provider_id=? AND status='free' AND start>? ORDER BY start LIMIT 1",
                          (p["id"], iso(now()))).fetchone()
        left = con.execute("SELECT COUNT(*) c FROM slots WHERE provider_id=? AND date(start)=? AND status='free' AND start>?",
                           (p["id"], t, iso(now()))).fetchone()["c"]
        clinics.append({"p": p, "waiting": with_pt, "next": nxt["start"] if nxt else None, "left": left})

    exceptions = con.execute("SELECT * FROM exceptions WHERE status='open' ORDER BY created_at DESC LIMIT 5").fetchall()
    activity = con.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 8").fetchall()
    board = bed_board(con)
    con.close()
    return render_template("overview.html", stats=stats, exceptions=exceptions, activity=activity, board=board,
                           week=week, scale=scale, board_cols=board_cols, clinics=clinics)


@app.route("/schedule")
def schedule():
    con = db.connect()
    day = request.args.get("date") or date.today().isoformat()
    providers = con.execute("SELECT * FROM providers").fetchall()
    appts = con.execute("SELECT a.*, p.name pname, p.mrn FROM appointments a JOIN patients p ON p.id=a.patient_id "
                        "WHERE date(a.start)=? AND a.status!='cancelled' ORDER BY a.start", (day,)).fetchall()
    free = {r["provider_id"]: r["c"] for r in con.execute(
        "SELECT provider_id, COUNT(*) c FROM slots WHERE date(start)=? AND status='free' GROUP BY provider_id", (day,))}
    by_prov = defaultdict(list)
    for a in appts:
        by_prov[a["provider_id"]].append(a)
    patients = con.execute("SELECT id, name, mrn FROM patients ORDER BY name").fetchall()
    con.close()
    d = date.fromisoformat(day)
    con = db.connect()
    strip = []
    for i in range(-3, 4):
        x = d + timedelta(days=i)
        n = con.execute("SELECT COUNT(*) c FROM appointments WHERE date(start)=? AND status!='cancelled'", (x.isoformat(),)).fetchone()["c"]
        strip.append({"day": x, "n": n})
    con.close()
    return render_template("schedule.html", day=d, strip=strip, providers=providers, by_prov=by_prov, free=free, patients=patients,
                           prev=(d - timedelta(days=1)).isoformat(), nxt=(d + timedelta(days=1)).isoformat())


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
        con.commit()
        flash(f"Visit marked {status}")
    con.close()
    return back("schedule")


@app.route("/beds")
def beds():
    con = db.connect()
    board = bed_board(con)
    requests_ = con.execute("SELECT r.*, p.name pname, p.mrn, w.name wname FROM bed_requests r JOIN patients p ON p.id=r.patient_id "
                            "JOIN wards w ON w.id=r.ward_id WHERE r.status='waiting' "
                            "ORDER BY CASE r.priority WHEN 'urgent' THEN 0 ELSE 1 END, r.created_at").fetchall()
    wards = con.execute("SELECT * FROM wards").fetchall()
    patients = con.execute("SELECT id, name, mrn FROM patients WHERE id NOT IN (SELECT patient_id FROM beds WHERE patient_id IS NOT NULL) "
                           "ORDER BY name").fetchall()
    con.close()
    return render_template("beds.html", board=board, requests=requests_, wards=wards, patients=patients)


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


@app.route("/staffing")
def staffing():
    con = db.connect()
    start = date.today()
    days = [start + timedelta(days=i) for i in range(7)]
    wards = con.execute("SELECT * FROM wards").fetchall()
    staff = con.execute("SELECT s.*, w.code wcode FROM staff s JOIN wards w ON w.id=s.ward_id ORDER BY s.ward_id, s.role DESC, s.name").fetchall()
    shifts = {(r["staff_id"], r["day"]): r["kind"] for r in con.execute(
        "SELECT * FROM shifts WHERE day BETWEEN ? AND ?", (days[0].isoformat(), days[-1].isoformat()))}
    leave = {(r["staff_id"], r["day"]) for r in con.execute("SELECT * FROM leave")}
    gaps = con.execute("SELECT * FROM exceptions WHERE kind='shortfall' AND status='open' ORDER BY id").fetchall()
    con.close()
    by_ward = defaultdict(list)
    for s in staff:
        by_ward[s["ward_id"]].append(s)
    return render_template("staffing.html", days=days, wards=wards, by_ward=by_ward, shifts=shifts, leave=leave,
                           gaps=gaps, has_roster=bool(shifts))


@app.route("/supplies")
def supplies():
    con = db.connect()
    items = con.execute("SELECT * FROM inventory ORDER BY CAST(on_hand AS REAL)/reorder_level, item").fetchall()
    pos = con.execute("SELECT po.*, i.item, i.supplier FROM purchase_orders po JOIN inventory i ON i.id=po.item_id "
                      "ORDER BY po.id DESC LIMIT 20").fetchall()
    con.close()
    return render_template("supplies.html", items=items, pos=pos)


@app.post("/supplies/<int:item_id>/use")
def use_stock(item_id):
    con = db.connect()
    qty = max(1, int(request.form.get("qty", 1)))
    db.write(con, actor(), "UPDATE inventory SET on_hand=MAX(0, on_hand-?) WHERE id=?", (qty, item_id))
    db.log(con, actor(), "issued", "inventory", item_id, f"{qty} issued to ward")
    con.commit()
    con.close()
    flash(f"Issued {qty}")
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


@app.route("/billing")
def billing():
    con = db.connect()
    claims = con.execute("SELECT c.*, p.name pname, p.mrn, p.id pid, "
                         "(SELECT COALESCE(SUM(amount),0) FROM payments y WHERE y.claim_id=c.id) paid "
                         "FROM claims c JOIN patients p ON p.id=c.patient_id ORDER BY c.id DESC").fetchall()
    pending_adm = con.execute("SELECT COUNT(*) c FROM admissions WHERE status='discharged' AND billed=0").fetchone()["c"]
    pending_opd = con.execute("SELECT COUNT(*) c FROM appointments WHERE status='completed'").fetchone()["c"]
    totals = con.execute("SELECT COALESCE(SUM(total),0) t, COALESCE(SUM(payer_share),0) payer, COALESCE(SUM(patient_share),0) pat, "
                         "(SELECT COALESCE(SUM(amount),0) FROM payments) collected FROM claims").fetchone()
    con.close()
    return render_template("billing.html", claims=claims, pending=pending_adm + pending_opd, totals=totals, methods=PAY_METHODS)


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
    d = date.fromisoformat(dob)
    t = date.today()
    return t.year - d.year - ((t.month, t.day) < (d.month, d.day))


def bill_detail(con, cid):
    c = con.execute("SELECT * FROM claims WHERE id=?", (cid,)).fetchone()
    if not c:
        return None
    p = con.execute("SELECT * FROM patients WHERE id=?", (c["patient_id"],)).fetchone()
    lines = [dict(r, line_total=r["qty"] * r["amount"]) for r in
             con.execute("SELECT * FROM charges WHERE claim_id=? ORDER BY id", (cid,))]
    pays = con.execute("SELECT * FROM payments WHERE claim_id=? ORDER BY id", (cid,)).fetchall()
    paid = sum(x["amount"] for x in pays)
    source = None
    if lines:
        first = lines[0]
        if first["source"] == "admission":
            source = con.execute("SELECT a.*, b.label bed, w.name ward FROM admissions a JOIN beds b ON b.id=a.bed_id "
                                 "JOIN wards w ON w.id=b.ward_id WHERE a.id=?", (first["source_id"],)).fetchone()
            source = dict(source, kind="Inpatient stay") if source else None
        else:
            source = con.execute("SELECT a.*, pr.name prov, pr.clinic, pr.room FROM appointments a "
                                 "JOIN providers pr ON pr.id=a.provider_id WHERE a.id=?", (first["source_id"],)).fetchone()
            source = dict(source, kind="Outpatient visit") if source else None
    balance = max(0, c["patient_share"] - paid)
    return {"c": c, "p": p, "lines": lines, "pays": pays, "paid": paid, "balance": balance, "source": source,
            "pct": round(c["payer_share"] / c["total"] * 100) if c["total"] else 0,
            "state": "Paid" if balance == 0 and c["patient_share"] > 0 else ("Part paid" if paid else "Unpaid")}


@app.route("/patients")
def patients():
    con = db.connect()
    q = (request.args.get("q") or "").strip()
    sql = ("SELECT p.*, (SELECT COUNT(*) FROM claims c WHERE c.patient_id=p.id) bills, "
           "(SELECT COALESCE(SUM(c.patient_share),0) FROM claims c WHERE c.patient_id=p.id) - "
           "(SELECT COALESCE(SUM(y.amount),0) FROM payments y WHERE y.patient_id=p.id) balance, "
           "(SELECT b.label FROM beds b WHERE b.patient_id=p.id) bed FROM patients p")
    args = ()
    if q:
        sql += " WHERE p.name LIKE ? OR p.mrn LIKE ? OR p.phone LIKE ?"
        args = (f"%{q}%",) * 3
    rows = con.execute(sql + " ORDER BY (bed IS NULL), p.name", args).fetchall()
    con.close()
    return render_template("patients.html", rows=rows, q=q)


@app.route("/patients/mrn/<mrn>")
def patient_by_mrn(mrn):
    con = db.connect()
    p = con.execute("SELECT id FROM patients WHERE mrn=?", (mrn,)).fetchone()
    con.close()
    return redirect(url_for("patient", pid=p["id"])) if p else redirect(url_for("patients", q=mrn))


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
    visits = con.execute("SELECT a.*, pr.name prov, pr.clinic FROM appointments a JOIN providers pr ON pr.id=a.provider_id "
                         "WHERE a.patient_id=? ORDER BY a.start DESC LIMIT 8", (pid,)).fetchall()
    msgs = con.execute("SELECT * FROM messages WHERE patient_id=? ORDER BY id DESC LIMIT 6", (pid,)).fetchall()
    con.close()
    totals = {"billed": sum(b["c"]["total"] for b in bills), "insurer": sum(b["c"]["payer_share"] for b in bills),
              "paid": sum(b["paid"] for b in bills), "balance": sum(b["balance"] for b in bills)}
    return render_template("patient.html", p=p, age=age(p["dob"]), stay=stay, bills=bills, pays=pays, visits=visits,
                           msgs=msgs, totals=totals, methods=PAY_METHODS)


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


@app.route("/messages")
def messages():
    con = db.connect()
    rows = con.execute("SELECT m.*, p.name pname, p.mrn FROM messages m JOIN patients p ON p.id=m.patient_id "
                       "ORDER BY m.id DESC LIMIT 60").fetchall()
    patients = con.execute("SELECT id, name, mrn FROM patients ORDER BY name").fetchall()
    con.close()
    return render_template("messages.html", rows=rows, patients=patients)


@app.post("/messages/inbound")
def inbound():
    con = db.connect()
    db.write(con, actor(), "INSERT INTO messages (patient_id, direction, kind, body, status, created_at) VALUES (?,?,?,?,?,?)",
             (int(request.form["patient_id"]), "in", "patient message", request.form["body"].strip(), "new", iso(now())))
    con.commit()
    con.close()
    flash("Message received. Run the messages agent to process it")
    return back("messages")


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
    con.close()
    return render_template("agents.html", perms=PERMISSIONS, last=last)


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


if __name__ == "__main__":
    app.run(debug=True)
