"""Every button on the site, by voice. Each action first PROPOSES what it will do (read from the database),
and only runs after the staff member says or taps yes. Money and controlled-drug approvals need a tap."""
import json
import re
from datetime import date, datetime, timedelta

import db
from db import iso, now

BN = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")
EN = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def bn(x):
    return str(x).translate(BN)


def tk(n, B):
    s = f"৳{n:,.0f}"
    return s.translate(BN) if B else s


def when(s, B):
    d = datetime.fromisoformat(s)
    return (d.strftime("%a %d %b, ") + bn(d.strftime("%H:%M"))) if B else d.strftime("%a %d %b, %H:%M")


# ------------------------------------------------------------------ finding things by what was said

MRN_RE = re.compile(r"(?<!\d)(2\d{5})(?!\d)")


def mrn_in(text):
    """A patient's unique number (MRN), like 204177, spoken in English or Bangla digits."""
    m = MRN_RE.search(str(text or "").translate(EN))
    return m.group(1) if m else None


def toks(name):
    return [t for t in re.findall(r"[a-zA-Z]+", name or "") if len(t) > 1 and t.lower() not in ("dr", "the", "ke", "er", "of", "for")]


def like(con, sql, name, extra=()):
    mrn = mrn_in(name)
    if mrn:
        return con.execute(sql.replace("{where}", "p.mrn = ?"), [mrn] + list(extra)).fetchall()
    t = toks(name)
    if not t:
        return []
    where = " AND ".join("p.name LIKE ?" for _ in t)
    return con.execute(sql.replace("{where}", where), [f"%{x}%" for x in t] + list(extra)).fetchall()


def bed_label(text):
    m = re.search(r"\b([a-dA-D])\s*-?\s*(\d{1,2})\b", (text or "").translate(EN))
    return f"{m.group(1).upper()}{int(m.group(2)):02d}" if m else None


def find_item(con, text, items=None):
    from voice import ITEM_WORDS
    rows = items or [dict(r) for r in con.execute("SELECT * FROM inventory WHERE on_hand IS NOT NULL")]
    words = [ITEM_WORDS.get(w, w).rstrip("s") for w in re.findall(r"[\wঀ-৿]+", (text or "").lower()) if len(w) > 2]
    best = max(((sum(w in r["item"].lower() for w in words), r) for r in rows), key=lambda x: x[0], default=(0, None))
    return best[1] if best[0] else None


def find_staff(con, name):
    t = toks(name)
    if not t:
        return []
    return con.execute("SELECT s.*, w.name wname, w.code wcode FROM staff s JOIN wards w ON w.id=s.ward_id WHERE " +
                       " AND ".join("s.name LIKE ?" for _ in t), [f"%{x}%" for x in t]).fetchall()


def to_day(v):
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        from bot import parse_day
        return parse_day(str(v))


# ------------------------------------------------------------------ replies

def propose(r, action, params, bn_text, en_text, B, tap=False):
    r["confirm"] = {"action": action, "params": params, "text": bn_text if B else en_text, "tap": tap}
    if tap:
        r["text"] = (bn_text + " নিশ্চিত হতে স্ক্রিনে 'Yes' ট্যাপ করুন।") if B else (en_text + " Tap Yes on the screen to confirm.")
    else:
        r["text"] = (bn_text + " বলুন 'হ্যাঁ' বা 'না'।") if B else (en_text + " Say yes or no.")
    return r


def say(r, B, bn_text, en_text, link=None):
    r["text"] = bn_text if B else en_text
    if link:
        r["link"] = link
    return r


def which(r, rows, B, label, query):
    r["ask"] = [[f"{x['name']} · {label(x)}", query(x)] for x in rows[:6]]
    r["text"] = f"{bn(len(rows))} জন পেয়েছি। কোনজন?" if B else f"I found {len(rows)}. Which one?"
    return r


def has_who(name):
    return bool(toks(name) or mrn_in(name))


def no_name(r, B, what_bn, what_en):
    return say(r, B, f"কার নাম? যেমন: {what_bn}", f"Whose name? Try: {what_en}")


# ------------------------------------------------------------------ appointments

def p_visit(kind):
    def f(con, a, r, B, H):
        if not has_who(a.get("name")):
            return no_name(r, B, "Fahim er appointment cancel koro", "cancel Fahim Chowdhury's appointment")
        rows = like(con, "SELECT ap.id, ap.start, ap.provider_id, p.name, pr.name prov FROM appointments ap JOIN patients p ON p.id=ap.patient_id "
                         "JOIN providers pr ON pr.id=ap.provider_id WHERE {where} AND ap.status='booked' AND date(ap.start)>=? ORDER BY ap.start",
                    a["name"], (date.today().isoformat(),))
        if not rows:
            return say(r, B, f"{a['name']} এর কোনো বুক করা অ্যাপয়েন্টমেন্ট পাইনি।", f"No booked appointment found for {a['name']}.", H["url_for"]("schedule"))
        q = {"cancel_visit": "cancel the appointment of {}", "no_show": "mark {} as no-show", "move_visit": "move the appointment of {}"}[kind]
        if len(rows) > 1:
            return which(r, rows, B, lambda x: when(x["start"], False), lambda x: q.format(x["name"]) + (f" to {a['day']}" if a.get("day") and kind == "move_visit" else ""))
        x = rows[0]
        if kind == "cancel_visit":
            return propose(r, "cancel_visit", {"aid": x["id"]}, f"{x['name']} এর {when(x['start'], True)} এর অ্যাপয়েন্টমেন্ট ({x['prov']}) বাতিল করবো?",
                           f"Cancel {x['name']}'s visit on {when(x['start'], False)} with {x['prov']}?", B)
        if kind == "no_show":
            return propose(r, "no_show", {"aid": x["id"]}, f"{x['name']} কে no-show মার্ক করবো?", f"Mark {x['name']} as a no-show?", B)
        day = to_day(a.get("day")) or date.today() + timedelta(days=1)
        s = con.execute("SELECT * FROM slots WHERE provider_id=? AND status='free' AND date(start)>=? AND start>? ORDER BY start LIMIT 1",
                        (x["provider_id"], day.isoformat(), iso(now() + timedelta(minutes=20)))).fetchone()
        if not s:
            return say(r, B, f"{x['prov']} এর সামনে কোনো খালি সময় নেই।", f"{x['prov']} has no open slots from then.")
        return propose(r, "move_visit", {"aid": x["id"], "slot": s["id"]},
                       f"{x['name']} কে {when(x['start'], True)} থেকে {when(s['start'], True)} এ সরাবো? রোগী এসএমএস পাবেন।",
                       f"Move {x['name']} from {when(x['start'], False)} to {when(s['start'], False)}? The patient gets an SMS.", B)
    return f


def p_missed_all(con, a, r, B, H):
    n = con.execute("SELECT COUNT(*) FROM appointments WHERE date(start)=? AND status='booked' AND start<?",
                    (date.today().isoformat(), iso(now() - timedelta(minutes=90)))).fetchone()[0]
    if not n:
        return say(r, B, "না-আসা কোনো রোগী নেই।", "No missed visits to mark.")
    return propose(r, "missed_all", {}, f"আজ {bn(n)} জন রোগী ৯০ মিনিটের বেশি দেরি করেও আসেননি। সবাইকে no-show করবো?",
                   f"{n} visits today are over 90 minutes late and never checked in. Mark them all no-show?", B)


