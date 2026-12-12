"""Rule-based operational agents. No external APIs, no clinical decisions.

Each agent reads what it needs, writes only through db.write() (which enforces
the permission map), logs every action, and escalates anything unusual to the
human exceptions queue.
"""
import re
import json
import math
from datetime import date, datetime, timedelta

import ai
import db
from db import iso, log, now, raise_exception, write

CURRENCY = "৳"

# Words that mean a message or booking note is clinical. Agents never answer these.
CLINICAL_WORDS = ["pain", "fever", "bleed", "blood", "dizzy", "breath", "chest", "vomit", "rash", "swelling",
                  "dose", "dosage", "medicine", "medication", "tablet", "side effect", "symptom", "infection",
                  "headache", "faint", "pregnan", "normal?", "worse", "allergy", "stitches"]


def is_clinical(text):
    t = (text or "").lower()
    return any(w in t for w in CLINICAL_WORDS)


def money(n):
    return f"{CURRENCY}{n:,.0f}"


# ------------------------------------------------------------------ scheduling

class SchedulingAgent:
    key = "scheduling"
    name = "Scheduling"
    summary = "Finds open slots, books visits, sends confirmations and reminders"
    ai_role = "Reads the reason for a visit and suggests the right clinic. A person still confirms"

    # English, Banglish and Bangla words, so the suggestion works even when the AI is off
    RULES = [(["knee", "bone", "fracture", "joint", "back pain", "sprain", "shoulder", "hatu", "haat", "hat ", "pa ", "komor", "kandh", "har ",
               "hadd", "mochka", "হাঁটু", "হাড়", "কোমর", "জোড়া", "মচকা", "কাঁধ"], "Orthopaedics"),
             (["child", "baby", "son", "daughter", "infant", "vaccin", "baccha", "bacha", "chele", "meye", "shishu", "tika", "বাচ্চা", "শিশু",
               "ছেলে", "মেয়ে", "টিকা"], "Paediatrics"),
             (["heart", "chest", "palpitation", "blood pressure", "bp", "buk", "pressure", "hridrog", "বুক", "হার্ট", "প্রেশার", "হৃদ"], "Cardiology"),
             (["pregnan", "antenatal", "period", "delivery", "gorbho", "pregnant", "mashik", "গর্ভ", "প্রেগন্যান্ট", "মাসিক", "ডেলিভারি"], "Obstetrics"),
             (["surgery", "lump", "hernia", "wound", "stitches", "post-op", "operation", "kata", "ghaa", "ga ", "chaka", "অপারেশন", "কাটা",
               "ঘা", "চাকা", "হার্নিয়া"], "General surgery")]

    def suggest(self, con, reason):
        clinics = [dict(r) for r in con.execute("SELECT id, clinic FROM providers")]
        out = ai.suggest_clinic(reason, clinics)
        if out:
            name = next(c["clinic"] for c in clinics if c["id"] == out["clinic_id"])
            return {"provider_id": out["clinic_id"], "clinic": name, "why": out["why"], "source": "ai"}
        t = reason.lower()
        name = next((c for words, c in self.RULES if any(w in t for w in words)), "Internal medicine")
        pid = next(c["id"] for c in clinics if c["clinic"] == name)
        return {"provider_id": pid, "clinic": name, "why": "Matched by keyword rules", "source": "rules"}

    def book(self, con, patient_id, provider_id, day, note=""):
        slot = con.execute("SELECT * FROM slots WHERE provider_id=? AND date(start)=? AND status='free' "
                           "AND start > ? ORDER BY start LIMIT 1", (provider_id, day, iso(now()))).fetchone()
        if not slot:
            nxt = con.execute("SELECT * FROM slots WHERE provider_id=? AND status='free' AND start > ? "
                              "ORDER BY start LIMIT 1", (provider_id, iso(now()))).fetchone()
            if not nxt:
                raise_exception(con, self.key, "no_slot", f"No open slots for provider #{provider_id}",
                                "All slots in the next 14 days are booked.")
                return None, "No open slots in the next 14 days, sent to the exceptions queue"
            slot = nxt
        write(con, self.key, "UPDATE slots SET status='booked' WHERE id=?", (slot["id"],))
        cur = write(con, self.key,
                    "INSERT INTO appointments (patient_id, provider_id, slot_id, start, status, note, created_by, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (patient_id, provider_id, slot["id"], slot["start"], "booked", note, self.key, iso(now())))
        appt_id = cur.lastrowid
        p = con.execute("SELECT * FROM patients WHERE id=?", (patient_id,)).fetchone()
        prov = con.execute("SELECT * FROM providers WHERE id=?", (provider_id,)).fetchone()
        when = datetime.fromisoformat(slot["start"])
        write(con, self.key, "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at) "
                             "VALUES (?,?,?,?,?,?,?)",
              (patient_id, "out", "confirmation",
               f"Your visit with {prov['name']} is booked for {when:%a %d %b, %H:%M} in {prov['room']}. "
               f"Reply R to reschedule.", "queued", iso(now()), iso(now())))
        log(con, self.key, "booked", "appointments", appt_id, f"{p['name']} with {prov['name']} at {when:%d %b %H:%M}")
        msg = f"Booked {p['name']} with {prov['name']} at {when:%a %d %b, %H:%M}"
        if slot["start"][:10] != day:
            msg += " (first open slot after the requested day)"
        if is_clinical(note):
            raise_exception(con, self.key, "clinical_note", f"Booking note for {p['name']} mentions symptoms",
                            f'Note: "{note}". Booked as requested. A nurse should review whether triage is needed.',
                            {"type": "ack"})
            msg += ". The note mentions symptoms, so a nurse was asked to review it"
        return appt_id, msg

    def run(self, con):
        """Queue reminders for visits in the next 24 hours."""
        rows = con.execute("SELECT a.*, p.name pname, pr.name prov, pr.room FROM appointments a "
                           "JOIN patients p ON p.id=a.patient_id JOIN providers pr ON pr.id=a.provider_id "
                           "WHERE a.status='booked' AND a.reminded=0 AND a.start BETWEEN ? AND ?",
                           (iso(now()), iso(now() + timedelta(hours=24)))).fetchall()
        for a in rows:
            when = datetime.fromisoformat(a["start"])
            write(con, self.key, "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at) "
                                 "VALUES (?,?,?,?,?,?,?)",
                  (a["patient_id"], "out", "reminder",
                   f"Reminder: your visit with {a['prov']} is at {when:%H:%M} on {when:%a %d %b}, {a['room']}. "
                   f"Please arrive 15 minutes early with your hospital card.", "queued", iso(now()), iso(now())))
            write(con, self.key, "UPDATE appointments SET reminded=1 WHERE id=?", (a["id"],))
            log(con, self.key, "reminded", "messages", a["patient_id"],
                f"Reminder SMS to {a['pname']} for {a['prov']} at {when:%a %H:%M}")
        if rows:
            log(con, self.key, "reminders", "messages", None, f"{len(rows)} reminders queued")
        return f"{len(rows)} reminders queued for visits in the next 24 hours"


# ------------------------------------------------------------------ beds

class BedAgent:
    key = "beds"
    name = "Bed management"
    summary = "Matches waiting patients to free beds and tracks cleaning turnover"
    ai_role = "When a ward is full, looks at cleaning, due discharges and other wards and suggests the fastest way to free a bed. Rules still place every patient"

    def run(self, con):
        reqs = con.execute("SELECT r.*, p.name pname, w.name wname FROM bed_requests r JOIN patients p ON p.id=r.patient_id "
                           "JOIN wards w ON w.id=r.ward_id WHERE r.status='waiting' "
                           "ORDER BY CASE r.priority WHEN 'urgent' THEN 0 ELSE 1 END, r.created_at").fetchall()
        placed = 0
        blocked = []
        for r in reqs:
            bed = con.execute("SELECT * FROM beds WHERE ward_id=? AND status='available' ORDER BY label LIMIT 1",
                              (r["ward_id"],)).fetchone()
            if not bed:
                cleaning = con.execute("SELECT COUNT(*) c FROM beds WHERE ward_id=? AND status='cleaning'",
                                       (r["ward_id"],)).fetchone()["c"]
                hint = f"{cleaning} {'bed' if cleaning == 1 else 'beds'} in cleaning on this ward." if cleaning else "No beds in cleaning on this ward."
                eid = raise_exception(con, self.key, "no_bed", f"No free bed in {r['wname']} for {r['pname']}",
                                      f"Priority: {r['priority']}. Source: {r['source']}. {hint} "
                                      f"Approve to keep waiting, or reject to cancel the request.",
                                      {"type": "bed_wait", "request_id": r["id"]})
                blocked.append((eid, r))
                continue
            write(con, self.key, "UPDATE beds SET status='occupied', patient_id=? WHERE id=?", (r["patient_id"], bed["id"]))
            cur = write(con, self.key, "INSERT INTO admissions (patient_id, bed_id, admitted_at, expected_discharge, status) "
                                       "VALUES (?,?,?,?,?)",
                        (r["patient_id"], bed["id"], iso(now()), (date.today() + timedelta(days=3)).isoformat(), "admitted"))
            write(con, self.key, "UPDATE bed_requests SET status='placed' WHERE id=?", (r["id"],))
            log(con, self.key, "assigned", "beds", bed["id"], f"{r['pname']} to {bed['label']} ({r['priority']})")
            placed += 1
        noted = self._advise(con, blocked)
        return f"{placed} of {len(reqs)} waiting patients placed in beds" + (f", AI advice on {noted} full-ward cases" if noted else "")

    def _advise(self, con, blocked):
        if not blocked or not ai.enabled():
            return 0
        cases = []
        for eid, r in blocked:
            cleaning = [x["label"] for x in con.execute("SELECT label FROM beds WHERE ward_id=? AND status='cleaning'", (r["ward_id"],))]
            due = [f"{x['label']} due {x['expected_discharge']}" for x in con.execute(
                "SELECT b.label, a.expected_discharge FROM admissions a JOIN beds b ON b.id=a.bed_id WHERE b.ward_id=? AND a.status='admitted' "
                "AND a.expected_discharge<=? ORDER BY a.expected_discharge", (r["ward_id"], (date.today() + timedelta(days=1)).isoformat()))]
            other = [f"{x['label']} ({x['name']})" for x in con.execute(
                "SELECT b.label, w.name FROM beds b JOIN wards w ON w.id=b.ward_id WHERE b.status='available' AND b.ward_id<>? ORDER BY b.label LIMIT 4",
                (r["ward_id"],))]
            cases.append({"id": eid, "ward": r["wname"], "priority": r["priority"], "beds_in_cleaning": cleaning,
                          "due_out_by_tomorrow": due, "free_on_other_wards": other})
        notes = ai.bed_advice(cases)
        for eid, note in notes.items():
            db.ai_note(con, self.key, eid, note)
        return len(notes)

    def mark_clean(self, con, bed_id, actor="staff"):
        write(con, actor, "UPDATE beds SET status='available' WHERE id=? AND status='cleaning'", (bed_id,))
        log(con, actor, "cleaned", "beds", bed_id, "Bed ready")


# ------------------------------------------------------------------ staffing

class StaffingAgent:
    key = "staffing"
    name = "Staffing"
    summary = "Builds the 7-day nurse roster from occupancy, leave and rest rules"
    ai_role = "For every uncovered shift, picks the best free nurse from the ones the rules allow and says why. A person still assigns"

    def run(self, con, start=None):
        start = start or date.today()
        days = [start + timedelta(days=i) for i in range(7)]
        write(con, self.key, "DELETE FROM shifts WHERE day >= ? AND day <= ?", (days[0].isoformat(), days[-1].isoformat()))
        wards = con.execute("SELECT * FROM wards").fetchall()
        leave = {(r["staff_id"], r["day"]) for r in con.execute("SELECT * FROM leave")}
        count = {}
        last = {}  # staff_id -> (day, kind)
        gaps = 0
        gap_list = []
        for d in days:
            ds = d.isoformat()
            for w in wards:
                occupied = con.execute("SELECT COUNT(*) c FROM beds WHERE ward_id=? AND status='occupied'", (w["id"],)).fetchone()["c"]
                need = max(1, math.ceil(occupied / w["nurse_ratio"]))
                pool = con.execute("SELECT * FROM staff WHERE ward_id=? ORDER BY role DESC, id", (w["id"],)).fetchall()
                for kind in ("day", "night"):
                    assigned = 0
                    # fewest shifts first so the load spreads evenly
                    for s in sorted(pool, key=lambda s: count.get(s["id"], 0)):
                        if assigned >= need:
                            break
                        sid = s["id"]
                        if (sid, ds) in leave or count.get(sid, 0) >= s["max_shifts"]:
                            continue
                        prev = last.get(sid)
                        if prev and prev[0] == ds:
                            continue  # one shift per day
                        if prev and kind == "day" and prev[1] == "night" and prev[0] == (d - timedelta(days=1)).isoformat():
                            continue  # rest after a night shift
                        write(con, self.key, "INSERT INTO shifts (staff_id, ward_id, day, kind) VALUES (?,?,?,?)",
                              (sid, w["id"], ds, kind))
                        count[sid] = count.get(sid, 0) + 1
                        last[sid] = (ds, kind)
                        assigned += 1
                    if assigned < need:
                        gaps += 1
                        gap_list.append((w, ds, kind))
                        raise_exception(con, self.key, "shortfall",
                                        f"{w['name']} {kind} shift on {d:%a %d %b} is {need - assigned} {'nurse' if need - assigned == 1 else 'nurses'} short",
                                        f"Needs {need} for {occupied} occupied beds at 1:{w['nurse_ratio']}. "
                                        f"Covered {assigned}. Arrange agency cover or a float nurse.",
                                        {"type": "ack", "gap": [w["id"], ds, kind]})
        total = sum(count.values())
        log(con, self.key, "rostered", "shifts", None, f"{total} shifts over 7 days, {gaps} gaps")
        noted = self._advise(con, gap_list, leave, count)
        return f"Roster built: {total} shifts over 7 days, {gaps} shifts short" + (f", AI suggested cover for {noted}" if noted else "")

    def _advise(self, con, gap_list, leave, count):
        if not gap_list or not ai.enabled():
            return 0
        gaps = []
        for w, ds, kind in gap_list[:12]:   # keep one call small
            eid = con.execute("SELECT id FROM exceptions WHERE status='open' AND kind='shortfall' AND action=?",
                              (json.dumps({"type": "ack", "gap": [w["id"], ds, kind]}),)).fetchone()
            if not eid:
                continue
            busy = {x["staff_id"] for x in con.execute("SELECT staff_id FROM shifts WHERE day=?", (ds,))}
            prev = (date.fromisoformat(ds) - timedelta(days=1)).isoformat()
            nights = {x["staff_id"] for x in con.execute("SELECT staff_id FROM shifts WHERE day=? AND kind='night'", (prev,))}
            cands = []
            for st in con.execute("SELECT s.*, w.name wname FROM staff s JOIN wards w ON w.id=s.ward_id"):
                if st["id"] in busy or (st["id"], ds) in leave or count.get(st["id"], 0) >= st["max_shifts"]:
                    continue
                if kind == "day" and st["id"] in nights:
                    continue
                cands.append({"id": st["id"], "home_ward": st["wname"], "same_ward": st["ward_id"] == w["id"],
                              "shifts_this_week": count.get(st["id"], 0), "limit": st["max_shifts"], "night_before": st["id"] in nights})
            gaps.append({"id": eid["id"], "ward": w["name"], "day": ds, "shift": kind, "candidates": cands[:10]})
        picks = ai.cover_advice(gaps)
        for gid, p in picks.items():
            g = next(x for x in gaps if x["id"] == gid)
            c = next((x for x in g["candidates"] if x["id"] == p["staff_id"]), None)
            if c:
                c = {**c, "name": con.execute("SELECT name FROM staff WHERE id=?", (c["id"],)).fetchone()["name"]}
            note = (f"Suggested cover: {c['name']} ({'this ward' if c['same_ward'] else 'float from ' + c['home_ward']}). {p['why']}"
                    if c else f"No suitable nurse is free. {p['why'] or 'Book agency cover.'}")
            db.ai_note(con, self.key, gid, note)
        return len(picks)


# ------------------------------------------------------------------ inventory

class InventoryAgent:
    key = "inventory"
    name = "Supplies"
    summary = "Watches stock levels and raises purchase orders below the reorder point"
    APPROVAL_LIMIT = 50000
    ai_role = "Compares this week's use with last week's and flags unusual use or wastage on items being reordered. Rules still place every order"

    def run(self, con):
        low = con.execute("SELECT * FROM inventory WHERE on_hand < reorder_level").fetchall()
        auto = held = 0
        po_exc = {}
        for it in low:
            open_po = con.execute("SELECT id FROM purchase_orders WHERE item_id=? AND status IN ('pending approval','ordered')",
                                  (it["id"],)).fetchone()
            if open_po:
                continue
            total = it["reorder_qty"] * it["unit_cost"]
            needs_ok = it["controlled"] or total > self.APPROVAL_LIMIT
            status = "pending approval" if needs_ok else "ordered"
            cur = write(con, self.key, "INSERT INTO purchase_orders (item_id, qty, total, status, created_by, created_at) "
                                       "VALUES (?,?,?,?,?,?)", (it["id"], it["reorder_qty"], total, status, self.key, iso(now())))
            if needs_ok:
                why = "a controlled drug" if it["controlled"] else f"over the {money(self.APPROVAL_LIMIT)} auto-approve limit"
                po_exc[it["id"]] = raise_exception(con, self.key, "po_approval", f"Approve order: {it['reorder_qty']} × {it['item']}",
                                f"{money(total)} from {it['supplier']}. Needs sign-off because it is {why}. "
                                f"On hand {it['on_hand']}, reorder point {it['reorder_level']}.",
                                {"type": "po", "po_id": cur.lastrowid})
                held += 1
            else:
                auto += 1
            log(con, self.key, "ordered" if not needs_ok else "drafted", "purchase_orders", cur.lastrowid,
                f"{it['reorder_qty']} × {it['item']} ({money(total)})")
        noted = self._review(con, po_exc)
        return f"{auto} orders placed, {held} waiting for approval" + (f", {noted} unusual-use notes from AI" if noted else "")

    def _review(self, con, po_exc):
        """Rules pick items whose use jumped; the AI explains each in a sentence for the manager."""
        if not ai.enabled():
            return 0
        wk1 = (now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M")
        wk2 = (now() - timedelta(days=14)).strftime("%Y-%m-%d %H:%M")
        items, ids = [], {}
        for it in con.execute("SELECT * FROM inventory WHERE on_hand IS NOT NULL"):
            last = -(con.execute("SELECT COALESCE(SUM(delta),0) FROM stock_moves WHERE item_id=? AND delta<0 AND ts>=?", (it["id"], wk1)).fetchone()[0])
            before = -(con.execute("SELECT COALESCE(SUM(delta),0) FROM stock_moves WHERE item_id=? AND delta<0 AND ts>=? AND ts<?",
                                   (it["id"], wk2, wk1)).fetchone()[0])
            jump = before and last >= 1.5 * before and last - before >= 5
            if not (jump or it["id"] in po_exc):
                continue
            daily = last / 7 if last else 0
            items.append({"id": it["id"], "item": it["item"], "unit": it["unit"], "used_last_7_days": last, "used_7_days_before": before,
                          "on_hand": it["on_hand"], "reorder_point": it["reorder_level"], "usual_order_qty": it["reorder_qty"],
                          "days_left": round(it["on_hand"] / daily, 1) if daily else None})
            ids[it["id"]] = (jump, it)
        notes = ai.supply_review(items[:15])
        n = 0
        for iid, note in notes.items():
            jump, it = ids.get(iid, (False, None))
            if not it:
                continue
            eid = po_exc.get(iid)
            if jump and not eid:
                eid = raise_exception(con, self.key, "unusual_use", f"Unusual use: {it['item']}",
                                      "Use this week is at least 1.5 times last week. Check for wastage or a change on a ward.", {"type": "ack"})
            if eid:
                db.ai_note(con, self.key, eid, note)
                n += 1
        return n


# ------------------------------------------------------------------ billing

class BillingAgent:
    key = "billing"
    name = "Billing"
    summary = "Compiles charges, checks coverage and submits claims"
    ai_role = "Writes a plain-language note explaining why a bill was held and what to do next"

    PREFIX = {"Medicine": "MED", "IV fluid": "IVF", "Consumable": "CON", "Test": "LAB", "Procedure": "PRO"}
    GROUP = {"Medicine": "Medicines", "IV fluid": "IV fluids and saline", "Consumable": "Consumables",
             "Test": "Tests and investigations", "Procedure": "Procedures"}

    def _items(self, con, patient_id, admission_id=None):
        """Unbilled medicines, fluids, consumables and services issued to the patient."""
        if admission_id:
            rows = con.execute("SELECT * FROM patient_items WHERE patient_id=? AND claim_id IS NULL AND admission_id=? ORDER BY id",
                               (patient_id, admission_id)).fetchall()
        else:
            rows = con.execute("SELECT * FROM patient_items WHERE patient_id=? AND claim_id IS NULL AND admission_id IS NULL ORDER BY id",
                               (patient_id,)).fetchall()
        merged = {}
        for r in rows:  # one bill line per product, quantities added up
            k = (r["item_id"], r["price"])
            if k in merged:
                merged[k]["qty"] += r["qty"]
                merged[k]["ids"].append(r["id"])
            else:
                merged[k] = {"code": f"{self.PREFIX.get(r['category'], 'ITM')}-{r['item_id']:03d}", "desc": f"{r['name']} ({r['unit']})" if r["unit"] in ("bag", "vial", "ampoule", "bottle", "nebule", "hour") else r["name"],
                             "qty": r["qty"], "amount": r["price"], "cat": self.GROUP.get(r["category"], "Other"), "ids": [r["id"]]}
        order = list(self.GROUP.values())
        lines = sorted(merged.values(), key=lambda m: (order.index(m["cat"]) if m["cat"] in order else 99, m["desc"]))
        return [(m["code"], m["desc"], m["qty"], m["amount"], m["cat"]) for m in lines], [i for m in lines for i in m["ids"]]

    def _claim(self, con, patient, lines, source, source_id, item_ids=()):
        total = sum(l[3] * l[2] for l in lines)
        cov = patient["coverage_status"]
        if cov == "expired":
            note = ai.billing_note({"reason": "insurance policy not active", "payer": patient["payer"],
                                    "bill_total": money(total), "options": ["bill patient directly", "ask patient to renew policy"]})
            detail = (f"{note} " if note else "") + (f"{patient['payer']} policy {patient['policy_no']} is not active. "
                      f"Bill of {money(total)} is on hold. Approve to bill the patient directly.")
            if note:
                detail = "AI note: " + detail
            raise_exception(con, self.key, "coverage", f"Coverage expired for {patient['name']}", detail,
                            {"type": "self_pay", "patient_id": patient["id"], "source": source, "source_id": source_id})
            return None
        payer_share = round(total * patient["coverage_pct"] / 100) if cov == "active" else 0
        status = "submitted" if cov == "active" else "patient invoice"
        cur = write(con, self.key, "INSERT INTO claims (patient_id, payer, total, payer_share, patient_share, status, created_at) "
                                   "VALUES (?,?,?,?,?,?,?)",
                    (patient["id"], patient["payer"], total, payer_share, total - payer_share, status, iso(now())))
        for code, desc, qty, amount, cat in lines:
            write(con, self.key, "INSERT INTO charges (patient_id, source, source_id, code, description, qty, amount, claim_id, category) "
                                 "VALUES (?,?,?,?,?,?,?,?,?)", (patient["id"], source, source_id, code, desc, qty, amount, cur.lastrowid, cat))
        for i in item_ids:
            write(con, self.key, "UPDATE patient_items SET claim_id=? WHERE id=?", (cur.lastrowid, i))
        log(con, self.key, status, "claims", cur.lastrowid, f"{patient['name']}: {money(total)}")
        return cur.lastrowid

    def apply_packages(self, con):
        """Add each ward's admission kit and daily items, and each clinic's visit items, without anyone typing them.
        Every line has a key, so running this again never adds the same thing twice."""
        added = 0
        pk = {}
        for r in con.execute("SELECT k.*, i.item, i.category, i.unit, i.price, i.on_hand FROM packages k "
                             "JOIN inventory i ON i.id=k.item_id WHERE i.price IS NOT NULL"):
            pk.setdefault((r["scope"], r["trigger"]), []).append(r)

        def add(pid, row, qty, key, adm_id, when):
            nonlocal added
            if con.execute("SELECT 1 FROM patient_items WHERE auto_key=?", (key,)).fetchone():
                return
            write(con, self.key, "INSERT INTO patient_items (patient_id, item_id, name, category, unit, qty, price, admission_id, "
                                 "issued_by, issued_at, auto_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (pid, row["item_id"], row["item"], row["category"], row["unit"], qty, row["price"], adm_id, self.key, when, key))
            if row["on_hand"] is not None:
                write(con, self.key, "UPDATE inventory SET on_hand=MAX(0, on_hand-?) WHERE id=?", (qty, row["item_id"]))
            added += 1

        stays = con.execute("SELECT a.*, w.code FROM admissions a JOIN beds b ON b.id=a.bed_id JOIN wards w ON w.id=b.ward_id "
                            "WHERE a.status='admitted' OR (a.status='discharged' AND a.billed=0)").fetchall()
        for a in stays:
            start = datetime.fromisoformat(a["admitted_at"])
            end = datetime.fromisoformat(a["discharged_at"]) if a["discharged_at"] else now()
            days = max(1, (end.date() - start.date()).days)
            for row in pk.get((f"ward:{a['code']}", "admission"), []):
                add(a["patient_id"], row, row["qty"], f"adm{a['id']}-kit-{row['id']}", a["id"], a["admitted_at"])
            for day in range(1, days + 1):
                when = iso(min(start + timedelta(days=day - 1, hours=8), end))
                for row in pk.get((f"ward:{a['code']}", "daily"), []):
                    add(a["patient_id"], row, row["qty"], f"adm{a['id']}-d{day}-{row['id']}", a["id"], when)
        for ap in con.execute("SELECT a.*, pr.clinic FROM appointments a JOIN providers pr ON pr.id=a.provider_id "
                              "WHERE a.status='completed'").fetchall():
            for row in pk.get((f"clinic:{ap['clinic']}", "visit"), []):
                add(ap["patient_id"], row, row["qty"], f"appt{ap['id']}-{row['id']}", None, ap["start"])
        if added:
            log(con, self.key, "packages", "patient_items", None, f"{added} package items added automatically")
        return added

    def run(self, con, force_self_pay=None):
        done = 0
        auto = self.apply_packages(con)
        adms = con.execute("SELECT a.*, b.ward_id FROM admissions a JOIN beds b ON b.id=a.bed_id "
                           "WHERE a.status='discharged' AND a.billed=0").fetchall()
        for a in adms:
            p = dict(con.execute("SELECT * FROM patients WHERE id=?", (a["patient_id"],)).fetchone())
            if force_self_pay == ("admission", a["id"]):
                p["coverage_status"] = "none"
            w = con.execute("SELECT * FROM wards WHERE id=?", (a["ward_id"],)).fetchone()
            nights = max(1, (datetime.fromisoformat(a["discharged_at"]).date() - datetime.fromisoformat(a["admitted_at"]).date()).days)
            lines = [(f"BED-{w['code']}", f"{w['name']} bed day", nights, w["day_rate"], "Room and nursing"),
                     ("NUR-STD", "Nursing care", nights, 1200, "Room and nursing"),
                     ("ADM-FEE", "Admission and records", 1, 800, "Admission and records")]
            extra, ids = self._items(con, p["id"], a["id"])
            if self._claim(con, p, lines + extra, "admission", a["id"], ids):
                write(con, self.key, "UPDATE admissions SET billed=1 WHERE id=?", (a["id"],))
                done += 1
        appts = con.execute("SELECT a.*, pr.clinic FROM appointments a JOIN providers pr ON pr.id=a.provider_id "
                            "WHERE a.status='completed'").fetchall()
        for a in appts:
            p = dict(con.execute("SELECT * FROM patients WHERE id=?", (a["patient_id"],)).fetchone())
            if force_self_pay == ("appointment", a["id"]):
                p["coverage_status"] = "none"
            extra, ids = self._items(con, p["id"])
            if self._claim(con, p, [("OPD-CON", f"{a['clinic']} consultation", 1, 1000, "Consultation")] + extra,
                           "appointment", a["id"], ids):
                write(con, self.key, "UPDATE appointments SET status='billed' WHERE id=?", (a["id"],))
                done += 1
        # outpatient extras with no visit to ride on (a counter sale): bill them now, no button needed
        for r in con.execute("SELECT DISTINCT patient_id FROM patient_items WHERE claim_id IS NULL AND admission_id IS NULL "
                             "AND patient_id NOT IN (SELECT patient_id FROM appointments WHERE status IN ('booked','checked in','completed') "
                             "AND date(start)=date('now','localtime'))").fetchall():
            if self.bill_items_now(con, r["patient_id"]):
                done += 1
        return f"{auto} package items added, {done} bills created from {len(adms)} discharges and {len(appts)} visits"

    def bill_items_now(self, con, patient_id, actor="staff"):
        """A pharmacy bill for outpatient items that are not part of a stay or a visit bill yet."""
        p = dict(con.execute("SELECT * FROM patients WHERE id=?", (patient_id,)).fetchone())
        if p["coverage_status"] == "expired":
            p["coverage_status"] = "none"  # counter sale: the patient pays, the expired policy is flagged on the profile
        lines, ids = self._items(con, patient_id)
        if not lines:
            return None
        return self._claim(con, p, lines, "pharmacy", patient_id, ids)


# ------------------------------------------------------------------ communications

class CommsAgent:
    key = "comms"
    name = "Patient messages"
    summary = "Sends discharge packs and surveys, answers admin questions, routes clinical ones to nurses"
    ai_role = "Understands any message (English, Bangla, Banglish), drafts admin replies, flags clinical ones"

    ADMIN_REPLIES = [
        (["reschedul", "move my appointment", "change my appointment", "another time", "afternoon"],
         "We can move your visit. Reply with a day that suits you and the front desk will confirm a new time."),
        (["document", "bring", "paper", "card"],
         "Please bring your national ID or birth certificate, your hospital card if you have one, and your insurance card."),
        (["visiting", "visit hours", "visitor"],
         "Visiting hours are 4 pm to 7 pm daily. Two visitors per patient at a time."),
        (["bill", "payment", "invoice", "pay"],
         "Our billing desk will send your invoice by SMS. You can pay at the cash counter on the ground floor."),
    ]

    def run(self, con):
        # 1. answer or route new inbound messages
        inbound = con.execute("SELECT m.*, p.name pname FROM messages m JOIN patients p ON p.id=m.patient_id "
                              "WHERE m.direction='in' AND m.status='new'").fetchall()
        answered = routed = 0
        for m in inbound:
            rule_clinical = is_clinical(m["body"])
            read = None if rule_clinical else ai.read_message(m["body"])
            if rule_clinical or (read and read["intent"] == "clinical"):
                write(con, self.key, "UPDATE messages SET status='with nurse' WHERE id=?", (m["id"],))
                who = "the keyword check" if rule_clinical else "AI"
                raise_exception(con, self.key, "clinical_message", f"Clinical question from {m['pname']}",
                                f'"{m["body"]}". Flagged by {who}, not answered. Approve once a nurse has called the patient back.',
                                {"type": "ack", "message_id": m["id"]})
                routed += 1
                continue
            reply, kind = None, "reply"
            if read and read["reply"] and read["intent"] not in ("other", "clinical") and not is_clinical(read["reply"]):
                reply, kind = read["reply"], "AI reply"
            if not reply:
                reply = next((r for keys, r in self.ADMIN_REPLIES if any(k in m["body"].lower() for k in keys)), None)
            if not reply:
                write(con, self.key, "UPDATE messages SET status='with front desk' WHERE id=?", (m["id"],))
                raise_exception(con, self.key, "unmatched_message", f"Message from {m['pname']} needs a person",
                                f'"{m["body"]}". No safe automatic reply.', {"type": "ack", "message_id": m["id"]})
                routed += 1
                continue
            write(con, self.key, "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at) "
                                 "VALUES (?,?,?,?,?,?,?)",
                  (m["patient_id"], "out", kind, reply, "queued", iso(now()), iso(now())))
            write(con, self.key, "UPDATE messages SET status='answered' WHERE id=?", (m["id"],))
            log(con, self.key, "AI replied" if kind == "AI reply" else "replied", "messages", m["id"],
                f'{m["pname"]} asked "{m["body"][:60]}" → {reply[:80]}')
            answered += 1

        # 2. discharge packs and follow-up surveys
        packs = 0
        for a in con.execute("SELECT a.*, p.name pname FROM admissions a JOIN patients p ON p.id=a.patient_id "
                             "WHERE a.status='discharged'"):
            sent = con.execute("SELECT 1 FROM messages WHERE patient_id=? AND kind='discharge pack'", (a["patient_id"],)).fetchone()
            if sent:
                continue
            write(con, self.key, "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at) "
                                 "VALUES (?,?,?,?,?,?,?)",
                  (a["patient_id"], "out", "discharge pack",
                   "You have been discharged. Your care team's written instructions are in your discharge folder. "
                   "For questions about your recovery, call the ward nurse station.", "queued", iso(now()), iso(now())))
            survey_at = datetime.fromisoformat(a["discharged_at"]) + timedelta(days=2)
            write(con, self.key, "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at) "
                                 "VALUES (?,?,?,?,?,?,?)",
                  (a["patient_id"], "out", "survey",
                   "How was your stay? Reply with a number from 1 to 5. Your answer helps us improve.",
                   "scheduled", iso(survey_at), iso(now())))
            log(con, self.key, "discharge pack", "messages", a["patient_id"],
                f"Discharge pack sent to {a['pname']}, survey set for {survey_at:%a %d %b}")
            packs += 1

        # 3. release anything due
        due = con.execute("SELECT COUNT(*) c FROM messages WHERE direction='out' AND status IN ('queued','scheduled') "
                          "AND send_at <= ?", (iso(now()),)).fetchone()["c"]
        write(con, self.key, "UPDATE messages SET status='sent' WHERE direction='out' AND status IN ('queued','scheduled') "
                             "AND send_at <= ?", (iso(now()),))
        log(con, self.key, "processed", "messages", None,
            f"{answered} answered, {routed} routed to staff, {packs} discharge packs, {due} sent")
        return f"{answered} answered, {routed} routed to staff, {packs} discharge packs, {due} messages sent"


SURGE_SEND = None   # set by the app: send(chat_id, text, inline_keyboard) on Telegram


# ------------------------------------------------------------------ AI advice for the rule-based agents

_PHONE = re.compile(r"\+?\d[\d\s-]{7,}\d")


def scrub(con, text):
    """Remove people's names, phone numbers and record numbers before anything goes to the AI."""
    text = text or ""
    names = set()
    for sql in ("SELECT name FROM patients", "SELECT name FROM staff", "SELECT name FROM amb_requests", "SELECT driver FROM ambulances"):
        try:
            names.update(r[0] for r in con.execute(sql) if r[0] and len(r[0]) > 2)
        except Exception:
            pass
    for n in sorted(names, key=len, reverse=True):
        if n in text:
            text = text.replace(n, "[person]")
    text = _PHONE.sub("[phone]", text)
    return re.sub(r"\b\d{6,}\b", "[number]", text)


def advise_open(con, key, facts=None, limit=8):
    """Add an AI note to this agent's open Needs-a-person items that have none yet. Returns how many got one."""
    if not ai.enabled():
        return 0
    rows = con.execute("SELECT id, kind, summary, detail FROM exceptions WHERE agent=? AND status='open' AND (ai_note IS NULL OR ai_note='') "
                       "ORDER BY id DESC LIMIT ?", (key, limit)).fetchall()
    cases = [{"id": r["id"], "kind": r["kind"], "summary": scrub(con, r["summary"]), "detail": scrub(con, r["detail"])[:400]} for r in rows]
    notes = ai.adviser_notes(key, cases, facts or {})
    for eid, note in notes.items():
        if any(c["id"] == eid for c in cases):
            db.ai_note(con, key, eid, note)
    return len(notes)


def _with_ai(msg, n):
    return msg + (f", AI advice on {n} items" if n else "")


class SurgeAgent:
    key = "surge"
    name = "Surge Radar"
    summary = "Predicts department pressure from visits, last year's curve, weather and season; warns doctors and proposes a playbook"
    ai_role = "Reads each pressure alert and stock or bed warning and says what to prepare first. Rules still make every forecast"

    def run(self, con):
        import surge
        msg = surge.run(con, send=SURGE_SEND)
        return _with_ai(msg, advise_open(con, self.key, {"free_beds": con.execute("SELECT COUNT(*) FROM beds WHERE status='available'").fetchone()[0]}))


class AmbulanceAgent:
    key = "ambulance"
    name = "Ambulance"
    summary = "Suggests the nearest free ambulance, tells the driver, the patient and the emergency team, and chases anything left waiting"
    ai_role = "Reads requests left waiting and suggests what the dispatcher should do first. Rules still pick the nearest ambulance"

    def run(self, con):
        import ambulance
        msg = ambulance.check(con)
        f = {"free_ambulances": con.execute("SELECT COUNT(*) FROM ambulances WHERE status='available'").fetchone()[0],
             "open_requests": con.execute("SELECT COUNT(*) FROM amb_requests WHERE status NOT IN ('closed','cancelled','arrived')").fetchone()[0]}
        return _with_ai(msg, advise_open(con, self.key, f))


CURRENT_ROLE = None   # set by the app: the signed-in person's role, for the few decisions only one role may make
FOLLOW_SEND = None   # set by the app: send(chat_id, text, inline_keyboard) on Telegram
FOLLOW_BASE = None   # set by the app: the public web address patients can open


class FollowUpAgent:
    key = "followup"
    name = "Follow-up care"
    summary = "Reminds patients of the medicines staff entered, when a course runs out, the follow-up visit and bills due; flags what the pharmacy will need"
    ai_role = "Reads missed follow-ups, overdue bills and refill demand and suggests who to call first. Reminders still come only from what staff entered"

    def run(self, con):
        import followup
        c = followup.run(con, send=FOLLOW_SEND, base=(FOLLOW_BASE() if FOLLOW_BASE else ""))
        msg = (f"{c['dose']} dose reminders, {c['low']} running-out alerts, {c['visit']} visit reminders, {c['pay']} payment reminders"
               + (f", {c['flag']} items for a person" if c["flag"] else ""))
        return _with_ai(msg, advise_open(con, self.key))


class PayrollAgent:
    key = "payroll"
    name = "Payroll"
    summary = "Builds last month's pay draft from the roster and leave, then asks a person to approve it. Never pays or changes a salary"
    ai_role = "Compares the draft with last month, overtime and leave, and points out anything to check before approving. Never approves"

    def run(self, con):
        import payroll
        msg = payroll.check(con)
        runs = con.execute("SELECT id, month, total_net, status FROM pay_runs ORDER BY month DESC LIMIT 2").fetchall()
        f = {"runs": [{"month": r["month"], "total_net": r["total_net"], "status": r["status"]} for r in runs]}
        if runs:
            f.update(dict(con.execute("SELECT COUNT(*) employees, ROUND(SUM(ot_hours)) overtime_hours, SUM(ot_hours > 40) over_40h_overtime, "
                                      "SUM(leave_days) leave_days, ROUND(SUM(leave_cut)) leave_cut FROM pay_lines WHERE run_id=?", (runs[0]["id"],)).fetchone()))
        return _with_ai(msg, advise_open(con, self.key, f))


class AgreementsAgent:
    key = "agreements"
    name = "Agreements"
    summary = "Warns when an MOU is about to end or the other side has not signed. Never signs or edits an agreement"
    ai_role = "Reads agreements ending or waiting for a signature and says which to act on first. Never signs or edits"

    def run(self, con):
        import mou
        return _with_ai(mou.check(con), advise_open(con, self.key))


AGENTS = {a.key: a for a in (SchedulingAgent(), BedAgent(), StaffingAgent(), InventoryAgent(), BillingAgent(), CommsAgent(), SurgeAgent(),
                             AmbulanceAgent(), FollowUpAgent(), PayrollAgent(), AgreementsAgent())}


# ------------------------------------------------------------------ human actions

def discharge(con, admission_id, actor="staff"):
    """Clinician-confirmed discharge. Hands the admin follow-up to the agents."""
    a = con.execute("SELECT a.*, p.name pname FROM admissions a JOIN patients p ON p.id=a.patient_id WHERE a.id=?",
                    (admission_id,)).fetchone()
    if not a or a["status"] != "admitted":
        return "Admission not found or already discharged"
    db.write(con, actor, "UPDATE admissions SET status='discharged', discharged_at=? WHERE id=?", (iso(now()), admission_id))
    db.write(con, actor, "UPDATE beds SET status='cleaning', patient_id=NULL WHERE id=?", (a["bed_id"],))
    log(con, actor, "discharged", "admissions", admission_id, f"{a['pname']}, clinician confirmed")
    # bill straight away: the ward package and anything staff added go on the bill automatically
    try:
        AGENTS["billing"].run(con)
        billed = con.execute("SELECT billed FROM admissions WHERE id=?", (admission_id,)).fetchone()["billed"]
    except db.PermissionDenied:
        billed = 0
    return (f"{a['pname']} discharged. Bed sent to cleaning. "
            + ("The bill was created automatically with every item from the stay" if billed
               else "The bill is waiting for a person because the insurance needs checking"))


def resolve(con, exc_id, decision, actor="staff"):
    e = con.execute("SELECT * FROM exceptions WHERE id=?", (exc_id,)).fetchone()
    if not e or e["status"] != "open":
        return "Already resolved"
    action = json.loads(e["action"] or "{}")
    t = action.get("type")
    if t == "po":
        db.write(con, actor, "UPDATE purchase_orders SET status=? WHERE id=?",
                 ("ordered" if decision == "approve" else "rejected", action["po_id"]))
    elif t == "payroll":
        import payroll
        if CURRENT_ROLE and CURRENT_ROLE() != "Admin":
            return "Only the Admin role can decide payroll"
        if decision == "approve" and not payroll.approve(con, actor, action["run_id"]):
            return "That payroll was already approved"
        db.write(con, actor, "UPDATE exceptions SET status=?, resolved_by=?, resolved_at=? WHERE id=?",
                 ("approved" if decision == "approve" else "rejected", actor, iso(now()), exc_id))
        log(con, actor, "approved" if decision == "approve" else "rejected", "exceptions", exc_id, e["summary"])
        return "Payroll approved. Pay the salaries, then mark it paid on the Payroll page" if decision == "approve" else "Left as a draft. Fix it on the Payroll page"
    elif t == "surge_stock" and decision == "approve":
        made = []
        for iid in action.get("items", []):
            it = con.execute("SELECT * FROM inventory WHERE id=?", (iid,)).fetchone()
            if it:
                cur = db.write(con, actor, "INSERT INTO purchase_orders (item_id, qty, total, status, created_by, created_at) VALUES (?,?,?,?,?,?)",
                               (it["id"], it["reorder_qty"], it["reorder_qty"] * it["unit_cost"], "ordered", actor, iso(now())))
                log(con, actor, "ordered", "purchase_orders", cur.lastrowid, f"{it['reorder_qty']} × {it['item']} (surge playbook)")
                made.append(it["item"])
        db.write(con, actor, "UPDATE exceptions SET status='approved', resolved_by=?, resolved_at=? WHERE id=?", (actor, iso(now()), exc_id))
        log(con, actor, "approved", "exceptions", exc_id, e["summary"])
        return f"Approved. {len(made)} orders placed"
    elif t == "bed_wait" and decision == "reject":
        db.write(con, actor, "UPDATE bed_requests SET status='cancelled' WHERE id=?", (action["request_id"],))
    elif t == "self_pay" and decision == "approve":
        db.write(con, actor, "UPDATE exceptions SET status='approved', resolved_by=?, resolved_at=? WHERE id=?",
                 (actor, iso(now()), exc_id))
        AGENTS["billing"].run(con, force_self_pay=(action["source"], action["source_id"]))
        log(con, actor, "approved", "exceptions", exc_id, e["summary"])
        return "Approved. Patient invoice created"
    if action.get("message_id") and decision == "approve":
        db.write(con, actor, "UPDATE messages SET status='handled by staff' WHERE id=?", (action["message_id"],))
    status = "approved" if decision == "approve" else "rejected"
    db.write(con, actor, "UPDATE exceptions SET status=?, resolved_by=?, resolved_at=? WHERE id=?",
             (status, actor, iso(now()), exc_id))
    log(con, actor, status, "exceptions", exc_id, e["summary"])
    return f"{status.capitalize()}: {e['summary']}"
