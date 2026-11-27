"""Optional AI layer using Groq's free API (OpenAI-compatible).

Put your key in a .env file next to app.py:
    GROQ_API_KEY=gsk_...
    GROQ_MODEL=openai/gpt-oss-120b   (optional)

No key, no internet, or a rate-limit error: every function returns None and
the agents fall back to their normal rules. Only the minimum text is sent
(message body, visit reason, bill figures). No names, MRNs or phone numbers.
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
