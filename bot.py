"""Patient chatbot: answers patients and books, moves or cancels visits, on the web chat page and on Telegram.

How it stays safe
- Slots, doctors, fees and times come from the database or the fixed FACTS below. The AI only reads
  what the patient wants; it never invents a slot or a price.
- Symptom or medicine questions go to a nurse. Emergency words get the emergency number at once.
- A new patient is registered with name and phone, and the front desk is told when they book.
- Staff can take over any chat; the bot then stays quiet until they hand it back.
"""
import json
import re
from datetime import date, datetime, timedelta

import ai
import db
from db import iso, now
from voice import is_bangla, bn

FEE = 1000
EMERGENCY = re.compile(r"(chest pain|can'?t breathe|cannot breathe|not breathing|unconscious|fainted|heavy bleeding|bleeding a lot|seizure|"
                       r"stroke|suicide|বুকে ব্যথা|বুক ব্যথা|শ্বাস নিতে|শ্বাসকষ্ট|অজ্ঞান|প্রচুর রক্ত|খিঁচুনি|"
                       r"buke betha|buke batha|shash nite|onggan|ojjan)", re.I)
BOOK_WORDS = re.compile(r"(book|appointment|appoinment|serial|siriyal|সিরিয়াল|সিরিয়াল|অ্যাপয়েন্ট|অ্যাপয়েন্ট|বুক|"
                        r"dekhate chai|dekhabo|dekhaite|daktar|doctor|ডাক্তার|ডাক্তার|ডক্টর|consult)", re.I)
RESCHED_WORDS = re.compile(r"(reschedul|change.*(time|appointment)|move.*(visit|appointment)|somoy (bodl|change)|অন্য সময়|সময় বদল|"
                           r"time change|date change|পিছিয়ে|pichiye|ager din|onno din)", re.I)
CANCEL_WORDS = re.compile(r"(cancel|batil|বাতিল|ক্যান্সেল|asbo na|আসবো না|ashbo na)", re.I)
MINE_WORDS = re.compile(r"(my appointment|amar appointment|amar serial|আমার সিরিয়াল|আমার অ্যাপয়েন্ট|kobe amar|when is my|কবে আমার)", re.I)
BASE_URL = None   # set by the app: the public web address patients can open
CARE_WORDS = re.compile(r"(amar oshudh|amar osudh|amar medicine|my medicine|my medication|oshudher somoy|ওষুধের সময়|আমার ওষুধ|ওষুধ কখন|medicine time|amar bokeya|আমার বকেয়া|বকেয়া|how much do i owe|my balance|my bill|amar bill)", re.I)
HUMAN_WORDS = re.compile(r"(human|agent|manush|মানুষ|staff|front desk|reception|kotha bolte|কথা বলতে|call me)", re.I)
RESET_WORDS = re.compile(r"^\s*(?:(?:menu|start|/start|hi|hello|hey|salam|assalamu\w*|stop|thak|baad)\b|মেনু|আসসালামু|হ্যালো|থাক|বাদ)", re.I)
YES = re.compile(r"^\s*(?:(?:yes|y|ha|haa|haan|hya|hm|ok|okay|ji|thik ache|confirm)\b|জি|হ্যাঁ|হ্যা|হা|ঠিক আছে)", re.I)
NO = re.compile(r"^\s*(?:(?:no|n|na|nah|lagbe na)\b|না|নাহ|লাগবে না)", re.I)
BN_TO_EN = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


BANGLISH = re.compile(r"\b(ami|amar|apni|apnar|ache|achhe|nai|chai|korte|korbo|nite|dite|kobe|koto|kokhon|kothay|ki|keno|aro|somoy|din|"
                      r"aj|ajke|kal|porshu|daktar|dekhate|dekhabo|serial|bacchar|baccha|jor|betha|batha|pete|matha|hat|pa|"
                      r"assalamu|alaikum|salam|haan|ha|na|thik|dhonnobad|bhai|apu|hobe|lagbe|jabe|ashbo|asbo)\b", re.I)
ENGLISH = re.compile(r"\b(i|my|me|the|is|are|want|need|when|what|where|how|book|appointment|tomorrow|today|please|can|could|"
                     r"would|cancel|change|time|hello|hi|thanks|thank|doctor|visit|yes|no|more|another|earliest)\b", re.I)
CLINIC_WORDS = [(r"(bacch|baccha|বাচ্চা|শিশু|chele|meye|ছেলে|মেয়ে|newborn|infant)", "child"),
                (r"(hatu|হাঁটু|haddi|হাড়|komor|কোমর|ghar|ঘাড়|fracture|bhanga|ভাঙা)", "bone joint knee back"),
                (r"(cardio|buk|বুক|heart|হার্ট|প্রেশার|pressure|bp)", "heart chest"),
                (r"(pregnan|gorbho|গর্ভ|pet e baccha|period|mashik|মাসিক)", "pregnancy"),
                (r"(operation|অপারেশন|surgery|সার্জারি|hernia|appendix|ghaa|ঘা)", "surgery")]


def lang_of(text, prev):
    if is_bangla(text) and re.search(r"[\u0980-\u09FF]", text):
        return "bn"
    words = re.findall(r"[a-zA-Z]+", text)
    if not words:
        return prev
    b, e = len(BANGLISH.findall(text)), len(ENGLISH.findall(text))
    if b > e:
        return "bn"
    if e > b:
        return "en"
    return prev


def facts(con, hospital):
    docs = "; ".join(f"{p['clinic']}: {p['name']}, room {p['room']}" for p in con.execute("SELECT * FROM providers"))
    return (f"Hospital: {hospital['name']}, {hospital['address']}. Phone {hospital['phone']}. "
            "Outpatient clinics: Saturday to Thursday, 9 am to 5 pm, closed Friday. Emergency: open 24 hours. "
            f"Consultation fee: {FEE} taka per visit, paid at the counter or by bKash. "
            "Visiting hours: 4 pm to 7 pm daily, two visitors per patient. "
            "Bring: national ID or birth certificate, hospital card if you have one, insurance card, and old reports. "
            "Bills: sent by SMS, pay at the cash counter on the ground floor or by bKash. "
            "Reports: lab reports are ready the next working day at the report counter. "
            "Parking: behind the main building, free for patients. "
            f"Doctors: {docs}.")


