"""Agreements and MOUs: write one, sign it (the hospital, then the other side from a link), and watch the dates.

Only people sign. The hospital's signature is drawn or typed by a signed-in person on the Admin or Billing role, and the other party
signs from their own link. Agents never sign, never edit a signed text, and only warn when a date is near or a signature is missing.

This keeps a simple signature record (who, when, from where, and a fingerprint of the exact text). It is not a certified digital
signature, so have a lawyer review any text before it is relied on.
"""
import hashlib
import re
import secrets
from datetime import date, datetime, timedelta

import db
from db import iso, log, now, raise_exception, write

SCHEMA = """
CREATE TABLE IF NOT EXISTS agreements (
    id INTEGER PRIMARY KEY, code TEXT, title TEXT, kind TEXT, party TEXT, party_contact TEXT, body TEXT, start_on TEXT, end_on TEXT,
    status TEXT DEFAULT 'draft', token TEXT, created_by TEXT, created_at TEXT, warned_at TEXT
);
CREATE TABLE IF NOT EXISTS agreement_sigs (
    id INTEGER PRIMARY KEY, agreement_id INTEGER, side TEXT, name TEXT, title TEXT, method TEXT, sig TEXT, doc_hash TEXT, ts TEXT, ip TEXT
);
"""

KINDS = ["Supplier", "Insurance panel", "Referral partner", "Service", "Other"]

TEMPLATES = {
    "Supplier": ("Supply agreement", """This agreement is between {hospital} ("the Hospital") and {party} ("the Supplier"), for the period {start} to {end}.

1. Supply. The Supplier will supply the goods listed in the order form agreed in writing, to the Hospital's stores, at the prices agreed.
2. Quality. All medicines and supplies must be genuine, in date and stored as the manufacturer requires. The Hospital may return anything that is not.
3. Delivery. The Supplier will deliver within the time agreed for each order and tell the Hospital at once if it cannot.
4. Payment. The Hospital will pay valid invoices within 30 days of receiving the goods.
5. Ending. Either side may end this agreement with 30 days' written notice.
6. Disputes. The parties will first try to settle any dispute by talking. If that fails, the courts of Bangladesh decide."""),
    "Insurance panel": ("Insurance panel MOU", """This memorandum is between {hospital} ("the Hospital") and {party} ("the Insurer"), for the period {start} to {end}.

1. Panel. The Hospital will treat members of the Insurer's plans at the agreed rates and show the Insurer's panel notice at reception.
2. Claims. The Hospital will send each claim with the supporting bill. The Insurer will pay the insurer's share within 30 days of a complete claim.
3. Members' share. Members pay their own share (co-pay) at the hospital as set by their plan.
4. Privacy. Each side will use patients' information only for treatment, billing and claims, and keep it safe.
5. Ending. Either side may end this MOU with 60 days' written notice."""),
    "Referral partner": ("Referral partnership MOU", """This memorandum is between {hospital} ("the Hospital") and {party} ("the Partner"), for the period {start} to {end}.

1. Purpose. The two organisations will refer patients to each other when the other can give the care needed.
2. Transfers. A referring doctor will send the patient's summary with the patient. Each side will keep a record of every transfer.
3. No payment for referrals. Neither side pays or receives money for sending a patient.
4. Emergency. In an emergency the nearest suitable facility receives the patient first.
5. Ending. Either side may end this MOU with 30 days' written notice."""),
    "Service": ("Service agreement", """This agreement is between {hospital} ("the Hospital") and {party} ("the Provider"), for the period {start} to {end}.

1. Service. The Provider will give the services described in the scope agreed in writing between the parties.
2. Fees. The Hospital will pay the agreed fee within 30 days of a valid invoice.
3. Standards. The Provider will work with care and follow the Hospital's safety and privacy rules.
4. Ending. Either side may end this agreement with 30 days' written notice."""),
    "Other": ("Agreement", """This agreement is between {hospital} and {party}, for the period {start} to {end}.

Write the terms here."""),
}


def ensure(con):
    con.executescript(SCHEMA)


def fmt(d):
    try:
        return date.fromisoformat(d).strftime("%d %B %Y")
    except (TypeError, ValueError):
        return d or ""


def template(kind, hospital, party, start, end):
    title, body = TEMPLATES.get(kind, TEMPLATES["Other"])
    return title, body.format(hospital=hospital, party=party or "[the other party]", start=fmt(start), end=fmt(end))


