"""Local SQLite database: schema, seed data and permission-guarded writes.

Everything lives in one file (wardline.db). No external APIs are used.
"""
import json
import random
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import os

# On Vercel the code folder is read-only, so the demo database lives in /tmp.
# It resets whenever Vercel recycles the server. Use a hosted database for real data.
ON_VERCEL = bool(os.environ.get("VERCEL"))
DB_PATH = Path(os.environ.get("WARDLINE_DB") or ("/tmp/wardline.db" if ON_VERCEL else Path(__file__).with_name("wardline.db")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS patients (
    id INTEGER PRIMARY KEY, mrn TEXT UNIQUE, name TEXT, dob TEXT, phone TEXT,
    payer TEXT, policy_no TEXT, coverage_status TEXT, coverage_pct INTEGER
);
CREATE TABLE IF NOT EXISTS providers (
    id INTEGER PRIMARY KEY, name TEXT, clinic TEXT, room TEXT
);
CREATE TABLE IF NOT EXISTS slots (
    id INTEGER PRIMARY KEY, provider_id INTEGER, start TEXT, status TEXT DEFAULT 'free'
);
CREATE TABLE IF NOT EXISTS appointments (
    id INTEGER PRIMARY KEY, patient_id INTEGER, provider_id INTEGER, slot_id INTEGER,
    start TEXT, status TEXT, note TEXT, reminded INTEGER DEFAULT 0, created_by TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS wards (
    id INTEGER PRIMARY KEY, code TEXT, name TEXT, nurse_ratio INTEGER, day_rate INTEGER
);
CREATE TABLE IF NOT EXISTS beds (
    id INTEGER PRIMARY KEY, ward_id INTEGER, label TEXT, status TEXT, patient_id INTEGER
);
CREATE TABLE IF NOT EXISTS admissions (
    id INTEGER PRIMARY KEY, patient_id INTEGER, bed_id INTEGER, admitted_at TEXT,
    expected_discharge TEXT, discharged_at TEXT, status TEXT, billed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS bed_requests (
    id INTEGER PRIMARY KEY, patient_id INTEGER, ward_id INTEGER, source TEXT,
    priority TEXT, status TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS staff (
    id INTEGER PRIMARY KEY, name TEXT, role TEXT, ward_id INTEGER, max_shifts INTEGER
);
CREATE TABLE IF NOT EXISTS leave (
    id INTEGER PRIMARY KEY, staff_id INTEGER, day TEXT
);
CREATE TABLE IF NOT EXISTS shifts (
    id INTEGER PRIMARY KEY, staff_id INTEGER, ward_id INTEGER, day TEXT, kind TEXT
);
CREATE TABLE IF NOT EXISTS inventory (
    id INTEGER PRIMARY KEY, item TEXT, category TEXT, unit TEXT, on_hand INTEGER,
    reorder_level INTEGER, reorder_qty INTEGER, unit_cost INTEGER, controlled INTEGER DEFAULT 0, supplier TEXT
);
CREATE TABLE IF NOT EXISTS purchase_orders (
    id INTEGER PRIMARY KEY, item_id INTEGER, qty INTEGER, total INTEGER, status TEXT,
    created_by TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS charges (
    id INTEGER PRIMARY KEY, patient_id INTEGER, source TEXT, source_id INTEGER,
    code TEXT, description TEXT, qty INTEGER, amount INTEGER, claim_id INTEGER
);
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY, patient_id INTEGER, payer TEXT, total INTEGER,
    payer_share INTEGER, patient_share INTEGER, status TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS patient_items (
    id INTEGER PRIMARY KEY, patient_id INTEGER, item_id INTEGER, name TEXT, category TEXT, unit TEXT, qty INTEGER,
    price INTEGER, admission_id INTEGER, issued_by TEXT, issued_at TEXT, claim_id INTEGER
);
CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY, scope TEXT, trigger TEXT, item_id INTEGER, qty INTEGER
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY, claim_id INTEGER, patient_id INTEGER, amount INTEGER, method TEXT,
    reference TEXT, received_by TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, patient_id INTEGER, direction TEXT, kind TEXT, body TEXT,
    status TEXT, send_at TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS exceptions (
    id INTEGER PRIMARY KEY, agent TEXT, kind TEXT, summary TEXT, detail TEXT,
    action TEXT, status TEXT DEFAULT 'open', created_at TEXT, resolved_by TEXT, resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS serial_alerts (
    id INTEGER PRIMARY KEY, appointment_id INTEGER, stage TEXT, sent_at TEXT, UNIQUE(appointment_id, stage)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY, ts TEXT, actor TEXT, action TEXT, entity TEXT, entity_id INTEGER, detail TEXT
);
"""

# Which tables each agent may write to. Anything else is refused and logged.
# No agent can touch clinical records; there are none in this database by design.
PERMISSIONS = {
    "scheduling": {"slots", "appointments", "messages", "exceptions", "audit_log"},
    "beds": {"beds", "bed_requests", "admissions", "exceptions", "audit_log"},
    "staffing": {"shifts", "exceptions", "audit_log"},
    "inventory": {"purchase_orders", "exceptions", "audit_log"},
    "billing": {"charges", "claims", "admissions", "appointments", "patient_items", "inventory", "exceptions", "audit_log"},
    "comms": {"messages", "exceptions", "audit_log", "chat_sessions", "patients", "serial_alerts", "amb_requests"},  # patients: chatbot registration only
    "ambulance": {"ambulances", "amb_requests", "exceptions", "audit_log"},
    "followup": {"rx_events", "fu_visits", "rx", "messages", "exceptions", "audit_log"},
    "party": {"agreement_sigs", "agreements", "audit_log"},              # the other side of an agreement, signing from their link
    "chief": {"exceptions", "audit_log"},                                  # runs other agents; writes only its log and conflicts
    "payroll": {"pay_runs", "pay_lines", "exceptions", "audit_log"},     # drafts only: a person approves and records payment
    "agreements": {"agreements", "exceptions", "audit_log"},             # can flag and mark expired; can never sign or edit a text
    "surge": {"surge_alerts", "surge_replies", "doctor_links", "daily_load", "weather_days", "settings", "exceptions", "audit_log"},
    "staff": None,  # humans: unrestricted on admin tables
}

_WRITE_RE = re.compile(r"^\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(\w+)", re.I)


class PermissionDenied(Exception):
    pass


def now():
    return datetime.now().replace(microsecond=0)


def iso(dt):
    return dt.isoformat(sep=" ", timespec="minutes") if isinstance(dt, datetime) else dt.isoformat()


def connect():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def write(con, actor, sql, params=()):
    """Run an INSERT/UPDATE/DELETE as `actor`, enforcing the permission map."""
    m = _WRITE_RE.match(sql)
    if not m:
        raise ValueError("write() only accepts INSERT, UPDATE or DELETE")
    table = m.group(1).lower()
    # people sign in as "staff:<name>" and may write to any admin table; agents only to their own
    allowed = None if actor == "staff" or actor.startswith("staff:") else PERMISSIONS.get("party" if actor.startswith("party:") else actor, set())
    if allowed is not None and table not in allowed:
        con.execute(
            "INSERT INTO audit_log (ts, actor, action, entity, detail) VALUES (?,?,?,?,?)",
            (iso(now()), actor, "blocked", table, f"Write to {table} refused by permission map"),
        )
        raise PermissionDenied(f"{actor} may not write to {table}")
    return con.execute(sql, params)


def log(con, actor, action, entity, entity_id=None, detail=""):
    write(con, actor, "INSERT INTO audit_log (ts, actor, action, entity, entity_id, detail) VALUES (?,?,?,?,?,?)",
          (iso(now()), actor, action, entity, entity_id, detail))


def raise_exception(con, agent, kind, summary, detail="", action=None):
    """Queue something for a human. Skips duplicates that are still open."""
    dup = con.execute("SELECT id FROM exceptions WHERE status='open' AND kind=? AND summary=?",
                      (kind, summary)).fetchone()
    if dup:
        return dup["id"]
    cur = write(con, agent,
                "INSERT INTO exceptions (agent, kind, summary, detail, action, created_at) VALUES (?,?,?,?,?,?)",
                (agent, kind, summary, detail, json.dumps(action or {}), iso(now())))
    log(con, agent, "escalated", "exceptions", cur.lastrowid, summary)
    return cur.lastrowid


# ---------------------------------------------------------------- seed data

FIRST = ["Nusrat", "Tanvir", "Farzana", "Rakib", "Sadia", "Imran", "Mehjabin", "Arif", "Shirin", "Kamal",
         "Lamia", "Fahim", "Rumana", "Sabbir", "Tasnim", "Jahid", "Afroza", "Nayeem", "Rehana", "Shakil",
         "Mitu", "Habib", "Sumaiya", "Ovi", "Parvin", "Rasel", "Anika", "Mahmud", "Ishrat", "Zahid"]
LAST = ["Rahman", "Hossain", "Akter", "Islam", "Chowdhury", "Ahmed", "Karim", "Sultana", "Haque", "Sarker",
        "Begum", "Uddin", "Mia", "Khan", "Das", "Roy", "Siddique", "Alam"]
PAYERS = ["Green Delta Health", "MetLife Bangladesh", "Pragati Life", "Self-pay"]



# Product and service catalogue, priced in taka per issue unit.
# (name, category, unit, on_hand, reorder_level, reorder_qty, unit_cost, patient_price, controlled, supplier)
# on_hand None = a service (test or procedure) that is billed but not stocked. patient_price None = ward stock, not billed.
CATALOG = [
    # medicines
    ("Paracetamol 500 mg tablet", "Medicine", "tablet", 2400, 800, 3000, 1, 2, 0, "Beximco Pharma"),
    ("Paracetamol 1 g IV infusion", "Medicine", "bottle", 120, 60, 200, 120, 165, 0, "Square Pharma"),
    ("Omeprazole 20 mg capsule", "Medicine", "capsule", 1500, 500, 2000, 4, 6, 0, "Square Pharma"),
    ("Esomeprazole 40 mg injection", "Medicine", "vial", 160, 80, 200, 90, 125, 0, "Incepta"),
    ("Ceftriaxone 1 g injection", "Medicine", "vial", 140, 150, 300, 180, 240, 0, "Beximco Pharma"),
    ("Metronidazole 500 mg IV infusion", "Medicine", "bottle", 180, 80, 240, 70, 95, 0, "Opsonin Pharma"),
    ("Amoxicillin 500 mg capsule", "Medicine", "capsule", 900, 300, 1200, 6, 8, 0, "ACI"),
    ("Azithromycin 500 mg tablet", "Medicine", "tablet", 400, 150, 500, 30, 40, 0, "Square Pharma"),
    ("Ondansetron 8 mg injection", "Medicine", "ampoule", 260, 100, 300, 25, 35, 0, "Incepta"),
    ("Ketorolac 30 mg injection", "Medicine", "ampoule", 220, 100, 300, 22, 30, 0, "Renata"),
    ("Diclofenac 75 mg injection", "Medicine", "ampoule", 300, 100, 300, 12, 18, 0, "Healthcare Pharma"),
    ("Hydrocortisone 100 mg injection", "Medicine", "vial", 90, 40, 120, 75, 100, 0, "Popular Pharma"),
    ("Insulin regular 10 ml vial", "Medicine", "vial", 35, 20, 60, 380, 480, 0, "Novo Nordisk BD"),
    ("Salbutamol nebuliser solution", "Medicine", "nebule", 420, 150, 500, 18, 25, 0, "Square Pharma"),
    ("Morphine 10 mg injection", "Medicine", "ampoule", 22, 30, 60, 95, 130, 1, "Essential Drugs Co"),
    ("Tetanus toxoid vaccine", "Medicine", "dose", 80, 30, 100, 45, 60, 0, "Incepta Vaccine"),
    ("Oral rehydration salt sachet", "Medicine", "sachet", 1200, 400, 1500, 5, 6, 0, "SMC"),
    # IV fluids and saline
    ("Normal saline 0.9% 500 ml", "IV fluid", "bag", 380, 200, 500, 85, 110, 0, "Opsonin Pharma"),
    ("Normal saline 0.9% 1000 ml", "IV fluid", "bag", 260, 150, 400, 110, 145, 0, "Opsonin Pharma"),
    ("Dextrose 5% 500 ml", "IV fluid", "bag", 210, 120, 300, 80, 105, 0, "Libra Infusions"),
    ("Dextrose saline (DNS) 500 ml", "IV fluid", "bag", 240, 120, 300, 85, 110, 0, "Libra Infusions"),
    ("Hartmann's solution 500 ml", "IV fluid", "bag", 190, 100, 300, 95, 125, 0, "Beximco Infusions"),
    ("Cholera saline 1000 ml", "IV fluid", "bag", 140, 80, 200, 120, 160, 0, "Orion Infusion"),
    ("Paediatric saline 0.45% 500 ml", "IV fluid", "bag", 110, 60, 150, 90, 120, 0, "Orion Infusion"),
    ("Dextrose 25% 25 ml ampoule", "IV fluid", "ampoule", 200, 80, 200, 20, 28, 0, "Opsonin Pharma"),
    # consumables
    ("IV cannula 18G", "Consumable", "piece", 140, 80, 300, 45, 60, 0, "MedSupply BD"),
    ("IV cannula 20G", "Consumable", "piece", 160, 120, 400, 45, 60, 0, "MedSupply BD"),
    ("IV cannula 22G (paediatric)", "Consumable", "piece", 90, 60, 200, 48, 65, 0, "MedSupply BD"),
    ("IV infusion set", "Consumable", "piece", 300, 150, 500, 25, 35, 0, "MedSupply BD"),
    ("Syringe 3 ml", "Consumable", "piece", 900, 300, 1000, 5, 7, 0, "MedSupply BD"),
    ("Syringe 5 ml", "Consumable", "piece", 850, 300, 1000, 6, 8, 0, "MedSupply BD"),
    ("Syringe 10 ml", "Consumable", "piece", 500, 200, 800, 8, 11, 0, "MedSupply BD"),
    ("Foley urinary catheter 16Fr", "Consumable", "piece", 60, 30, 100, 90, 120, 0, "MedSupply BD"),
    ("Urine collection bag", "Consumable", "piece", 80, 40, 120, 40, 55, 0, "MedSupply BD"),
    ("Gauze swabs (pack of 10)", "Consumable", "pack", 300, 120, 400, 25, 35, 0, "MedSupply BD"),
    ("Micropore tape", "Consumable", "roll", 120, 50, 150, 60, 80, 0, "3M Bangladesh"),
    ("Oxygen face mask", "Consumable", "piece", 70, 30, 100, 110, 150, 0, "MedSupply BD"),
    ("Nebuliser mask kit", "Consumable", "piece", 60, 30, 100, 120, 160, 0, "MedSupply BD"),
    ("Sterile surgical gloves (pair)", "Consumable", "pair", 600, 200, 800, 12, 18, 0, "MedSupply BD"),
    # tests and procedures (not stocked)
    ("Complete blood count (CBC)", "Test", "test", None, None, None, None, 400, 0, None),
    ("Random blood sugar", "Test", "test", None, None, None, None, 150, 0, None),
    ("Serum electrolytes", "Test", "test", None, None, None, None, 900, 0, None),
    ("Dengue NS1 antigen", "Test", "test", None, None, None, None, 500, 0, None),
    ("Chest X-ray", "Test", "film", None, None, None, None, 600, 0, None),
    ("ECG", "Test", "test", None, None, None, None, 300, 0, None),
    ("Ultrasound, whole abdomen", "Test", "scan", None, None, None, None, 1500, 0, None),
    ("Oxygen therapy", "Procedure", "hour", None, None, None, None, 120, 0, None),
    ("Nebulisation session", "Procedure", "session", None, None, None, None, 100, 0, None),
    ("Wound dressing", "Procedure", "dressing", None, None, None, None, 200, 0, None),
    # ward stock, used but not charged to patients
    ("Nitrile gloves, M", "PPE", "box of 100", 34, 40, 120, 650, None, 0, "MedSupply BD"),
    ("Surgical masks", "PPE", "box of 50", 210, 80, 200, 300, None, 0, "MedSupply BD"),
    ("N95 respirators", "PPE", "box of 20", 18, 25, 60, 2400, None, 0, "SafeAir Ltd"),
    ("Isolation gowns", "PPE", "pack of 10", 41, 30, 80, 900, None, 0, "MedSupply BD"),
    ("Bed linen set", "Linen", "set", 96, 60, 80, 1100, None, 0, "Dhaka Textiles"),
]

# What each kind of stay typically uses, for demo data: (item name, min qty, max qty)
USAGE = {
    "A": [("Normal saline 0.9% 500 ml", 2, 6), ("IV cannula 20G", 1, 2), ("IV infusion set", 1, 3), ("Ceftriaxone 1 g injection", 2, 8),
          ("Paracetamol 500 mg tablet", 6, 18), ("Omeprazole 20 mg capsule", 4, 10), ("Complete blood count (CBC)", 1, 2),
          ("Dengue NS1 antigen", 0, 1), ("Dextrose saline (DNS) 500 ml", 0, 3), ("Syringe 5 ml", 2, 8)],
    "B": [("Hartmann's solution 500 ml", 2, 5), ("IV cannula 18G", 1, 2), ("IV infusion set", 1, 3), ("Metronidazole 500 mg IV infusion", 2, 6),
          ("Ketorolac 30 mg injection", 2, 6), ("Wound dressing", 1, 3), ("Gauze swabs (pack of 10)", 2, 5), ("Ultrasound, whole abdomen", 0, 1),
          ("Foley urinary catheter 16Fr", 0, 1), ("Sterile surgical gloves (pair)", 2, 6)],
    "C": [("Paediatric saline 0.45% 500 ml", 1, 4), ("IV cannula 22G (paediatric)", 1, 2), ("Oral rehydration salt sachet", 2, 8),
          ("Salbutamol nebuliser solution", 0, 6), ("Nebulisation session", 0, 6), ("Paracetamol 500 mg tablet", 2, 8),
          ("Random blood sugar", 0, 1), ("Syringe 3 ml", 2, 6)],
    "D": [("Normal saline 0.9% 1000 ml", 2, 6), ("Oxygen therapy", 6, 36), ("ECG", 1, 3), ("Serum electrolytes", 1, 2),
          ("Insulin regular 10 ml vial", 0, 1), ("Esomeprazole 40 mg injection", 2, 6), ("Hydrocortisone 100 mg injection", 0, 4),
          ("Morphine 10 mg injection", 0, 3), ("Oxygen face mask", 1, 1), ("Syringe 10 ml", 3, 10), ("Chest X-ray", 0, 1)],
    "OPD": [("ECG", 0, 1), ("Complete blood count (CBC)", 0, 1), ("Chest X-ray", 0, 1), ("Tetanus toxoid vaccine", 0, 1),
            ("Wound dressing", 0, 1), ("Random blood sugar", 0, 1)],
}


# Package billing: what each ward or clinic charges automatically.
# scope "ward:A" or "clinic:Cardiology"; trigger "admission" (once), "daily" (every bed day) or "visit" (each completed visit).
# Medicines are not in packages: a clinician decides those, and staff add them as extras.
PACKAGES = {
    ("ward:A", "admission"): [("IV cannula 20G", 1), ("IV infusion set", 1), ("Complete blood count (CBC)", 1), ("Random blood sugar", 1)],
    ("ward:A", "daily"): [("Normal saline 0.9% 500 ml", 2), ("Syringe 5 ml", 2)],
    ("ward:B", "admission"): [("IV cannula 18G", 1), ("IV infusion set", 1), ("Complete blood count (CBC)", 1), ("Sterile surgical gloves (pair)", 2)],
    ("ward:B", "daily"): [("Hartmann's solution 500 ml", 2), ("Wound dressing", 1), ("Gauze swabs (pack of 10)", 1), ("Syringe 5 ml", 2)],
    ("ward:C", "admission"): [("IV cannula 22G (paediatric)", 1), ("IV infusion set", 1), ("Random blood sugar", 1)],
    ("ward:C", "daily"): [("Paediatric saline 0.45% 500 ml", 1), ("Syringe 3 ml", 2)],
    ("ward:D", "admission"): [("IV cannula 18G", 1), ("IV infusion set", 2), ("ECG", 1), ("Serum electrolytes", 1), ("Oxygen face mask", 1)],
    ("ward:D", "daily"): [("Normal saline 0.9% 1000 ml", 2), ("Oxygen therapy", 12), ("Syringe 10 ml", 3)],
    ("clinic:Internal medicine", "visit"): [("Random blood sugar", 1)],
    ("clinic:Cardiology", "visit"): [("ECG", 1)],
    ("clinic:Obstetrics", "visit"): [("Ultrasound, whole abdomen", 1)],
    ("clinic:General surgery", "visit"): [("Wound dressing", 1)],
}


def ensure_packages(con):
    have = {r[1] for r in con.execute("PRAGMA table_info(patient_items)")}
    if "auto_key" not in have:
        con.execute("ALTER TABLE patient_items ADD COLUMN auto_key TEXT")
    if con.execute("SELECT COUNT(*) FROM packages").fetchone()[0]:
        return
    ids = {r["item"]: r["id"] for r in con.execute("SELECT id, item FROM inventory")}
    for (scope, trig), rows in PACKAGES.items():
        for name, qty in rows:
            con.execute("INSERT INTO packages (scope, trigger, item_id, qty) VALUES (?,?,?,?)", (scope, trig, ids[name], qty))


def ensure_beds(con):
    """Track when each bed last changed state, for cleaning timers. A trigger keeps it right on every update."""
    have = {r[1] for r in con.execute("PRAGMA table_info(beds)")}
    if "status_since" not in have:
        con.execute("ALTER TABLE beds ADD COLUMN status_since TEXT")
        con.execute("UPDATE beds SET status_since=?", (iso(now() - timedelta(minutes=45)),))
    con.execute("CREATE TRIGGER IF NOT EXISTS bed_status_since AFTER UPDATE OF status ON beds "
                "WHEN OLD.status IS NOT NEW.status BEGIN "
                "UPDATE beds SET status_since=strftime('%Y-%m-%d %H:%M', 'now', 'localtime') WHERE id=NEW.id; END")


def ensure_appointments(con, demo=False):
    """When each visit last changed status, so the waiting room can show how long people have waited."""
    have = {r[1] for r in con.execute("PRAGMA table_info(appointments)")}
    if "status_at" not in have:
        con.execute("ALTER TABLE appointments ADD COLUMN status_at TEXT")
        con.execute("UPDATE appointments SET status_at=start")
    con.execute("CREATE TRIGGER IF NOT EXISTS appt_status_at AFTER UPDATE OF status ON appointments "
                "WHEN OLD.status IS NOT NEW.status BEGIN "
                "UPDATE appointments SET status_at=strftime('%Y-%m-%d %H:%M', 'now', 'localtime') WHERE id=NEW.id; END")
    if demo:  # a few people already in the waiting room
        con.execute("UPDATE appointments SET status_at=? WHERE status='checked in'", (iso(now() - timedelta(minutes=41)),))
        rows = con.execute("SELECT id FROM appointments WHERE date(start)=? AND status='booked' ORDER BY start LIMIT 4",
                           (date.today().isoformat(),)).fetchall()
        for r, mins in zip(rows, (34, 18, 9, 3)):
            con.execute("UPDATE appointments SET status='checked in' WHERE id=?", (r["id"],))
            con.execute("UPDATE appointments SET status_at=? WHERE id=?", (iso(now() - timedelta(minutes=mins)), r["id"]))


def ensure_chat(con):
    """Chatbot conversations (web chat page and Telegram) and which channel each message used."""
    con.execute("CREATE TABLE IF NOT EXISTS chat_sessions (id INTEGER PRIMARY KEY, channel TEXT, ext_id TEXT, patient_id INTEGER, "
                "data TEXT, bot_paused INTEGER DEFAULT 0, updated_at TEXT, UNIQUE(channel, ext_id))")
    if "channel" not in {r[1] for r in con.execute("PRAGMA table_info(messages)")}:
        con.execute("ALTER TABLE messages ADD COLUMN channel TEXT DEFAULT 'sms'")


def ensure_booking_codes(con):
    """A short code for each online booking: the patient's link to their live status page."""
    if "code" not in {r[1] for r in con.execute("PRAGMA table_info(appointments)")}:
        con.execute("ALTER TABLE appointments ADD COLUMN code TEXT")


def ensure_ai_notes(con):
    """Advice the AI wrote for a queued item, shown apart from the rule-based detail."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(exceptions)")}
    if "ai_note" not in cols:
        con.execute("ALTER TABLE exceptions ADD COLUMN ai_note TEXT")


def ai_note(con, agent, exc_id, note):
    if exc_id and note:
        write(con, agent, "UPDATE exceptions SET ai_note=? WHERE id=?", (note, exc_id))


def ensure_stock_moves(con):
    """Every change to on_hand is recorded by a trigger, so usage rates and history need no extra code at each call site."""
    con.execute("CREATE TABLE IF NOT EXISTS stock_moves (id INTEGER PRIMARY KEY, item_id INTEGER, delta INTEGER, balance INTEGER, ts TEXT)")
    con.execute("CREATE TRIGGER IF NOT EXISTS stock_move AFTER UPDATE OF on_hand ON inventory "
                "WHEN OLD.on_hand IS NOT NEW.on_hand AND NEW.on_hand IS NOT NULL BEGIN "
                "INSERT INTO stock_moves (item_id, delta, balance, ts) VALUES (NEW.id, NEW.on_hand - OLD.on_hand, NEW.on_hand, "
                "strftime('%Y-%m-%d %H:%M', 'now', 'localtime')); END")
    if con.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0]:
        return
    # two weeks of past ward use, so days-left has something to work from on a fresh demo
    rng = random.Random(7)
    for it in con.execute("SELECT * FROM inventory WHERE on_hand IS NOT NULL").fetchall():
        daily = max(1, it["reorder_level"] / rng.uniform(5, 11))
        bal = it["on_hand"]
        rows = []
        for back in range(1, 15):
            for _ in range(rng.choice((1, 2))):
                use = max(1, round(daily / 1.5 * rng.uniform(0.5, 1.4)))
                ts = now() - timedelta(days=back, hours=rng.randint(0, 20))
                rows.append((it["id"], -use, ts))
        rows.sort(key=lambda r: r[2], reverse=True)
        for item_id, delta, ts in rows:  # walk back from today's balance
            con.execute("INSERT INTO stock_moves (item_id, delta, balance, ts) VALUES (?,?,?,?)", (item_id, delta, bal, iso(ts)))
            bal -= delta


def ensure_catalog(con):
    """Add patient prices to older databases and upsert every catalogue item by name."""
    have = {r[1] for r in con.execute("PRAGMA table_info(inventory)")}
    if "price" not in have:
        con.execute("ALTER TABLE inventory ADD COLUMN price INTEGER")
    have = {r[1] for r in con.execute("PRAGMA table_info(charges)")}
    if "category" not in have:
        con.execute("ALTER TABLE charges ADD COLUMN category TEXT")
    for (name, cat, unit, on_hand, rl, rq, cost, price, ctrl, sup) in CATALOG:
        row = con.execute("SELECT id FROM inventory WHERE item=?", (name,)).fetchone()
        if row:
            con.execute("UPDATE inventory SET category=?, unit=?, unit_cost=?, price=?, controlled=?, supplier=? WHERE id=?",
                        (cat, unit, cost, price, ctrl, sup, row["id"]))
        else:
            con.execute("INSERT INTO inventory (item, category, unit, on_hand, reorder_level, reorder_qty, unit_cost, price, controlled, supplier) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)", (name, cat, unit, on_hand, rl, rq, cost, price, ctrl, sup))


def seed_usage(con, rng):
    """Demo: what admitted, discharged and today's outpatients have already been given."""
    items = {r["item"]: r for r in con.execute("SELECT * FROM inventory WHERE price IS NOT NULL")}
    stays = con.execute("SELECT a.*, w.code FROM admissions a JOIN beds b ON b.id=a.bed_id JOIN wards w ON w.id=b.ward_id").fetchall()
    for a in stays:
        start = datetime.fromisoformat(a["admitted_at"])
        span = max(1, int(((datetime.fromisoformat(a["discharged_at"]) if a["discharged_at"] else now()) - start).total_seconds() // 3600))
        for name, lo, hi in USAGE[a["code"]]:
            if items[name]["category"] != "Medicine":
                continue  # fluids, consumables and tests come from the ward package automatically
            q = rng.randint(lo, hi)
            if q:
                it = items[name]
                con.execute("INSERT INTO patient_items (patient_id, item_id, name, category, unit, qty, price, admission_id, issued_by, issued_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?)", (a["patient_id"], it["id"], name, it["category"], it["unit"], q, it["price"],
                                                             a["id"], "staff:Ward nurse", iso(start + timedelta(hours=rng.randint(0, span)))))
    for ap in con.execute("SELECT * FROM appointments WHERE status='completed'").fetchall():
        for name, lo, hi in rng.sample(USAGE["OPD"], 2):
            q = rng.randint(lo, hi)
            if q:
                it = items[name]
                con.execute("INSERT INTO patient_items (patient_id, item_id, name, category, unit, qty, price, issued_by, issued_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?)", (ap["patient_id"], it["id"], name, it["category"], it["unit"], q, it["price"],
                                                           "staff:Front desk", ap["start"]))


FEMALE = {"Nusrat", "Farzana", "Sadia", "Mehjabin", "Shirin", "Lamia", "Rumana", "Tasnim", "Afroza", "Rehana",
          "Mitu", "Sumaiya", "Parvin", "Anika", "Ishrat"}
DISTRICTS = ["Dhaka", "Dhaka", "Dhaka", "Gazipur", "Narayanganj", "Chattogram", "Cumilla", "Mymensingh", "Sylhet",
             "Rajshahi", "Khulna", "Barishal", "Rangpur", "Bogura"]
DHAKA_AREAS = ["Dhanmondi", "Mirpur 10", "Mohammadpur", "Uttara Sector 7", "Banani", "Bashundhara R/A", "Old Dhaka", "Malibagh"]
RELATIONS = ["Mother", "Father", "Spouse", "Brother", "Sister", "Son", "Daughter"]
PATIENT_EXTRA = [("gender", "TEXT"), ("district", "TEXT"), ("address", "TEXT"), ("language", "TEXT"), ("channel", "TEXT"),
                 ("emergency_name", "TEXT"), ("emergency_relation", "TEXT"), ("emergency_phone", "TEXT"),
                 ("coverage_until", "TEXT"), ("registered_at", "TEXT"), ("admin_note", "TEXT")]


def ensure_patient_profile(con, rng=None):
    """Add the profile columns to older databases and fill demo values where they are empty."""
    rng = rng or random.Random(11)
    have = {r[1] for r in con.execute("PRAGMA table_info(patients)")}
    for col, typ in PATIENT_EXTRA:
        if col not in have:
            con.execute(f"ALTER TABLE patients ADD COLUMN {col} {typ}")
    today = date.today()
    for p in con.execute("SELECT * FROM patients WHERE registered_at IS NULL").fetchall():
        district = rng.choice(DISTRICTS)
        address = (f"House {rng.randint(2, 88)}, Road {rng.randint(1, 27)}, {rng.choice(DHAKA_AREAS)}, Dhaka"
                   if district == "Dhaka" else f"Ward {rng.randint(1, 30)}, {district} Sadar, {district}")
        if p["coverage_status"] == "active":
            until = (today + timedelta(days=rng.choice([9, 18, 27] + list(range(60, 420, 37))))).isoformat()
        elif p["coverage_status"] == "expired":
            until = (today - timedelta(days=rng.randint(5, 90))).isoformat()
        else:
            until = None
        has_contact = rng.random() > 0.12
        con.execute("UPDATE patients SET gender=?, district=?, address=?, language=?, channel=?, emergency_name=?, "
                    "emergency_relation=?, emergency_phone=?, coverage_until=?, registered_at=? WHERE id=?",
                    ("Female" if p["name"].split()[0] in FEMALE else "Male", district, address,
                     rng.choices(["Bangla", "English"], weights=[4, 1])[0], rng.choices(["SMS", "WhatsApp"], weights=[3, 2])[0],
                     f"{rng.choice(FIRST)} {p['name'].split()[-1]}" if has_contact else None,
                     rng.choice(RELATIONS) if has_contact else None,
                     f"01{rng.randint(3, 9)}{rng.randint(10000000, 99999999)}" if has_contact else None,
                     until, (today - timedelta(days=rng.randint(20, 1500))).isoformat(), p["id"]))


def seed(con, rng=None):
    rng = rng or random.Random(7)
    today = date.today()
    con.executescript(SCHEMA)

    # patients
    used = set()
    for i in range(60):
        while True:
            name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
            if name not in used:
                used.add(name)
                break
        payer = rng.choices(PAYERS, weights=[4, 3, 2, 2])[0]
        status = "none" if payer == "Self-pay" else rng.choices(["active", "expired"], weights=[9, 1])[0]
        pct = 0 if payer == "Self-pay" else rng.choice([70, 80, 90])
        dob = date(rng.randint(1950, 2018), rng.randint(1, 12), rng.randint(1, 28))
        con.execute("INSERT INTO patients (mrn, name, dob, phone, payer, policy_no, coverage_status, coverage_pct) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (f"{204100 + i * 7}", name, dob.isoformat(), f"01{rng.randint(3, 9)}{rng.randint(10000000, 99999999)}",
                     payer, "" if payer == "Self-pay" else f"P-{rng.randint(100000, 999999)}", status, pct))

    ensure_patient_profile(con)

    # outpatient providers and slots for 14 days, 09:00 to 17:00 every 20 min
    providers = [("Dr. Shahana Parvin", "Internal medicine", "OPD 2"),
                 ("Dr. Monirul Haque", "Orthopaedics", "OPD 5"),
                 ("Dr. Rubaiya Karim", "Paediatrics", "OPD 3"),
                 ("Dr. Ashraf Uddin", "Cardiology", "OPD 7"),
                 ("Dr. Tahmina Sultana", "Obstetrics", "OPD 4"),
                 ("Dr. Faisal Ahmed", "General surgery", "OPD 6")]
    for p in providers:
        con.execute("INSERT INTO providers (name, clinic, room) VALUES (?,?,?)", p)
    for pid in range(1, len(providers) + 1):
        for d in range(-6, 14):
            day = today + timedelta(days=d)
            t = datetime.combine(day, datetime.min.time()).replace(hour=9)
            while t.hour < 17:
                con.execute("INSERT INTO slots (provider_id, start) VALUES (?,?)", (pid, iso(t)))
                t += timedelta(minutes=20)

    # book past week (already seen and billed), today and tomorrow so the screens look lived in
    rows = con.execute("SELECT id, provider_id, start FROM slots WHERE date(start) <= date(?)",
                       ((today + timedelta(days=1)).isoformat(),)).fetchall()
    notes = ["Follow-up visit", "New patient", "Review test results", "Post-op check", "Annual review", ""]
    for s in rows:
        day = s["start"][:10]
        past = day < today.isoformat()
        busy = 0.35 + 0.08 * (date.fromisoformat(day).weekday() in (5, 6, 0))  # Sat to Mon busier
        if rng.random() < (busy + rng.uniform(-0.05, 0.1) if past else 0.45):
            pat = rng.randint(1, 60)
            status = "billed" if past else "booked"
            if day == today.isoformat() and s["start"][11:13] in ("09", "10"):
                status = rng.choice(["completed", "checked in", "booked"])
            con.execute("UPDATE slots SET status='booked' WHERE id=?", (s["id"],))
            con.execute("INSERT INTO appointments (patient_id, provider_id, slot_id, start, status, note, reminded, created_by, created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (pat, s["provider_id"], s["id"], s["start"], status, rng.choice(notes), int(past), "staff", iso(now())))

    # wards and beds
    wards = [("A", "General medicine", 6, 3500, 12), ("B", "Surgery", 5, 4500, 10),
             ("C", "Paediatrics", 4, 3000, 8), ("D", "High dependency", 2, 9000, 6)]
    for code, name, ratio, rate, n in wards:
        cur = con.execute("INSERT INTO wards (code, name, nurse_ratio, day_rate) VALUES (?,?,?,?)", (code, name, ratio, rate))
        for b in range(1, n + 1):
            con.execute("INSERT INTO beds (ward_id, label, status) VALUES (?,?,?)", (cur.lastrowid, f"{code}{b:02d}", "available"))

    # admit patients 1..26 into beds
    beds = con.execute("SELECT id FROM beds").fetchall()
    rng.shuffle(beds)
    pat = 1
    for b in beds[:26]:
        adm = now() - timedelta(days=rng.randint(0, 6), hours=rng.randint(0, 12))
        exp = today + timedelta(days=rng.choice([0, 0, 1, 1, 2, 3, 4]))
        con.execute("UPDATE beds SET status='occupied', patient_id=? WHERE id=?", (pat, b["id"]))
        con.execute("INSERT INTO admissions (patient_id, bed_id, admitted_at, expected_discharge, status) VALUES (?,?,?,?,?)",
                    (pat, b["id"], iso(adm), exp.isoformat(), "admitted"))
        pat += 1
    for b in beds[26:28]:
        con.execute("UPDATE beds SET status='cleaning' WHERE id=?", (b["id"],))
    con.execute("UPDATE beds SET status='blocked' WHERE id=?", (beds[28]["id"],))
    ensure_beds(con)
    for b, mins in zip(beds[26:28], (25, 140)):
        con.execute("UPDATE beds SET status_since=? WHERE id=?", (iso(now() - timedelta(minutes=mins)), b["id"]))

    # two discharged admissions waiting for billing
    for p in (27, 28):
        adm = now() - timedelta(days=4)
        con.execute("INSERT INTO admissions (patient_id, bed_id, admitted_at, expected_discharge, discharged_at, status) "
                    "VALUES (?,?,?,?,?,?)", (p, beds[26]["id"], iso(adm), today.isoformat(), iso(now() - timedelta(hours=5)), "discharged"))

    # pending bed requests
    for p, ward, src, pri in [(29, 1, "Emergency", "urgent"), (30, 2, "Emergency", "routine"),
                              (31, 4, "Ward B transfer", "urgent"), (32, 3, "Outpatient", "routine")]:
        con.execute("INSERT INTO bed_requests (patient_id, ward_id, source, priority, status, created_at) VALUES (?,?,?,?,?,?)",
                    (p, ward, src, pri, "waiting", iso(now() - timedelta(minutes=rng.randint(10, 90)))))

    # nursing staff
    counts = {1: 6, 2: 6, 3: 5, 4: 7}
    used_staff = set()
    for ward_id, n in counts.items():
        for _ in range(n):
            while True:
                name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
                if name not in used and name not in used_staff:
                    used_staff.add(name)
                    break
            role = rng.choices(["Staff nurse", "Senior nurse"], weights=[3, 1])[0]
            cur = con.execute("INSERT INTO staff (name, role, ward_id, max_shifts) VALUES (?,?,?,?)", (name, role, ward_id, 5))
            if rng.random() < 0.35:
                for d in rng.sample(range(7), rng.randint(1, 3)):
                    con.execute("INSERT INTO leave (staff_id, day) VALUES (?,?)", (cur.lastrowid, (today + timedelta(days=d)).isoformat()))

    # inventory: the full product and service catalogue, then what patients have already used
    ensure_catalog(con)
    ensure_stock_moves(con)
    ensure_ai_notes(con)
    ensure_appointments(con, demo=True)
    ensure_booking_codes(con)
    import surge
    surge.ensure(con)
    surge.seed_demo(con)
    import ambulance
    ambulance.ensure(con)
    ensure_chat(con)
    ensure_packages(con)
    seed_usage(con, rng)
    import followup
    followup.ensure(con)
    followup.seed_demo(con)
    import payroll, mou
    payroll.ensure(con)
    payroll.seed_demo(con)
    mou.ensure(con)
    mou.seed_demo(con, "Wardline General Hospital")

    # inbound patient messages waiting for the comms agent
    for p, body in [(40, "Can I move my appointment on Sunday to the afternoon?"),
                    (41, "I have had a fever since last night after the surgery, is that normal?"),
                    (42, "What documents do I need to bring for admission?"),
                    (43, "amar appointment ta kal bikale korte chai, possible?")]:
        con.execute("INSERT INTO messages (patient_id, direction, kind, body, status, created_at) VALUES (?,?,?,?,?,?)",
                    (p, "in", "patient message", body, "new", iso(now() - timedelta(minutes=rng.randint(5, 50)))))

    con.execute("INSERT INTO audit_log (ts, actor, action, entity, detail) VALUES (?,?,?,?,?)",
                (iso(now()), "system", "seeded", "database", "Demo data created"))
    con.commit()


def init(reset=False):
    if reset and DB_PATH.exists():
        DB_PATH.unlink()
    fresh = not DB_PATH.exists()
    con = connect()
    if fresh:
        seed(con)
    else:
        con.executescript(SCHEMA)  # adds any tables introduced since this database was made
        ensure_patient_profile(con)
        ensure_catalog(con)
        ensure_packages(con)
        ensure_beds(con)
        ensure_stock_moves(con)
        ensure_ai_notes(con)
        ensure_appointments(con)
        ensure_booking_codes(con)
        import surge
        surge.ensure(con)
        surge.seed_demo(con)
        import ambulance
        ambulance.ensure(con)
        ensure_chat(con)
        import followup
        followup.ensure(con)
        followup.seed_demo(con)
        import payroll, mou
        payroll.ensure(con)
        payroll.seed_demo(con)
        mou.ensure(con)
        mou.seed_demo(con, "Wardline General Hospital")
        con.commit()
    con.close()


if __name__ == "__main__":
    init(reset=True)
    print(f"Database created at {DB_PATH}")