# ------------------------------------------------------------------ small parsers

def norm_phone(text):
    d = re.sub(r"\D", "", (text or "").translate(BN_TO_EN))
    if d.startswith("880"):
        d = "0" + d[3:]
    elif d.startswith("88") and len(d) == 13:
        d = d[2:]
    return d if re.fullmatch(r"01[3-9]\d{8}", d) else None


def find_mrn(text):
    m = re.search(r"\b(\d{6})\b", (text or "").translate(BN_TO_EN))
    return m.group(1) if m else None


DAYS_EN = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
DAYS_BN = [("সোমবার", "s[oh]+mbar"), ("মঙ্গলবার", "mong[o]?lbar"), ("বুধবার", "budhbar"), ("বৃহস্পতিবার", "bri[h]?[o]?sp[o]?tibar"),
           ("শুক্রবার", "shukr[o]?bar"), ("শনিবার", "sh?[o]?nibar"), ("রবিবার", "robibar")]


def parse_day(text):
    t = (text or "").lower().translate(BN_TO_EN)
    today = date.today()
    if re.search(r"\b(today|aj|aaj|ajke|ajkei)\b|(?<![\u0980-\u09FF])আজ", t):
        return today
    if re.search(r"day after\b|\bporshu\b|\bporsu\b|পরশু", t):
        return today + timedelta(days=2)
    if re.search(r"\b(tomorrow|kal|kaal|kalke)\b|(?<![\u0980-\u09FF])কাল", t):
        return today + timedelta(days=1)
    for i, (b, r) in enumerate(DAYS_BN):
        if b in t or b[:-3] + " " in t + " " or re.search(rf"\b{r}\b", t):
            return today + timedelta(days=(i - today.weekday()) % 7 or 7)
    for i, d in enumerate(DAYS_EN):
        if re.search(rf"\b{d}\b", t):
            return today + timedelta(days=(i - today.weekday()) % 7 or 7)
    m = re.search(r"\b(\d{1,2})\s*(?:/|-|\.|\s)?\s*(dec|jan|feb|12|01|1)\b", t) or re.search(r"\b(\d{1,2})\s*(?:tarikh|তারিখ|th|st|nd|rd)\b", t)
    if m:
        day = int(m.group(1))
        for add in range(0, 45):
            d = today + timedelta(days=add)
            if d.day == day:
                return d
    if re.search(r"(any|je kono|যেকোনো|যে কোনো|joto taratari|যত তাড়াতাড়ি|তাড়াতাড়ি|asap|earliest|soonest|first available)", t):
        return today
    return None


# ------------------------------------------------------------------ the conversation

