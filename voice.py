"""Voice assistant: a spoken question becomes one fixed command, and the answer comes from the database.

The AI (or the keyword rules below) only picks which command was asked. Every number in the
answer is read from the database and placed into a fixed sentence, so the assistant cannot
make up a bed count or a bill. Clinical questions are always refused.
"""
import re
from datetime import date, datetime, timedelta

BN_DIGITS = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")
WARD_BN = {"A": "এ", "B": "বি", "C": "সি", "D": "ডি"}
PAGES = {"overview": ("overview", "ওভারভিউ", "Overview"), "exceptions": ("exceptions", "নিডস আ পার্সন", "Needs a person"),
         "patients": ("patients", "রোগীদের", "Patients"), "schedule": ("schedule", "অ্যাপয়েন্টমেন্ট", "Appointments"),
         "beds": ("beds", "বেড", "Beds"), "staffing": ("staffing", "স্টাফিং", "Staffing"),
         "supplies": ("supplies", "সাপ্লাই", "Supplies"), "billing": ("billing", "বিলিং", "Billing"),
         "packages": ("packages", "বিলিং প্যাকেজ", "Billing packages"), "messages": ("messages", "মেসেজ", "Patient messages"),
         "agents": ("agents_page", "এজেন্ট", "Agents"), "audit": ("audit", "অডিট লগ", "Audit log")}
AGENT_WORDS = {"beds": ("bed", "বেড"), "scheduling": ("schedul", "appointment", "অ্যাপয়েন্ট", "reminder"),
               "staffing": ("staff", "roster", "nurse", "নার্স", "স্টাফ"), "inventory": ("suppl", "stock", "inventory", "স্টক", "সাপ্লাই"),
               "billing": ("bill", "বিল"), "comms": ("message", "মেসেজ", "sms")}
ITEM_WORDS = {"গ্লাভস": "glove", "glabs": "glove", "স্যালাইন": "saline", "স্যালাইনের": "saline", "মাস্ক": "n95", "mask": "n95",
              "সিরিঞ্জ": "syringe", "প্যারাসিটামল": "paracetamol", "ক্যানুলা": "cannula", "গজ": "gauze", "ব্যান্ডেজ": "bandage",
              "চাদর": "linen", "অক্সিজেন": "oxygen"}


def bn(n):
    return str(n).translate(BN_DIGITS)


def taka(n, lang):
    s = f"৳{n:,.0f}"
    return s.translate(BN_DIGITS) if lang == "bn" else s


def is_bangla(text):
    if re.search(r"[ঀ-৿]", text):
        return True
    return bool(re.search(r"\b(koyta|koyjon|khali|ache|achhe|ase|nai|koto|koydin|cholbe|kholo|dekhao|chalao|ajke|aj|rate|kal|er|e|ki|kি|kon|kothay|dibo|debo|hole|korbo|koro|amar|ami|ekhon|baki|osudh|oshudh|jor|ajker|dao|daw|bolo|kaj|dekhao|koyti|kon|kara|kemon|chap|rogir|bachalo|bachlo|shoptah|shomoy)\b", text.lower()))


# ------------------------------------------------------------------ understanding without AI

def find_ward(t):
    m = re.search(r"\b([abcd])\s*(?:ward|ওয়ার্ড|ওয়ার্ড)", t) or re.search(r"(?:ward|ওয়ার্ড|ওয়ার্ড)\s*([abcd])\b", t)
    if m:
        return m.group(1).upper()
    for bnl, code in (("এ ওয়ার্ড", "A"), ("বি ওয়ার্ড", "B"), ("সি ওয়ার্ড", "C"), ("ডি ওয়ার্ড", "D"),
                      ("এ ওয়ার্ড", "A"), ("বি ওয়ার্ড", "B"), ("সি ওয়ার্ড", "C"), ("ডি ওয়ার্ড", "D")):
        if bnl in t:
            return code
    for words, code in ((("paediatric", "pediatric", "child", "shishu", "শিশু", "পেডিয়াট"), "C"), (("surgery", "surgical", "সার্জারি"), "B"),
                        (("high dependency", "hdu", "icu", "আইসিইউ"), "D"), (("general medicine", "medicine ward", "মেডিসিন"), "A")):
        if any(w in t for w in words):
            return code
    return None


FILTERS = {
    "beds": [("available", r"(free|khali|খালি|empty|available)"), ("due", r"(due|discharge|chuti|ছুটি|বের হবে|ber hobe)"),
             ("cleaning", r"(clean|porishkar|পরিষ্কার)"), ("long", r"(long stay|onek din|অনেক দিন|long)")],
    "supplies": [("need", r"(low|reorder|kom|কম|order lagbe|অর্ডার লাগবে|out of stock|nai|নাই)"),
                 ("soon", r"(soon|shesh hobe|শেষ হবে|run out|furiye|ফুরিয়ে)"), ("ctrl", r"(controlled|কন্ট্রোলড)")],
    "messages": [("nurse", r"(nurse|নার্স)"), ("needs", r"(reply|uttor|উত্তর|need|baki|বাকি)"), ("queued", r"(queued|queue)")],
    "schedule": [("missed", r"(missed|ashe nai|আসে নাই|আসেনি|didn'?t come|never came)"), ("late", r"(late|deri|দেরি)"),
                 ("waiting", r"(waiting|opekkha|অপেক্ষা)"), ("seen", r"(seen|dekha hoyeche|দেখা হয়েছে|done)"),
                 ("open", r"(open slot|khali slot|খালি স্লট|free slot|open)"), ("come", r"(to come|ashbe|আসবে|booked)")],
    "staffing": [("gaps", r"(gap|short|kom|কম|uncovered|cover)")],
}
PAGE_WORDS = [("beds", r"(bed|বেড)"), ("supplies", r"(suppl|stock|স্টক|সাপ্লাই|item)"), ("messages", r"(message|মেসেজ)"),
              ("schedule", r"(appointment|অ্যাপয়েন্ট|অ্যাপয়েন্ট|patient|রোগী|visit|slot|স্লট)"), ("staffing", r"(nurse|staff|shift|নার্স|শিফট)")]
YES_WORDS = re.compile(r"^\s*(?:(?:yes|yeah|yep|ok|okay|haan|ha|hya|ji|koro|kore dao|confirm|sure|do it)\b|হ্যাঁ|হ্যা|হা|জি|করো|করে দাও|ঠিক আছে)", re.I)
NO_WORDS = re.compile(r"^\s*(?:(?:no|nope|na|cancel|thak|stop|baad)\b|না|থাক|বাদ|ক্যান্সেল)", re.I)
ACTION_WORDS = [
    ("check_in", r"(check ?in|chek in|চেক ইন|এসেছে|eseche|arrived)"),
    ("mark_seen", r"(mark seen|seen koro|dekha shesh|দেখা শেষ|seen kore|is seen)"),
    ("discharge", r"(discharge|ডিসচার্জ|chuti dao|ছুটি দাও)"),
    ("place_beds", r"(place (them|everyone|all|patients)|bed e dao|বেডে দাও|bed dao|assign beds?|waiting.*bed.*(dao|koro|place))"),
    ("issue_stock", r"(issue|দাও .*ward|ward e (dao|pathao)|পাঠাও)"),
    ("book", r"(book|serial dao|সিরিয়াল দাও|appointment (dao|koro|nao))"),
]
FILLER = r"\b(ke|k|er|ta|take|please|plz|koro|kore|dao|din|the|a|patient|now|ekhon|amake|ar|and|for|with|to|by|ji)\b"


