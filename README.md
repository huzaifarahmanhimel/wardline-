# Wardline

Hospital operations console where rule-based agents run the admin work (appointments, beds, nurse rosters, supplies, billing, patient messages). Clinical decisions stay with clinicians. No external APIs: everything runs on a local SQLite database.

## Run

    pip install -r requirements.txt
    python app.py

Open http://127.0.0.1:5000. The database (wardline.db) is created with demo data on first run. Reset it with `python db.py` or the button in the sidebar.

## Sign in

The app opens on a sign-in page. It is a demo login: any name and any password work. The name you type labels your actions in the audit log (for example "Nusrat Rahman approved order"). Passwords are not checked or stored, so add real authentication before using it with real patient data.

## Patients and bills

- **Patients** page: search by name, record number or phone; each patient has a page with their stay, visits, messages and every bill broken down line by line
- Each **patient profile** has a digital wristband with a QR code, a printable credit-card-size **patient card**, "Next for this patient" actions (collect a balance, renew cover, missing emergency contact), contact and emergency details, an insurance cover meter with days left, a **patient journey** timeline of every touchpoint, a "where the money went" bar, visit reliability, and the message thread as a chat
- **Medicines and supplies**: a catalogue of 54 priced products and services (medicines, every common saline and IV fluid, cannulas and other consumables, lab tests, X-ray, ECG, oxygen, nebulisation, dressing). Billing is automatic: each ward has an admission kit and a daily package (saline, cannula, syringes, tests), and each clinic a visit package (for example an ECG for Cardiology), which the billing agent adds by itself and never twice. Discharge and marking a visit "Seen" create the bill on the spot; counter sales are billed on the next run. Staff only add extras such as medicines a doctor ordered, or remove a package item that was not used. Admins edit packages on the **Billing packages** page. Bills group lines into Room and nursing, Medicines, IV fluids and saline, Consumables, Tests and Procedures with subtotals. Prices live in `CATALOG` in `db.py`
- Staff can **edit** contact, emergency contact, language, preferred channel and an admin note; every change is in the audit log
- **Collect payment** on any bill (Cash, bKash, Nagad, card or bank transfer, with an optional transaction ID)
- Printable **bill sheet**, **money receipt** and **billing statement** for each patient, with the amount in words (lakh and crore). Use "Print or save as PDF"
- Hospital name and address on printouts are set in `HOSPITAL` in `app.py`

## Deploy on Vercel (free)

1. Go to https://vercel.com/new and sign in with GitHub
2. Import the `wardline` repo. Vercel detects Flask by itself, so leave the settings as they are
3. Before clicking Deploy, open **Environment Variables** and add:
   - `GROQ_API_KEY` your free Groq key
   - `CRON_SECRET` any long random text
   - `FLASK_SECRET_KEY` any other long random text
4. Click **Deploy**. You get a link like `wardline-xxxx.vercel.app`

Every push to GitHub redeploys automatically. The agents also run by themselves once a day (free plan limit), and you can press "Run all agents" any time.

**Important:** on Vercel the database is demo data stored in temporary space. It resets when Vercel restarts the server. For real, lasting data, move it to a hosted database such as Turso before using it with real patients.

## Turn on AI (free)

1. Get a free key at https://console.groq.com (no credit card)
2. Copy `.env.example` to `.env` and paste your key after `GROQ_API_KEY=`
3. Restart `python app.py`. The Agents page shows "Connected"

AI is used in three places:
- **Patient messages**: understands English, Bangla and Banglish, drafts admin replies, flags clinical questions for a nurse
- **Scheduling**: "Suggest clinic" button on the booking form picks a clinic from the visit reason. A person still books
- **Billing**: writes a plain note on held bills explaining what to do

Without a key, or when the free daily limit is hit, every agent falls back to its normal rules. Only message text, visit reasons and bill figures are sent to Groq, never names, record numbers or phone numbers. Use demo data while testing.

## Patient chatbot (Telegram)

Patients chat in Bangla, Banglish or English with the hospital's Telegram bot.
The bot asks for a mobile number or MRN, registers new patients (name and phone), then:

- books a visit: asks the reason, picks the clinic, offers three real open slots, books the one they choose
- moves or cancels their next visit, or tells them when it is
- answers admin questions (hours, fee, documents, visiting, reports, bills, address) only from fixed facts
- sends symptom or medicine questions to a nurse, and gives the emergency number for emergency words
- tells the front desk when a newly registered patient books

Staff see every chat on the Messages page, can press "I'll take this" to stop the bot and reply themselves,
and their replies reach the patient on Telegram directly.