# ------------------------------------------------------------------ beds

def p_assign_bed(con, a, r, B, H):
    label = bed_label(a.get("bed"))
    if not label:
        return say(r, B, "কোন বেড? যেমন: Rahima ke A05 e dao।", "Which bed? Try: put Rahima in A05.")
    bed = con.execute("SELECT b.*, w.name wname FROM beds b JOIN wards w ON w.id=b.ward_id WHERE b.label=?", (label,)).fetchone()
    if not bed:
        return say(r, B, f"{label} নামে কোনো বেড নেই।", f"There is no bed {label}.")
    if bed["status"] != "available":
        st = {"occupied": ("ভর্তি আছে", "occupied"), "cleaning": ("পরিষ্কার হচ্ছে", "being cleaned"), "blocked": ("বন্ধ", "out of service")}[bed["status"]]
        return say(r, B, f"বেড {label} এখন {st[0]}।", f"Bed {label} is {st[1]}.", H["url_for"]("beds"))
    if not has_who(a.get("name")):
        return no_name(r, B, f"Rahima ke {label} e dao", f"put Rahima Begum in {label}")
    adm = like(con, "SELECT ad.id, p.name, b.label FROM admissions ad JOIN patients p ON p.id=ad.patient_id JOIN beds b ON b.id=ad.bed_id "
                    "WHERE {where} AND ad.status='admitted'", a["name"])
    if len(adm) == 1:
        x = adm[0]
        return propose(r, "move_bed", {"adm": x["id"], "bed": bed["id"]}, f"{x['name']} কে বেড {x['label']} থেকে {label} এ সরাবো? {x['label']} পরিষ্কারে যাবে।",
                       f"Move {x['name']} from bed {x['label']} to {label}? {x['label']} goes for cleaning.", B)
    req = like(con, "SELECT br.id, p.name, br.priority FROM bed_requests br JOIN patients p ON p.id=br.patient_id WHERE {where} AND br.status='waiting'", a["name"])
    if len(req) > 1:
        return which(r, req, B, lambda x: x["priority"], lambda x: f"put {x['name']} in {label}")
    if req:
        x = req[0]
        rw = con.execute("SELECT br.ward_id, w.name FROM bed_requests br JOIN wards w ON w.id=br.ward_id WHERE br.id=?", (x["id"],)).fetchone()
        warn_bn = f" খেয়াল করুন: অনুরোধ ছিল {rw['name']} ওয়ার্ডের জন্য।" if rw["ward_id"] != bed["ward_id"] else ""
        warn_en = f" Note: the request was for {rw['name']}." if rw["ward_id"] != bed["ward_id"] else ""
        return propose(r, "assign_bed", {"req": x["id"], "bed": bed["id"]}, f"অপেক্ষায় থাকা {x['name']} কে বেড {label} ({bed['wname']}) এ ভর্তি করবো?{warn_bn}",
                       f"Admit {x['name']} from the waiting list to bed {label} ({bed['wname']})?{warn_en}", B)
    return say(r, B, f"{a['name']} বেডের অপেক্ষার তালিকায় নেই। আগে বেড রিকোয়েস্ট দিন।",
               f"{a['name']} isn't on the bed waiting list. Add a bed request first.", H["url_for"]("beds"))


def free_beds(con, ward_id):
    return [x["label"] for x in con.execute("SELECT label FROM beds WHERE ward_id=? AND status='available' ORDER BY label", (ward_id,))]


def p_place_one(con, a, r, B, H):
    """Put one waiting patient in the first free bed of the ward they were requested for."""
    if not has_who(a.get("name")):
        return p_place_all(con, a, r, B, H)
    req = like(con, "SELECT br.*, p.name, p.mrn, w.name wname, w.code FROM bed_requests br JOIN patients p ON p.id=br.patient_id "
                    "JOIN wards w ON w.id=br.ward_id WHERE {where} AND br.status='waiting'", a["name"])
    if len(req) > 1:
        return which(r, req, B, lambda x: x["mrn"], lambda x: f"{x['mrn']} ke bed dao")
    if not req:
        return say(r, B, f"{a['name']} বেডের অপেক্ষার তালিকায় নেই।", f"{a['name']} isn't on the bed waiting list.", H["url_for"]("beds") + "#waiting")
    x = req[0]
    free = free_beds(con, x["ward_id"])
    if not free:
        other = con.execute("SELECT b.label, w.name FROM beds b JOIN wards w ON w.id=b.ward_id WHERE b.status='available' ORDER BY b.label LIMIT 3").fetchall()
        alt_bn = (" অন্য ওয়ার্ডে খালি: " + ", ".join(o["label"] for o in other) + f"। চাইলে বলুন: {x['mrn']} ke {other[0]['label']} e dao।") if other else " হাসপাতালে এখন কোনো বেড খালি নেই।"
        alt_en = (" Free elsewhere: " + ", ".join(f"{o['label']} ({o['name']})" for o in other) + f". To use one, say: put {x['mrn']} in {other[0]['label']}.") if other else " No bed is free anywhere right now."
        r["link"] = H["url_for"]("beds")
        return say(r, B, f"{x['name']} এর জন্য {x['wname']} ওয়ার্ডে কোনো বেড খালি নেই।" + alt_bn,
                   f"{x['wname']} has no free bed for {x['name']}." + alt_en)
    bed = con.execute("SELECT * FROM beds WHERE label=?", (free[0],)).fetchone()
    return propose(r, "assign_bed", {"req": x["id"], "bed": bed["id"]},
                   f"{x['name']} ({bn(x['mrn'])}) কে {x['wname']} এর বেড {free[0]} এ ভর্তি করবো?",
                   f"Admit {x['name']} ({x['mrn']}) to bed {free[0]} in {x['wname']}?", B)


def p_place_all(con, a, r, B, H):
    rows = con.execute("SELECT br.*, p.name, w.name wname FROM bed_requests br JOIN patients p ON p.id=br.patient_id JOIN wards w ON w.id=br.ward_id "
                       "WHERE br.status='waiting' ORDER BY CASE br.priority WHEN 'urgent' THEN 0 ELSE 1 END, br.created_at").fetchall()
    if not rows:
        return say(r, B, "এখন কেউ বেডের অপেক্ষায় নেই।", "No one is waiting for a bed.")
    left = {}
    can, cant = [], []
    for x in rows:
        if x["ward_id"] not in left:
            left[x["ward_id"]] = len(free_beds(con, x["ward_id"]))
        if left[x["ward_id"]] > 0:
            left[x["ward_id"]] -= 1
            can.append(x)
        else:
            cant.append(x)
    if not can:
        r["link"] = H["url_for"]("beds")
        names = ", ".join(f"{x['name']} ({x['wname']})" for x in cant)
        return say(r, B, f"কাউকে বসানো যাচ্ছে না, ওদের ওয়ার্ডে বেড খালি নেই: {names}। অন্য ওয়ার্ডে দিতে বলুন, যেমন: {cant[0]['name']} ke A04 e dao।",
                   f"No one can be placed yet; their wards are full: {names}. To use another ward's bed, say e.g. put {cant[0]['name']} in A04.")
    msg_bn = f"{bn(len(can))} জনকে বেডে বসাবো: " + ", ".join(x["name"] for x in can) + "।"
    msg_en = f"Place {len(can)} in beds: " + ", ".join(x["name"] for x in can) + "."
    if cant:
        msg_bn += " " + ", ".join(x["name"] for x in cant) + " অপেক্ষায় থাকবেন, ওদের ওয়ার্ড ভর্তি।"
        msg_en += " " + ", ".join(x["name"] for x in cant) + " will keep waiting; their ward is full."
    return propose(r, "place_beds", {}, msg_bn + " করবো?", msg_en + " Go ahead?", B)