class Bot:
    def __init__(self, con, sess, hospital, book_slot, move_slot):
        self.con, self.s, self.hospital = con, sess, hospital
        self.book_slot, self.move_slot = book_slot, move_slot
        self.d = json.loads(sess["data"] or "{}")
        self.out = []
        self.lang = self.d.get("lang", "bn")
        self.status = "answered by bot"

    # ---------- output
    def say(self, bn_text, en_text, buttons=None, contact=False):
        self.out.append({"text": bn_text if self.lang == "bn" else en_text, "buttons": buttons or [], "contact": contact})

    def step(self, name, **kw):
        self.d["step"] = name
        self.d.update(kw)

    # ---------- helpers
    def patient(self):
        pid = self.s["patient_id"]
        return self.con.execute("SELECT * FROM patients WHERE id=?", (pid,)).fetchone() if pid else None

    def upcoming(self):
        return self.con.execute("SELECT a.*, pr.name prov, pr.clinic, pr.room FROM appointments a JOIN providers pr ON pr.id=a.provider_id "
                                "WHERE a.patient_id=? AND ((a.status='booked' AND a.start > ?) OR "
                                "(a.status IN ('booked','checked in') AND date(a.start)=date(?))) ORDER BY a.start LIMIT 1",
                                (self.s["patient_id"], iso(now()), iso(now()))).fetchone()

    def free_slots(self, provider_id, start_day, skip=0, n=3):
        start = max(iso(now() + timedelta(minutes=30)), start_day.isoformat() + " 00:00")
        return self.con.execute("SELECT s.*, pr.name prov, pr.clinic, pr.room FROM slots s JOIN providers pr ON pr.id=s.provider_id "
                                "WHERE s.provider_id=? AND s.status='free' AND s.start >= ? ORDER BY s.start LIMIT ? OFFSET ?",
                                (provider_id, start, n, skip)).fetchall()

    @staticmethod
    def when(start, lang):
        d = datetime.fromisoformat(start)
        if lang == "bn":
            wd = ["সোম", "মঙ্গল", "বুধ", "বৃহস্পতি", "শুক্র", "শনি", "রবি"][d.weekday()]
            return f"{wd} {bn(d.day)} ডিসেম্বর, {bn(d.strftime('%H:%M'))}" if d.month == 12 else f"{wd} {bn(d.strftime('%d/%m'))}, {bn(d.strftime('%H:%M'))}"
        return d.strftime("%a %d %b, %H:%M")

    def nurse(self, text, urgent=False):
        p = self.patient()
        who = p["name"] if p else "An unregistered chat user"
        db.raise_exception(self.con, "comms", "clinical_message",
                           f"{'URGENT: ' if urgent else ''}{who} asked a clinical question in chat",
                           f"Message: \"{text[:300]}\". The chatbot did not answer it. A nurse should call back"
                           + (f" on {p['phone']}." if p else "."), {"type": "ack"})
        self.status = "with nurse"

    # ---------- entry
    def handle(self, text):
        text = (text or "").strip()
        if text:
            self.lang = lang_of(text, self.lang)
            self.d["lang"] = self.lang
        step = self.d.get("step", "start")

        if text and EMERGENCY.search(text):
            self.say(f"এটা জরুরি মনে হচ্ছে। এখনই ৯৯৯ এ কল করুন অথবা সরাসরি ইমার্জেন্সিতে চলে আসুন (২৪ ঘণ্টা খোলা)। হাসপাতালের নম্বর: {self.hospital['phone']}। একজন নার্সকেও জানিয়ে দিচ্ছি।",
                     f"This sounds urgent. Call 999 now or come straight to Emergency, open 24 hours. Hospital: {self.hospital['phone']}. I'm also alerting a nurse.")
            if self.s["patient_id"]:
                self.nurse(text, urgent=True)
            return self.finish()

        m = re.match(r"^/start\s+([A-Fa-f0-9]{6})$", text)
        if m:
            return self.from_ticket(m.group(1).upper())
        m = re.match(r"^/start\s+(book|mine|hours)(?:_(bn|en))?$", text)
        if m:   # from the website's chat button: go straight to what they tapped, in the page's language
            self.lang = m.group(2) or "bn"
            self.d["lang"] = self.lang
            text = ({"book": "ডাক্তার দেখাতে চাই", "mine": "আমার সিরিয়াল কবে?", "hours": "ভিজিটিং আওয়ার কখন?"} if self.lang == "bn"
                    else {"book": "Book a doctor", "mine": "When is my appointment?", "hours": "Visiting hours?"})[m.group(1)]
            if self.s["patient_id"]:
                self.step("idle")
                return self.understand(text)
            self.d["first"] = text
            self.step("ask_id")
            self.say(f"আসসালামু আলাইকুম, {self.hospital['name']} এ স্বাগতম। শুরু করতে আপনার মোবাইল নম্বর বা হাসপাতাল কার্ডের ৬ সংখ্যার নম্বর (MRN) লিখুন, অথবা নিচের বাটনে চাপুন।",
                     f"Welcome to {self.hospital['name']}. To start, type your mobile number or the 6-digit number on your hospital card (MRN), or tap the button below.",
                     contact=True)
            return self.finish()

        if not self.s["patient_id"]:
            return self.identify(text, step)

        if RESET_WORDS.match(text) and step != "start":
            self.step("idle")
            return self.menu(greet=True)

        if step == "book_reason":
            return self.got_reason(text)
        if step in ("book_day", "move_day"):
            return self.got_day(text)
        if step in ("book_pick", "move_pick"):
            if re.fullmatch(r"\s*[1-3১-৩]\s*", text) or re.search(r"(more|aro|আরো|আরও|onno somoy|other)", text, re.I) or parse_day(text):
                return self.got_pick(text)
        if step == "cancel_confirm":
            if YES.match(text):
                return self.do_cancel()
            if NO.match(text):
                self.step("idle")
                self.say("ঠিক আছে, অ্যাপয়েন্টমেন্ট আগের মতোই থাকলো।", "Okay, your appointment stays as it is.")
                return self.finish()
        return self.understand(text)

    def finish(self):
        self.d["lang"] = self.lang
        return self.out

    def ticket(self, code):
        site = self.hospital.get("site") or ""
        return f"{site}/s/{code}" if site else f"/s/{code}"

    def from_ticket(self, code):
        """Opened from a booking's ticket page: link this chat to that patient, then show the live serial."""
        a = self.con.execute("SELECT * FROM appointments WHERE code=?", (code,)).fetchone()
        if not a:
            self.say("এই বুকিং কোডটা পাইনি। আপনার মোবাইল নম্বর লিখুন।", "I couldn't find that booking code. Please type your mobile number.", contact=True)
            self.step("ask_id")
            return self.finish()
        if self.s["patient_id"] and self.s["patient_id"] != a["patient_id"]:
            self.say("এই চ্যাট অন্য একজন রোগীর সাথে যুক্ত। সমস্যা হলে হাসপাতালে ফোন করুন।",
                     "This chat is already linked to a different patient. Please call the hospital if this is a mistake.")
            return self.finish()
        db.write(self.con, "comms", "UPDATE chat_sessions SET patient_id=? WHERE id=?", (a["patient_id"], self.s["id"]))
        self.s = dict(self.s)
        self.s["patient_id"] = a["patient_id"]
        self.step("idle")
        p = self.patient()
        self.say(f"স্বাগতম, {p['name']}। এই চ্যাটে এখন থেকে আপনার সিরিয়ালের আপডেট পাবেন: কখন আসতে হবে, আর কখন আপনার পালা।",
                 f"Welcome, {p['name']}. From now on you'll get your serial updates here: when to come in, and when it's your turn.")
        return self.understand("amar serial kobe")

    # ---------- who is this
    def identify(self, text, step):
        if step == "start" and (norm_phone(text) or find_mrn(text)):
            step = "ask_id"
        if step == "start":
            self.d["first"] = text if text and not RESET_WORDS.match(text) else ""
            self.step("ask_id")
            self.say(f"আসসালামু আলাইকুম, {self.hospital['name']} এ স্বাগতম। আমি অ্যাপয়েন্টমেন্ট বুক করতে আর আপনার প্রশ্নের উত্তর দিতে পারি।\nশুরু করতে আপনার মোবাইল নম্বর বা হাসপাতাল কার্ডের ৬ সংখ্যার নম্বর (MRN) লিখুন।",
                     f"Welcome to {self.hospital['name']}. I can book appointments and answer your questions.\nTo start, type your mobile number or the 6-digit number on your hospital card (MRN).",
                     contact=True)
            return self.finish()
        if step == "ask_id":
            phone, mrn = norm_phone(text), find_mrn(text)
            if phone:
                p = self.con.execute("SELECT * FROM patients WHERE replace(replace(phone,'-',''),' ','') LIKE ?", (f"%{phone[-10:]}",)).fetchone()
                if p:
                    return self.linked(p)
                self.step("ask_name", phone=phone)
                self.say("এই নম্বরে কোনো রেকর্ড পাইনি, তাই নতুন রেজিস্ট্রেশন করে দিচ্ছি। আপনার পুরো নাম লিখুন (রোগীর নাম)।",
                         "I couldn't find a record for this number, so I'll register you. Please type the patient's full name.")
                return self.finish()
            if mrn:
                p = self.con.execute("SELECT * FROM patients WHERE mrn=?", (mrn,)).fetchone()
                if p:
                    return self.linked(p)
                self.say("এই MRN পাইনি। আপনার মোবাইল নম্বর লিখুন (০১ দিয়ে শুরু)।", "I couldn't find that MRN. Please type your mobile number, starting with 01.", contact=True)
                return self.finish()
            self.say("নম্বরটা ঠিক বুঝিনি। ০১ দিয়ে শুরু ১১ সংখ্যার মোবাইল নম্বর লিখুন, যেমন ০১৭১২৩৪৫৬৭৮।",
                     "I didn't catch the number. Type an 11-digit mobile number starting with 01, like 01712345678.", contact=True)
            return self.finish()
        if step == "ask_name":
            name = " ".join(re.sub(r"[^\w\s.ঀ-৿-]", " ", text).split())[:40]
            if len(re.findall(r"[A-Za-zঀ-৿]", name)) < 3:
                self.say("নামটা আবার লিখুন, যেমন: Rahima Begum।", "Please type the full name again, like: Rahima Begum.")
                return self.finish()
            return self.register(name.title() if re.search(r"[a-z]", name) else name)
        self.step("start")
        return self.identify(text, "start")

    def register(self, name):
        mrn = str(int(self.con.execute("SELECT MAX(CAST(mrn AS INTEGER)) FROM patients").fetchone()[0] or 204000) + 1)
        phone = self.d.get("phone")
        cur = db.write(self.con, "comms", "INSERT INTO patients (mrn, name, phone, payer, coverage_status, coverage_pct, language, channel, registered_at, admin_note) "
                                          "VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (mrn, name, phone, "Self pay", "none", 0, "Bangla" if self.lang == "bn" else "English",
                        "Telegram" if self.s["channel"] == "telegram" else "Web chat", iso(now()),
                        "Registered by the chatbot. Check ID and details at first visit."))
        db.log(self.con, "comms", "registered", "patients", cur.lastrowid, f"{name} ({mrn}) registered through {self.s['channel']} chat")
        self.d["new"] = True
        p = self.con.execute("SELECT * FROM patients WHERE id=?", (cur.lastrowid,)).fetchone()
        self.say(f"রেজিস্ট্রেশন হয়ে গেছে। আপনার হাসপাতাল নম্বর (MRN): {bn(mrn)}। এটা লিখে রাখুন।",
                 f"You're registered. Your hospital number (MRN) is {mrn}. Please keep it.")
        return self.linked(p, fresh=True)

    def linked(self, p, fresh=False):
        db.write(self.con, "comms", "UPDATE chat_sessions SET patient_id=? WHERE id=?", (p["id"], self.s["id"]))
        self.s = dict(self.s)
        self.s["patient_id"] = p["id"]
        first = self.d.pop("first", "")
        self.step("idle")
        if not fresh:
            self.say(f"ধন্যবাদ, {p['name']}।", f"Thanks, {p['name']}.")
        if first:
            return self.understand(first)
        return self.menu()

    def menu(self, greet=False):
        p = self.patient()
        if greet and p:
            self.say(f"আবার স্বাগতম, {p['name']}।", f"Welcome back, {p['name']}.")
        self.say("কী করতে চান? নিচের একটা বেছে নিন বা নিজের মতো লিখুন।", "What would you like to do? Pick one or just type.",
                 buttons=["ডাক্তার দেখাতে চাই", "আমার সিরিয়াল কবে?", "সময় বদলাতে চাই", "ক্যান্সেল করতে চাই", "ভিজিটিং আওয়ার কখন?"] if self.lang == "bn"
                 else ["Book a doctor", "When is my appointment?", "Change my time", "Cancel my appointment", "Visiting hours?"])
        return self.finish()

    # ---------- what do they want
    def understand(self, text):
        intent = self.classify(text)
        kind = intent["intent"]
        if kind == "book":
            reason = intent.get("reason") or ""
            day = intent.get("day")
            if reason and len(reason) > 3:
                return self.got_reason(reason, day=day)
            self.step("book_reason", day=day.isoformat() if day else None)
            self.say("কী সমস্যার জন্য ডাক্তার দেখাতে চান? এক লাইনে লিখুন, যেমন: হাঁটুতে ব্যথা, বা বাচ্চার জ্বর।",
                     "What is the visit for? One line is enough, like: knee pain, or my child has a fever.")
            return self.finish()
        if kind == "reschedule":
            a = self.upcoming()
            if not a:
                self.say("আপনার সামনে কোনো বুক করা অ্যাপয়েন্টমেন্ট পাইনি। নতুন বুক করবেন?", "I couldn't find an upcoming appointment for you. Would you like to book one?",
                         buttons=["ডাক্তার দেখাতে চাই"] if self.lang == "bn" else ["Book a doctor"])
                self.step("idle")
                return self.finish()
            self.step("move_day", appt=a["id"], provider=a["provider_id"])
            self.say(f"আপনার এখনকার সিরিয়াল: {self.when(a['start'], 'bn')}, {a['prov']}। কোন দিন আসতে চান?",
                     f"Your current visit: {self.when(a['start'], 'en')} with {a['prov']}. Which day suits you instead?",
                     buttons=self.day_buttons())
            if intent.get("day"):
                return self.got_day("", day=intent["day"])
            return self.finish()
        if kind == "cancel":
            a = self.upcoming()
            if not a:
                self.say("বাতিল করার মতো কোনো অ্যাপয়েন্টমেন্ট পাইনি।", "I couldn't find an upcoming appointment to cancel.")
                return self.finish()
            self.step("cancel_confirm", appt=a["id"])
            self.say(f"{self.when(a['start'], 'bn')} এ {a['prov']} এর সিরিয়ালটা বাতিল করবো?", f"Cancel your visit with {a['prov']} on {self.when(a['start'], 'en')}?",
                     buttons=["হ্যাঁ, বাতিল করুন", "না"] if self.lang == "bn" else ["Yes, cancel it", "No"])
            return self.finish()
        if kind == "mine":
            a = self.upcoming()
            live = None
            if a and a["start"][:10] == now().date().isoformat():
                import serial
                live = serial.where(self.con, a["id"])
            if live:
                eta = live["eta"].strftime("%H:%M")
                here = live["status"] == "checked in"
                late_bn = f" ডাক্তার প্রায় {serial.bn(live['late_by'])} মিনিট দেরিতে চলছেন।" if live["late_by"] >= 15 else ""
                late_en = f" The doctor is running about {live['late_by']} minutes late." if live["late_by"] >= 15 else ""
                self.say(f"আজ {a['prov']} ({a['clinic']}), রুম {a['room']}। আপনার সিরিয়াল নম্বর {serial.bn(live['serial'])}, আপনার আগে {serial.bn(live['ahead'])} জন। "
                         f"আনুমানিক {serial.bn(eta)} এ ডাক পড়বে।{late_bn}" + ("" if here else " এসে রিসেপশনে চেক-ইন করবেন।") + " পালা কাছে এলে এখানে জানিয়ে দেবো।",
                         f"Today with {a['prov']} ({a['clinic']}), room {a['room']}. Your serial number is {live['serial']}, with {live['ahead']} ahead of you. "
                         f"Expected around {eta}.{late_en}" + ("" if here else " Please check in at reception when you arrive.") + " I'll message you here when your turn is close.")
            elif a:
                self.say(f"আপনার পরের সিরিয়াল: {self.when(a['start'], 'bn')}, {a['prov']} ({a['clinic']}), রুম {a['room']}। ১৫ মিনিট আগে আসবেন।",
                         f"Your next visit: {self.when(a['start'], 'en')} with {a['prov']} ({a['clinic']}), room {a['room']}. Please come 15 minutes early.")
            else:
                self.say("আপনার সামনে কোনো অ্যাপয়েন্টমেন্ট নেই। বুক করবেন?", "You have no upcoming appointments. Would you like to book one?",
                         buttons=["ডাক্তার দেখাতে চাই"] if self.lang == "bn" else ["Book a doctor"])
            return self.finish()
        if kind == "care":
            return self.my_care()
        if kind == "clinical":
            self.nurse(text)
            self.say("এটা চিকিৎসা নিয়ে প্রশ্ন, তাই আমি উত্তর দিতে পারবো না। একজন নার্সকে জানিয়েছি, উনি আপনাকে ফোন করবেন। অবস্থা খারাপ হলে এখনই ইমার্জেন্সিতে আসুন বা ৯৯৯ এ কল করুন।\nডাক্তার দেখাতে চাইলে বলুন, সিরিয়াল দিয়ে দিচ্ছি।",
                     "That's a medical question, so I can't answer it. I've told a nurse and they'll call you. If you feel worse, come to Emergency or call 999.\nIf you'd like to see a doctor, I can book that now.",
                     buttons=["ডাক্তার দেখাতে চাই"] if self.lang == "bn" else ["Book a doctor"])
            return self.finish()
        if kind == "human":
            self.status = "with front desk"
            db.raise_exception(self.con, "comms", "unmatched_message", f"{self.patient()['name']} asked to talk to a person in chat",
                               f"Message: \"{text[:200]}\". Reply from the Messages page.", {"type": "ack"})
            self.say("ঠিক আছে, ফ্রন্ট ডেস্কে জানিয়ে দিয়েছি। একজন স্টাফ এখানেই উত্তর দেবেন।", "Okay, I've let the front desk know. A staff member will reply here.")
            return self.finish()
        if kind == "faq" and intent.get("answer"):
            self.say(intent["answer"], intent["answer"])
            return self.finish()
        if kind == "greeting":
            return self.menu(greet=True)
        self.status = "with front desk"
        self.say("এটা ঠিক বুঝতে পারিনি, তাই ফ্রন্ট ডেস্কে পাঠালাম। ওরা এখানেই উত্তর দেবেন। চাইলে নিচের একটা বেছে নিন।",
                 "I didn't quite get that, so I've passed it to the front desk. They'll reply here. Or pick one below.",
                 buttons=["ডাক্তার দেখাতে চাই", "আমার সিরিয়াল কবে?"] if self.lang == "bn" else ["Book a doctor", "When is my appointment?"])
        return self.finish()

    @staticmethod
    def base_url():
        return BASE_URL() if BASE_URL else ""

    def my_care(self):
        """What staff entered for this patient: today's medicine times, next visit, what is due. Never advice."""
        import followup
        if not self.s["patient_id"]:
            self.say("আপনার তথ্য দেখাতে আগে আপনাকে চিনতে হবে। 'ডাক্তার দেখাতে চাই' লিখুন, আমি আপনার নম্বর চেয়ে নেবো।",
                     "I need to know who you are first. Type 'Book a doctor' and I'll ask for your number.",
                     buttons=["ডাক্তার দেখাতে চাই"] if self.lang == "bn" else ["Book a doctor"])
            return self.finish()
        pid = self.s["patient_id"]
        B = self.lang == "bn"
        plan = followup.today_plan(self.con, pid)
        dues = followup.dues(self.con, pid)
        vis = [v for v in followup.visits(self.con, pid) if v["status"] in ("open", "booked")]
        link = followup.me_url(self.con, pid, self.base_url())
        lines_bn, lines_en = [], []
        for x in plan:
            what = x["drug"] + (f", {x['dose']}" if x["dose"] else "")
            lines_bn.append(f"{'✅' if x['taken'] else '💊'} {followup.label_time(x['time'])}: {what}")
            lines_en.append(f"{'✅' if x['taken'] else '💊'} {followup.label_time(x['time'], False)}: {what}")
        if not plan:
            lines_bn.append("আজ কোনো ওষুধের সময় নেই।")
            lines_en.append("No medicine times today.")
        for v in vis[:1]:
            lines_bn.append(f"🩺 ডাক্তারের সাথে দেখা: {followup.bn(v['due_on'][8:10] + '/' + v['due_on'][5:7])} এর মধ্যে")
            lines_en.append(f"🩺 See the doctor by {v['due_on'][8:10]}/{v['due_on'][5:7]}")
        for d in dues[:2]:
            lines_bn.append(f"💳 বকেয়া {followup.taka(d['balance'])}, {followup.bn(d['due'].strftime('%d/%m'))} এর মধ্যে")
            lines_en.append(f"💳 {followup.taka(d['balance'])} to pay by {d['due']:%d %b}")
        tail = f"\n{link}" if link else ""
        self.say("\n".join(lines_bn) + tail, "\n".join(lines_en) + tail)
        return self.finish()

    def classify(self, text):
        from agents import is_clinical, CommsAgent
        if CARE_WORDS.search(text or ""):
            return {"intent": "care"}
        fx = facts(self.con, self.hospital)
        out = ai._chat(
            "You read one message from a hospital patient (English, Bangla or Banglish) for an admin chatbot.\n"
            "intent: book (wants to see a doctor or get a serial), reschedule, cancel, mine (asks when their appointment is), "
            "faq (admin question answered by FACTS), clinical (asks about symptoms, medicines, test results or what to do medically, without asking to book), "
            "human (wants a person), greeting, other.\n"
            "If they want a doctor AND mention symptoms, intent is book and reason is the symptoms.\n"
            "reason: short English reason for the visit or null. day: YYYY-MM-DD if they named a day (today is "
            f"{date.today():%A %Y-%m-%d}) or null.\n"
            "answer: only for faq, a short answer in the patient's language (Bangla script if Bangla or Banglish) using ONLY these FACTS; "
            "if FACTS don't cover it, use intent other.\n"
            f"FACTS: {fx}\n"
            'Reply as JSON: {"intent": "...", "reason": null, "day": null, "answer": null}',
            text, max_tokens=250)
        if out and out.get("intent"):
            day = None
            try:
                day = date.fromisoformat(out["day"]) if out.get("day") else None
            except ValueError:
                day = parse_day(text)
            answer = out.get("answer")
            if out["intent"] == "faq" and answer and is_clinical(answer):
                out["intent"], answer = "other", None
            if out["intent"] == "clinical" and BOOK_WORDS.search(text):
                out["intent"] = "book"
                out["reason"] = out.get("reason") or text
            return {"intent": out["intent"], "reason": out.get("reason"), "day": day or parse_day(text), "answer": answer}
        # keyword rules when AI is not available
        t = text.lower()
        if RESCHED_WORDS.search(t):
            return {"intent": "reschedule", "day": parse_day(t)}
        if CANCEL_WORDS.search(t):
            return {"intent": "cancel"}
        if MINE_WORDS.search(t) or re.search(r"(সিরিয়াল কবে|serial kobe|appointment kobe)", t):
            return {"intent": "mine"}
        if BOOK_WORDS.search(t):
            reason = re.sub(BOOK_WORDS, " ", t)
            reason = re.sub(r"\b(i|want|to|a|an|the|chai|ami|amar|er|jonno|দেখাতে|চাই|please|plz|kal|aj|today|tomorrow)\b", " ", reason)
            for w in ("দেখাতে", "দেখাবো", "চাই", "আমি", "আমার", "জন্য", "একটা", "সিরিয়াল", "দিন", "please"):
                reason = reason.replace(w, " ")
            reason = " ".join(reason.split())
            return {"intent": "book", "reason": reason if len(reason) > 3 else "", "day": parse_day(t)}
        if is_clinical(text) or re.search(r"(jor|জ্বর|betha|ব্যথা|osudh|ওষুধ|ঔষধ|dose|ডোজ|normal\?|স্বাভাবিক)", t):
            return {"intent": "clinical"}
        if HUMAN_WORDS.search(t):
            return {"intent": "human"}
        bn_ = self.lang == "bn"
        rules = [(r"(visiting|visit hour|ভিজিটিং|dekha korar somoy|দেখা করার সময়)", "ভিজিটিং আওয়ার প্রতিদিন বিকেল ৪টা থেকে সন্ধ্যা ৭টা। একসাথে দুইজন ভিজিটর।", "Visiting hours are 4 pm to 7 pm daily, two visitors at a time."),
                 (r"(fee|fees|ফি|taka koto|কত টাকা|cost|charge)", f"ডাক্তার দেখানোর ফি {bn(FEE)} টাকা। কাউন্টারে বা বিকাশে দিতে পারবেন।", f"The consultation fee is {FEE} taka, paid at the counter or by bKash."),
                 (r"(open|khola|খোলা|time|somoy|সময়|hours|kokhon)", "আউটডোর শনি থেকে বৃহস্পতিবার সকাল ৯টা থেকে বিকেল ৫টা, শুক্রবার বন্ধ। ইমার্জেন্সি ২৪ ঘণ্টা খোলা।", "Outpatient clinics run Saturday to Thursday, 9 am to 5 pm, closed Friday. Emergency is open 24 hours."),
                 (r"(address|kothay|কোথায়|location|thikana|ঠিকানা)", f"ঠিকানা: {self.hospital['address']}। ফোন: {self.hospital['phone']}।", f"Address: {self.hospital['address']}. Phone: {self.hospital['phone']}."),
                 (r"(document|kagoj|কাগজ|bring|ki niye|কী নিয়ে)", "জাতীয় পরিচয়পত্র বা জন্ম নিবন্ধন, হাসপাতাল কার্ড (থাকলে), ইন্স্যুরেন্স কার্ড আর পুরনো রিপোর্ট নিয়ে আসবেন।", "Please bring your national ID or birth certificate, hospital card if you have one, insurance card and old reports."),
                 (r"(report|রিপোর্ট)", "ল্যাব রিপোর্ট পরের কর্মদিবসে রিপোর্ট কাউন্টারে পাবেন।", "Lab reports are ready the next working day at the report counter."),
                 (r"(bill|বিল|payment|pay|bkash|বিকাশ)", "বিল এসএমএসে পাঠানো হয়। নিচতলার ক্যাশ কাউন্টারে বা বিকাশে দিতে পারবেন।", "Bills are sent by SMS. Pay at the ground-floor cash counter or by bKash."),
                 (r"(park|পার্কিং)", "মূল ভবনের পেছনে রোগীদের জন্য ফ্রি পার্কিং আছে।", "Free patient parking is behind the main building.")]
        for pat, b, e in rules:
            if re.search(pat, t):
                return {"intent": "faq", "answer": b if bn_ else e}
        if re.search(r"^(thanks|thank you|ধন্যবাদ|dhonnobad|ok|okay)\b", t):
            return {"intent": "faq", "answer": "আপনাকেও ধন্যবাদ। আর কিছু লাগলে লিখবেন।" if bn_ else "You're welcome. Message any time."}
        return {"intent": "other"}

    # ---------- booking
    def day_buttons(self):
        return ["আজ", "কাল", "পরশু", "যত তাড়াতাড়ি সম্ভব"] if self.lang == "bn" else ["Today", "Tomorrow", "Day after", "Earliest possible"]

    def got_reason(self, reason, day=None):
        from agents import SchedulingAgent
        hint = reason + " " + " ".join(en for pat, en in CLINIC_WORDS if re.search(pat, reason, re.I))
        sug = SchedulingAgent().suggest(self.con, hint)
        prov = self.con.execute("SELECT * FROM providers WHERE id=?", (sug["provider_id"],)).fetchone()
        day = day or (date.fromisoformat(self.d["day"]) if self.d.get("day") else None)
        self.step("book_day", reason=reason[:120], provider=prov["id"], day=None)
        self.say(f"আপনাকে {prov['clinic']} বিভাগে {prov['name']} দেখাবেন, ফি {bn(FEE)} টাকা। কোন দিন আসতে চান?",
                 f"You'll see {prov['name']} in {prov['clinic']}. The fee is {FEE} taka. Which day suits you?",
                 buttons=self.day_buttons())
        if day:
            return self.got_day("", day=day)
        return self.finish()

    def got_day(self, text, day=None):
        day = day or parse_day(text)
        if not day and len(text) > 14:
            intent = self.classify(text)
            if intent["intent"] in ("clinical", "other", "book") and self.d["step"] == "book_day":
                return self.got_reason(intent.get("reason") or text, day=intent.get("day"))   # they described the problem
            return self.understand(text)
        if not day:
            self.say("দিনটা বুঝিনি। লিখুন: আজ, কাল, শনিবার, বা ১২ তারিখ।", "I didn't get the day. Try: today, tomorrow, Saturday or 12 Dec.", buttons=self.day_buttons())
            return self.finish()
        if day.weekday() == 4:
            self.say("শুক্রবার আউটডোর বন্ধ, তাই পরের দিন থেকে খুঁজছি।", "Clinics are closed on Friday, so I'm looking from the next day.")
            day += timedelta(days=1)
        self.d["from_day"] = day.isoformat()
        self.d["skip"] = 0
        return self.offer()

    def offer(self):
        moving = self.d["step"].startswith("move")
        slots = self.free_slots(self.d["provider"], date.fromisoformat(self.d["from_day"]), self.d.get("skip", 0))
        if not slots:
            self.say("এই ডাক্তারের সামনে কোনো খালি সময় নেই। ফ্রন্ট ডেস্কে জানালাম, ওরা আপনাকে জানাবে।",
                     "This doctor has no open times coming up. I've told the front desk and they'll get back to you.")
            self.status = "with front desk"
            self.step("idle")
            return self.finish()
        self.d["options"] = [s["id"] for s in slots]
        self.step("move_pick" if moving else "book_pick")
        first_day = slots[0]["start"][:10]
        note_bn = "" if first_day == self.d["from_day"] else "ওই দিন খালি নেই, সবচেয়ে কাছের সময়গুলো: "
        note_en = "" if first_day == self.d["from_day"] else "That day is full. The nearest times are: "
        lines_bn = "\n".join(f"{bn(i + 1)}) {self.when(s['start'], 'bn')}" for i, s in enumerate(slots))
        lines_en = "\n".join(f"{i + 1}) {self.when(s['start'], 'en')}" for i, s in enumerate(slots))
        self.say(f"{note_bn}{slots[0]['prov']} এর খালি সময়:\n{lines_bn}\nনম্বর লিখে বেছে নিন।",
                 f"{note_en}Open times with {slots[0]['prov']}:\n{lines_en}\nReply with a number.",
                 buttons=[str(i + 1) for i in range(len(slots))] + (["আরো সময়", "অন্য দিন"] if self.lang == "bn" else ["More times", "Another day"]))
        return self.finish()

    def got_pick(self, text):
        t = text.translate(BN_TO_EN).strip()
        if re.search(r"(more|aro|আরো|আরও)", t, re.I):
            self.d["skip"] = self.d.get("skip", 0) + 3
            return self.offer()
        if re.search(r"(another day|onno din|অন্য দিন)", t, re.I) or (parse_day(t) and not re.fullmatch(r"\d", t)):
            if parse_day(t):
                return self.got_day(t)
            self.step("move_day" if self.d["step"].startswith("move") else "book_day")
            self.say("কোন দিন?", "Which day?", buttons=self.day_buttons())
            return self.finish()
        i = int(re.sub(r"\D", "", t) or 0) - 1
        opts = self.d.get("options") or []
        if not 0 <= i < len(opts):
            self.say("১, ২ বা ৩ লিখুন।", "Reply 1, 2 or 3.")
            return self.finish()
        slot_id = opts[i]
        p = self.patient()
        if self.d["step"] == "move_pick":
            ok, msg = self.move_slot(self.con, "scheduling", self.d["appt"], slot_id)
            if not ok:
                self.say("দুঃখিত, সময়টা এইমাত্র অন্য কেউ নিয়ে নিয়েছে। আবার দেখাচ্ছি।", "Sorry, that time was just taken. Here are the latest times.")
                return self.offer()
            s = self.con.execute("SELECT s.*, pr.name prov, pr.room FROM slots s JOIN providers pr ON pr.id=s.provider_id WHERE s.id=?", (slot_id,)).fetchone()
            self.step("idle")
            self.say(f"হয়ে গেছে। আপনার নতুন সময়: {self.when(s['start'], 'bn')}, {s['prov']}, রুম {s['room']}।",
                     f"Done. Your new time: {self.when(s['start'], 'en')} with {s['prov']}, room {s['room']}.")
            return self.finish()
        aid, msg = self.book_slot(self.con, "scheduling", p["id"], slot_id, self.d.get("reason", ""), quiet=True)
        if not aid:
            self.say("দুঃখিত, সময়টা এইমাত্র অন্য কেউ নিয়ে নিয়েছে। আবার দেখাচ্ছি।", "Sorry, that time was just taken. Here are the latest times.")
            return self.offer()
        s = self.con.execute("SELECT s.*, pr.name prov, pr.clinic, pr.room FROM slots s JOIN providers pr ON pr.id=s.provider_id WHERE s.id=?", (slot_id,)).fetchone()
        if self.d.get("new"):
            db.raise_exception(self.con, "comms", "new_patient", f"New patient {p['name']} booked through chat",
                               f"{p['name']} (MRN {p['mrn']}, phone {p['phone']}) registered through the {self.s['channel']} chatbot and booked "
                               f"{s['prov']} ({s['clinic']}) for {datetime.fromisoformat(s['start']):%a %d %b, %H:%M}. "
                               f"Reason: {self.d.get('reason') or 'not given'}. Check their ID and details when they arrive.", {"type": "ack"})
            self.d["new"] = False
        self.step("idle")
        import secrets
        code = secrets.token_hex(3).upper()
        db.write(self.con, "scheduling", "UPDATE appointments SET code=? WHERE id=?", (code, aid))
        serial = self.con.execute("SELECT COUNT(*) FROM appointments WHERE provider_id=? AND date(start)=date(?) AND status!='cancelled' "
                                  "AND (start<? OR (start=? AND id<=?))", (s["provider_id"], s["start"], s["start"], s["start"], aid)).fetchone()[0]
        self.say(f"বুকিং কনফার্ম। {self.when(s['start'], 'bn')}, {s['prov']} ({s['clinic']}), রুম {s['room']}।\n"
                 f"সিরিয়াল নম্বর: {bn(serial)}। বুকিং কোড: {code}। MRN: {bn(p['mrn'])}।\n"
                 f"আপনার টিকেট ও লাইভ সিরিয়াল: {self.ticket(code)}\n১৫ মিনিট আগে আসবেন, সাথে জাতীয় পরিচয়পত্র আনবেন। পালা কাছে এলে এখানে জানিয়ে দেবো।",
                 f"Booked. {self.when(s['start'], 'en')} with {s['prov']} ({s['clinic']}), room {s['room']}.\n"
                 f"Serial number: {serial}. Booking code: {code}. MRN: {p['mrn']}.\n"
                 f"Your ticket and live serial: {self.ticket(code)}\nPlease come 15 minutes early with your national ID. I'll message you here when your turn is close.")
        return self.finish()

    def do_cancel(self):
        a = self.con.execute("SELECT * FROM appointments WHERE id=? AND status='booked'", (self.d.get("appt"),)).fetchone()
        self.step("idle")
        if not a:
            self.say("এই অ্যাপয়েন্টমেন্ট আর বাতিলযোগ্য নেই।", "That appointment can't be cancelled any more.")
            return self.finish()
        db.write(self.con, "scheduling", "UPDATE appointments SET status='cancelled' WHERE id=?", (a["id"],))
        db.write(self.con, "scheduling", "UPDATE slots SET status='free' WHERE id=?", (a["slot_id"],))
        db.log(self.con, "scheduling", "cancelled", "appointments", a["id"], f"Cancelled by the patient in chat")
        self.say("আপনার অ্যাপয়েন্টমেন্ট বাতিল করা হয়েছে। নতুন সময় লাগলে লিখবেন।", "Your appointment is cancelled. Message us any time to book again.",
                 buttons=["ডাক্তার দেখাতে চাই"] if self.lang == "bn" else ["Book a doctor"])
        return self.finish()