def name_from(text, words):
    from voice_actions import mrn_in
    if mrn_in(text):
        return mrn_in(text)
    t = re.sub(r"\b(?:" + words + r")\b", " ", text, flags=re.I)
    t = re.sub(FILLER, " ", t, flags=re.I)
    t = re.sub(r"[^A-Za-z\s]", " ", t)
    return " ".join(w for w in t.split() if len(w) > 1).title()


def follow_up(text, prev, lang):
    """Short follow-ups like "ar B te?" or "kal?" reuse the last command with one detail changed."""
    if not prev or len(text.split()) > 6 or prev.get("command") in (None, "unknown", "clinical", "open_page"):
        return None
    t = " " + text.lower() + " "
    args = dict(prev.get("args") or {})
    changed = False
    w = find_ward(t)
    if not w:
        m = re.search(r"\b([abcd])\s*(?:te|e|ward|er)?\b", t) or re.search(r"(এ|বি|সি|ডি)\s*(?:তে|ওয়ার্ড|ওয়ার্ড|এ)", t)
        if m:
            w = {"এ": "A", "বি": "B", "সি": "C", "ডি": "D"}.get(m.group(1), m.group(1).upper())
    if w and "ward" in args or (w and prev["command"] in ("beds_free", "nurses_on", "issue_stock")):
        args["ward"], changed = w, True
    if re.search(r"(tomorrow|\bkal\b|কাল)", t) and prev["command"] == "nurses_on":
        args["when"], changed = "tomorrow", True
    if re.search(r"(today|\baj\b|আজ)", t) and prev["command"] == "nurses_on":
        args["when"], changed = "today", True
    if re.search(r"(night|rat|রাত)", t) and prev["command"] == "nurses_on":
        args["shift"], changed = "night", True
    if re.search(r"(\bday\b|din e|দিনে)", t) and prev["command"] == "nurses_on":
        args["shift"], changed = "day", True
    if prev["command"] == "stock_days" and not changed:
        words = [ITEM_WORDS.get(x, x) for x in re.findall(r"[\w\u0980-\u09FF]+", t) if x not in ("ar", "and", "what", "about", "koydin")]
        if words:
            args["item"], changed = " ".join(words), True
    if prev["command"] in ("patient_bill", "check_in", "mark_seen", "discharge") and not changed:
        n = name_from(text, r"(ar|and|what about|er|এর)")
        if n:
            args["name"], changed = n, True
    return {"command": prev["command"], "args": args, "lang": lang} if changed else None


def rule_parse(text, is_clinical, prev=None, page=None):
    lang = "bn" if is_bangla(text) else "en"
    if prev and prev.get("lang") and (len(text.split()) <= 3 or re.match(r"\s*(ar|আর|and)\b", text.lower())):
        lang = prev["lang"]   # "ar B te?" keeps the language of the question it follows
    r = _rule_parse(text, is_clinical, page, lang)
    if r["command"] == "unknown":
        r = follow_up(text, prev, lang) or r
    return r