def p_bed_state(kind):
    def f(con, a, r, B, H):
        label = bed_label(a.get("bed"))
        bed = con.execute("SELECT * FROM beds WHERE label=?", (label,)).fetchone() if label else None
        if not bed:
            return say(r, B, "কোন বেড? যেমন: B03 porishkar hoyeche।", "Which bed? Try: B03 is clean.")
        if kind == "bed_clean":
            if bed["status"] != "cleaning":
                return say(r, B, f"বেড {label} পরিষ্কারের তালিকায় নেই।", f"Bed {label} isn't waiting for cleaning.")
            return propose(r, "bed_clean", {"bed": bed["id"]}, f"বেড {label} পরিষ্কার আর তৈরি বলে মার্ক করবো?", f"Mark bed {label} clean and ready?", B)
        if bed["status"] not in ("available", "blocked"):
            return say(r, B, f"বেড {label} এ এখন রোগী আছে বা পরিষ্কার হচ্ছে।", f"Bed {label} is in use or being cleaned.")
        off = bed["status"] == "available"
        return propose(r, "bed_service", {"bed": bed["id"]}, f"বেড {label} {'বন্ধ রাখবো (out of service)' if off else 'আবার চালু করবো'}?",
                       f"{'Take bed ' + label + ' out of service' if off else 'Bring bed ' + label + ' back into service'}?", B)
    return f


def p_bed_request(con, a, r, B, H):
    if not has_who(a.get("name")):
        return no_name(r, B, "Rahima er jonno C ward e bed lagbe", "Rahima Begum needs a bed in ward C")
    rows = like(con, "SELECT p.* FROM patients p WHERE {where}", a["name"])
    if not rows:
        return say(r, B, f"{a['name']} নামে কোনো রোগী পাইনি।", f"No patient called {a['name']}.")
    if len(rows) > 1:
        return which(r, rows, B, lambda x: x["mrn"], lambda x: f"{x['name']} needs a bed in ward {a.get('ward') or 'A'}")
    ward = con.execute("SELECT * FROM wards WHERE code=?", ((a.get("ward") or "").upper(),)).fetchone()
    if not ward:
        return say(r, B, "কোন ওয়ার্ডে? A, B, C না D?", "Which ward? A, B, C or D?")
    urgent = bool(a.get("urgent"))
    x = rows[0]
    return propose(r, "bed_request", {"pid": x["id"], "ward": ward["id"], "urgent": urgent},
                   f"{x['name']} এর জন্য {ward['name']} এ {'জরুরি ' if urgent else ''}বেড রিকোয়েস্ট দেবো?",
                   f"Add a{'n urgent' if urgent else ''} bed request for {x['name']} in {ward['name']}?", B)


# ------------------------------------------------------------------ staffing

def p_set_shift(con, a, r, B, H):
    rows = find_staff(con, a.get("name"))
    if not rows:
        return say(r, B, f"{a.get('name') or 'এই নামে'} কোনো নার্স পাইনি।", f"No nurse called {a.get('name') or 'that'}.", H["url_for"]("staffing"))
    if len(rows) > 1:
        return which(r, rows, B, lambda x: x["wcode"], lambda x: f"put {x['name']} on {a.get('kind') or 'day'} shift {a.get('day') or 'tomorrow'}")
    s = rows[0]
    kind = a.get("kind") if a.get("kind") in ("day", "night", "off", "leave") else None
    if not kind:
        return say(r, B, f"{s['name']} কে কী দেবো? দিনের শিফট, রাতের শিফট, অফ না ছুটি?", f"Day, night, off or leave for {s['name']}?")
    d = to_day(a.get("day")) or date.today() + timedelta(days=1)
    if not 0 <= (d - date.today()).days <= 6:
        return say(r, B, "শুধু সামনের ৭ দিনের রোস্টার বদলানো যায়।", "Only the next 7 days of the roster can be changed.")
    warn = ""
    if kind in ("day", "night"):
        cell = H["roster_state"](con)["cells"].get(f"{s['id']}|{d.isoformat()}", {})
        w = (cell.get("warn") or {}).get(kind) or []
        warn = (" সতর্কতা: " + ", ".join(w) + "।") if (w and B) else ((" Warning: " + ", ".join(w) + ".") if w else "")
    lab = {"day": ("দিনের শিফট", "day shift"), "night": ("রাতের শিফট", "night shift"), "off": ("অফ", "off"), "leave": ("ছুটি", "leave")}[kind]
    return propose(r, "set_shift", {"sid": s["id"], "day": d.isoformat(), "kind": kind, "ward": s["ward_id"]},
                   f"{s['name']} কে {d:%a %d %b} {lab[0]} দেবো?{warn}", f"Put {s['name']} on {lab[1]} on {d:%a %d %b}?{warn}", B)


def p_fill_gap(con, a, r, B, H):
    st = H["roster_state"](con)
    ward = (a.get("ward") or "").upper() or None
    d = to_day(a.get("day"))
    gaps = [g for g in st["gaps"] if (not ward or g["wcode"] == ward) and (not d or g["day"] == d.isoformat())
            and (not a.get("kind") or g["kind"] == a.get("kind"))]
    if not gaps:
        return say(r, B, "এমন কোনো খালি শিফট নেই।", "No uncovered shift matches that.", H["url_for"]("staffing"))
    g = gaps[0]
    c = next((x for x in g["cands"] if not x["warn"]), g["cands"][0] if g["cands"] else None)
    if not c:
        return say(r, B, f"{g['wname']} এর {g['kind']} শিফটে কেউ ফাঁকা নেই। এজেন্সি নার্স লাগবে।",
                   f"No one is free for {g['wname']} {g['kind']}. You'll need agency cover.")
    warn = (" সতর্কতা: " + ", ".join(c["warn"]) + "।") if (c["warn"] and B) else ((" Warning: " + ", ".join(c["warn"]) + ".") if c["warn"] else "")
    gd = date.fromisoformat(g["day"])
    return propose(r, "set_shift", {"sid": c["id"], "day": g["day"], "kind": g["kind"], "ward": g["ward_id"]},
                   f"{g['wname']} এ {gd:%a %d %b} {'রাতের' if g['kind'] == 'night' else 'দিনের'} শিফটে {c['name']} ({'এই ওয়ার্ডের' if c['home'] else c['ward'] + ' ওয়ার্ড থেকে'}) কে দেবো?{warn}",
                   f"Cover {g['wname']} {g['kind']} on {gd:%a %d %b} with {c['name']} ({'this ward' if c['home'] else 'float from ' + c['ward']})?{warn}", B)


# ------------------------------------------------------------------ supplies