Telegram setup (free): message @BotFather in Telegram, send `/newbot`, copy the token, add it in Vercel as
`TELEGRAM_BOT_TOKEN`, redeploy, then press "Connect Telegram" on the Messages page.

## Voice assistant (Bangla, Banglish, English)

Every page has a mic button in the bottom-right corner. Tap it and speak; it stops when you stop talking
(Chrome and Edge show your words live). Ask, for example
"C ward e koyta bed khali?", "Waiting room e koyjon ache?", "Gloves koydin cholbe?",
"Sadia Roy er bill koto?", "Open the beds page" or "Run the supplies agent".

- Speech to text: Groq Whisper (`whisper-large-v3`, free tier), using the same `GROQ_API_KEY`.
- The AI only decides which question was asked. Every number in the answer is read from the
  database and placed into a fixed Bangla or English sentence, so it cannot invent figures.
- Without a key, typed questions still work through keyword rules; recording needs the key.
- Answers are read aloud with the browser's own voice. If the device has no Bangla voice, the
  answer shows as text. Clinical questions are always refused.
- Follow-ups remember the last question: "C ward e koyta bed khali?" then "ar B te?".
- Page filters: "free bed gulo dekhao", "low stock dekhao", "late patient der dekhao".
- Almost every button on the site works by voice (`voice_actions.py`). Say "what can you do?" for the list.

| Area | Say, for example |
|---|---|
| Appointments | "Fahim er appointment cancel koro", "mark Fahim no-show", "move Fahim's appointment to Sunday", "mark all missed visits no-show" |
| Beds | "waiting patient der bed e bosao", "Sadia Roy ke bed dao", "Rahima ke A05 e dao", "B03 porishkar hoyeche", "take C02 out of service", "Rahima er jonno C ward e bed lagbe" |
| Staffing | "put Imran on night shift tomorrow", "Nasrin ke kal chuti dao", "fill the night shift gap in ward B" |
| Supplies | "order 20 boxes of gloves", "approve the morphine order", "gloves delivery eseche", "we counted 30 boxes of gloves" |
| Billing | "Sadia Roy 2000 taka bkash e dise", "print Sadia Roy's bill" |
| Patients | "open Fahim's profile", "register new patient Karim Uddin 01711223344" |
| Messages | "reply to Fahim that your report is ready", "mark Fahim handled", "take over Fahim's chat" |
| Needs a person | "ki ki decision baki?", "approve number 2", "reject number 1" |

- Any patient can be named by their unique number (MRN) instead of their name: say just "204177" for
  where they are, what they owe and their cover, or "204177 er bill koto", "204177 300 taka bkash e dise".
- Nothing changes until you say or tap yes. Taking money and approving decisions or orders need a
  tap on Yes; a spoken yes is refused, on the screen and again on the server.
- A reply to a patient is read back word for word before it is sent.
- Every voice question and action is written to the audit log with "by voice".

## Ambulances (/ambulances, patient page /ambulance)

Sends and tracks ambulances; it never judges how ill anyone is. Every patient page tells people in a
life-threatening emergency to call 999 first. `ambulance.py`.

- **Asking:** patients use `/ambulance` (share location with one tap, or type an address, plus a mobile number), the
  Telegram bot (say "ambulance", then send location), or staff add a phone-call request (an address, a Google Maps link
  or "lat, lng"). Limit: 3 requests an hour per number.
- **Dispatch:** the Ambulances page lists free ambulances nearest first with distance and an ETA for Dhaka traffic.
  A person picks one and presses Send. Optionally an urgent bed request is added (when the caller is a registered patient).
- **Driver on Telegram:** each driver links once with their own link (`t.me/<bot>?start=drv_<token>`). A job arrives with
  the caller's name, phone, address and location, and one button per step: on the way, with the patient, bringing them
  in, reached the hospital, cleaned and free again. Sharing Live Location moves the ambulance on the patient's map.
  Staff can press the same steps on the page for drivers not on Telegram.
- **Patient:** `/a/<code>` shows the step, the ETA, the ambulance and driver (with a call button) and a map, updating
  by itself. Telegram callers also get a message at each step.
- **Emergency team:** told on Needs a person the moment an ambulance is sent, with the expected arrival time, and
  updated when the ambulance reaches the patient and when it sets off for the hospital.
- **Agent:** chases requests nobody has sent an ambulance to after 3 minutes, and ambulances in cleaning over 40.
  Stats: free ambulances, open trips, minutes from request to dispatch and to the patient. Voice: "koyta ambulance khali?"
- Demo fleet: 4 ambulances in Dhaka with demo drivers. Change them in `ambulance.py`, and the hospital's location in `HOSPITAL_AT`.

## Surge Radar (/surge)

