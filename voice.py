"""Voice assistant: a spoken question becomes one fixed command, and the answer comes from the database.

The AI (or the keyword rules below) only picks which command was asked. Every number in the
answer is read from the database and placed into a fixed sentence, so the assistant cannot
make up a bed count or a bill. Clinical questions are always refused.
"""
import re
from datetime import date, timedelta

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
    return bool(re.search(r"\b(koyta|koyjon|khali|ache|achhe|ase|nai|koto|koydin|cholbe|kholo|dekhao|chalao|ajke|aj|rate|kal|er|e|ki|kি|kon|kothay|dibo|debo|hole|korbo|koro|amar|ami|ekhon|baki|osudh|oshudh|jor)\b", text.lower()))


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


def rule_parse(text, is_clinical):
    t = " " + text.lower().strip() + " "
    lang = "bn" if is_bangla(text) else "en"
    out = lambda c, **a: {"command": c, "args": a, "lang": lang}
    if is_clinical(text) or re.search(r"(ওষুধ|ঔষধ|medicine dibo|osudh|oshudh|dose|ডোজ|জ্বর|ব্যথা)", t):
        return out("clinical")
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
        name = (a.get("name") or "").strip().title()
        toks = [t for t in re.findall(r"[a-zA-Z]+", name) if len(t) > 1]
        if not toks:
            r["text"] = "কোন রোগীর বিল? নাম বলুন, যেমন: সাদিয়া রয় এর বিল কত?" if B else "Whose bill? Say a name, like: what is Sadia Roy's bill?"
            return r
        sql = "SELECT * FROM patients WHERE " + " AND ".join("name LIKE ?" for _ in toks)
        found = con.execute(sql, [f"%{t}%" for t in toks]).fetchall()
        if not found:
            r["text"] = f"{name} নামে কোনো রোগী পাইনি।" if B else f"I couldn't find a patient called {name}."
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

    r["command"] = "unknown"
    r["text"] = ("বুঝতে পারিনি। জিজ্ঞেস করতে পারেন: সি ওয়ার্ডে কয়টা বেড খালি? ওয়েটিং রুমে কয়জন? গ্লাভস কয়দিন চলবে?" if B else
                 "I didn't catch that. Try: how many beds are free in ward C? Who is in the waiting room? How long will gloves last?")
    return r