def p_order(con, a, r, B, H):
    it = find_item(con, a.get("item"))
    if not it:
        return say(r, B, "কোন জিনিস অর্ডার করবো? যেমন: 20 box gloves order koro।", "Which item? Try: order 20 boxes of gloves.")
    qty = int(a.get("qty") or it["reorder_qty"])
    total = qty * it["unit_cost"]
    limit = H["AGENTS"]["inventory"].APPROVAL_LIMIT
    sign = bool(it["controlled"]) or total > limit
    return propose(r, "order_stock", {"item": it["id"], "qty": qty},
                   f"{it['supplier']} থেকে {it['item']} {bn(qty)} {it['unit']} অর্ডার দেবো, মোট {tk(total, True)}?" + (" এটা অনুমোদনের জন্য যাবে।" if sign else ""),
                   f"Order {qty} {it['unit']} of {it['item']} from {it['supplier']}, {tk(total, False)} in total?" + (" It will wait for sign-off." if sign else ""), B)


def p_po(kind):
    def f(con, a, r, B, H):
        status = "pending approval" if kind == "approve_po" else "ordered"
        rows = [dict(x) for x in con.execute("SELECT po.*, i.item, i.unit, i.controlled FROM purchase_orders po JOIN inventory i ON i.id=po.item_id "
                                             "WHERE po.status=? ORDER BY po.id", (status,))]
        if a.get("item"):
            it = find_item(con, a["item"], [{"item": x["item"], **x} for x in rows]) if rows else None
            rows = [x for x in rows if it and x["item"] == it["item"]]
        if not rows:
            return say(r, B, "এমন কোনো অর্ডার নেই।" if kind == "approve_po" else "আসার অপেক্ষায় এমন কোনো অর্ডার নেই।",
                       "No order like that is waiting." if kind == "approve_po" else "No order like that is on the way.", H["url_for"]("supplies") + "#orders")
        if len(rows) > 1:
            r["ask"] = [[f"PO-{x['id']:04d} · {x['qty']} {x['item']}", f"{'approve' if kind == 'approve_po' else 'receive'} the {x['item']} order"] for x in rows[:6]]
            return say(r, B, f"{bn(len(rows))}টা অর্ডার আছে। কোনটা?", f"There are {len(rows)} orders. Which one?")
        x = rows[0]
        if kind == "approve_po":
            po_no = f"{x['id']:04d}"
            return propose(r, "approve_po", {"po": x["id"]}, f"PO-{bn(po_no)}: {x['item']} {bn(x['qty'])} {x['unit']}, {tk(x['total'], True)} অনুমোদন দেবো?",
                           f"Approve PO-{x['id']:04d}: {x['qty']} {x['unit']} of {x['item']}, {tk(x['total'], False)}?", B, tap=True)
        return propose(r, "receive_po", {"po": x["id"]}, f"{x['item']} এর {bn(x['qty'])} {x['unit']} ডেলিভারি রিসিভ করে স্টকে যোগ করবো?",
                       f"Receive {x['qty']} {x['unit']} of {x['item']} and add it to stock?", B)
    return f


def p_count(con, a, r, B, H):
    it = find_item(con, a.get("item"))
    n = a.get("count")
    if not it or n is None:
        return say(r, B, "কোন জিনিস আর কত আছে? যেমন: shelf e 30 box gloves ache।", "Which item and how many? Try: we counted 30 boxes of gloves.")
    n = int(n)
    if n == it["on_hand"]:
        return say(r, B, f"সিস্টেমেও {bn(n)} আছে, কিছু বদলানোর দরকার নেই।", f"The system already shows {n}. Nothing to change.")
    return propose(r, "stock_count", {"item": it["id"], "count": n},
                   f"{it['item']}: সিস্টেমে {bn(it['on_hand'])}, গোনা হয়েছে {bn(n)}। সিস্টেম ঠিক করে {bn(n)} করবো?",
                   f"{it['item']}: the system says {it['on_hand']}, you counted {n}. Correct it to {n}?", B)


# ------------------------------------------------------------------ billing and patients

def p_payment(con, a, r, B, H):
    if not has_who(a.get("name")):
        return no_name(r, B, "Sadia Roy 2000 taka bkash e dise", "Sadia Roy paid 2000 taka by bKash")
    rows = like(con, "SELECT p.* FROM patients p WHERE {where}", a["name"])
    if len(rows) > 1:
        return which(r, rows, B, lambda x: x["mrn"], lambda x: f"{x['name']} paid {a.get('amount') or ''} taka by {a.get('method') or 'cash'}")
    if not rows:
        return say(r, B, f"{a['name']} নামে কোনো রোগী পাইনি।", f"No patient called {a['name']}.")
    p = rows[0]
    bills = [b for b in (H["bill_detail"](con, x["id"]) for x in con.execute("SELECT id FROM claims WHERE patient_id=? ORDER BY id", (p["id"],))) if b and b["balance"] > 0]
    if not bills:
        return say(r, B, f"{p['name']} এর কোনো বাকি বিল নেই।", f"{p['name']} has nothing to pay.", H["url_for"]("patient", pid=p["id"]))
    due = sum(b["balance"] for b in bills)
    amt = int(float(a.get("amount") or 0))
    if amt <= 0:
        return say(r, B, f"{p['name']} এর বাকি {tk(due, True)}। কত টাকা দিয়েছেন?", f"{p['name']} owes {tk(due, False)}. How much did they pay?")
    if amt > due:
        return say(r, B, f"বাকি মাত্র {tk(due, True)}, এর বেশি নেওয়া যাবে না।", f"Only {tk(due, False)} is due. I can't take more than that.")
    method = {"bkash": "bKash", "nagad": "Nagad", "card": "Card", "cash": "Cash", "bank": "Bank transfer"}.get((a.get("method") or "cash").lower().replace(" ", ""), "Cash")
    return propose(r, "take_payment", {"pid": p["id"], "amount": amt, "method": method},
                   f"{p['name']} এর কাছ থেকে {method} এ {tk(amt, True)} জমা নেবো? (বাকি {tk(due, True)})",
                   f"Take {tk(amt, False)} by {method} from {p['name']}? (owes {tk(due, False)})", B, tap=True)


def p_open(kind):
    def f(con, a, r, B, H):
        rows = like(con, "SELECT p.* FROM patients p WHERE {where}", a.get("name"))
        if not rows:
            return say(r, B, f"{a.get('name') or 'এই নামে'} কোনো রোগী পাইনি।", f"No patient called {a.get('name') or 'that'}.")
        if len(rows) > 1:
            return which(r, rows, B, lambda x: x["mrn"], lambda x: ("print the bill of " if kind == "print_bill" else "open the profile of ") + x["name"])
        p = rows[0]
        if kind == "print_bill":
            c = con.execute("SELECT id FROM claims WHERE patient_id=? ORDER BY id DESC LIMIT 1", (p["id"],)).fetchone()
            if not c:
                return say(r, B, f"{p['name']} এর এখনো কোনো বিল হয়নি।", f"{p['name']} has no bill yet.")
            r["go"], r["link"] = True, H["url_for"]("bill_sheet", cid=c["id"])
            return say(r, B, f"{p['name']} এর সর্বশেষ বিল খুলছি।", f"Opening {p['name']}'s latest bill.", r["link"])
        r["go"], r["link"] = True, H["url_for"]("patient", pid=p["id"])
        return say(r, B, f"{p['name']} এর প্রোফাইল খুলছি।", f"Opening {p['name']}'s profile.", r["link"])
    return f


