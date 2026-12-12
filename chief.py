"""Chief agent: looks at the hospital, decides which agents to run and in what order, runs them one by one,
and flags conflicts between them. It never approves, pays or signs, and the only things it writes are its own
audit lines and Needs-a-person items (PERMISSIONS["chief"])."""
from datetime import date, timedelta

import db

WHO = "chief"

# Groups shown in the middle column of the Chief agent page
GROUPS = [
    ("flow", "Patient flow", ["scheduling", "comms", "followup", "ambulance"]),
    ("care", "Beds and staff", ["surge", "beds", "staffing"]),
    ("money", "Supplies and money", ["inventory", "billing"]),
    ("admin", "Administration", ["payroll", "agreements"]),
]
GROUP_OF = {k: g for g, _, ks in GROUPS for k in ks}


def _one(con, sql, args=()):
    try:
        r = con.execute(sql, args).fetchone()
        return (r[0] if r else 0) or 0
    except Exception:
        return 0


def _ran_today(con, key):
    return _one(con, "SELECT COUNT(*) FROM audit_log WHERE actor=? AND ts >= ?", (key, date.today().isoformat())) > 0


def snapshot(con):
    t = date.today()
    week = [(t + timedelta(days=i)).isoformat() for i in range(7)]
    return {
        "beds_free": _one(con, "SELECT COUNT(*) FROM beds WHERE status='available'"),
        "beds_total": _one(con, "SELECT COUNT(*) FROM beds"),
        "waiting_bed": _one(con, "SELECT COUNT(*) FROM bed_requests WHERE status='waiting'"),
        "surge": _one(con, "SELECT COUNT(*) FROM surge_alerts WHERE status NOT IN ('closed','dismissed','resolved') AND session_day >= ?", (t.isoformat(),)),
        "amb_open": _one(con, "SELECT COUNT(*) FROM amb_requests WHERE status NOT IN ('closed','cancelled','arrived')"),
        "low_stock": _one(con, "SELECT COUNT(*) FROM inventory WHERE on_hand < reorder_level"),
        "inbox": _one(con, "SELECT COUNT(*) FROM messages WHERE direction='in' AND status='new'"),
        "roster_days": _one(con, f"SELECT COUNT(DISTINCT day) FROM shifts WHERE day IN ({','.join('?' * 7)})", week),
        "unbilled": _one(con, "SELECT COUNT(*) FROM admissions WHERE status='discharged' AND id NOT IN "
                              "(SELECT DISTINCT admission_id FROM patient_items WHERE claim_id IS NOT NULL AND admission_id IS NOT NULL)"),
        "visits_24h": _one(con, "SELECT COUNT(*) FROM appointments WHERE status='booked' AND reminded=0 AND start <= ?",
                           ((t + timedelta(days=1)).isoformat() + "T23:59",)),
        "open_exc": _one(con, "SELECT COUNT(*) FROM exceptions WHERE status='open'"),
    }


def plan(con, agents):
    """Ordered steps: (key, reason) to run, plus skipped ones with a reason. Rules decide; no AI needed."""
    s = snapshot(con)
    steps, skip = [], []

    def add(k, why):
        if k in agents and k not in [x["key"] for x in steps]:
            steps.append({"key": k, "why": why})

    if s["amb_open"]:
        add("ambulance", f"{s['amb_open']} ambulance request open, the most urgent thing in the building")
    if s["surge"]:
        add("surge", "Surge alert active, check it first so beds, staff and stock plan for it")
        add("beds", f"{s['beds_free']} beds free and {s['waiting_bed']} waiting, place patients before more arrive")
        add("staffing", "Busy wards need their shifts covered")
        add("inventory", "Stock runs down faster during a surge")
    else:
        add("surge", "Check for an early rise in patients")
    if s["waiting_bed"]:
        add("beds", f"{s['waiting_bed']} patients waiting for a bed, {s['beds_free']} free")
    add("scheduling", f"{s['visits_24h']} visits in the next day need reminders" if s["visits_24h"] else "Keep the visit book and reminders up to date")
    add("comms", f"{s['inbox']} new patient messages to answer or route" if s["inbox"] else "Send queued patient messages")
    add("followup", "Dose, refill, visit and payment reminders for patients at home")
    add("billing", f"{s['unbilled']} discharged stays to bill" if s["unbilled"] else "Turn finished stays into bills and claims")
    if s["low_stock"]:
        add("inventory", f"{s['low_stock']} supplies below reorder level")
    else:
        skip.append({"key": "inventory", "why": "All supplies above reorder level"})
    if s["roster_days"] < 7 or not _ran_today(con, "staffing"):
        add("staffing", "Next 7 days of shifts need building or checking" if s["roster_days"] < 7 else "Daily roster check")
    else:
        skip.append({"key": "staffing", "why": "Roster for the week already built today"})
    if not s["amb_open"]:
        skip.append({"key": "ambulance", "why": "No open ambulance request"})
    if date.today().day <= 7 or not _ran_today(con, "payroll"):
        add("payroll", "Check last month's payroll draft")
    else:
        skip.append({"key": "payroll", "why": "Monthly, already checked today"})
    if not _ran_today(con, "agreements"):
        add("agreements", "Daily check for agreements ending or waiting for a signature")
    else:
        skip.append({"key": "agreements", "why": "Already checked today"})

    run_keys = {x["key"] for x in steps}
    skip = [x for x in skip if x["key"] not in run_keys and x["key"] in agents]
    for k in agents:
        if k not in run_keys and k not in [x["key"] for x in skip]:
            skip.append({"key": k, "why": "Nothing for it to do right now"})
    return {"snapshot": s, "steps": steps, "skip": skip}


def run_step(con, agents, key, run_agent):
    """Run one agent and say what came of it. run_agent is app.run_agent (commits, catches PermissionDenied)."""
    before = _one(con, "SELECT COALESCE(MAX(id),0) FROM exceptions")
    line = run_agent(con, key)
    new = con.execute("SELECT id, summary FROM exceptions WHERE id > ? AND agent=? AND status='open'", (before, key)).fetchall()
    blocked = line.startswith("Blocked")
    msg = line.split(": ", 1)[1] if ": " in line else line
    return {"key": key, "status": "blocked" if blocked else ("flag" if new else "done"), "msg": msg,
            "flags": [r["summary"] for r in new][:3]}


def conflicts(con, by):
    """Look across agents for things that clash. Each one goes to Needs a person, never fixed silently."""
    out = []
    today = date.today().isoformat()
    rows = con.execute(
        "SELECT w.id, w.name, COUNT(b.id) occ FROM wards w JOIN beds b ON b.ward_id=w.id AND b.status='occupied' GROUP BY w.id").fetchall()
    for w in rows:
        nights = _one(con, "SELECT COUNT(*) FROM shifts WHERE ward_id=? AND day=? AND kind='night'", (w["id"], today))
        if w["occ"] and not nights:
            summary = f"{w['name']} has {w['occ']} patients in beds but no night nurse tonight"
            db.raise_exception(con, WHO, "chief_conflict", summary,
                               "Bed management placed patients here, but Staffing has nobody on the night shift. "
                               "Cover the shift or move patients before the evening handover.")
            out.append(summary)
    con.commit()
    return out


def log_run(con, by, steps, found):
    db.log(con, WHO, "ran agents", "agents", None,
           f"started by {by.replace('staff:', '')}: " + ", ".join(f"{s['key']} {s['status']}" for s in steps)
           + (f"; {len(found)} conflicts" if found else ""))
    con.commit()