def _num(t):
    m = re.search(r"(\d[\d,]*)", t.translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")))
    return int(m.group(1).replace(",", "")) if m else None


def more_actions(t, text, out):
    """Keyword rules for the rest of the site's buttons (used when the AI is off or slow)."""
    from voice_actions import bed_label
    from bot import parse_day
    T = t.translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789"))
    if re.search(r"(ambulance|অ্যাম্বুলেন্স|এম্বুলেন্স|ambulence)", t):
        return out("ambulance")
    if re.search(r"(follow.?up|ওষুধ শেষ|oshudh shesh|osudh shesh|medicine (run|ending|finish)|who.*(medicine|medication).*(run|end)|ফলো.?আপ)", t):
        return out("followups")
    if re.search(r"(surge|crisis|krisis|sonkot|ক্রাইসিস|সংকট|chap kemon|chap ki|rogir chap|রোগীর চাপ|চাপ কেমন|dengue|ডেঙ্গু|which department.*(busy|pressure)|kon bibhag)", t):
        return out("surge")
    if re.search(r"(koto (shomoy|somoy|time|taka) (bachlo|bachalo|bacha|save)|time saved|how much (time|money).*(save|saved)|\bimpact\b|\broi\b|কত সময় বাঁচ|কত টাকা বাঁচ)", t):
        return out("impact", month=bool(re.search(r"(month|mash|মাস|30)", t)))
    if re.search(r"(ki ki bolte pari|ki parbe|ki ki parbe|what can (you|i) (do|say)|help me use|কী কী পারো|কী বলতে পারি|কি কি পারো)", t):
        return out("help")
    if re.search(r"(decision|সিদ্ধান্ত|needs a person|approval baki|অনুমোদন বাকি|exceptions?)", t) and not re.search(r"(approve|reject|অনুমোদন দাও|বাতিল)", t):
        return out("list_decisions")
    m = re.search(r"(approve|reject|অনুমোদন দাও|বাতিল করো)\s*(?:number|no\.?|নম্বর)?\s*(\d+)|(\d+)\s*(?:number|no|নম্বর)\s*(approve|reject|অনুমোদন দাও|বাতিল করো)", T)
    if m:
        verb = (m.group(1) or m.group(4) or "")
        return out("approve_decision" if verb in ("approve", "অনুমোদন দাও") else "reject_decision", number=int(m.group(2) or m.group(3)))
    if re.search(r"(sob|all|সব).*(no.?show)|(no.?show).*(sob|all|সব)", t):
        return out("missed_all")
    if re.search(r"(no.?show|ashe ?nai|আসেনি|আসে নাই)", t):
        return out("no_show", name=name_from(text, r"(no.?show|ashe ?nai|আসেনি|আসে নাই|mark|as|koro)"))
    if re.search(r"(appointment|visit|serial|সিরিয়াল|অ্যাপয়েন্ট).*(cancel|batil|বাতিল)|(cancel|batil|বাতিল).*(appointment|visit|serial|সিরিয়াল)", t):
        return out("cancel_visit", name=name_from(text, r"(appointment|visit|serial|cancel|batil|the|of)"))
    if re.search(r"(move|sorao|সরাও|reschedul|pichiye|পিছিয়ে|change the time).*(appointment|visit|serial)|(appointment|visit|serial).*(move|sorao|সরাও|pichiye|পিছিয়ে)", t):
        d = parse_day(t)
        return out("move_visit", name=name_from(text, r"(move|sorao|reschedule|appointment|visit|serial|the|of|to|tomorrow|today|kal|aj|porshu|monday|tuesday|wednesday|thursday|saturday|sunday)"),
                   day=d.isoformat() if d else None)
    bed = bed_label(text)
    PLACE = r"(dao|দাও|daw|bosao|বসাও|bosai|বসিয়ে|bosiye|place|put|assign|admit|vorti|ভর্তি|give)"
    if not bed and re.search(r"(bed|বেড)", t) and re.search(PLACE, t) and not re.search(r"(request|lagbe|লাগবে|chai\b|clean|porishkar|পরিষ্কার|khali\b|খালি|koyta|কয়টা)", t):
        who = name_from(text, r"(waiting|wait|list|bed|beds|patients?|rogi|der|ke|ki|e|te|er|ekta|a|an|in|to|the|them|everyone|all|sob|sobai|shobai|"
                              r"dao|daw|bosao|bosai|bosiye|place|put|assign|admit|vorti|give|koro|please|plz|jara|ache|ase|ward)")
        return out("place_one", name=who) if who else out("place_beds")
    if bed and re.search(r"(clean|porishkar|পরিষ্কার|ready|তৈরি)", t):
        return out("bed_clean", bed=bed)
    if bed and re.search(r"(out of service|bondho|বন্ধ|block|chalu|চালু|back in service|kholo|খোলো)", t):
        return out("bed_service", bed=bed)
    if bed and re.search(r"(dao|দাও|assign|admit|bosao|বসাও|vorti|ভর্তি|move|sorao|সরাও|put|in bed)", t):
        return out("assign_bed", bed=bed, name=name_from(re.sub(r"\b[a-dA-D]\s*-?\s*\d{1,2}\b", " ", text), r"(dao|assign|admit|bosao|vorti|move|sorao|put|in|bed|e|te)"))
    if re.search(r"(bed lagbe|বেড লাগবে|bed chai|bed request|needs a bed)", t):
        from voice import find_ward
        return out("bed_request", name=name_from(text, r"(bed lagbe|bed chai|bed request|needs a bed|jonno|ward|urgent|joruri|[abcd] ward|in ward [abcd])"),
                   ward=find_ward(t) or (re.search(r"\bward\s*([abcd])\b", t).group(1).upper() if re.search(r"\bward\s*([abcd])\b", t) else None),
                   urgent=bool(re.search(r"(urgent|joruri|জরুরি)", t)))
    if re.search(r"(shift|duty|ডিউটি|শিফট|night e dao|day te dao|রাতে দাও|দিনে দাও)", t) or (re.search(r"(nurse|নার্স)", t) and re.search(r"(chuti|ছুটি|leave|off)", t)):
        if re.search(r"(gap|ফাঁকা|khali shift|খালি শিফট|cover|puron|পূরণ|fill)", t):
            from voice import find_ward
            d = parse_day(t)
            return out("fill_gap", ward=find_ward(t), day=d.isoformat() if d else None,
                       kind="night" if re.search(r"(night|rat|রাত)", t) else ("day" if re.search(r"(\bday\b|din|দিন)", t) else None))
        d = parse_day(t)
        kind = "night" if re.search(r"(night|rat|রাত)", t) else "leave" if re.search(r"(chuti|ছুটি|leave)", t) else "off" if re.search(r"\boff\b|অফ", t) else "day" if re.search(r"(\bday\b|din|দিন)", t) else None
        return out("set_shift", name=name_from(text, r"(put|give|shift|duty|night|day|rat|din|chuti|leave|off|nurse|tomorrow|today|kal|aj|porshu|monday|tuesday|wednesday|thursday|saturday|sunday|on|e|te)"),
                   kind=kind, day=d.isoformat() if d else None)
    if re.search(r"(delivery|ডেলিভারি|maal|মাল).*(eseche|এসেছে|receive|পেয়েছি|arrived|came)|(receive|রিসিভ)", t):
        return out("receive_po", item=re.sub(r"(delivery|eseche|receive|arrived|came|the|order|er)", " ", t))
    if re.search(r"(approve|অনুমোদন).*(order|অর্ডার|po)|(order|অর্ডার|po).*(approve|অনুমোদন)", t):
        return out("approve_po", item=re.sub(r"(approve|order|the|po|koro|দাও)", " ", t))
    if re.search(r"\b(order|kino|anao)\b|অর্ডার|আনাও", t):
        return out("order_stock", item=re.sub(r"(order|kino|anao|koro|dao|\d+|box|boxes|pack|pcs)", " ", T), qty=_num(t))
    if re.search(r"(count|gune|গুনে|gona|গোনা|shelf|তাকে)", t) and _num(t) is not None:
        return out("stock_count", item=re.sub(r"(count|counted|gune|gona|shelf|e|ache|we|there|are|\d+|box|boxes)", " ", T), count=_num(t))
    if re.search(r"(taka|টাকা|paid|payment|joma|জমা|bkash|বিকাশ|nagad|নগদ|\bcash\b|ক্যাশ)", t) and _num(t):
        method = "bkash" if re.search(r"(bkash|বিকাশ)", t) else "nagad" if re.search(r"(nagad|নগদ)", t) else "card" if re.search(r"\bcard\b|কার্ড", t) else "cash"
        from voice_actions import mrn_in as _m
        if _m(t):   # amount is the number that isn't the MRN
            nums = [int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", T) if x.replace(",", "") != _m(t)]
            if nums:
                return out("take_payment", name=_m(t), amount=nums[0], method=method)
        return out("take_payment", name=name_from(re.sub(r"\d[\d,]*", " ", text), r"(taka|paid|payment|joma|dise|diyeche|bkash|nagad|cash|card|by|e|of|tk)"),
                   amount=_num(t), method=method)
    if re.search(r"(print|প্রিন্ট)", t) and re.search(r"(bill|বিল|receipt)", t):
        return out("print_bill", name=name_from(text, r"(print|bill|receipt|the|of|er)"))
    if re.search(r"(profile|প্রোফাইল)", t):
        return out("open_profile", name=name_from(text, r"(profile|open|kholo|dekhao|the|of|er)"))
    if re.search(r"(register|রেজিস্টার|notun rogi|নতুন রোগী|new patient)", t):
        ph = re.search(r"(01\d[\d\s-]{8,12})", T)
        return out("register", name=name_from(re.sub(r"[\d\s-]{6,}", " ", text), r"(register|notun|rogi|new|patient|koro|number|phone|mobile|nombor)"),
                   phone=ph.group(1) if ph else None)
    m = re.search(r"(?:reply to|tell|message|উত্তর দাও|reply dao|ke bolo|ke janao)\s*(.+?)\s*(?:that|je|যে|:)\s*(.+)", text, re.I)
    if m:
        return out("reply_message", name=m.group(1), text=m.group(2))
    if re.search(r"(handled|হ্যান্ডেল)", t):
        return out("mark_handled", name=name_from(text, r"(handled|mark|koro|as)"))
    if re.search(r"(take over|ami dekhchi|আমি দেখছি|bot bondho|বট বন্ধ|hand back|bot chalu|বট চালু)", t):
        return out("take_over", name=name_from(text, r"(take over|ami dekhchi|bot bondho|hand back|bot chalu|chat|er|the|of|to the bot)"),
                   back=bool(re.search(r"(hand back|bot chalu|বট চালু)", t)))
    return None


def _rule_parse(text, is_clinical, page, lang):
    t = " " + text.lower().strip() + " "
    out = lambda c, **a: {"command": c, "args": a, "lang": lang}
    from voice_actions import mrn_in
    if mrn_in(text) and len(re.sub(r"(?i)\b(mrn|id|patient|rogi|number|nombor|ke|kon|who|is|er|info|details|ta|dekhao|show)\b|[\d০-৯\s?।.]|রোগী|কে|কোন", "", text)) == 0:
        return out("patient_info", name=mrn_in(text))
    more = more_actions(t, text, out)
    if more:
        return more
    # actions
    for cmd, pat in ACTION_WORDS:
        if re.search(pat, t):
            if cmd == "place_beds":
                return out("place_beds")
            if cmd == "issue_stock":
                qty = re.search(r"\b(\d+)\b", t.translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")))
                words = [ITEM_WORDS.get(w, w) for w in re.findall(r"[\w\u0980-\u09FF]+", t)]
                item = " ".join(w for w in words if len(w) > 2 and not re.fullmatch(r"(issue|ward|dao|box|boxes|pathao|koro|\d+)", w))
                return out("issue_stock", item=item, qty=int(qty.group(1)) if qty else 1, ward=find_ward(t))
            if cmd == "book":
                from bot import parse_day
                d = parse_day(t)
                doc = next((c for c in ("medicine", "ortho", "paediatric", "pediatric", "cardio", "obstet", "surgery", "shahana", "monirul",
                                        "rubaiya", "ashraf", "tahmina", "faisal") if c in t), None)
                return out("book", name=name_from(text, pat + r"|(tomorrow|today|kal|aj|porshu|doctor|dr|with|sathe|er|appointment|" + (doc or "zzz") + r"\w*)"),
                           doctor=doc, day=d.isoformat() if d else None, reason=None)
            return out(cmd, name=name_from(text, pat))
    if is_clinical(text) or re.search(r"(ওষুধ|ঔষধ|medicine dibo|osudh|oshudh|dose|ডোজ|জ্বর|ব্যথা)", t):
        return out("clinical")
    if re.search(r"(update|আপডেট|briefing|brief|summary|সামারি|ki obostha|কী অবস্থা|কি অবস্থা|ki ki kaj|কী কী কাজ|কি কি কাজ|kaj baki|কাজ বাকি|"
                 r"what'?s pending|what should i do|ki korte hobe|কী করতে হবে|today'?s status|ajker khobor|আজকের খবর)", t):
        return out("briefing")
    if re.search(r"(appo?i?n?t?ment|appoinment|অ্যাপয়েন্ট|অ্যাপয়েন্ট|serial|সিরিয়াল|visit|ভিজিট|opd)", t) and \
            re.search(r"(aj|ajke|today|আজ|ki ki|কী কী|কি কি|koyta|কয়টা|কয়টা|how many|list|kara|কারা|ke ke|কে কে|ache|আছে)", t):
        doc = next((d for d in ("shahana", "monirul", "rubaiya", "ashraf", "tahmina", "faisal", "medicine", "ortho", "paediatric", "pediatric",
                                "cardio", "obstet", "surgery") if d in t), None)
        return out("appointments_today", doctor=doc)
    # filters on a page
    if re.search(r"(dekhao|দেখাও|show|filter|list|gulo|গুলো|only|shudhu|শুধু)", t):
        target = next((pg for pg, pat in PAGE_WORDS if re.search(pat, t)), None) or page
        for pg in ([target] if target in FILTERS else []) + [k for k in FILTERS if k != target]:
            for f, pat in FILTERS[pg]:
                if re.search(pat, t):
                    return out("show", page=pg, filter=f)

    if re.search(r"(run|chalao|চালাও|চালান|start)", t):
        if re.search(r"\b(all|sob|সব)\b|সব", t):
            return out("run_agent", agent="all")
        for key, words in AGENT_WORDS.items():
            if any(w in t for w in words):
                return out("run_agent", agent=key)
    if re.search(r"(open|kholo|খোলো|খোল|dekhao|দেখাও|jao|যাও|go to|show)", t) and not re.search(r"(koyta|কয়টা|কয়টা|how many|koyjon|কয়জন|কয়জন)", t):
        for page, words in (("beds", ("bed", "বেড")), ("schedule", ("appointment", "অ্যাপয়েন্ট", "schedule")), ("staffing", ("staff", "roster", "স্টাফ")),
                            ("supplies", ("suppl", "stock", "সাপ্লাই", "স্টক")), ("billing", ("billing", "বিলিং", "bill")),
                            ("messages", ("message", "মেসেজ")), ("patients", ("patient", "রোগী")), ("exceptions", ("needs a person", "exception")),
                            ("audit", ("audit", "log", "অডিট")), ("agents", ("agent", "এজেন্ট")), ("overview", ("overview", "home", "ওভারভিউ"))):
            if any(w in t for w in words):
                return out("open_page", page=page)
    if re.search(r"(bed|বেড)", t):
        return out("beds_free", ward=find_ward(t))
    if re.search(r"(waiting|wait|অপেক্ষা|ওয়েটিং|ওয়েটিং)", t):
        return out("waiting_room")
    if re.search(r"(nurse|নার্স)", t):
        shift = "night" if re.search(r"(night|rat|রাত)", t) else ("day" if re.search(r"(\bday\b|din|দিনে|সকাল)", t) else None)
        when = "tomorrow" if re.search(r"(tomorrow|\bkal\b|কাল)", t) else "today"
        return out("nurses_on", ward=find_ward(t), shift=shift, when=when)
    if re.search(r"(bill|বিল)", t):
        m = re.search(r"([a-z]+(?:\s+[a-z]+)?)\s*(?:er|এর|'s)?\s*(?:bill|বিল)", t)
        name = m.group(1).strip() if m else ""
        from voice_actions import mrn_in as _m
        if _m(text):
            return out("patient_bill", name=_m(text))
        return out("patient_bill", name=re.sub(r"\b(er|the|of|what|is)\b", "", name).strip())
    if re.search(r"(message|মেসেজ|reply|রিপ্লাই)", t):
        return out("messages_pending")
    if re.search(r"(koydin|কয়দিন|কয়দিন|cholbe|চলবে|stock|স্টক|days left|last|kototuku)", t):
        words = [ITEM_WORDS.get(w, w) for w in re.findall(r"[\wঀ-৿]+", t)]
        return out("stock_days", item=" ".join(w for w in words if len(w) > 2))
    return out("unknown")


# ------------------------------------------------------------------ answers from the database

def answer(con, cmd, H):
    """H holds the app's helpers: bed_board, roster_state, stock_state, bill_detail, url_for, run_agent, AGENTS, schedule_today."""
    c, a, lang = cmd["command"], cmd.get("args") or {}, cmd["lang"]
    B = lang == "bn"
    r = {"lang": lang, "command": c}

    if c == "clinical":
        r["text"] = ("দুঃখিত, আমি শুধু হাসপাতালের অ্যাডমিন কাজে সাহায্য করি। ওষুধ বা রোগের প্রশ্ন ডাক্তার বা নার্সকে করুন।" if B else
                     "Sorry, I only help with admin work. Please ask a doctor or nurse about symptoms or medicines.")
        return r

    if c == "beds_free":
        board = H["bed_board"](con)
        ward = (a.get("ward") or "").upper() or None
        r["link"] = H["url_for"]("beds")
        if ward:
            w = next((w for w in board if w["ward"]["code"] == ward), None)
            if not w:
                ward = None
            else:
                free = [b["label"] for b in w["beds"] if b["status"] == "available"]
                cleaning = sum(b["status"] == "cleaning" for b in w["beds"])
                r["chips"] = [f"{x} free" for x in free[:6]]
                if B:
                    head = f"{WARD_BN[ward]} ওয়ার্ডে ({w['ward']['name']}) "
                    r["text"] = head + (f"এখন {bn(len(free))}টা বেড খালি: {', '.join(free)}।" if free else "এখন কোনো বেড খালি নেই।") + \
                        (f" {bn(cleaning)}টা বেড পরিষ্কার হচ্ছে।" if cleaning else "")
                else:
                    r["text"] = f"Ward {ward}, {w['ward']['name']}: " + (f"{len(free)} free {'bed' if len(free) == 1 else 'beds'}, {', '.join(free)}." if free else "no free beds right now.") + \
                        (f" {cleaning} being cleaned." if cleaning else "")
                return r
        total = sum(w["free"] for w in board)
        parts = [(w["ward"]["code"], w["free"]) for w in board]
        r["chips"] = [f"{code}: {n} free" for code, n in parts]
        r["text"] = (f"এখন মোট {bn(total)}টা বেড খালি। " + ", ".join(f"{WARD_BN[code]} ওয়ার্ডে {bn(n)}টা" for code, n in parts) + "।") if B else \
            (f"{total} beds are free in total. " + ", ".join(f"ward {code} {n}" for code, n in parts) + ".")
        return r

    if c == "waiting_room":
        waiting = H["schedule_today"](con)
        r["link"] = H["url_for"]("schedule") + "#waitroom"
        if not waiting:
            r["text"] = "ওয়েটিং রুমে এখন কেউ নেই।" if B else "No one is in the waiting room right now."
            return r
        top = waiting[0]
        r["chips"] = [f"{w['name']} · {w['wait']} min" for w in waiting[:5]]
        r["text"] = (f"ওয়েটিং রুমে এখন {bn(len(waiting))} জন আছেন। সবচেয়ে বেশি অপেক্ষা করছেন {top['name']}, {bn(top['wait'])} মিনিট, {top['prov']} এর জন্য।" if B else
                     f"{len(waiting)} {'person is' if len(waiting) == 1 else 'people are'} waiting. {top['name']} has waited longest, {top['wait']} minutes, for {top['prov']}.")
        return r

    if c == "nurses_on":
        st = H["roster_state"](con)
        i = 1 if a.get("when") == "tomorrow" else 0
        ds = st["dk"][i]
        shifts = [a["shift"]] if a.get("shift") in ("day", "night") else ["day", "night"]
        ward = (a.get("ward") or "").upper() or None
        rows = [row for row in st["cover"] if not ward or row["ward"]["code"] == ward]
        r["link"] = H["url_for"]("staffing")
        when_bn, when_en = ("কাল", "tomorrow") if i else ("আজ", "today")
        lines, chips = [], []
        for row in rows:
            for k in shifts:
                cell = row["cells"][i][k]
                short = row["need"] - cell["have"]
                chips += [f"{row['ward']['code']} {k}: {n}" for n in cell["names"]][:4]
                if B:
                    sh = "দিনে" if k == "day" else "রাতে"
                    lines.append(f"{when_bn} {sh} {WARD_BN[row['ward']['code']]} ওয়ার্ডে {bn(cell['have'])} জন নার্স, দরকার {bn(row['need'])} জন" +
                                 (f", {bn(short)} জন কম" if short > 0 else ""))
                else:
                    lines.append(f"Ward {row['ward']['code']} {k} {when_en}: {cell['have']} of {row['need']} nurses" + (f", {short} short" if short > 0 else ""))
        r["chips"] = chips[:6]
        r["text"] = ("। ".join(lines) + "।") if B else (". ".join(lines) + ".")
        return r

    if c == "stock_days":
        items = H["stock_state"](con)["items"]
        q = (a.get("item") or "").lower()
        words = [ITEM_WORDS.get(w, w) for w in re.findall(r"[\wঀ-৿]+", q)]
        words = [w.rstrip("s") for w in words if len(w) > 2]
        scored = sorted(((sum(w in i["item"].lower() for w in words), i) for i in items), key=lambda x: -x[0])
        if not words or not scored or scored[0][0] == 0:
            r["text"] = "কোন জিনিসের কথা বলছেন বুঝিনি। যেমন বলুন: গ্লাভস কয়দিন চলবে?" if B else "I couldn't tell which item. Try: how long will gloves last?"
            r["link"] = H["url_for"]("supplies")
            return r
        it = scored[0][1]
        r["link"] = H["url_for"]("supplies")
        r["chips"] = [f"{it['on_hand']} {it['unit']}", f"{it['daily']}/day"] + ([f"{it['incoming']} on order"] if it["incoming"] else [])
        low = it["on_hand"] < it["reorder_level"]
        if it["days"] is None:
            r["text"] = (f"{it['item']} এখন {bn(it['on_hand'])} {it['unit']} আছে। গত দুই সপ্তাহে ব্যবহার হয়নি।" if B else
                         f"{it['item']}: {it['on_hand']} {it['unit']} on hand, not used in the last two weeks.")
        else:
            r["text"] = (f"{it['item']} এখন {bn(it['on_hand'])} {it['unit']} আছে। দিনে প্রায় {bn(it['daily'])} খরচ হয়, তাই আরও {bn(it['days'])} দিন চলবে।" +
                         (" রিঅর্ডার লেভেলের নিচে, অর্ডার করা দরকার।" if low else "") +
                         (f" {bn(it['incoming'])} অর্ডারে আছে।" if it["incoming"] else "")) if B else \
                (f"{it['item']}: {it['on_hand']} {it['unit']} on hand, about {it['daily']} used a day, so roughly {it['days']} days left." +
                 (" It's below the reorder point." if low else "") + (f" {it['incoming']} on order." if it["incoming"] else ""))
        return r

    if c == "patient_bill":
        from voice_actions import mrn_in
        name = (a.get("name") or "").strip().title()
        toks = [t for t in re.findall(r"[a-zA-Z]+", name) if len(t) > 1]
        if mrn_in(name):
            name = mrn_in(name)
        if not toks and not mrn_in(name):
            r["text"] = "কোন রোগীর বিল? নাম বলুন, যেমন: সাদিয়া রয় এর বিল কত?" if B else "Whose bill? Say a name, like: what is Sadia Roy's bill?"
            return r
        if mrn_in(name):
            found = con.execute("SELECT * FROM patients WHERE mrn=?", (name,)).fetchall()
        else:
            sql = "SELECT * FROM patients WHERE " + " AND ".join("name LIKE ?" for _ in toks)
            found = con.execute(sql, [f"%{t}%" for t in toks]).fetchall()
        if not found:
            r["text"] = (f"{name} নম্বরে কোনো রোগী নেই।" if B else f"No patient has the number {name}.") if mrn_in(name) else \
                (f"{name} নামে কোনো রোগী পাইনি।" if B else f"I couldn't find a patient called {name}.")
            r["link"] = H["url_for"]("patients")
            return r
        if len(found) > 1:
            r["ask"] = [[f"{p['name']} · {p['mrn']}", f"{p['name']} er bill koto" if B else f"What is {p['name']}'s bill"] for p in found[:6]]
            r["text"] = f"{bn(len(found))} জন {name} পেয়েছি। কোনজন?" if B else f"I found {len(found)} patients called {name}. Which one?"
            return r
        p = found[0]
        bills = [H["bill_detail"](con, x["id"]) for x in con.execute("SELECT id FROM claims WHERE patient_id=?", (p["id"],))]
        billed = sum(b["c"]["total"] for b in bills)
        due = sum(b["balance"] for b in bills)
        stay = next((b for w in H["bed_board"](con) for b in w["beds"] if b.get("pid") == p["id"]), None)
        r["link"] = H["url_for"]("patient", pid=p["id"])
        r["chips"] = [p["mrn"], f"Billed {taka(billed, 'en')}", f"Due {taka(due, 'en')}"] + ([f"Bed {stay['label']}"] if stay else [])
        if B:
            r["text"] = (f"{p['name']} এর মোট বিল {taka(billed, 'bn')}, এখনো বাকি {taka(due, 'bn')}।" if bills else f"{p['name']} এর এখনো কোনো বিল হয়নি।") + \
                (f" এখন বেড {stay['label']} এ ভর্তি আছেন, এই ভর্তির আনুমানিক বিল {taka(stay['bill_so_far'], 'bn')}।" if stay else "")
        else:
            r["text"] = (f"{p['name']} has been billed {taka(billed, 'en')} and owes {taka(due, 'en')}." if bills else f"{p['name']} has no bills yet.") + \
                (f" Currently in bed {stay['label']}, this stay is about {taka(stay['bill_so_far'], 'en')} so far." if stay else "")
        return r

    if c == "messages_pending":
        open_in = con.execute("SELECT status, COUNT(DISTINCT patient_id) n FROM messages WHERE direction='in' "
                              "AND status IN ('new','with front desk','with nurse') GROUP BY status").fetchall()
        nurse = sum(x["n"] for x in open_in if x["status"] == "with nurse")
        need = sum(x["n"] for x in open_in if x["status"] != "with nurse")
        r["link"] = H["url_for"]("messages")
        r["text"] = (f"{bn(need)} জন রোগীর মেসেজের রিপ্লাই বাকি, আর {bn(nurse)} জন নার্সের ফোনের অপেক্ষায়।" if B else
                     f"{need} {'patient needs' if need == 1 else 'patients need'} a reply, and {nurse} {'is' if nurse == 1 else 'are'} waiting for a nurse to call back.")
        return r

    if c == "open_page":
        page = PAGES.get(a.get("page") or "")
        if page:
            r["link"] = H["url_for"](page[0])
            r["go"] = True
            r["text"] = f"{page[1]} পেজ খুলছি।" if B else f"Opening {page[2]}."
            return r

    if c == "run_agent":
        agent = a.get("agent")
        keys = list(H["AGENTS"]) if agent == "all" else ([agent] if agent in H["AGENTS"] else [])
        if keys:
            lines = [H["run_agent"](con, k) for k in keys]
            r["detail"] = lines
            r["link"] = H["url_for"]("audit")
            name = "সব এজেন্ট" if agent == "all" else H["AGENTS"][agent].name
            r["text"] = (f"{name} চালানো হয়েছে। ফলাফল স্ক্রিনে দেখুন।" if B else
                         f"Ran {'all agents' if agent == 'all' else H['AGENTS'][agent].name}. The results are on screen.")
            return r

    if c == "appointments_today":
        rows = con.execute("SELECT a.*, p.name pname, pr.name prov, pr.clinic FROM appointments a JOIN patients p ON p.id=a.patient_id "
                           "JOIN providers pr ON pr.id=a.provider_id WHERE date(a.start)=? AND a.status!='cancelled' ORDER BY a.start",
                           (date.today().isoformat(),)).fetchall()
        doc = (a.get("doctor") or "").lower()
        if doc:
            rows = [x for x in rows if any(w in (x["prov"] + " " + x["clinic"]).lower() for w in re.findall(r"[a-z]{4,}", doc))]
        r["link"] = H["url_for"]("schedule")
        if not rows:
            r["text"] = "আজ কোনো অ্যাপয়েন্টমেন্ট নেই।" if B else "There are no appointments today."
            return r
        n = len(rows)
        seen = sum(x["status"] in ("completed", "billed") for x in rows)
        waiting = sum(x["status"] == "checked in" for x in rows)
        nos = sum(x["status"] == "no-show" for x in rows)
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M")
        coming = [x for x in rows if x["status"] == "booked" and x["start"] >= now_s]
        who = rows[0]["prov"] if doc else None
        nxt = coming[:3]
        r["chips"] = [f"{x['start'][11:16]} · {x['pname']} · {x['prov'].replace('Dr. ', '')}" for x in nxt]
        if B:
            head = (f"আজ {who} এর" if who else "আজ মোট") + f" {bn(n)}টা অ্যাপয়েন্টমেন্ট। {bn(seen)} জনকে দেখা হয়েছে, {bn(waiting)} জন ওয়েটিং রুমে, {bn(len(coming))} জন এখনো আসবেন।"
            if nos:
                head += f" {bn(nos)} জন আসেননি।"
            if nxt:
                head += " পরের রোগী: " + ", ".join(f"{bn(x['start'][11:16])} এ {x['pname']}" for x in nxt) + "।"
        else:
            head = (f"{who} has" if who else "There are") + f" {n} appointments today: {seen} seen, {waiting} waiting, {len(coming)} still to come."
            if nos:
                head += f" {nos} no-shows."
            if nxt:
                head += " Next: " + ", ".join(f"{x['pname']} at {x['start'][11:16]}" for x in nxt) + "."
        if not doc:
            per = {}
            for x in rows:
                per.setdefault(x["prov"], 0)
                per[x["prov"]] += 1
            r["detail"] = [f"{k}: {v}" for k, v in per.items()]
        r["text"] = head
        return r

    if c == "briefing":
        items = H["briefing"](con)
        r["link"] = H["url_for"]("overview")
        if not items:
            r["text"] = "আজ জরুরি কিছু বাকি নেই। সব ঠিক আছে।" if B else "Nothing urgent right now. Everything is on track."
            return r
        top = items[:5]
        r["chips"] = [i[2] for i in top]
        r["text"] = (f"আজকের আপডেট, {bn(len(items))}টা কাজ বাকি। " + " ".join(f"{bn(k + 1)}) {i[0]}।" for k, i in enumerate(top))) if B else \
            (f"Today's update, {len(items)} things need you. " + " ".join(f"{k + 1}) {i[1]}." for k, i in enumerate(top)))
        return r

    if c == "show":
        pg, f = a.get("page"), a.get("filter")
        if pg not in FILTERS:
            pg = next((k for k, fs in FILTERS.items() if any(x == f for x, _ in fs)), None)
        if pg and any(x == f for x, _ in FILTERS[pg]):
            page = {"beds": "beds", "supplies": "supplies", "messages": "messages", "schedule": "schedule", "staffing": "staffing"}[pg]
            r["do"] = {"filter": f, "path": H["url_for"](page), "url": H["url_for"](page) + ("#gaps" if f == "gaps" else f"?f={f}")}
            label = {"available": ("খালি বেড", "free beds"), "due": ("আজ যারা ছুটি পাবেন", "patients due out"), "cleaning": ("পরিষ্কার হচ্ছে এমন বেড", "beds being cleaned"),
                     "long": ("অনেক দিন ধরে ভর্তি", "long stays"), "need": ("যেগুলো অর্ডার করতে হবে", "supplies to reorder"),
                     "soon": ("যেগুলো শিগগির শেষ হবে", "supplies running out"), "ctrl": ("কন্ট্রোলড ওষুধ", "controlled drugs"),
                     "needs": ("যাদের রিপ্লাই বাকি", "messages needing a reply"), "nurse": ("নার্সের অপেক্ষায়", "patients waiting for a nurse"),
                     "queued": ("পাঠানোর অপেক্ষায়", "queued messages"), "come": ("যারা এখনো আসেননি", "visits still to come"),
                     "waiting": ("ওয়েটিং রুমে যারা আছেন", "patients waiting"), "seen": ("যাদের দেখা হয়েছে", "patients seen"),
                     "open": ("খালি স্লট", "open slots"), "late": ("যারা দেরি করছেন", "late patients"), "missed": ("যারা আসেননি", "missed visits"),
                     "gaps": ("খালি নার্স শিফট", "uncovered nurse shifts")}[f]
            r["text"] = f"{label[0]} দেখাচ্ছি।" if B else f"Showing {label[1]}."
            return r

    if c in ACTIONS:
        return ACTIONS[c](con, a, r, B, H)
    import voice_actions
    if c in voice_actions.PROPOSE:
        return voice_actions.PROPOSE[c](con, a, r, B, H)

    r["command"] = "unknown"
    r["text"] = ("বুঝতে পারিনি। জিজ্ঞেস করতে পারেন: সি ওয়ার্ডে কয়টা বেড খালি? ওয়েটিং রুমে কয়জন? গ্লাভস কয়দিন চলবে?" if B else
                 "I didn't catch that. Try: how many beds are free in ward C? Who is in the waiting room? How long will gloves last?")
    return r


# ------------------------------------------------------------------ actions: propose first, run only after a yes

def find_people(con, name, sql_extra="", params=()):
    from voice_actions import mrn_in
    if mrn_in(name):
        return con.execute(sql_extra.format(where="p.mrn = ?"), [mrn_in(name)] + list(params)).fetchall()
    toks = [t for t in re.findall(r"[a-zA-Z]+", name or "") if len(t) > 1]
    if not toks:
        return []
    where = " AND ".join("p.name LIKE ?" for _ in toks)
    return con.execute(sql_extra.format(where=where), [f"%{t}%" for t in toks] + list(params)).fetchall()


def ask_which(r, rows, B, label, cmd, lang):
    r["ask"] = [[f"{x['name']} · {label(x)}", (f"{x['name']} " + {"check_in": "ke check in koro", "mark_seen": "seen koro", "discharge": "ke discharge koro"}.get(cmd, ""))
                 if B else ({"check_in": "Check in ", "mark_seen": "Mark seen ", "discharge": "Discharge "}.get(cmd, "") + x["name"])] for x in rows[:6]]
    r["text"] = f"{bn(len(rows))} জন পেয়েছি। কোনজন?" if B else f"I found {len(rows)}. Which one?"
    return r


def propose(r, action, params, bn_text, en_text, B):
    r["confirm"] = {"action": action, "params": params, "text": bn_text if B else en_text}
    r["text"] = (bn_text + " বলুন 'হ্যাঁ' বা 'না'।") if B else (en_text + " Say yes or no.")
    return r


def _check_in(con, a, r, B, H, seen=False):
    want = "checked in" if seen else "booked"
    rows = find_people(con, a.get("name"), "SELECT ap.id, ap.start, p.name, pr.name prov FROM appointments ap JOIN patients p ON p.id=ap.patient_id "
                       "JOIN providers pr ON pr.id=ap.provider_id WHERE {where} AND date(ap.start)=? AND ap.status=? ORDER BY ap.start",
                       (date.today().isoformat(), want))
    if not a.get("name"):
        r["text"] = "কার নাম? যেমন: Fahim ke check in koro।" if B else "Whose name? Try: check in Fahim Chowdhury."
        return r
    if not rows:
        r["text"] = (f"আজ {a['name']} নামে {'চেক-ইন করা' if seen else 'বুক করা'} কাউকে পাইনি।" if B else
                     f"No {'checked-in' if seen else 'booked'} visit today for {a['name']}.")
        r["link"] = H["url_for"]("schedule")
        return r
    if len(rows) > 1:
        return ask_which(r, rows, B, lambda x: x["start"][11:16], "mark_seen" if seen else "check_in", r["lang"])
    x = rows[0]
    when = x["start"][11:16]
    if seen:
        return propose(r, "mark_seen", {"aid": x["id"]}, f"{x['name']} ({when}, {x['prov']}) কে Seen করে বিল তৈরি করবো?",
                       f"Mark {x['name']} ({when}, {x['prov']}) as seen and bill the visit?", B)
    return propose(r, "check_in", {"aid": x["id"]}, f"{x['name']} ({when}, {x['prov']}) কে চেক ইন করবো?",
                   f"Check in {x['name']} for {when} with {x['prov']}?", B)


def _discharge(con, a, r, B, H):
    rows = find_people(con, a.get("name"), "SELECT ad.id, p.name, b.label bed FROM admissions ad JOIN patients p ON p.id=ad.patient_id "
                       "JOIN beds b ON b.id=ad.bed_id WHERE ad.status='admitted' AND {where}")
    if not rows:
        r["text"] = f"{a.get('name') or 'এই নামে'} কেউ এখন ভর্তি নেই।" if B else f"No admitted patient called {a.get('name') or 'that'}."
        return r
    if len(rows) > 1:
        return ask_which(r, rows, B, lambda x: "bed " + x["bed"], "discharge", r["lang"])
    x = rows[0]
    return propose(r, "discharge", {"adm": x["id"]}, f"{x['name']} কে বেড {x['bed']} থেকে ডিসচার্জ করবো? ডাক্তার সই করেছেন তো?",
                   f"Discharge {x['name']} from bed {x['bed']}? Only if the doctor has signed off.", B)


def _place_beds(con, a, r, B, H):
    n = con.execute("SELECT COUNT(*) c FROM bed_requests WHERE status='waiting'").fetchone()["c"]
    free = con.execute("SELECT COUNT(*) c FROM beds WHERE status='available'").fetchone()["c"]
    if not n:
        r["text"] = "এখন কেউ বেডের অপেক্ষায় নেই।" if B else "No one is waiting for a bed."
        return r
    return propose(r, "place_beds", {}, f"{bn(n)} জন বেডের অপেক্ষায়, {bn(free)}টা বেড খালি। বেড এজেন্ট দিয়ে সবাইকে বসাবো?",
                   f"{n} waiting for a bed, {free} free. Let the bed agent place them?", B)


def _issue(con, a, r, B, H):
    items = H["stock_state"](con)["items"]
    words = [ITEM_WORDS.get(w, w).rstrip("s") for w in re.findall(r"[\w\u0980-\u09FF]+", (a.get("item") or "").lower()) if len(w) > 2]
    best = max(((sum(w in i["item"].lower() for w in words), i) for i in items), key=lambda x: x[0], default=(0, None))
    if not best[0]:
        r["text"] = "কোন জিনিস? যেমন: 10 box gloves B ward e issue koro।" if B else "Which item? Try: issue 10 boxes of gloves to ward B."
        return r
    it, qty = best[1], max(1, int(a.get("qty") or 1))
    ward = (a.get("ward") or "").upper() or None
    w = con.execute("SELECT * FROM wards WHERE code=?", (ward,)).fetchone() if ward else None
    if not w:
        r["text"] = f"{it['item']} কোন ওয়ার্ডে দেবো? A, B, C না D?" if B else f"Which ward gets the {it['item']}? A, B, C or D?"
        return r
    if qty > it["on_hand"]:
        r["text"] = f"{it['item']} আছে মাত্র {bn(it['on_hand'])} {it['unit']}।" if B else f"Only {it['on_hand']} {it['unit']} of {it['item']} left."
        return r
    return propose(r, "issue_stock", {"item": it["id"], "qty": qty, "ward": w["id"]},
                   f"{it['item']} {bn(qty)} {it['unit']} {w['name']} ({ward}) ওয়ার্ডে দেবো?", f"Issue {qty} {it['unit']} of {it['item']} to {w['name']} ({ward})?", B)


def _book(con, a, r, B, H):
    from agents import SchedulingAgent
    rows = find_people(con, a.get("name"), "SELECT p.* FROM patients p WHERE {where}")
    if not a.get("name") or not rows:
        r["text"] = (f"{a.get('name') or 'এই নামে'} কোনো রোগী পাইনি।" if B else f"I couldn't find a patient called {a.get('name') or 'that'}.")
        r["link"] = H["url_for"]("schedule")
        return r
    if len(rows) > 1:
        r["ask"] = [[f"{x['name']} · {x['mrn']}", f"Book {x['name']}" + (f" with {a['doctor']}" if a.get("doctor") else "") + (f" on {a['day']}" if a.get("day") else "")] for x in rows[:6]]
        r["text"] = f"{bn(len(rows))} জন পেয়েছি। কোনজন?" if B else f"I found {len(rows)}. Which one?"
        return r
    p = rows[0]
    doc = (a.get("doctor") or "").lower()
    prov = None
    if doc:
        for x in con.execute("SELECT * FROM providers"):
            if any(t in (x["name"] + " " + x["clinic"]).lower() for t in re.findall(r"[a-z]{4,}", doc)):
                prov = x
                break
    if not prov:
        if not a.get("reason"):
            r["text"] = f"{p['name']} কে কোন ডাক্তারের কাছে? যেমন: medicine, ortho, cardiology।" if B else f"Which doctor or clinic for {p['name']}?"
            return r
        prov = con.execute("SELECT * FROM providers WHERE id=?", (SchedulingAgent().suggest(con, a["reason"])["provider_id"],)).fetchone()
    day = a.get("day") or date.today().isoformat()
    s = con.execute("SELECT * FROM slots WHERE provider_id=? AND status='free' AND start > datetime('now','localtime','+20 minutes') "
                    "AND date(start) >= ? ORDER BY start LIMIT 1", (prov["id"], day)).fetchone()
    if not s:
        r["text"] = f"{prov['name']} এর সামনে কোনো খালি সময় নেই।" if B else f"{prov['name']} has no open slots coming up."
        return r
    when = datetime.fromisoformat(s["start"])
    note_bn = "" if s["start"][:10] == day else " (ওই দিন খালি ছিল না, এটা সবচেয়ে কাছের সময়)"
    note_en = "" if s["start"][:10] == day else " (that day was full, this is the nearest)"
    return propose(r, "book", {"pid": p["id"], "slot": s["id"], "reason": a.get("reason") or ""},
                   f"{p['name']} কে {prov['name']} এর কাছে {when:%a %d %b, %H:%M} এ বুক করবো?{note_bn}",
                   f"Book {p['name']} with {prov['name']} on {when:%a %d %b, %H:%M}?{note_en}", B)


ACTIONS = {"check_in": _check_in, "mark_seen": lambda con, a, r, B, H: _check_in(con, a, r, B, H, seen=True),
           "discharge": _discharge, "issue_stock": _issue, "book": _book}


def execute(con, action, p, who, H):
    """Run an action the staff member said yes to. Returns (ok, English text, Bangla text, link)."""
    import db
    import voice_actions
    if action not in ("check_in", "mark_seen", "discharge", "issue_stock", "book"):
        return voice_actions.run(con, action, p, who, H)
    if action in ("check_in", "mark_seen"):
        a = con.execute("SELECT ap.*, pt.name FROM appointments ap JOIN patients pt ON pt.id=ap.patient_id WHERE ap.id=?", (p["aid"],)).fetchone()
        want = "checked in" if action == "mark_seen" else "booked"
        if not a or a["status"] != want:
            return False, "That visit has already changed.", "এই ভিজিট আগেই বদলে গেছে।", None
        status = "completed" if action == "mark_seen" else "checked in"
        db.write(con, who, "UPDATE appointments SET status=? WHERE id=?", (status, a["id"]))
        db.log(con, who, status, "appointments", a["id"], "by voice")
        if action == "mark_seen":
            H["AGENTS"]["billing"].run(con)
            return True, f"{a['name']} marked seen. The bill is made.", f"{a['name']} কে Seen করা হয়েছে, বিল তৈরি হয়ে গেছে।", H["url_for"]("schedule")
        return True, f"{a['name']} is checked in.", f"{a['name']} চেক ইন হয়ে গেছে।", H["url_for"]("schedule") + "#waitroom"
    if action == "discharge":
        from agents import discharge
        msg = discharge(con, p["adm"], who)
        return True, f"Discharged. {msg}", f"ডিসচার্জ হয়ে গেছে। বিল আর বেড পরিষ্কারের কাজ শুরু হয়েছে।", H["url_for"]("beds")
    if action == "place_beds":
        msg = H["run_agent"](con, "beds")
        return True, msg, "বেড এজেন্ট কাজ শেষ করেছে। বিস্তারিত স্ক্রিনে।", H["url_for"]("beds")
    if action == "issue_stock":
        it = con.execute("SELECT * FROM inventory WHERE id=?", (p["item"],)).fetchone()
        w = con.execute("SELECT * FROM wards WHERE id=?", (p["ward"],)).fetchone()
        if not it or it["on_hand"] < p["qty"]:
            return False, "Not enough stock any more.", "এখন আর যথেষ্ট স্টক নেই।", None
        db.write(con, who, "UPDATE inventory SET on_hand=on_hand-? WHERE id=?", (p["qty"], it["id"]))
        db.log(con, who, "issued", "inventory", it["id"], f"{p['qty']} {it['unit']} of {it['item']} to {w['name']} (by voice)")
        left = it["on_hand"] - p["qty"]
        return (True, f"Issued {p['qty']} {it['unit']} of {it['item']} to {w['name']}. {left} left.",
                f"{w['name']} ওয়ার্ডে {bn(p['qty'])} {it['unit']} {it['item']} দেওয়া হয়েছে। বাকি {bn(left)}।", H["url_for"]("supplies"))
    if action == "book":
        aid, msg = H["book_slot"](con, who, p["pid"], p["slot"], p.get("reason") or "")
        if not aid:
            return False, msg, "সময়টা এইমাত্র অন্য কেউ নিয়ে নিয়েছে। আবার বলুন।", None
        return True, msg, "বুকিং হয়ে গেছে। রোগীকে কনফার্মেশন এসএমএস পাঠানো হচ্ছে।", H["url_for"]("schedule")
    return False, "Unknown action.", "অজানা কাজ।", None