def p_register(con, a, r, B, H):
    from bot import norm_phone
    name = " ".join(re.findall(r"[A-Za-z]+", a.get("name") or "")).title()
    phone = norm_phone(a.get("phone") or "")
    if len(name) < 3:
        return say(r, B, "নতুন রোগীর নাম কী?", "What's the new patient's name?")
    if not phone:
        return say(r, B, f"{name} এর মোবাইল নম্বর বলুন (০১ দিয়ে শুরু)।", f"What's {name}'s mobile number? It starts with 01.")
    dup = con.execute("SELECT name, mrn FROM patients WHERE replace(phone,'-','') LIKE ?", (f"%{phone[-10:]}",)).fetchone()
    if dup:
        return say(r, B, f"এই নম্বরে আগেই {dup['name']} (MRN {bn(dup['mrn'])}) আছেন।", f"That number already belongs to {dup['name']} (MRN {dup['mrn']}).")
    return propose(r, "register", {"name": name, "phone": phone}, f"নতুন রোগী রেজিস্টার করবো: {name}, {bn(phone)}?",
                   f"Register a new patient: {name}, {phone}?", B)


# ------------------------------------------------------------------ messages and decisions

def p_msg(kind):
    def f(con, a, r, B, H):
        rows = like(con, "SELECT DISTINCT p.id, p.name, p.mrn FROM patients p JOIN messages m ON m.patient_id=p.id WHERE {where}", a.get("name"))
        if not rows:
            return say(r, B, f"{a.get('name') or 'এই নামে'} কারো সাথে কোনো মেসেজ নেই।", f"No conversation with {a.get('name') or 'that patient'}.", H["url_for"]("messages"))
        if len(rows) > 1:
            return which(r, rows, B, lambda x: x["mrn"], lambda x: {"reply_message": f"reply to {x['name']} that {a.get('text') or ''}",
                                                                   "mark_handled": f"mark {x['name']} handled", "take_over": f"take over {x['name']}'s chat"}[kind])
        p = rows[0]
        if kind == "reply_message":
            text = (a.get("text") or "").strip()
            if len(text) < 2:
                return say(r, B, f"{p['name']} কে কী লিখবো?", f"What should I tell {p['name']}?")
            return propose(r, "reply_message", {"pid": p["id"], "text": text[:400]}, f"{p['name']} কে পাঠাবো: \"{text}\"",
                           f"Send to {p['name']}: \"{text}\"", B)
        if kind == "mark_handled":
            return propose(r, "mark_handled", {"pid": p["id"]}, f"{p['name']} এর প্রশ্নগুলো handled মার্ক করবো?", f"Mark {p['name']}'s questions as handled?", B)
        paused = con.execute("SELECT MIN(bot_paused) FROM chat_sessions WHERE patient_id=?", (p["id"],)).fetchone()[0]
        if paused is None:
            return say(r, B, f"{p['name']} টেলিগ্রামে চ্যাট করেননি।", f"{p['name']} hasn't chatted on Telegram.")
        back = a.get("back") or paused == 1
        return propose(r, "take_over", {"pid": p["id"]}, f"{p['name']} এর চ্যাট {'আবার বটকে দেবো' if back else 'আপনি নেবেন, বট চুপ থাকবে'}?",
                       f"{'Hand ' + p['name'] + chr(39) + 's chat back to the bot' if back else 'Take over ' + p['name'] + chr(39) + 's chat so the bot stays quiet'}?", B)
    return f


def open_decisions(con):
    return con.execute("SELECT * FROM exceptions WHERE status='open' ORDER BY created_at DESC, id DESC").fetchall()


def p_list_decisions(con, a, r, B, H):
    rows = open_decisions(con)
    r["link"] = H["url_for"]("exceptions")
    if not rows:
        return say(r, B, "কোনো সিদ্ধান্ত বাকি নেই।", "Nothing is waiting for sign-off.")
    r["ask"] = [[f"{i + 1}. {x['summary'][:48]}", f"approve number {i + 1}"] for i, x in enumerate(rows[:5])]
    lines = " ".join(f"{bn(i + 1) if B else i + 1}) {x['summary']}." for i, x in enumerate(rows[:3]))
    return say(r, B, f"{bn(len(rows))}টা সিদ্ধান্ত বাকি। {lines} অনুমোদন দিতে বলুন: ১ নম্বর approve।",
               f"{len(rows)} decisions are waiting. {lines} To approve one, say: approve number 1.")


def p_decide(kind):
    def f(con, a, r, B, H):
        rows = open_decisions(con)
        n = int(a.get("number") or 0)
        if not rows:
            return say(r, B, "কোনো সিদ্ধান্ত বাকি নেই।", "Nothing is waiting for sign-off.")
        if not 1 <= n <= len(rows):
            return p_list_decisions(con, a, r, B, H)
        x = rows[n - 1]
        yes = kind == "approve_decision"
        return propose(r, kind, {"exc": x["id"]}, f"{bn(n)} নম্বর {'অনুমোদন দেবো' if yes else 'বাতিল করবো'}: {x['summary']}?",
                       f"{'Approve' if yes else 'Reject'} number {n}: {x['summary']}?", B, tap=yes)
    return f


HELP_BN = ("আমি যা পারি: আজকের আপডেট, আজকের অ্যাপয়েন্টমেন্ট, খালি বেড, নার্স, স্টক কয়দিন চলবে, রোগীর বিল। "
           "কাজ: চেক ইন, Seen, ক্যান্সেল, no-show, অ্যাপয়েন্টমেন্ট সরানো, বুকিং, বেডে বসানো, বেড বদলানো, বেড পরিষ্কার, ডিসচার্জ, বেড রিকোয়েস্ট, "
           "নার্সের শিফট, খালি শিফট পূরণ, স্টক ইস্যু, অর্ডার, অর্ডার অনুমোদন, ডেলিভারি রিসিভ, স্টক গণনা, টাকা জমা, বিল প্রিন্ট, প্রোফাইল খোলা, "
           "নতুন রোগী, রোগীকে রিপ্লাই, সিদ্ধান্ত অনুমোদন। কিছু বদলানোর আগে আমি সবসময় জিজ্ঞেস করি।")
HELP_EN = ("I can tell you: today's update, today's appointments, free beds, nurses, how long stock lasts, a patient's bill. "
           "I can do: check in, mark seen, cancel, no-show, move a visit, book, put a patient in a bed, move beds, mark a bed clean, discharge, "
           "bed requests, nurse shifts, fill a shift gap, issue stock, order, approve orders, receive deliveries, stock counts, take payments, "
           "print bills, open profiles, register patients, reply to patients and approve decisions. I always ask before changing anything.")


def p_help(con, a, r, B, H):
    r["ask"] = [[x, x] for x in (["Ajker update dao", "Aj ki ki appointment ache?", "Ki ki decision baki?", "Rahima ke A05 e dao"] if B else
                                 ["Give me today's update", "What appointments are there today?", "What decisions are waiting?", "Order 20 boxes of gloves"])]
    return say(r, B, HELP_BN, HELP_EN)


