# Sprinto Lead Agent

An AI agent for Sprinto's outbound: it finds Series A–C B2B SaaS companies, scores them against the course
rubrics with quoted evidence from their own websites, finds the right person, drafts a personalised email for
a human to review and **Send**, and then **answers replies on its own** until an intro call is booked.

**Demo rules built in:** every email goes to `info@dayoneconsulting.in` (hard-coded in `scraper/agent.py`);
the first email is sent only when a person clicks Send; replies are answered automatically within seconds.

| Course piece | Where it lives |
|---|---|
| Rubric 1 (Series A–C, B2B), Rubric 2 (six signals, 100 points: 70+ fit, 40–69 review, under 40 drop), already-certified disqualifier, Evidence Map | `config/evidence_map.yaml`, `scraper/qualify.py` |
| Loop that fetches the next page only when a field is still empty, capped at 4 extra pages | `scraper/loop.py` |
| Rubric 3 contact ladder (Security → IT/Infra → CTO → Founder), under-50-people rule, no junior ICs | `config/evidence_map.yaml`, `scraper/contacts.py` |
| Human review: approve, edit or reject; Gmail OAuth sending | Emails tab, `scraper/workflow.py`, `scraper/google.py` |
| Feedback loop: capture before/after with context, store, retrieve the top 5 similar corrections (score floor), apply to the next draft | `scraper/outreach.py` |
| Disagreement score per contact role per week (0 untouched, edited = share changed, 100 rejected) | What it learned tab |
| Fixed rules that never come from learning (never email existing customers) | `config/outreach.yaml` → `fixed_rules` |
| Reply agent: tools with 4-part descriptions, 6-field state object, retry table, step cap | `scraper/agent.py`, Reply agent tab |
| Calendar rules enforced in code (30 min, Mon–Fri, 10:00–18:00 IST, no back-to-back) | `scraper/scheduling.py` |
| CRM updates | CRM tab |

**Framework choice:** the reply loop (check → propose → confirm / counter-propose / silence, with retries) is
written by hand as a small state machine rather than LangGraph: the state object, edges and retry table are
explicit in `scraper/agent.py`, which keeps it to three dependencies and easy to read and test.

## The two pages

- **`/` Live results** (the Demo Day page): ICP-fit companies with sources, Review and send (one click per first
  email), counters, conversations with the full email chain, the agent's reading of each reply (label, other labels
  considered, reason, exact words), action log, meetings and the disagreement score. It updates every 3 seconds.
- **`/classic` Workbench**: every setting and tool: pause the reply agent, follow-ups, rules it learned, CRM, CSV.

Reply labels: Interested, Needs more info, Hesitant, Not interested (plus Out of office, Pointed elsewhere, Unclear).
The agent answers questions and doubts from the product facts in `config/outreach.yaml` and offers times; a clear no
is logged in the CRM and deliberately gets no reply. The disagreement score compares the agent's label with an
independent second reading (a lighter model, `GEMINI_SECOND_MODEL`, default gemini-2.5-flash-lite): 0 = same, 1 = opposite.
Set `STUDENT_NAME` in Render to show your name in the page header.

Also on the live page:
- **Status** for every company uses the brief's names (Discovered → Researching → ICP Qualified → Contact Identified →
  Outreach Pending Approval → Email Sent → Replied → Interested → Meeting Scheduling → Meeting Booked, plus Not a Fit,
  Rejected, No Response, Follow-up Due, Contact Unavailable, Needs Human Review), with a dated history of every change.
- **Company description and category** are read from each homepage. **Why this person** shows the ladder rung, how the
  email was found, what the role usually cares about (marked as inferred), and the company's latest update (verified);
  the draft uses the same research.
- **Evals** (Run evals, `scraper/evals.py`), built as Session 5 describes: a test table of 34 cases (ICP decisions incl.
  size 45 / 220 / 600, reply handling, tool failures, rules in code), each with input, expected behaviour, assertions
  (code, or an AI judge for soft ones) and a severity (Critical / High / Low). Replies run through the real agent against
  a sandbox inbox and calendar (`scraper/sandbox.py`), so nothing real is sent. The report groups results by severity;
  any Critical failure means "does not ship". Past runs are kept so the pass rate can be compared over time.
