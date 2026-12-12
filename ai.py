"""Optional AI layer using Groq's free API (OpenAI-compatible).

Put your key in a .env file next to app.py:
    GROQ_API_KEY=gsk_...
    GROQ_MODEL=openai/gpt-oss-120b   (optional)

No key, no internet, or a rate-limit error: every function returns None and
the agents fall back to their normal rules. Only the minimum text is sent
(message body, visit reason, bill figures). No names, MRNs or phone numbers.
The one exception is the voice assistant: a staff member's spoken question goes
to Groq to be transcribed and understood, so a patient name they say goes too.
"""
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

ENV = Path(__file__).with_name(".env")
if ENV.exists():
    for line in ENV.read_text().splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

API_URL = os.environ.get("AI_BASE_URL", "https://api.groq.com/openai/v1") + "/chat/completions"
MODEL = os.environ.get("GROQ_MODEL") or "openai/gpt-oss-120b"
last_error = None


def key():
    return os.environ.get("GROQ_API_KEY", "").strip()


def enabled():
    return bool(key())


def status():
    if not enabled():
        return "off", "No API key. Agents use their built-in rules"
    if last_error:
        return "error", f"Last call failed: {last_error}. Agents fell back to rules"
    return "on", f"Groq · {MODEL}"


def _chat(system, user, max_tokens=300):
    """Call the model and return parsed JSON, or None on any problem."""
    global last_error
    if not enabled():
        return None
    payload = {
        "model": MODEL,
        "temperature": 0.2,
        # reasoning models spend tokens thinking first, so leave headroom
        "max_tokens": max_tokens + 800,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    if "gpt-oss" in MODEL:
        payload["reasoning_effort"] = "low"
    body = json.dumps(payload).encode()
    req = urllib.request.Request(API_URL, data=body, headers={
        "Authorization": f"Bearer {key()}", "Content-Type": "application/json", "User-Agent": "wardline/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.load(r)
        last_error = None
        return json.loads(data["choices"][0]["message"]["content"])
    except urllib.error.HTTPError as e:
        last_error = {429: "daily free limit reached", 401: "API key not accepted, check GROQ_API_KEY",
                      404: f"model '{MODEL}' not found, set GROQ_MODEL to a current Groq model"}.get(e.code, f"HTTP {e.code}")
    except Exception as e:  # network, timeout, bad JSON
        last_error = type(e).__name__
    return None


# ------------------------------------------------------------------ 1. patient messages

MESSAGE_PROMPT = """You are the front-desk assistant of a hospital in Bangladesh. You handle ADMIN questions only.
Patients may write in English, Bangla or Banglish (Bangla in English letters).

Classify the message and reply as JSON:
{"intent": "reschedule|cancel|documents|visiting|billing|directions|other|clinical", "reply": "..."}

Rules:
- "clinical" = anything about symptoms, pain, medicines, doses, test results, recovery, pregnancy or whether something is normal. For clinical, reply must be "".
- Never give medical advice, never guess a diagnosis, never promise a specific appointment time.
- For admin intents write a short, warm reply (max 2 sentences) in the same language style the patient used.
- Facts you may use: visiting hours 4 pm to 7 pm, two visitors at a time. Bring national ID or birth certificate, hospital card and insurance card. Bills are paid at the cash counter on the ground floor. The front desk confirms any new appointment time.
- If you are unsure, use intent "other" and reply ""."""


def read_message(body):
    out = _chat(MESSAGE_PROMPT, f"Patient message: {body}")
    if not out or "intent" not in out:
        return None
    return {"intent": str(out.get("intent", "other")).lower(), "reply": str(out.get("reply", "")).strip()}


# ------------------------------------------------------------------ 2. scheduling

CLINIC_PROMPT = """You route outpatient bookings at a hospital. Given the reason for a visit and a list of clinics,
pick the single best clinic. Do not give medical advice. Reply as JSON:
{"clinic_id": <id from the list>, "why": "<one short sentence, no diagnosis>"}
If the reason is too vague, choose Internal medicine."""


def suggest_clinic(reason, clinics):
    listing = "\n".join(f"{c['id']}: {c['clinic']}" for c in clinics)
    out = _chat(CLINIC_PROMPT, f"Clinics:\n{listing}\n\nReason for visit: {reason}", max_tokens=120)
    try:
        cid = int(out["clinic_id"])
        if any(c["id"] == cid for c in clinics):
            return {"clinic_id": cid, "why": str(out.get("why", "")).strip()}
    except (TypeError, KeyError, ValueError):
        pass
    return None


# ------------------------------------------------------------------ 3. billing

BILLING_PROMPT = """You write short notes for hospital billing staff. Explain in plain words, max 2 sentences,
why a bill was held and what the staff member should do next. No patient names. Reply as JSON: {"note": "..."}"""


def billing_note(facts):
    out = _chat(BILLING_PROMPT, json.dumps(facts), max_tokens=150)
    return str(out["note"]).strip() if out and out.get("note") else None


# ------------------------------------------------------------------ 3b. bed, staffing and supplies advisers
# Each gets facts computed from the database and returns short advice for the "Needs a person" queue.
# Nothing the AI says is written to beds, rosters or orders. A wrong pick is rejected by the checks below.

def _batch(prompt, cases, max_tokens=600):
    if not cases:
        return {}
    out = _chat(prompt, json.dumps(cases, ensure_ascii=False), max_tokens=max_tokens)
    res = {}
    for x in (out or {}).get("items", []) if isinstance(out, dict) else []:
        try:
            res[int(x["id"])] = x
        except (TypeError, KeyError, ValueError):
            pass
    return res


BED_PROMPT = """You help a hospital bed manager in Bangladesh. Each case is a patient waiting for a bed on a full ward.
You get facts only: beds being cleaned on that ward, patients due to go home today or tomorrow, free beds on other wards.
For each case write ONE short practical sentence (max 30 words) on the fastest admin way to free a bed:
chase a cleaning, prepare a due discharge, or consider another ward's bed with the doctor's agreement.
Never judge how sick a patient is, never give medical advice, never invent beds or names that are not in the facts.
Reply as JSON: {"items": [{"id": <case id>, "note": "..."}]}"""


def bed_advice(cases):
    return {k: str(v.get("note", "")).strip()[:300] for k, v in _batch(BED_PROMPT, cases).items() if v.get("note")}


COVER_PROMPT = """You help a hospital nurse manager in Bangladesh fill uncovered shifts.
Each gap lists candidate nurses who are free that day, with: home ward, shifts this week vs their limit, and whether
they worked the night before. Pick the ONE best candidate per gap: same ward first, then fewest shifts, never someone
coming off a night shift for a day shift. If none is suitable, set "staff_id" to null and suggest agency cover.
Only use staff ids that appear in that gap's candidates, and never the same nurse for two gaps on the same day.
Reply as JSON: {"items": [{"id": <gap id>, "staff_id": <id or null>, "why": "<max 20 words>"}]}"""


def cover_advice(gaps):
    res = {}
    for gid, v in _batch(COVER_PROMPT, gaps, max_tokens=700).items():
        ids = {c["id"] for g in gaps if g["id"] == gid for c in g["candidates"]}
        sid = v.get("staff_id")
        try:
            sid = int(sid) if sid is not None else None
        except (TypeError, ValueError):
            sid = None
        if sid is not None and sid not in ids:
            continue  # the model picked someone who isn't free: ignore it
        day = next(g["day"] for g in gaps if g["id"] == gid)
        if sid is not None and any(r["staff_id"] == sid and r["day"] == day for r in res.values()):
            continue  # already suggested for another gap that day
        res[gid] = {"staff_id": sid, "why": str(v.get("why", "")).strip()[:200], "day": day}
    return res


SUPPLY_PROMPT = """You review hospital stock for a supplies manager in Bangladesh. Each item has: units used in the last 7 days,
units used in the 7 days before, stock on hand, reorder point and days of stock left at the current rate.
For each item write ONE short sentence (max 30 words): is the use normal, rising or unusually high, and what the
manager should check (for example wastage, a ward using more than usual, or ordering more than the usual quantity).
Use only the numbers given. Never give medical advice.
Reply as JSON: {"items": [{"id": <item id>, "note": "..."}]}"""


def supply_review(items):
    return {k: str(v.get("note", "")).strip()[:300] for k, v in _batch(SUPPLY_PROMPT, items).items() if v.get("note")}


# ------------------------------------------------------------------ 4. voice assistant

STT_URL = os.environ.get("AI_BASE_URL", "https://api.groq.com/openai/v1") + "/audio/transcriptions"
STT_MODEL = os.environ.get("GROQ_STT_MODEL") or "whisper-large-v3-turbo"
STT_HINT = ("Wardline hospital, Dhaka. C ward e koyta bed khali? Waiting room e koyjon ache? "
            "Aj rate Paediatrics e koyjon nurse? Gloves koydin cholbe? Bill koto? বেড খালি, নার্স, বিল, স্যালাইন.")


def transcribe(audio, filename="voice.webm", mime="audio/webm"):
    """Speech to text with Groq Whisper. Returns the text, or None."""
    global last_error
    if not enabled():
        return None
    boundary = "----wardline" + os.urandom(8).hex()
    parts = []
    for name, value in (("model", STT_MODEL), ("prompt", STT_HINT), ("response_format", "json"), ("temperature", "0")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                 f"Content-Type: {mime}\r\n\r\n".encode() + audio + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(STT_URL, data=b"".join(parts), headers={
        "Authorization": f"Bearer {key()}", "Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": "wardline/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        last_error = None
        return (data.get("text") or "").strip()
    except urllib.error.HTTPError as e:
        last_error = {429: "daily free limit reached", 401: "API key not accepted, check GROQ_API_KEY",
                      400: "audio not accepted", 413: "recording too long"}.get(e.code, f"HTTP {e.code}")
    except Exception as e:
        last_error = type(e).__name__
    return None


VOICE_PROMPT = """You turn a hospital staff member's spoken request into ONE command for an admin dashboard.
They speak English, Bangla or Banglish. You never answer the question yourself; you only pick the command.

Questions:
- beds_free {"ward": "A|B|C|D|null"}   free beds. Wards: A General medicine, B Surgery, C Paediatrics (shishu), D High dependency (HDU, ICU)
- waiting_room {}                      who is waiting in outpatients
- nurses_on {"ward": "A|B|C|D|null", "shift": "day|night|null", "when": "today|tomorrow"}
- stock_days {"item": "<item in English, e.g. gloves, saline, N95, syringe, paracetamol>"}   how long a supply will last
- patient_bill {"name": "<patient name in English letters>"}
- messages_pending {}                   patient messages that still need a reply
- appointments_today {"doctor": "<doctor or clinic in English or null>"}   today's appointments, how many, who is next
- briefing {}                           today's update: what needs doing across the hospital
Screen:
- open_page {"page": "overview|exceptions|patients|schedule|beds|staffing|supplies|billing|packages|messages|agents|audit"}
- show {"page": "beds|supplies|messages|schedule|staffing|null", "filter": "available|due|cleaning|long|need|soon|ctrl|needs|nurse|queued|come|waiting|seen|open|late|missed|gaps"}
  filter the list on a page, e.g. "show free beds", "due out gulo dekhao", "low stock dekhao", "late patient der dekhao"
Actions (staff will confirm before anything happens):
- check_in {"name": "..."}        mark a booked outpatient as arrived
- mark_seen {"name": "..."}       doctor has seen a checked-in patient (bills the visit)
- discharge {"name": "..."}       discharge an admitted patient
- book {"name": "...", "doctor": "<doctor or clinic in English or null>", "day": "YYYY-MM-DD|null", "reason": "<short or null>"}
- issue_stock {"item": "<English>", "qty": <number>, "ward": "A|B|C|D|null"}
- place_beds {}                   place everyone on the bed waiting list ("waiting patient der bed e bosao")
- place_one {"name": "..."}       put ONE named waiting patient in a free bed of their ward ("Sadia Roy ke bed dao"); use assign_bed when a bed label is given
- run_agent {"agent": "scheduling|beds|staffing|inventory|billing|comms|all"}
- cancel_visit {"name": "..."} / no_show {"name": "..."} / missed_all {} (mark every missed visit today no-show)
- move_visit {"name": "...", "day": "YYYY-MM-DD|null"}
- assign_bed {"name": "...", "bed": "<label like A05>"}   put a waiting or admitted patient in that bed
- bed_clean {"bed": "A05"} / bed_service {"bed": "A05"} (take out of service or bring back)
- bed_request {"name": "...", "ward": "A|B|C|D", "urgent": true|false}
- set_shift {"name": "<nurse>", "day": "YYYY-MM-DD|null", "kind": "day|night|off|leave"}
- fill_gap {"ward": "A|B|C|D|null", "day": "YYYY-MM-DD|null", "kind": "day|night|null"}
- order_stock {"item": "<English>", "qty": <number|null>} / approve_po {"item": "<English or null>"} / receive_po {"item": "<English or null>"}
- stock_count {"item": "<English>", "count": <number>}
- take_payment {"name": "...", "amount": <number>, "method": "cash|bkash|nagad|card|bank"}
- print_bill {"name": "..."} / open_profile {"name": "..."}
- register {"name": "...", "phone": "<01...>"}
- reply_message {"name": "...", "text": "<the reply, in the language they want sent>"} / mark_handled {"name": "..."} / take_over {"name": "...", "back": true|false}
- list_decisions {} / approve_decision {"number": n} / reject_decision {"number": n}   items waiting on the Needs a person page
- help {}   what can I say
- ambulance {}   how many ambulances are free, open trips
- followups {}   whose medicine is running out, follow-up visits, overdue bills
- surge {}   which departments are under pressure / crisis / dengue load
- impact {"month": true|false}   how much time or money the agents saved
- patient_info {"name": "<6-digit MRN>"}   the user says only a patient's number
Every "name" above may instead be the patient's unique number (MRN, 6 digits like 204177). Keep it as digits.
Other:
- clinical {}   ANY question about symptoms, diagnosis, medicines, doses or treatment
- unknown {}

If PREVIOUS is given and the new words only change a detail (another ward, day, item or person, e.g. "ar B te?", "and tomorrow?"),
reuse the previous command with the changed args.
Reply as JSON: {"command": "...", "args": {...}, "lang": "bn|en"}
lang is "bn" if they spoke Bangla or Banglish, "en" if English.
Transliterate names into English letters (সাদিয়া রয় -> Sadia Roy). Today is {today}."""


def parse_voice(text, prev=None, page=None):
    from datetime import date as _d
    ctx = (f"PREVIOUS: {json.dumps(prev)}\n" if prev else "") + (f"Current page: {page}\n" if page else "")
    out = _chat(VOICE_PROMPT.replace("{today}", _d.today().strftime("%A %Y-%m-%d")), f"{ctx}Staff said: {text}", max_tokens=160)
    if not out or "command" not in out:
        return None
    return {"command": str(out["command"]), "args": out.get("args") or {}, "lang": "bn" if out.get("lang") == "bn" else "en"}


# ------------------------------------------------------------------ 5. advisers for the rule-based agents
# Surge, Ambulance, Follow-up, Payroll and Agreements keep exact rules for every action. The AI only reads the
# items they queued for a person (names, phone numbers and record numbers removed first) and adds one short
# note on what to do first. Nothing it says changes a record.

ADVISER_PROMPT = """You help hospital admin staff in Bangladesh. Role: {role}
You get items an automatic agent queued for a person, with names, phones and record numbers removed, plus a few facts.
For each item write ONE practical sentence (max 30 words): what to check or do first, and why it matters now.
Use only the facts given. Never give medical advice, never judge how sick anyone is, never invent numbers.
Reply as JSON: {{"items": [{{"id": <item id>, "note": "..."}}]}}"""

ROLES = {
    "surge": "you advise the emergency and outpatient lead on department pressure forecasts, beds, staff and stock to prepare",
    "ambulance": "you advise the ambulance dispatcher on requests waiting for a vehicle and on drivers who have not answered",
    "followup": "you advise the follow-up desk on patients who missed booking a visit, bills overdue, and pharmacy refill demand",
    "payroll": "you advise the hospital administrator reviewing a monthly payroll draft: compare with last month, overtime and leave",
    "agreements": "you advise the administrator on MOUs that are ending soon or still waiting for the other side to sign",
}


def adviser_notes(agent, cases, facts):
    if not cases or agent not in ROLES:
        return {}
    out = _chat(ADVISER_PROMPT.format(role=ROLES[agent]), json.dumps({"facts": facts, "items": cases}, ensure_ascii=False), max_tokens=500)
    res = {}
    for x in (out or {}).get("items", []) if isinstance(out, dict) else []:
        try:
            if str(x.get("note", "")).strip():
                res[int(x["id"])] = str(x["note"]).strip()[:300]
        except (TypeError, KeyError, ValueError):
            pass
    return res


CHIEF_PROMPT = """You are the coordinator of a hospital's admin agents in Bangladesh. You get the hospital's numbers before the run
and what each agent did. Write a brief for the duty manager: 2 short sentences on how the hospital stands, then the 3 most
important things for a person to do now, most urgent first, each max 15 words. Admin only, never medical advice, use only the facts.
Reply as JSON: {"brief": "...", "top": ["...", "...", "..."]}"""


def chief_brief(facts):
    out = _chat(CHIEF_PROMPT, json.dumps(facts, ensure_ascii=False), max_tokens=350)
    if not out or not out.get("brief"):
        return None
    return {"brief": str(out["brief"]).strip()[:500], "top": [str(t).strip()[:160] for t in (out.get("top") or [])][:3]}