def doc_hash(a):
    """A fingerprint of the exact text and key facts. If anything changes after signing, it no longer matches."""
    raw = "|".join([a["title"] or "", a["party"] or "", a["start_on"] or "", a["end_on"] or "", a["body"] or ""])
    return hashlib.sha256(raw.encode()).hexdigest()


def sigs(con, aid):
    return con.execute("SELECT * FROM agreement_sigs WHERE agreement_id=? ORDER BY id", (aid,)).fetchall()


def view(con, a):
    """An agreement with everything the pages need: signatures, whether the text is unchanged, days left, a live status."""
    d = dict(a)
    ss = [dict(s) for s in sigs(con, a["id"])]
    h = doc_hash(a)
    for s in ss:
        s["intact"] = s["doc_hash"] == h
    d["sigs"] = ss
    d["hospital_sig"] = next((s for s in ss if s["side"] == "hospital"), None)
    d["party_sig"] = next((s for s in ss if s["side"] == "party"), None)
    d["hash"] = h
    d["days_left"] = (date.fromisoformat(a["end_on"]) - date.today()).days if a["end_on"] else None
    st = a["status"]
    if st == "signed" and d["days_left"] is not None and d["days_left"] < 0:
        st = "expired"
    d["state"] = st
    d["locked"] = bool(ss)
    return d


def create(con, actor, title, kind, party, contact, start, end, body):
    ensure(con)
    title, party, body = (title or "").strip()[:120], (party or "").strip()[:100], (body or "").strip()
    if not title or not party or not body or len(body) > 20000:
        return None
    try:
        if end and start and date.fromisoformat(end) < date.fromisoformat(start):
            return None
    except ValueError:
        return None
    n = con.execute("SELECT COALESCE(MAX(id),0)+1 FROM agreements").fetchone()[0]
    cur = write(con, actor, "INSERT INTO agreements (code, title, kind, party, party_contact, body, start_on, end_on, status, token, created_by, created_at) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"AGR-{n:04d}", title, kind if kind in KINDS else "Other", party, (contact or "").strip()[:100], body, start or None, end or None,
                 "draft", secrets.token_hex(12), actor, iso(now())))
    log(con, actor, "created agreement", "agreements", cur.lastrowid, f"{title} with {party}")
    return cur.lastrowid


def edit(con, actor, aid, title, party, contact, start, end, body):
    a = con.execute("SELECT * FROM agreements WHERE id=?", (aid,)).fetchone()
    if not a or sigs(con, aid) or a["status"] in ("cancelled",):
        return False       # once anyone has signed, the text is frozen
    write(con, actor, "UPDATE agreements SET title=?, party=?, party_contact=?, start_on=?, end_on=?, body=? WHERE id=?",
          ((title or a["title"]).strip()[:120], (party or a["party"]).strip()[:100], (contact or "").strip()[:100], start or None, end or None,
           (body or a["body"]).strip(), aid))
    log(con, actor, "edited agreement", "agreements", aid, a["code"])
    return True


def _valid_sig(method, data, name):
    if method == "drawn":
        return bool(data) and data.startswith("data:image/png;base64,") and len(data) <= 200_000 and re.fullmatch(r"[A-Za-z0-9+/=]+", data.split(",", 1)[1] or "") is not None
    if method == "typed":
        return bool((name or "").strip())
    return False


def sign(con, actor, aid, side, name, title, method, data, ip=""):
    """Record one person's signature. Only a person calls this, from a signing screen. Returns an error text or None."""
    a = con.execute("SELECT * FROM agreements WHERE id=?", (aid,)).fetchone()
    name, title = " ".join((name or "").split())[:80], " ".join((title or "").split())[:80]
    if not a or a["status"] in ("cancelled", "signed"):
        return "This agreement can no longer be signed."
    if a["end_on"] and date.fromisoformat(a["end_on"]) < date.today():
        return "This agreement's end date has passed."
    if not name:
        return "Type your full name."
    if not _valid_sig(method, data, name):
        return "Draw or type your signature first."
    ss = sigs(con, aid)
    if any(s["side"] == side for s in ss):
        return "Already signed."
    if side == "party" and not any(s["side"] == "hospital" for s in ss):
        return "The hospital has not signed yet."
    sig = data if method == "drawn" else name
    write(con, actor, "INSERT INTO agreement_sigs (agreement_id, side, name, title, method, sig, doc_hash, ts, ip) VALUES (?,?,?,?,?,?,?,?,?)",
          (aid, side, name, title, method, sig, doc_hash(a), iso(now()), ip))
    status = "signed" if side == "party" else "awaiting party"
    write(con, actor, "UPDATE agreements SET status=? WHERE id=?", (status, aid))
    log(con, actor, "signed agreement", "agreements", aid, f"{a['code']} signed by {name} for the {'hospital' if side == 'hospital' else 'other party'}")
    return None