- **Session 5 behaviour:** every email names the company in the body; "maybe next quarter" gets a short holding reply and
  goes to a person; "remove us" puts the company on a suppression list; tool failures follow slide 18 (calendar: retry
  then escalate; send: retry then skip; booking with revoked access: abort, no retry; CRM down after a booking: escalate
  at once); the ICP has a 50–200 people band with soft edges (from Hunter's headcount; unknown size never rejects).
- **Disagreement score** has two views: draft vs your edit (0 untouched, 100 rejected) and reply readings.
  **Your call** ✓/✗ under each company's status measures how often the ICP scoring agrees with you.

## Put it online for Demo Day (about 30 minutes, no card)

You need: a GitHub account, a Render account (sign in with GitHub), a Google account for sending (a test Gmail),
and a free Gemini key from https://aistudio.google.com.

1. **GitHub.** Create a new repository (private is fine). Choose *Add file → Upload files*, drag in everything
   inside this folder (not the folder itself), and commit.
2. **Render.** https://dashboard.render.com → *New + → Blueprint* → pick the repository. Render reads
   `render.yaml` and creates the web service and a free Postgres database. Fill in the values it asks for
   (you can leave Google ones empty for now and add them in step 4). Wait for "Live" and copy the address,
   e.g. `https://sprinto-lead-agent.onrender.com`. Put that address in **PUBLIC_URL** (Environment tab).
   Render sometimes asks for a card as an anti-fraud check; if it does and you have none, tell your instructor.
3. **Google Cloud** (signed in with the test Gmail): https://console.cloud.google.com → new project →
   *APIs & Services → Library*: enable **Gmail API** and **Google Calendar API** → *OAuth consent screen*:
   External, add your test Gmail under **Test users** → *Credentials → Create credentials → OAuth client ID*,
   type **Web application**, authorised redirect URI: `PUBLIC_URL/oauth/callback`
   (e.g. `https://sprinto-lead-agent.onrender.com/oauth/callback`). Copy the client ID and secret.
4. **Render → Environment:** set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GEMINI_API_KEY`, `SENDER_NAME`
   (and `HUNTER_API_KEY` if you have one). Save; the service restarts.
5. **Connect Gmail:** open `PUBLIC_URL/oauth/start?key=ADMIN_KEY` (ADMIN_KEY is in the Environment tab).
   Google warns "hasn't verified this app": click Continue and allow everything. The top right of the
   dashboard now says *connected*. Test apps must reconnect every 7 days: **reconnect the morning of Demo Day**.
6. **Keep it awake:** free services sleep after 15 idle minutes, and a sleeping service can't answer replies.
   Make a free job at https://cron-job.org that opens `PUBLIC_URL/healthz` every 10 minutes.

### Dry run (today)

Set `DRY_RUN_RECIPIENT` to a **second** email address of yours (not the connected Gmail). The dashboard shows
an amber DRY RUN line, and every email goes there instead of the demo inbox. Then:
1. Leads → **+ Find new leads** → *use this week's funding news* (or paste 3–5 websites). Wait for 3+ Good fits.
2. Emails to approve → read, edit if you like → **Approve & send**.
3. From your second inbox, reply "Yes, what times work?". Within ~10 seconds the agent answers with three times.
4. Reply "The second one works". The agent checks the calendar, books it, confirms, and logs it to the CRM.
   Watch every step on the **Reply agent** tab.
5. **Delete `DRY_RUN_RECIPIENT`** in Render before Demo Day, so emails go to `info@dayoneconsulting.in`.

## Run it on your computer (optional)

## Set up (once)

You need Python 3.11 or newer.

```bash
cd lead-dashboard
python -m venv .venv
# Windows:      .venv\Scripts\activate
# macOS/Linux:  source .venv/bin/activate
pip install -r requirements.txt
```

Optional keys (everything still works without them): copy `.env.example` to `.env`, open it in Notepad and fill in
- `HUNTER_API_KEY` (free account at hunter.io): finds named people and their emails. Without it, you only get emails printed on the website.
- `GEMINI_API_KEY` (free at aistudio.google.com, no card needed; optionally `GEMINI_MODEL`, default `gemini-2.5-flash`):
  reads the pages, writes the drafts and understands replies with AI. Without it, keyword rules and a fixed email
  template are used. Either way, every quote is checked against the page before it is kept.

Also put your name in `config/outreach.yaml` (`sender: name:`), so emails are signed by you.

### Connect Gmail and Calendar (once, about 10 minutes)

Use a **test Gmail account** for your assignment: real emails go out from it.

1. Go to https://console.cloud.google.com, signed in with that test account, and create a project (any name).
   No billing or card is needed.
2. **APIs & Services → Library**: search for and **Enable** both *Gmail API* and *Google Calendar API*.
3. **APIs & Services → OAuth consent screen** (may be called *Google Auth Platform*): choose **External**,
   fill in the app name and your email, then under **Audience / Test users** add your test Gmail address.
4. **APIs & Services → Credentials → Create credentials → OAuth client ID**: application type **Desktop app**.
   Download the JSON file, rename it to `google_client.json` and put it in the `config` folder.
   (Online, use a **Web application** client and the GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET settings instead.)
5. Start the dashboard (`python server.py`) and click **Connect Google** at the top right. Google will say
   *"Google hasn't verified this app"*: that is expected for your own test app, so click **Continue**, and
   allow sending email, reading email and managing calendar events.

Your sign-in is saved in `data/google_token.json` on your computer only. Because the app is in *testing*
mode, Google asks you to connect again every 7 days; the dashboard will tell you when.

## Use the dashboard

```bash
python server.py
```

It opens http://localhost:8765 in your browser. The tabs follow the workflow:

| Tab | What happens there |
|---|---|
| **Leads** | Press **+ Find new leads**, paste websites (or use this week's funding news). Each company gets a status, a reason and who to email. Click a Good fit and press **Write email**. |
| **Emails to approve** | Every draft waits here: first emails, follow-ups, meeting-time emails. Edit anything, then **Approve & send**. Warnings show if a draft uses a phrase you avoid, pitches too early or has a long ask. |
| **Replies** | Every reply, read with its whole thread, with what it understood. Questions the Sprinto facts can't answer are marked **Needs you** (the agent still replies and keeps scheduling, but never invents an answer). Out-of-office replies pause follow-ups. Below: who is due a follow-up. |
| **Reply agent** | Gmail is checked every 10 seconds. For each new reply the agent picks tools (check_calendar, send_email, book_meeting, update_crm, escalate_to_human) and answers on its own. Shows each conversation's state object and every step. Pause it with one click. |
| **CRM** | Every outcome: emails sent, meetings booked, people who said no, hand-overs. |
| **Meetings** | For interested people: offer three free times (checked against your calendar), then book the one they agreed to. Every booking follows the rules: 30 minutes, Monday–Friday, 10:00–18:00 IST, never back-to-back with another intro, no clash, 12 hours' notice. Booking twice never creates a second event. |
| **What it learned** | When you make the same kind of edit 3 times (rewriting the opening, moving Sprinto later, shortening the ask, cutting length), it becomes a rule for every new draft. Switch rules off, reword or delete them, add your own, and manage phrases to avoid. |

The settings for this half (sender name, the facts about Sprinto that drafts may use, follow-up timing,
meeting rules, how many repeats make a rule) are in `config/outreach.yaml`.

### First check

Paste these three and press **Check these websites**:

```
tailscale.com
posthog.com
cal.com
```

Each company appears with a status, a one-line reason and, where one was found, an email with a Copy
button. With a Hunter key, a named person (for example a security lead) appears with a
"✓ Confirmed email" or "Likely email (…% sure)" label.

## Use the command line

```bash
python -m scraper.run                       # this week's funding news
python -m scraper.run --input list.txt      # a .txt (one website per line) or a .csv with a domain/website/url column
python -m scraper.run --input list.txt --no-ai --limit 5
```

Each run writes `output/daily_record_<date>.html` and `.csv`. Everything is also kept in `data/leads.db`.

## Run it every weekday at 8 AM (India time)

```bash
chmod +x scripts/run_daily.sh
crontab -e
# add:
CRON_TZ=Asia/Kolkata
0 8 * * 1-5 /full/path/to/lead-dashboard/scripts/run_daily.sh
```
The log goes to `logs/daily.log`. (On Windows, use Task Scheduler to run `python -m scraper.run` in this folder.)

## Run the tests (no internet needed)

```bash
python -m unittest discover -s tests -v
```
They use small fixture websites, a fake Hunter and a fake Gmail/Calendar. Lead finding: a fit site that loops from its homepage to its
trust page, a JavaScript-only site that gets flagged, a public company that gets dropped, an invented
quote that gets rejected, the POC hierarchy, email extraction, a Greenhouse job board, robots.txt,
the 1-second wait, the never-scrape list (G2, Indeed, Wellfound, Dealroom), funding news and the 60-day skip.
Outreach: naming edit kinds and turning repeats into rules that reach the next draft, Google sign-in and token
refresh, send-once, reply labels (out of office with return date, one-word "Yes" read with the thread,
questions go to you, an AI label can't bypass that), follow-up timing and stop, every meeting rule,
offering slots, and booking without duplicates even if the app crashes mid-booking.

## How a decision is made

All rules are in `config/evidence_map.yaml`, so you can change them without touching code.

1. **Read** the homepage, pull out evidence, decide. If there isn't enough proof yet, read the next most
   useful page (trust page for compliance, careers or a public Greenhouse / Lever / Ashby job board for
   hiring, pricing for enterprise plans…), up to 4 extra pages. robots.txt is respected, there is a
   1-second wait between requests to the same site, and G2, Indeed, Wellfound and Dealroom are never scraped (blocked in `scraper/fetch.py`).
2. **Check quotes**: a finding only counts if its quote really appears on the page it names.
3. **Decide** (plain code, no AI):
   - any disqualifier (public/late-stage, consumer, not software, compliance competitor) or a round
     outside Series A–C → **Not a fit**
   - sells software to businesses + score ≥ 50 + at least 2 signals → **Good fit**
   - otherwise → **Check yourself** (too little text, or not enough proof)
4. **Who to email** (good fits only): Hunter's people ranked by the hierarchy
   (compliance/security owner → CTO/engineering lead → CEO/founder), then by Hunter's confidence.
   If Hunter finds nobody in those roles, the best email printed on the site (security@, compliance@,
   privacy@ first) is used.

## How the outreach decides

- **Drafts** use only the company's verified quotes and the Sprinto facts listed in `config/outreach.yaml`;
  the AI is told not to claim anything else. The draft's instructions include your active rules and the two
  past edits most similar to this company (shared evidence), so it learns *your* style.
- **Learning** (Act → Signal → Capture → Store → Retrieve → Apply): when you send, the sent version is compared
  with the draft, the kind of change is named, the before/after pair is stored in `data/leads.db`, and repeats
  become rules. One-off edits are kept as examples but do not become rules.
- **Replies** are labelled Interested, Not interested, Out of office, Asked a question, Pointed to someone else,
  or Unclear. Any message with a question goes to you, whatever the AI says.
- **Follow-ups**: after 3 days with no reply, a follow-up is drafted for your approval (in the same Gmail
  thread); after 2 follow-ups it stops.

## Things to know

- Some sites block automated visitors or only show content with JavaScript. Those come back as
  **Check yourself** so a person can look.
- When a website was only guessed from a company's name (funding-news mode), the row says
  "Check it's the right company".
- Each new first email starts a Gmail thread; follow-ups and meeting-time emails reply in that thread.
- "✓ Confirmed email" means Hunter verified it. "Likely email (83% sure), not confirmed" shows Hunter's confidence.
