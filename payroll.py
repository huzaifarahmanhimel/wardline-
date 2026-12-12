"""Employee payroll: who earns what, a monthly draft built from the roster, a person's approval, and payslips.

The agent only prepares a draft from facts already in the system (the roster and leave). A person on the Admin role
approves it and records that the money was paid. Wardline never moves money and never changes a salary by itself.
"""
import json
import random
from datetime import date, datetime, timedelta

import db
from db import iso, log, now, raise_exception, write

DEFAULT_RULES = {"std_shifts": 22, "shift_hours": 8, "ot_mult": 1.5, "paid_leave": 2}

SCHEMA = """
CREATE TABLE IF NOT EXISTS pay_profiles (
    id INTEGER PRIMARY KEY, staff_id INTEGER, name TEXT, role TEXT, base INTEGER DEFAULT 0, allowance INTEGER DEFAULT 0,
    deduct INTEGER DEFAULT 0, active INTEGER DEFAULT 1, joined_on TEXT
);
CREATE TABLE IF NOT EXISTS pay_runs (
    id INTEGER PRIMARY KEY, month TEXT UNIQUE, status TEXT, total_net INTEGER DEFAULT 0, created_by TEXT, created_at TEXT,
    approved_by TEXT, approved_at TEXT, paid_by TEXT, paid_at TEXT
);
CREATE TABLE IF NOT EXISTS pay_lines (
    id INTEGER PRIMARY KEY, run_id INTEGER, profile_id INTEGER, name TEXT, role TEXT, base INTEGER, allowance INTEGER, shifts INTEGER,
    ot_hours REAL, ot_pay INTEGER, leave_days INTEGER, leave_cut INTEGER, deduct INTEGER, gross INTEGER, net INTEGER
);
"""


def ensure(con):
    con.executescript(SCHEMA)


def rules(con):
    row = con.execute("SELECT value FROM settings WHERE key='pay_rules'").fetchone()
    r = dict(DEFAULT_RULES)
    if row:
        try:
            r.update({k: float(v) if k == "ot_mult" else int(v) for k, v in json.loads(row["value"]).items() if k in r})
        except (ValueError, TypeError):
            pass
    return r


def save_rules(con, actor, std, hours, mult, leave):
    new = {"std_shifts": max(1, min(31, std)), "shift_hours": max(1, min(24, hours)), "ot_mult": max(1.0, min(3.0, mult)), "paid_leave": max(0, min(10, leave))}
    con.execute("DELETE FROM settings WHERE key='pay_rules'")
    write(con, actor, "INSERT INTO settings (key, value) VALUES ('pay_rules', ?)", (json.dumps(new),))
    log(con, actor, "changed pay rules", "settings", None, json.dumps(new))


def month_bounds(month):
    y, m = int(month[:4]), int(month[5:7])
    start = date(y, m, 1)
    end = (date(y + (m == 12), m % 12 + 1, 1)) - timedelta(days=1)
    return start, end


def line_for(con, p, month, R):
    start, end = month_bounds(month)
    s, e = start.isoformat(), end.isoformat()
    shifts = leave = 0
    if p["staff_id"]:
        shifts = con.execute("SELECT COUNT(*) FROM shifts WHERE staff_id=? AND day BETWEEN ? AND ?", (p["staff_id"], s, e)).fetchone()[0]
        leave = con.execute("SELECT COUNT(*) FROM leave WHERE staff_id=? AND day BETWEEN ? AND ?", (p["staff_id"], s, e)).fetchone()[0]
    ot_hours = max(0, shifts - R["std_shifts"]) * R["shift_hours"]
    hourly = p["base"] / (R["std_shifts"] * R["shift_hours"])
    ot_pay = round(ot_hours * hourly * R["ot_mult"])
    unpaid = max(0, leave - R["paid_leave"])
    cut = round(p["base"] / 30 * unpaid)
    gross = p["base"] + p["allowance"] + ot_pay
    return {"profile_id": p["id"], "name": p["name"], "role": p["role"], "base": p["base"], "allowance": p["allowance"], "shifts": shifts,
            "ot_hours": ot_hours, "ot_pay": ot_pay, "leave_days": leave, "leave_cut": cut, "deduct": p["deduct"], "gross": gross,
            "net": max(0, gross - cut - p["deduct"])}