def cancel(con, actor, aid):
    a = con.execute("SELECT * FROM agreements WHERE id=?", (aid,)).fetchone()
    if not a or a["status"] in ("signed", "cancelled"):
        return False
    write(con, actor, "UPDATE agreements SET status='cancelled' WHERE id=?", (aid,))
    log(con, actor, "cancelled agreement", "agreements", aid, a["code"])
    return True


def by_token(con, token):
    return con.execute("SELECT * FROM agreements WHERE token=?", (token,)).fetchone() if re.fullmatch(r"[0-9a-f]{24}", token or "") else None


def listing(con):
    ensure(con)
    return [view(con, a) for a in con.execute("SELECT * FROM agreements ORDER BY id DESC").fetchall()]


def summary(con):
    items = listing(con)
    return {"total": len(items), "draft": sum(1 for a in items if a["state"] == "draft"),
            "awaiting": sum(1 for a in items if a["state"] == "awaiting party"), "signed": sum(1 for a in items if a["state"] == "signed"),
            "expiring": sum(1 for a in items if a["state"] == "signed" and a["days_left"] is not None and a["days_left"] <= 30),
            "expired": sum(1 for a in items if a["state"] == "expired")}


def check(con):
    """Agent run: flag agreements ending within 30 days, and ones the other side has had a few days without signing."""
    ensure(con)
    flagged = 0
    for a in listing(con):
        if a["state"] == "signed" and a["days_left"] is not None and 0 <= a["days_left"] <= 30:
            raise_exception(con, "agreements", "agreement_ending", f"{a['party']}: {a['code']} ends in {a['days_left']} days",
                            f"{a['title']} runs until {fmt(a['end_on'])}. Renew it, or let it end. Open it on the Agreements page.", {"type": "ack"})
            flagged += 1
        elif a["state"] == "awaiting party" and a["hospital_sig"]:
            signed_at = datetime.fromisoformat(a["hospital_sig"]["ts"])
            if now() - signed_at > timedelta(days=3):
                raise_exception(con, "agreements", "agreement_unsigned", f"{a['party']} has not signed {a['code']}",
                                f"The hospital signed on {signed_at:%d %b}. The other side still has to sign from their link. Send it again or call {a['party_contact'] or 'them'}.",
                                {"type": "ack"})
                flagged += 1
        elif a["state"] == "expired" and a["status"] == "signed":
            write(con, "agreements", "UPDATE agreements SET status='expired' WHERE id=?", (a["id"],))
    return f"{flagged} agreements need a look" if flagged else "All agreements in order"


def seed_demo(con, hospital):
    ensure(con)
    if con.execute("SELECT COUNT(*) FROM agreements").fetchone()[0]:
        return
    t = date.today()
    rows = [("Supplier", "Square Pharma Distribution", "01700-000001", t - timedelta(days=200), t + timedelta(days=165), "signed"),
            ("Insurance panel", "Delta Life Insurance", "01700-000002", t - timedelta(days=335), t + timedelta(days=21), "signed"),
            ("Referral partner", "Dhaka Cardiac Centre", "01700-000003", t - timedelta(days=2), t + timedelta(days=363), "awaiting party"),
            ("Service", "CleanCare Facility Services", "01700-000004", t, t + timedelta(days=365), "draft")]
    for kind, party, contact, s, e, st in rows:
        title, body = template(kind, hospital, party, s.isoformat(), e.isoformat())
        aid = create(con, "staff:demo", f"{title}: {party}", kind, party, contact, s.isoformat(), e.isoformat(), body)
        a = con.execute("SELECT * FROM agreements WHERE id=?", (aid,)).fetchone()
        if st in ("awaiting party", "signed"):
            for side, name, ttl, when in (("hospital", "Admin Office", "Hospital Director", s), ("party", party + " Representative", "Authorised signatory", s + timedelta(days=1))):
                if side == "party" and st != "signed":
                    break
                con.execute("INSERT INTO agreement_sigs (agreement_id, side, name, title, method, sig, doc_hash, ts, ip) VALUES (?,?,?,?,?,?,?,?,?)",
                            (aid, side, name, ttl, "typed", name, doc_hash(a), iso(datetime.combine(when, datetime.min.time()).replace(hour=11)), "demo"))
            con.execute("UPDATE agreements SET status=? WHERE id=?", (st, aid))