def p_patient_info(con, a, r, B, H):
    rows = like(con, "SELECT p.* FROM patients p WHERE {where}", a.get("name"))
    if not rows:
        return say(r, B, f"{a.get('name')} নম্বরে কোনো রোগী নেই।", f"No patient has the number {a.get('name')}.", H["url_for"]("patients"))
    if len(rows) > 1:
        return which(r, rows, B, lambda x: x["mrn"], lambda x: x["mrn"])
    p = rows[0]
    bed = con.execute("SELECT b.label FROM admissions ad JOIN beds b ON b.id=ad.bed_id WHERE ad.patient_id=? AND ad.status='admitted'", (p["id"],)).fetchone()
    ap = con.execute("SELECT ap.start, pr.name prov FROM appointments ap JOIN providers pr ON pr.id=ap.provider_id WHERE ap.patient_id=? AND ap.status='booked' "
                     "AND ap.start>=? ORDER BY ap.start LIMIT 1", (p["id"], iso(now() - timedelta(hours=2)))).fetchone()
    due = sum(b["balance"] for b in (H["bill_detail"](con, x["id"]) for x in con.execute("SELECT id FROM claims WHERE patient_id=?", (p["id"],))) if b)
    where_bn = f"বেড {bed['label']} এ ভর্তি" if bed else (f"{when(ap['start'], True)} এ {ap['prov']} এর কাছে অ্যাপয়েন্টমেন্ট" if ap else "এখন ভর্তি নেই, কোনো অ্যাপয়েন্টমেন্টও নেই")
    where_en = f"in bed {bed['label']}" if bed else (f"booked with {ap['prov']} on {when(ap['start'], False)}" if ap else "not admitted and has no upcoming visit")
    r["link"] = H["url_for"]("patient", pid=p["id"])
    r["ask"] = [[x, x] for x in ([f"{p['mrn']} er bill koto", f"{p['mrn']} er profile kholo"] if B else [f"What is {p['mrn']}'s bill", f"Open the profile of {p['mrn']}"])]
    return say(r, B, f"{bn(p['mrn'])}: {p['name']}, {where_bn}। বাকি {tk(due, True)}। কভার: {p['payer'] or 'নিজে পরিশোধ'}।",
               f"{p['mrn']} is {p['name']}, {where_en}. Owes {tk(due, False)}. Cover: {p['payer'] or 'self-pay'}.", r["link"])


def p_impact(con, a, r, B, H):
    import roi
    x = roi.report(con, 30 if a.get("month") else 7)
    r["link"] = H["url_for"]("impact")
    top = x["agents"][0]["name"] if x["agents"] else None
    return say(r, B, f"গত {bn(x['days'])} দিনে এজেন্টরা {bn(x['tasks'])}টা কাজ করেছে, প্রায় {bn(round(x['hours'], 1))} ঘণ্টা স্টাফ সময় বেঁচেছে, মানে {tk(x['money'], True)}।"
                     + (f" সবচেয়ে বেশি: {top}।" if top else "") + f" এই হারে মাসে প্রায় {tk(x['per_month_money'], True)}।",
               f"In the last {x['days']} days the agents did {x['tasks']} tasks and saved about {x['hours']:.1f} staff hours, worth {tk(x['money'], False)}."
               + (f" Most from {top}." if top else "") + f" At this pace that's about {tk(x['per_month_money'], False)} a month.")


def p_surge(con, a, r, B, H):
    import surge
    r["link"] = H["url_for"]("surge_page")
    return say(r, B, surge.summary(con, True), surge.summary(con, False))


def p_followups(con, a, r, B, H):
    import followup
    s = followup.summary(con)
    r["link"] = H["url_for"]("followups")
    return say(r, B, f"{bn(s['active'])}টা ওষুধের কোর্স চলছে, {bn(s['ending'])}টা দুই দিনের মধ্যে শেষ। ফলো-আপ ভিজিট বাকি {bn(s['visits_open'])}টা, দেরি {bn(s['visits_late'])}টা। "
                     f"বকেয়া বিল {bn(s['dues'])}টা, মোট {bn(s['dues_total'])} টাকা, দেরি {bn(s['dues_late'])}টা।",
               f"{s['active']} medicine courses running, {s['ending']} end within 2 days. {s['visits_open']} follow-up visits waiting, {s['visits_late']} overdue. "
               f"{s['dues']} bills to collect, {s['dues_total']:,} taka in total, {s['dues_late']} late.")


def p_ambulance(con, a, r, B, H):
    import ambulance
    st = ambulance.stats(con)
    new = con.execute("SELECT COUNT(*) FROM amb_requests WHERE status='new'").fetchone()[0]
    r["link"] = H["url_for"]("ambulances")
    return say(r, B, f"{bn(st['fleet'])}টা অ্যাম্বুলেন্সের মধ্যে {bn(st['free'])}টা খালি। চলমান ট্রিপ {bn(st['open'])}টা।"
                     + (f" {bn(new)}টা অনুরোধে এখনো অ্যাম্বুলেন্স পাঠানো হয়নি!" if new else ""),
               f"{st['free']} of {st['fleet']} ambulances are free, {st['open']} trips under way."
               + (f" {new} requests still need an ambulance sent!" if new else ""))


PROPOSE = {
    "followups": p_followups,
    "ambulance": p_ambulance,
    "surge": p_surge,
    "impact": p_impact,
    "patient_info": p_patient_info,
    "cancel_visit": p_visit("cancel_visit"), "no_show": p_visit("no_show"), "move_visit": p_visit("move_visit"), "missed_all": p_missed_all,
    "assign_bed": p_assign_bed, "place_one": p_place_one, "place_beds": p_place_all, "bed_clean": p_bed_state("bed_clean"), "bed_service": p_bed_state("bed_service"), "bed_request": p_bed_request,
    "set_shift": p_set_shift, "fill_gap": p_fill_gap,
    "order_stock": p_order, "approve_po": p_po("approve_po"), "receive_po": p_po("receive_po"), "stock_count": p_count,
    "take_payment": p_payment, "print_bill": p_open("print_bill"), "open_profile": p_open("open_profile"), "register": p_register,
    "reply_message": p_msg("reply_message"), "mark_handled": p_msg("mark_handled"), "take_over": p_msg("take_over"),
    "list_decisions": p_list_decisions, "approve_decision": p_decide("approve_decision"), "reject_decision": p_decide("reject_decision"),
    "help": p_help,
}


# ------------------------------------------------------------------ running an action after a yes