def prepare(con, actor, month):
    """Build (or rebuild) the draft for a month. A run that is already approved or paid is never touched."""
    ensure(con)
    run = con.execute("SELECT * FROM pay_runs WHERE month=?", (month,)).fetchone()
    if run and run["status"] != "draft":
        return None
    R = rules(con)
    if run:
        rid = run["id"]
        write(con, actor, "DELETE FROM pay_lines WHERE run_id=?", (rid,))
    else:
        rid = write(con, actor, "INSERT INTO pay_runs (month, status, created_by, created_at) VALUES (?,?,?,?)", (month, "draft", actor, iso(now()))).lastrowid
    total = 0
    for p in con.execute("SELECT * FROM pay_profiles WHERE active=1 ORDER BY role, name").fetchall():
        L = line_for(con, p, month, R)
        write(con, actor, "INSERT INTO pay_lines (run_id, profile_id, name, role, base, allowance, shifts, ot_hours, ot_pay, leave_days, leave_cut, deduct, gross, net) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (rid, L["profile_id"], L["name"], L["role"], L["base"], L["allowance"], L["shifts"], L["ot_hours"], L["ot_pay"], L["leave_days"], L["leave_cut"],
               L["deduct"], L["gross"], L["net"]))
        total += L["net"]
    write(con, actor, "UPDATE pay_runs SET total_net=? WHERE id=?", (total, rid))
    log(con, actor, "prepared payroll", "pay_runs", rid, f"{month}: draft, {total:,} net")
    return rid


def approve(con, actor, rid):
    r = con.execute("SELECT * FROM pay_runs WHERE id=?", (rid,)).fetchone()
    if not r or r["status"] != "draft":
        return False
    write(con, actor, "UPDATE pay_runs SET status='approved', approved_by=?, approved_at=? WHERE id=?", (actor, iso(now()), rid))
    log(con, actor, "approved payroll", "pay_runs", rid, f"{r['month']}: {r['total_net']:,}")
    return True


def mark_paid(con, actor, rid):
    """A person records that they paid the salaries by their own bank or cash process. Wardline moves no money."""
    r = con.execute("SELECT * FROM pay_runs WHERE id=?", (rid,)).fetchone()
    if not r or r["status"] != "approved":
        return False
    write(con, actor, "UPDATE pay_runs SET status='paid', paid_by=?, paid_at=? WHERE id=?", (actor, iso(now()), rid))
    log(con, actor, "recorded payroll paid", "pay_runs", rid, r["month"])
    return True


def save_profile(con, actor, pid, base, allowance, deduct):
    p = con.execute("SELECT * FROM pay_profiles WHERE id=?", (pid,)).fetchone()
    if not p:
        return False
    base, allowance, deduct = max(0, min(5_000_000, base)), max(0, min(2_000_000, allowance)), max(0, min(2_000_000, deduct))
    write(con, actor, "UPDATE pay_profiles SET base=?, allowance=?, deduct=? WHERE id=?", (base, allowance, deduct, pid))
    log(con, actor, "changed pay", "pay_profiles", pid, f"{p['name']}: base {p['base']:,} to {base:,}, allowance {p['allowance']:,} to {allowance:,}, deductions {p['deduct']:,} to {deduct:,}")
    return True


def add_employee(con, actor, name, role, base, allowance, deduct):
    name = " ".join((name or "").split())[:60]
    if not name or base <= 0:
        return None
    cur = write(con, actor, "INSERT INTO pay_profiles (staff_id, name, role, base, allowance, deduct, active, joined_on) VALUES (NULL,?,?,?,?,?,1,?)",
                (name, (role or "Staff").strip()[:40], base, max(0, allowance), max(0, deduct), date.today().isoformat()))
    log(con, actor, "added employee", "pay_profiles", cur.lastrowid, f"{name}, {role}")
    return cur.lastrowid


def toggle(con, actor, pid):
    p = con.execute("SELECT * FROM pay_profiles WHERE id=?", (pid,)).fetchone()
    if not p:
        return None
    write(con, actor, "UPDATE pay_profiles SET active=? WHERE id=?", (0 if p["active"] else 1, pid))
    log(con, actor, "left payroll" if p["active"] else "back on payroll", "pay_profiles", pid, p["name"])
    return not p["active"]


def last_month(today=None):
    t = today or date.today()
    first = t.replace(day=1)
    return (first - timedelta(days=1)).strftime("%Y-%m")