Predicts which departments will come under pressure in the next two weeks (dengue season, cold waves, heat,
heavy rain) and warns the right doctors. It predicts patient load; it never judges any patient. `surge.py`.

- **Load:** last 7 days of visits per department vs the 4 weeks before, and the same weeks last year. A rise only
  counts when it is clearly bigger than normal day-to-day variation, so a noisy week doesn't raise an alarm.
- **Forecast:** the next 14 days, from this year's level shaped like last year's curve and the weekday pattern.
  Beds: a projection of when the department's ward fills up.
- **Weather and season rules** (edited on the page, agreed with doctors): rain + heat + humidity for dengue,
  cold nights, heat, heavy rain, dengue season (Jun to Oct), winter (Dec to Feb). Live forecast for Dhaka from
  Open-Meteo (free, no key), falling back to monthly averages. A rule alone only puts a department on Watch.
- **Levels:** Normal, Watch, Alert, Crisis. On Alert or Crisis (at most every 3 days unless it gets worse):
  - doctors of that department get a Telegram message with buttons; one tap on "yes" opens a 5 to 8 pm OPD session
    (slots appear on the booking site and bot at once). If every doctor says no, Needs a person is told;
  - Needs a person gets the playbook: stock to order (approve to place the orders), and ward suggestions;
  - the booking site shows a "busy right now" note for that department.
- **Doctors on Telegram:** each doctor gets a personal link on the Surge Radar page (`t.me/<bot>?start=dr_<token>`).
  They also get a forecast every Sunday morning. Staff can record a yes given by phone on the page.
- **Demo history:** two years of simulated visits, clearly labelled on the page. "Use my real appointment data"
  switches to counts from the appointments table (it needs about 5 weeks of real data to work).
- Runs daily with the other agents (Vercel cron), or with "Check now". Voice: "rogir chap kemon?"

## Follow-up care (/followups, patient page /me/<code>)
Staff type in what a doctor or nurse prescribed (medicine, dose as written, times, days, a note) on the patient's page, and optionally the date the patient should see the doctor again. Wardline then only reminds. It never picks a medicine, a dose or a duration, and the AI is not involved.
- **Dose reminders** at each time set, on Telegram with a "taken" button. Patients without Telegram get a queued SMS.
- **Running-out alert** two days before a course ends, with a link to book the follow-up. A finished course is closed and the patient told once.
- **Follow-up visit** reminded two days before. If the date passes with no booking, a person is asked to call.
- **Payments**: a bill is due 7 days after it is made. Reminders go before it is due and when it is late. A week late goes to Needs a person.
- **Patient's own page** `/me/<code>`: today's medicine times with a "taken" tick, how long each lasts, the doctor visit, what is left to pay. The link goes in every reminder. Patients can also type "my medicines" in the chat.
- **Pharmacy outlook**: medicines in running courses plus patients due back for the same course, against what is on the shelf. A shortfall goes to Needs a person with a one-tap order.
- Reminders are sent after every change on the site and by `/cron/serial?key=CRON_SECRET` (point a free pinger at it every 5 to 10 minutes for exact dose times). The daily cron also runs the agent.
- Voice: "follow up kemon?", "kar oshudh shesh hobe?".

## Patient booking site (/book)

The patient side lives in the same project, at public pages that need no login (`patient_site.py`, `templates/patient/`):

- `/book` lists the doctors with their next free time. "Not sure which doctor?" suggests a department from one line
  (AI when the key is set, Bangla/Banglish/English keyword rules otherwise). It is not medical advice and says so.
- `/book/<doctor>` shows free times for the next 7 days. The patient gives a name and mobile number. A known number goes
  on the existing file; a new one creates a patient and flags the front desk on Needs a person.
- After booking, `/s/<code>` is the patient's ticket: serial number, booking code, doctor, time and room. On the day it
  shows live how many are ahead and the expected time, updating by itself. The patient can cancel there.
- `/find` reopens a booking with the code and mobile number.
- Connected to the Telegram bot both ways: the booking page has a "Book in chat instead" button; a bot booking replies
  with its serial number, booking code and ticket link; the ticket's "Get updates on Telegram" button opens the bot with
  the booking code (`t.me/<bot>?start=CODE`), which links that chat to the patient without typing a phone number.
- Limits: 2 online bookings per number per day, one per doctor per day. Only doctors and free times are shown,
  never other patients. Admin pages still need a login. The Appointments page links to the booking site and shows each online booking's code.

## Live serial tracker (Telegram)

Patients who chat with the hospital bot get live updates about their place in the doctor's line today:

- **Come now:** when 3 or fewer are ahead and their time is within an hour, if they haven't checked in yet.
- **Checked in:** their serial number, how many are ahead and the expected time.
- **Near / next:** when 2 or fewer are ahead, and when they are next.
- They can also ask the bot any time ("amar serial kokhon?").
- The expected time uses the doctor's real pace today (the gaps between finished visits), falling back to the slot length.
- Each update goes out once and is saved in the patient's messages. Updates are checked after every change on the site.
  To also send them when nobody is clicking, a free pinger such as cron-job.org can call `/cron/serial?key=CRON_SECRET`
  every 5 minutes.
- Doctor cards on the Overview and Appointments pages show each doctor's pace and how late they are running.

## Impact (ROI)

The Impact page counts the work the agents really did (from the audit log) and converts it into staff hours and taka,
using minutes-per-task and an hourly staff cost that the hospital can edit on the page. It shows the last 7 or 30 days,
a monthly projection, the full-time staff it equals, and how much was handled without a person.
Ask by voice: "ei shoptah e agent ra koto shomoy bachalo?"

## Files

- `db.py` schema, demo data, and the permission map (`PERMISSIONS`) that limits which tables each agent can write
- `agents.py` the six agents plus discharge and exception handling
- `ai.py` the optional Groq layer and its prompts
- `ambulance.py` ambulance dispatch; `surge.py` the Surge Radar; `serial.py` the live serial tracker; `roi.py` the Impact page numbers
- `voice.py` and `voice_actions.py` the voice assistant: understanding, answers, and every action it can propose and run
- `app.py` Flask routes, including the daily cron route
- `vercel.json` Vercel settings and the daily agent run
- `public/static/style.css` the stylesheet (served by Vercel's CDN)
- `templates/` the interface

## How the agents behave

| Agent | Does on its own | Sends to a person |
|---|---|---|
| Scheduling | Books first open slot, confirms, reminds 24 h ahead | Booking notes that mention symptoms |
| Bed management | Places waiting patients in free beds, urgent first. AI suggests how to free a bed on a full ward | No free bed on the ward |
| Staffing | 7-day roster from occupancy and nurse ratios, leave, 5-shift cap, rest after nights. AI picks the best free nurse for each gap | Uncovered shifts |
| Supplies | Reorders below reorder point. AI explains unusual use or wastage | Controlled drugs, orders over ৳50,000, unusual use |
| Billing | Compiles charges, checks cover, submits claims | Expired insurance |
| Patient messages | Discharge packs, surveys, admin replies | Any clinical question, unmatched messages |

Every write goes through `db.write()`, which checks the permission map and logs refusals. Everything is visible in the audit log.

## Before real use

- Replace the demo sign-in with real accounts and passwords, and limit pages by role
- Connect an SMS gateway (messages are queued and marked sent locally)
- Back up wardline.db, or move to PostgreSQL for multi-user use
- Change `app.secret_key` and run behind a proper server (gunicorn or waitress)

## Administration

A separate sidebar group, shown by role.

**People and payroll** (Admin only). Every employee has a base, allowance and deduction. Each month the Payroll agent prepares a draft from the shift roster and leave records: overtime above the normal shifts, and unpaid leave beyond the paid days, using rules you can edit on the page. A person approves the draft (Needs a person, or the run page), pays the salaries by their own bank or cash process, then marks it paid. Wardline moves no money and never changes a salary. Payslips print as PDF. Salary figures are demo values.

**Agreements** (Admin and Billing). MOUs and contracts with suppliers, insurers and partners, from simple templates. A person signs for the hospital (draw or type), then copies a link and sends it to the other side, who sign on their phone at `/sign/<token>`. The text locks after the first signature, and each signature stores a SHA-256 fingerprint, time and IP, so later edits show. The Agreements agent only warns about agreements ending within 30 days or waiting for a signature for 3+ days, and marks expired ones. It never signs. This is a simple signature record, not a certified digital signature; have a lawyer review real contracts.

## Chief agent

`/chief` (also the "Run all agents" button). It reads the hospital (free beds, waiting patients, surge, ambulance calls, low stock, messages), decides which agents to run and in what order, and runs them one at a time while the page animates each step along the network. Agents with nothing to do are skipped with a reason. After the run it looks for clashes between agents (for example patients placed in a ward with no night nurse) and sends them to Needs a person. When the AI is on, it also writes a short brief: how the hospital stands and the three things a person should do first. Surge, Ambulance, Follow-up, Payroll and Agreements now each have an AI adviser too: it reads the items they queued for a person, with names, phone numbers and record numbers removed, and adds one note on what to do first. Rules still make every action. It writes only its own audit lines and those notes; it never approves, pays or signs, and each agent keeps its own permissions.