def run(con, action, p, who, H):
    """Returns (ok, english, bangla, link)."""
    U = H["url_for"]
    if action in ("cancel_visit", "no_show"):
        a = con.execute("SELECT ap.*, pt.name FROM appointments ap JOIN patients pt ON pt.id=ap.patient_id WHERE ap.id=? AND ap.status='booked'", (p["aid"],)).fetchone()
        if not a:
            return False, "That visit has already changed.", "এই ভিজিট আগেই বদলে গেছে।", None
        st = "cancelled" if action == "cancel_visit" else "no-show"
        db.write(con, who, "UPDATE appointments SET status=? WHERE id=?", (st, a["id"]))
        if action == "cancel_visit":
            db.write(con, who, "UPDATE slots SET status='free' WHERE id=?", (a["slot_id"],))
        db.log(con, who, st, "appointments", a["id"], "by voice")
        return (True, f"{a['name']}'s visit is {st}." + (" The slot is open again." if st == "cancelled" else ""),
                f"{a['name']} এর ভিজিট {'বাতিল হয়েছে, স্লট আবার খালি' if st == 'cancelled' else 'no-show মার্ক হয়েছে'}।", U("schedule"))
    if action == "missed_all":
        rows = con.execute("SELECT id FROM appointments WHERE date(start)=? AND status='booked' AND start<?",
                           (date.today().isoformat(), iso(now() - timedelta(minutes=90)))).fetchall()
        for x in rows:
            db.write(con, who, "UPDATE appointments SET status='no-show' WHERE id=?", (x["id"],))
        db.log(con, who, "no-show", "appointments", None, f"{len(rows)} missed visits marked no-show by voice")
        return True, f"{len(rows)} visits marked no-show.", f"{bn(len(rows))}টা ভিজিট no-show মার্ক হয়েছে।", U("schedule")
    if action == "move_visit":
        ok, msg = H["move_appointment"](con, who, p["aid"], p["slot"])
        return ok, msg, ("অ্যাপয়েন্টমেন্ট সরানো হয়েছে, রোগী এসএমএস পাবেন।" if ok else "সময়টা এইমাত্র নেওয়া হয়ে গেছে, আবার বলুন।"), U("schedule")
    if action == "assign_bed":
        req = con.execute("SELECT br.*, p.name FROM bed_requests br JOIN patients p ON p.id=br.patient_id WHERE br.id=? AND br.status='waiting'", (p["req"],)).fetchone()
        bed = con.execute("SELECT * FROM beds WHERE id=? AND status='available'", (p["bed"],)).fetchone()
        if not req or not bed:
            return False, "That bed or request just changed.", "বেড বা রিকোয়েস্টটা এইমাত্র বদলে গেছে।", U("beds")
        db.write(con, who, "UPDATE beds SET status='occupied', patient_id=? WHERE id=?", (req["patient_id"], bed["id"]))
        db.write(con, who, "INSERT INTO admissions (patient_id, bed_id, admitted_at, expected_discharge, status) VALUES (?,?,?,?,?)",
                 (req["patient_id"], bed["id"], iso(now()), (date.today() + timedelta(days=3)).isoformat(), "admitted"))
        db.write(con, who, "UPDATE bed_requests SET status='placed' WHERE id=?", (req["id"],))
        db.log(con, who, "assigned", "beds", bed["id"], f"{req['name']} to {bed['label']} by voice")
        return True, f"{req['name']} is admitted to bed {bed['label']}.", f"{req['name']} কে বেড {bed['label']} এ ভর্তি করা হয়েছে।", U("beds") + f"#bed-{bed['id']}"
    if action == "move_bed":
        a = con.execute("SELECT ad.*, p.name, b.label old FROM admissions ad JOIN patients p ON p.id=ad.patient_id JOIN beds b ON b.id=ad.bed_id "
                        "WHERE ad.id=? AND ad.status='admitted'", (p["adm"],)).fetchone()
        bed = con.execute("SELECT * FROM beds WHERE id=? AND status='available'", (p["bed"],)).fetchone()
        if not a or not bed:
            return False, "That bed just changed.", "বেডটা এইমাত্র বদলে গেছে।", U("beds")
        db.write(con, who, "UPDATE beds SET status='cleaning', patient_id=NULL WHERE id=?", (a["bed_id"],))
        db.write(con, who, "UPDATE beds SET status='occupied', patient_id=? WHERE id=?", (a["patient_id"], bed["id"]))
        db.write(con, who, "UPDATE admissions SET bed_id=? WHERE id=?", (bed["id"], a["id"]))
        db.log(con, who, "moved", "beds", bed["id"], f"{a['name']} from {a['old']} to {bed['label']} by voice")
        return True, f"{a['name']} moved to {bed['label']}. {a['old']} is being cleaned.", f"{a['name']} কে {bed['label']} এ সরানো হয়েছে। {a['old']} পরিষ্কারে গেছে।", U("beds")
    if action == "bed_clean":
        H["AGENTS"]["beds"].mark_clean(con, p["bed"], who)
        b = con.execute("SELECT label FROM beds WHERE id=?", (p["bed"],)).fetchone()
        return True, f"Bed {b['label']} is ready.", f"বেড {b['label']} তৈরি।", U("beds")
    if action == "bed_service":
        b = con.execute("SELECT * FROM beds WHERE id=? AND status IN ('available','blocked')", (p["bed"],)).fetchone()
        if not b:
            return False, "That bed is in use now.", "বেডটা এখন ব্যবহারে আছে।", U("beds")
        new = "blocked" if b["status"] == "available" else "available"
        db.write(con, who, "UPDATE beds SET status=? WHERE id=?", (new, b["id"]))
        db.log(con, who, "out of service" if new == "blocked" else "back in service", "beds", b["id"], f"{b['label']} by voice")
        return True, f"Bed {b['label']} is {'out of service' if new == 'blocked' else 'back in service'}.", f"বেড {b['label']} {'বন্ধ' if new == 'blocked' else 'আবার চালু'}।", U("beds")
    if action == "bed_request":
        db.write(con, who, "INSERT INTO bed_requests (patient_id, ward_id, source, priority, status, created_at) VALUES (?,?,?,?,?,?)",
                 (p["pid"], p["ward"], "Voice", "urgent" if p.get("urgent") else "routine", "waiting", iso(now())))
        db.log(con, who, "requested", "bed_requests", None, "Bed request by voice")
        return True, "Bed request added to the waiting list.", "বেড রিকোয়েস্ট অপেক্ষার তালিকায় যোগ হয়েছে।", U("beds") + "#waiting"
    if action == "set_shift":
        s = con.execute("SELECT * FROM staff WHERE id=?", (p["sid"],)).fetchone()
        db.write(con, who, "DELETE FROM shifts WHERE staff_id=? AND day=?", (s["id"], p["day"]))
        db.write(con, who, "DELETE FROM leave WHERE staff_id=? AND day=?", (s["id"], p["day"]))
        if p["kind"] in ("day", "night"):
            db.write(con, who, "INSERT INTO shifts (staff_id, ward_id, day, kind) VALUES (?,?,?,?)", (s["id"], p["ward"], p["day"], p["kind"]))
        elif p["kind"] == "leave":
            db.write(con, who, "INSERT INTO leave (staff_id, day) VALUES (?,?)", (s["id"], p["day"]))
        db.log(con, who, "rostered", "shifts", s["id"], f"{s['name']} {p['kind']} on {p['day']} by voice")
        closed = H["settle_gaps"](con, who)
        lab = {"day": "দিনের শিফটে", "night": "রাতের শিফটে", "off": "অফে", "leave": "ছুটিতে"}[p["kind"]]
        return (True, f"{s['name']} is on {p['kind']} on {p['day']}." + (f" {closed} gap closed." if closed else ""),
                f"{s['name']} কে {lab} দেওয়া হয়েছে।" + (" একটা খালি শিফট পূরণ হলো।" if closed else ""), U("staffing"))
    if action == "order_stock":
        it = con.execute("SELECT * FROM inventory WHERE id=?", (p["item"],)).fetchone()
        qty = p["qty"]
        total = qty * it["unit_cost"]
        limit = H["AGENTS"]["inventory"].APPROVAL_LIMIT
        sign = bool(it["controlled"]) or total > limit
        cur = db.write(con, who, "INSERT INTO purchase_orders (item_id, qty, total, status, created_by, created_at) VALUES (?,?,?,?,?,?)",
                       (it["id"], qty, total, "pending approval" if sign else "ordered", who, iso(now())))
        if sign:
            db.raise_exception(con, who, "po_approval", f"Approve order: {qty} × {it['item']}",
                               f"{H['money'](total)} from {it['supplier']}. Needs sign-off. On hand {it['on_hand']}.", {"type": "po", "po_id": cur.lastrowid})
        db.log(con, who, "drafted" if sign else "ordered", "purchase_orders", cur.lastrowid, f"{qty} × {it['item']} by voice")
        return (True, f"Order placed for {qty} {it['unit']} of {it['item']}" + (", waiting for sign-off." if sign else "."),
                f"{it['item']} {bn(qty)} {it['unit']} এর অর্ডার দেওয়া হয়েছে" + (", অনুমোদনের অপেক্ষায়।" if sign else "।"), U("supplies") + "#orders")
    if action == "approve_po":
        exc = next((e for e in con.execute("SELECT * FROM exceptions WHERE kind='po_approval' AND status='open'")
                    if json.loads(e["action"] or "{}").get("po_id") == p["po"]), None)
        if exc:
            msg = H["resolve"](con, exc["id"], "approve", who)
        else:
            db.write(con, who, "UPDATE purchase_orders SET status='ordered' WHERE id=? AND status='pending approval'", (p["po"],))
            msg = "Order approved"
        return True, f"{msg}.", "অর্ডার অনুমোদিত হয়েছে, সাপ্লায়ারের কাছে গেছে।", U("supplies") + "#orders"
    if action == "receive_po":
        po = con.execute("SELECT po.*, i.item FROM purchase_orders po JOIN inventory i ON i.id=po.item_id WHERE po.id=? AND po.status='ordered'", (p["po"],)).fetchone()
        if not po:
            return False, "That order has already changed.", "অর্ডারটা আগেই বদলে গেছে।", None
        db.write(con, who, "UPDATE inventory SET on_hand=on_hand+? WHERE id=?", (po["qty"], po["item_id"]))
        db.write(con, who, "UPDATE purchase_orders SET status='received' WHERE id=?", (po["id"],))
        db.log(con, who, "received", "purchase_orders", po["id"], f"{po['qty']} received by voice")
        return True, f"Received {po['qty']} of {po['item']}. Stock updated.", f"{po['item']} এর {bn(po['qty'])} রিসিভ হয়েছে, স্টক আপডেট হয়েছে।", U("supplies")
    if action == "stock_count":
        it = con.execute("SELECT * FROM inventory WHERE id=?", (p["item"],)).fetchone()
        diff = p["count"] - it["on_hand"]
        db.write(con, who, "UPDATE inventory SET on_hand=? WHERE id=?", (p["count"], it["id"]))
        db.log(con, who, "counted", "inventory", it["id"], f"{it['item']}: system {it['on_hand']}, counted {p['count']} ({diff:+d}) by voice")
        return True, f"{it['item']} corrected to {p['count']} ({diff:+d}).", f"{it['item']} এখন {bn(p['count'])} ({bn(f'{diff:+d}')})।", U("supplies")
    if action == "take_payment":
        left = p["amount"]
        bills = [b for b in (H["bill_detail"](con, x["id"]) for x in con.execute("SELECT id FROM claims WHERE patient_id=? ORDER BY id", (p["pid"],))) if b and b["balance"] > 0]
        if sum(b["balance"] for b in bills) < left:
            return False, "The balance changed. Nothing was taken.", "বাকির হিসাব বদলে গেছে, কিছু নেওয়া হয়নি।", None
        last = None
        for b in bills:   # oldest bill first
            if left <= 0:
                break
            pay = min(left, b["balance"])
            cur = db.write(con, who, "INSERT INTO payments (claim_id, patient_id, amount, method, reference, received_by, created_at) VALUES (?,?,?,?,?,?,?)",
                           (b["c"]["id"], p["pid"], pay, p["method"], "voice", who.replace("staff:", ""), iso(now())))
            db.log(con, who, "received payment", "claims", b["c"]["id"], f"{H['money'](pay)} by {p['method']} (voice)")
            last, left = cur.lastrowid, left - pay
        return True, f"Payment of {H['money'](p['amount'])} recorded.", f"{tk(p['amount'], True)} জমা নেওয়া হয়েছে।", U("receipt", pay_id=last)
    if action == "register":
        mrn = str(int(con.execute("SELECT MAX(CAST(mrn AS INTEGER)) FROM patients").fetchone()[0] or 204000) + 1)
        cur = db.write(con, who, "INSERT INTO patients (mrn, name, phone, payer, coverage_status, coverage_pct, language, channel, registered_at, admin_note) "
                                 "VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (mrn, p["name"], p["phone"], "Self pay", "none", 0, "Bangla", "SMS", iso(now()), "Registered by voice. Check ID and details."))
        db.log(con, who, "registered", "patients", cur.lastrowid, f"{p['name']} ({mrn}) by voice")
        return True, f"{p['name']} registered. MRN {mrn}.", f"{p['name']} রেজিস্টার হয়েছে। MRN {bn(mrn)}।", U("patient", pid=cur.lastrowid)
    if action == "reply_message":
        H["send_reply"](con, who, p["pid"], p["text"])
        return True, "Reply sent.", "রিপ্লাই পাঠানো হয়েছে।", U("messages", p=p["pid"])
    if action == "mark_handled":
        n = H["close_thread"](con, who, p["pid"])
        return True, f"{n} question(s) marked handled.", "handled মার্ক হয়েছে।", U("messages", p=p["pid"])
    if action == "take_over":
        rows = con.execute("SELECT * FROM chat_sessions WHERE patient_id=?", (p["pid"],)).fetchall()
        paused = 0 if rows and all(x["bot_paused"] for x in rows) else 1
        for x in rows:
            db.write(con, who, "UPDATE chat_sessions SET bot_paused=? WHERE id=?", (paused, x["id"]))
        db.log(con, who, "took over chat" if paused else "handed chat back to bot", "chat_sessions", p["pid"], "by voice")
        return True, "You're handling this chat now." if paused else "The bot is answering again.", \
            "এখন আপনি চ্যাটটা দেখছেন, বট চুপ।" if paused else "বট আবার উত্তর দিচ্ছে।", U("messages", p=p["pid"])
    if action in ("approve_decision", "reject_decision"):
        msg = H["resolve"](con, p["exc"], "approve" if action == "approve_decision" else "reject", who)
        return True, f"{msg}.", "অনুমোদন দেওয়া হয়েছে।" if action == "approve_decision" else "বাতিল করা হয়েছে।", U("exceptions")
    if action == "place_beds":
        before = {x["id"]: x["name"] for x in con.execute("SELECT br.id, p.name FROM bed_requests br JOIN patients p ON p.id=br.patient_id WHERE br.status='waiting'")}
        H["run_agent"](con, "beds")
        still = {x["id"] for x in con.execute("SELECT id FROM bed_requests WHERE status='waiting'")}
        placed = [n for i, n in before.items() if i not in still]
        waiting = [n for i, n in before.items() if i in still]
        en = (f"Placed {len(placed)}: " + ", ".join(placed) + "." if placed else "No one could be placed.") + \
             (f" Still waiting (ward full): " + ", ".join(waiting) + "." if waiting else "")
        bn_ = (f"{bn(len(placed))} জনকে বেডে বসানো হয়েছে: " + ", ".join(placed) + "।" if placed else "কাউকে বসানো যায়নি।") + \
              (" এখনো অপেক্ষায় (ওয়ার্ড ভর্তি): " + ", ".join(waiting) + "।" if waiting else "")
        return bool(placed), en, bn_, U("beds")
    return False, "Unknown action.", "অজানা কাজ।", None
