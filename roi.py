"""Agent impact (ROI). Counts the work the agents actually did, from the audit log and the tables they wrote,
and turns it into staff time and money using minutes-per-task the hospital can change on the Impact page.

The counts are real. The minutes and the hourly cost are the hospital's own estimates, shown and editable."""
import json
from datetime import datetime, timedelta

from db import now

# key, label, agent, minutes a person would spend by hand, what is counted
TASKS = [
    ("reminders", "Appointment reminders sent", "scheduling", 2, "a phone call to remind the patient"),
    ("bookings", "Visits booked by the agent or chatbot", "scheduling", 4, "taking a booking on the phone"),
    ("serial", "Live serial updates on Telegram", "comms", 1.5, "a patient calling to ask when their turn is"),
    ("replies", "Patient questions answered", "comms", 3, "reading and answering a message"),
    ("discharge", "Discharge packs sent", "comms", 10, "preparing discharge instructions"),
    ("beds", "Patients placed in beds", "beds", 8, "finding a bed and updating the board"),
    ("roster", "Weekly rosters built", "staffing", 180, "building a 7-day nurse roster by hand"),
    ("orders", "Purchase orders raised", "inventory", 15, "checking stock and writing an order"),
    ("bills", "Bills and insurance claims made", "billing", 20, "adding up charges and filing a claim"),
    ("ambulance", "Ambulance trips coordinated", "ambulance", 8, "phoning drivers, the caller and the emergency team"),
    ("followup", "Medicine, visit and payment reminders", "followup", 1, "calling or texting each patient by hand"),
    ("voice", "Actions done by voice", "voice", 1, "clicks and typing saved per action"),
]
AGENT_NAMES = {"scheduling": "Scheduling", "comms": "Patient messages", "beds": "Bed management", "staffing": "Staffing",
               "inventory": "Supplies", "billing": "Billing", "voice": "Voice assistant", "ambulance": "Ambulance", "followup": "Follow-up care"}
DEFAULT_RATE = 150      # ৳ per staff hour (roughly a ৳26,000 monthly salary over 176 hours)
WEEK_HOURS = 48         # one full-time staff member's week


def settings(con):
    row = con.execute("SELECT value FROM settings WHERE key='roi'").fetchone()
    s = json.loads(row["value"]) if row else {}
    mins = {k: float(s.get("minutes", {}).get(k, m)) for k, _, _, m, _ in TASKS}
    return {"minutes": mins, "rate": float(s.get("rate", DEFAULT_RATE))}


def save(con, who, minutes, rate):
    import db
    val = json.dumps({"minutes": minutes, "rate": rate})
    if con.execute("SELECT 1 FROM settings WHERE key='roi'").fetchone():
        db.write(con, who, "UPDATE settings SET value=? WHERE key='roi'", (val,))
    else:
        db.write(con, who, "INSERT INTO settings (key, value) VALUES ('roi', ?)", (val,))
    db.log(con, who, "updated", "settings", None, f"Impact estimates: ৳{rate:g}/hour")


def counts(con, since):
    s = since.strftime("%Y-%m-%d %H:%M")
    q = lambda sql, *a: con.execute(sql, (s,) + a).fetchone()[0] or 0
    audit = lambda actor, *actions: q("SELECT COUNT(*) FROM audit_log WHERE ts>=? AND actor=? AND action IN (%s)" % ",".join("?" * len(actions)),
                                      actor, *actions)
    return {
        "reminders": audit("scheduling", "reminded"),
        "bookings": q("SELECT COUNT(*) FROM appointments WHERE created_at>=? AND created_by='scheduling'"),
        "serial": audit("comms", "serial update"),
        "replies": audit("comms", "replied") + q("SELECT COUNT(*) FROM messages WHERE created_at>=? AND direction='in' AND status='answered by bot'"),
        "discharge": audit("comms", "discharge pack"),
        "beds": audit("beds", "assigned"),
        # one roster a week is the real manual job, however often the agent rebuilds it
        "roster": len({datetime.fromisoformat(r[0][:10]).isocalendar()[:2] for r in con.execute(
            "SELECT ts FROM audit_log WHERE ts>=? AND actor='staffing' AND action='rostered'", (s,))}),
        "orders": audit("inventory", "ordered", "drafted"),
        "bills": audit("billing", "submitted", "patient invoice"),
        "voice": q("SELECT COUNT(*) FROM audit_log WHERE ts>=? AND detail LIKE '%by voice%'"),
        "ambulance": q("SELECT COUNT(*) FROM audit_log WHERE ts>=? AND action='dispatched' AND entity='amb_requests'"),
        "followup": q("SELECT COUNT(*) FROM messages WHERE created_at>=? AND kind IN ('dose reminder','medicine running out','medicine ended','follow-up visit','payment reminder')"),
    }


def report(con, days=7):
    st = settings(con)
    since = now() - timedelta(days=days)
    first = con.execute("SELECT MIN(ts) FROM audit_log WHERE actor NOT IN ('system')").fetchone()[0]
    have_days = max(1, min(days, (now() - datetime.fromisoformat(first)).days + 1)) if first else 1
    c = counts(con, since)
    rows = []
    for k, label, agent, _, what in TASKS:
        m = st["minutes"][k]
        mins = c[k] * m
        rows.append({"key": k, "label": label, "agent": agent, "agent_name": AGENT_NAMES[agent], "what": what,
                     "count": c[k], "each": m, "hours": mins / 60, "money": mins / 60 * st["rate"]})
    hours = sum(r["hours"] for r in rows)
    money = hours * st["rate"]
    tasks = sum(r["count"] for r in rows)
    by_agent = {}
    for r in rows:
        by_agent[r["agent_name"]] = by_agent.get(r["agent_name"], 0) + r["hours"]
    top = max(by_agent.values(), default=0) or 1
    agents = sorted(({"name": k, "hours": v, "pct": round(v / top * 100)} for k, v in by_agent.items() if v), key=lambda x: -x["hours"])
    weekly = sum(r["hours"] for r in rows if r["key"] == "roster")      # a weekly job: never scale it up from a few days
    per_week = (hours - weekly) / have_days * 7 + (weekly if have_days <= 7 else weekly / (have_days / 7))
    escalated = con.execute("SELECT COUNT(*) FROM exceptions WHERE created_at>=?", (since.strftime("%Y-%m-%d %H:%M"),)).fetchone()[0]
    return {"days": days, "have_days": have_days, "rows": rows, "tasks": tasks, "hours": hours, "money": money,
            "rate": st["rate"], "per_week_hours": per_week, "per_month_money": per_week * 52 / 12 * st["rate"],
            "fte": per_week / WEEK_HOURS, "agents": agents, "escalated": escalated,
            "auto_share": round(tasks / (tasks + escalated) * 100) if tasks + escalated else 0}