def summary(con):
    ensure(con)
    prof = con.execute("SELECT COUNT(*) n, COALESCE(SUM(base+allowance),0) t FROM pay_profiles WHERE active=1").fetchone()
    last = con.execute("SELECT * FROM pay_runs ORDER BY month DESC LIMIT 1").fetchone()
    return {"employees": prof["n"], "monthly": prof["t"], "last": dict(last) if last else None}


def check(con):
    """Agent run: on or after the 1st, prepare last month's draft if none exists, and ask a person to approve it."""
    ensure(con)
    month = last_month()
    if con.execute("SELECT 1 FROM pay_runs WHERE month=?", (month,)).fetchone() or not con.execute("SELECT 1 FROM pay_profiles").fetchone():
        return "No payroll draft needed"
    rid = prepare(con, "payroll", month)
    run = con.execute("SELECT * FROM pay_runs WHERE id=?", (rid,)).fetchone()
    n = con.execute("SELECT COUNT(*) FROM pay_lines WHERE run_id=?", (rid,)).fetchone()[0]
    label = datetime.strptime(month, "%Y-%m").strftime("%B %Y")
    raise_exception(con, "payroll", "payroll_approval", f"Approve payroll for {label}: ৳{run['total_net']:,}",
                    f"Draft for {n} employees, built from the roster and leave. Review it on the Payroll page. Approving does not pay anyone. "
                    "Salaries are paid by a person outside Wardline, then marked paid here.", {"type": "payroll", "run_id": rid})
    return f"Prepared the {label} draft for {n} employees, waiting for approval"


# ------------------------------------------------------------------ demo data

def seed_demo(con):
    """Demo salaries for the nurses already in the roster, a few other staff, and past shifts so a month has real overtime."""
    ensure(con)
    if con.execute("SELECT COUNT(*) FROM pay_profiles").fetchone()[0]:
        return
    pay = {"Senior nurse": (36000, 5000), "Staff nurse": (26000, 3000)}
    for s in con.execute("SELECT * FROM staff ORDER BY id").fetchall():
        b, a = pay.get(s["role"], (24000, 2000))
        con.execute("INSERT INTO pay_profiles (staff_id, name, role, base, allowance, deduct, active, joined_on) VALUES (?,?,?,?,?,?,1,?)",
                    (s["id"], s["name"], s["role"], b, a, round(b * 0.05), "2024-01-01"))
    others = [("Nusrat Jahan", "Receptionist", 18000, 2000), ("Rafiq Mia", "Receptionist", 18000, 2000), ("Dr. Anika Rahman", "Pharmacist", 45000, 4000),
              ("Tanvir Hasan", "Lab technician", 30000, 3000), ("Moni Begum", "Ward attendant", 15000, 1500), ("Kabir Sheikh", "Ward attendant", 15000, 1500),
              ("Salma Khatun", "Ward attendant", 15000, 1500)]
    try:
        drivers = [(r["driver"], "Ambulance driver", 20000, 2500) for r in con.execute("SELECT driver FROM ambulances WHERE driver IS NOT NULL")]
    except Exception:
        drivers = []
    for n, r, b, a in others + drivers:
        con.execute("INSERT INTO pay_profiles (staff_id, name, role, base, allowance, deduct, active, joined_on) VALUES (NULL,?,?,?,?,?,1,?)",
                    (n, r, b, a, round(b * 0.05), "2024-06-01"))
    # history: nurses worked 19 to 27 shifts a month, so some have overtime. Stops 9 days ago so it never touches the live roster.
    rng = random.Random(7)
    today = date.today()
    wards = {r["id"] for r in con.execute("SELECT id FROM wards")}
    first, last = today - timedelta(days=75), today - timedelta(days=9)
    for s in con.execute("SELECT * FROM staff").fetchall():
        target = rng.choice([20, 21, 22, 22, 23, 24, 25, 26, 27])
        d, days = first, []
        while d <= last:
            days.append(d)
            d += timedelta(days=1)
        for d in days:
            if rng.random() < target / 30:
                con.execute("INSERT INTO shifts (staff_id, ward_id, day, kind) VALUES (?,?,?,?)",
                            (s["id"], s["ward_id"] if s["ward_id"] in wards else None, d.isoformat(), rng.choice(["morning", "evening", "night"])))