# ------------------------------------------------------------------ running one message end to end

def session_for(con, channel, ext_id):
    s = con.execute("SELECT * FROM chat_sessions WHERE channel=? AND ext_id=?", (channel, ext_id)).fetchone()
    if not s:
        db.write(con, "comms", "INSERT INTO chat_sessions (channel, ext_id, data, updated_at) VALUES (?,?,?,?)", (channel, ext_id, "{}", iso(now())))
        s = con.execute("SELECT * FROM chat_sessions WHERE channel=? AND ext_id=?", (channel, ext_id)).fetchone()
    return s


def run(con, channel, ext_id, text, hospital, book_slot, move_slot):
    """Store the patient's message, let the bot answer (unless staff took over), store the replies. Returns the replies."""
    s = session_for(con, channel, ext_id)
    if s["bot_paused"] and s["patient_id"]:
        db.write(con, "comms", "INSERT INTO messages (patient_id, direction, kind, body, status, created_at, channel) VALUES (?,?,?,?,?,?,?)",
                 (s["patient_id"], "in", "chat", text, "with front desk", iso(now()), channel))
        return []
    b = Bot(con, s, hospital, book_slot, move_slot)
    pre = b.d.get("pre", [])
    replies = b.handle(text)
    pid = b.s["patient_id"]
    if pid:
        for kind_text in pre:   # what was said before we knew who they were
            db.write(con, "comms", "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at, channel) VALUES (?,?,?,?,?,?,?,?)",
                     (pid, kind_text[0], "chat" if kind_text[0] == "in" else "bot reply", kind_text[1],
                      "answered by bot" if kind_text[0] == "in" else "sent", kind_text[2], kind_text[2], channel))
        b.d.pop("pre", None)
        if text:
            db.write(con, "comms", "INSERT INTO messages (patient_id, direction, kind, body, status, created_at, channel) VALUES (?,?,?,?,?,?,?)",
                     (pid, "in", "chat", text, b.status, iso(now()), channel))
        for r in replies:
            db.write(con, "comms", "INSERT INTO messages (patient_id, direction, kind, body, status, send_at, created_at, channel) VALUES (?,?,?,?,?,?,?,?)",
                     (pid, "out", "bot reply", r["text"], "sent", iso(now()), iso(now()), channel))
    else:
        log = b.d.setdefault("pre", [])
        if text:
            log.append(["in", text, iso(now())])
        log += [["out", r["text"], iso(now())] for r in replies]
        b.d["pre"] = log[-12:]
    db.write(con, "comms", "UPDATE chat_sessions SET data=?, updated_at=? WHERE id=?", (json.dumps(b.d), iso(now()), s["id"]))
    return replies
