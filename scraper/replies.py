"""Reading replies from Gmail, understanding them with the thread's context, and knowing when to follow up.

Every reply gets a label, a one-line summary, a recommended action and a "needs you" flag. The agent never
answers a question itself: questions, unclear replies and anything it is not sure about go to you."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from .db import DB

LABELS = {
    "interested": ("Interested", "Offer meeting times."),
    "not_interested": ("Not interested", "Stop emailing them."),
    "out_of_office": ("Out of office", "Pause follow-ups until they are back."),
    "question": ("Asked a question", "Answer it yourself. The agent does not answer questions about Sprinto."),
    "wrong_person": ("Pointed to someone else", "Check who they suggested and decide whether to write to them."),
    "ambiguous": ("Unclear", "Read it and decide what to do."),
}
STAGE_FOR = {"interested": "interested", "not_interested": "not_interested", "out_of_office": "paused",
             "question": "needs_you", "wrong_person": "needs_you", "ambiguous": "needs_you"}

OOO = re.compile(r"\b(out of (the )?office|automatic reply|auto-?reply|autoreply|on (annual |parental |maternity |paternity )?leave|"
                 r"away (from|until)|on vacation|on holiday|limited access to (my )?e-?mail)\b", re.I)
NO = re.compile(r"\b(not interested|no thanks|no, thanks|not (right )?now|not a priority|not for us|remove me|unsubscribe|"
                r"stop (emailing|contacting)|please don'?t (email|contact)|we('re| are) (all set|good)|"
                r"already (use|using|have|work with|working with)|renewed with|signed with|went with)\b", re.I)
WRONG = re.compile(r"\b(not the right person|wrong person|(you should|better to|please) (reach out to|contact|speak to|talk to|email)|"
                   r"looping in|cc'?ing|i'?ve copied)\b", re.I)
YES = re.compile(r"\b(interested|happy to (chat|talk|connect|meet|jump)|let'?s (talk|chat|connect|meet|do it|set)|"
                 r"sounds (good|great|interesting)|sure|works for me|send (me |over )?(some )?(times|slots|a link|an invite)|"
                 r"when are you free|book (a |some )?time|set up a (call|meeting|time)|open to (a )?(call|chat))\b", re.I)
ONE_YES = {"yes", "yes!", "yes please", "sure", "ok", "okay", "yep", "yeah", "sounds good", "sure thing", "why not", "go ahead"}
ONE_NO = {"no", "nope", "no thanks", "no thank you", "not interested", "pass"}
ONE_MAYBE = {"maybe", "perhaps", "possibly", "not sure", "later", "maybe later"}
SCHED = re.compile(r"\b(times?|slots?|when|available|availability|free|calendar|call|meet(ing)?|schedule|works?|"
                   r"monday|tuesday|wednesday|thursday|friday|tomorrow|next week|am|pm|\d{1,2}(:\d\d)?)\b", re.I)


def real_questions(body: str) -> list[str]:
    """Questions that are not just about when to meet ('What times work?' is scheduling, not a question to answer)."""
    qs = [q.strip() for q in re.findall(r"[^.?!\n]*\?", body or "")]
    return [q for q in qs if q and not SCHED.search(q)]


MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def parse_return_date(text: str, received: date) -> date | None:
    """'back on 4 January' / 'until Jan 4th' / 'returning Monday, January 4' -> the next such date."""
    m = re.search(r"\b(?:until|till|back (?:in the office )?on|back|returning(?: on)?|return on|from)\b[^.\n]{0,25}?"
                  r"(?:(\d{1,2})(?:st|nd|rd|th)?\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
                  r"|(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?)", text, re.I)
    if not m:
        return None
    day = int(m.group(1) or m.group(4))
    mon = MONTHS[(m.group(2) or m.group(3)).lower()[:3]]
    for year in (received.year, received.year + 1):
        try:
            d = date(year, mon, day)
        except ValueError:
            return None
        if d >= received:
            return d
    return None


def _asked_for_call(text: str) -> bool:
    t = (text or "").lower()
    return "?" in t and any(w in t for w in ("call", "chat", "meeting", "talk", "time"))


def rule_classify(body: str, subject: str, previous_ours: str, automatic: bool, received: date) -> dict:
    """Keyword rules, used when there is no Gemini key (or as a safety net)."""
    text = f"{subject}\n{body}"
    short = re.sub(r"[^\w\s!']", "", body.strip().lower()).strip()
    r = {"label": "ambiguous", "confidence": 0.5, "summary": "", "return_date": None, "proposed_time": None}
    if automatic or OOO.search(text):
        back = parse_return_date(text, received)
        r.update(label="out_of_office", confidence=0.95, return_date=back.isoformat() if back else None,
                 summary="Automatic out-of-office reply" + (f"; back on {back:%d %b}." if back else "; no return date given."))
    elif short in ONE_YES or short.rstrip("!") in ONE_YES:
        ok = _asked_for_call(previous_ours)
        r.update(label="interested" if ok else "ambiguous", confidence=0.85 if ok else 0.4,
                 summary=f'Replied "{body.strip()}"' + (" to your question about a call." if ok else ", but your last email asked no clear question."))
    elif short in ONE_NO:
        r.update(label="not_interested", confidence=0.85, summary=f'Replied "{body.strip()}".')
    elif short in ONE_MAYBE:
        r.update(label="ambiguous", confidence=0.6, summary=f'Replied "{body.strip()}": not a clear yes or no.')
    elif NO.search(text):
        r.update(label="not_interested", confidence=0.8, summary="Said no or not now.")
    elif WRONG.search(text):
        r.update(label="wrong_person", confidence=0.75, summary="Pointed you to someone else.")
    elif real_questions(body):
        r.update(label="question", confidence=0.75, summary="Asked a question.")
    elif YES.search(text):
        r.update(label="interested", confidence=0.8, summary="Sounds open to a call.")
    else:
        r.update(summary="Could not tell what they want.")
    return r


def _ai_prompt(thread: list[dict], settings: dict) -> str:
    lines = ["You read replies to Sprinto's cold emails. Label the LAST message from the prospect, using the whole thread for context.",
             "Labels:",
             "- interested: wants a call or more info (a bare 'yes' to a question about a call counts)",
             "- not_interested: says no, not now, already uses something else, or asks to stop",
             "- out_of_office: automatic away message",
             "- question: asks anything about Sprinto, pricing, features or security that needs an answer",
             "- wrong_person: points to someone else",
             "- ambiguous: anything else, or when unsure",
             "Rules: if the message contains any question, use 'question' even if they also sound interested. "
             "Never answer the question. If they propose a specific meeting time, give it as proposed_time in IST.",
             "", "Thread, oldest first:"]
    for m in thread:
        lines.append(f"--- {'US (Sprinto)' if m['mine'] else 'PROSPECT'} ({datetime.fromtimestamp(m['date'], timezone.utc):%Y-%m-%d}):\n{m['body'][:2500]}")
    lines += ["", 'Reply with JSON only: {"label": "...", "confidence": 0.0-1.0, "summary": "one plain sentence", '
              '"return_date": "YYYY-MM-DD" or null, "proposed_time": "YYYY-MM-DDTHH:MM" or null}']
    return "\n".join(lines)


def classify(thread: list[dict], msg: dict, settings: dict, ask=None) -> dict:
    """Label one prospect message, then apply the safety rules on top."""
    received = datetime.fromtimestamp(msg["date"], timezone.utc).date()
    earlier = [m for m in thread if m["date"] <= msg["date"] and m is not msg]
    previous_ours = next((m["body"] for m in reversed(earlier) if m["mine"]), "")
    base = rule_classify(msg["body"], msg["subject"], previous_ours, msg.get("auto", False), received)
    r, method = base, "rules"
    if ask:
        try:
            out = ask(_ai_prompt([m for m in thread if m["date"] <= msg["date"]], settings)) or {}
            if out.get("label") in LABELS:
                r = {"label": out["label"], "confidence": float(out.get("confidence") or 0.5),
                     "summary": str(out.get("summary") or "")[:300], "return_date": out.get("return_date") or base["return_date"],
                     "proposed_time": out.get("proposed_time")}
                method = "ai"
        except Exception:
            pass
    # safety: an automatic reply is never interest; any question goes to a person
    if msg.get("auto") and r["label"] != "out_of_office":
        r = base
    if r["label"] in ("interested", "ambiguous") and real_questions(msg["body"]):
        r["label"] = "question"
    need = r["label"] in ("question", "wrong_person", "ambiguous") or r["confidence"] < float(settings["replies"]["min_confidence"])
    label_text, action = LABELS[r["label"]]
    if r["label"] == "out_of_office" and r.get("return_date"):
        action = f"Pause follow-ups until {date.fromisoformat(r['return_date']) + timedelta(days=1):%a %d %b}."
    if need and r["label"] not in ("question", "wrong_person", "ambiguous"):
        action = f"Probably {label_text.lower()}, but not sure: please read it. " + action
    return {**r, "needs_human": need, "action": action, "method": method}


def check_replies(db: DB, google, settings: dict, ask=None) -> int:
    """Look at every thread we started; store and label new messages from the prospect. Returns how many."""
    new = 0
    threads = {}
    for e in db.emails(status="sent"):
        if e.get("thread_id"):
            threads.setdefault(e["thread_id"], e)
    for tid, email in threads.items():
        msgs = google.thread(tid)
        for m in msgs:
            if m["mine"] or db.known_message(m["gmail_id"]):
                continue
            c = classify(msgs, m, settings, ask)
            rid = db.add_reply(gmail_id=m["gmail_id"], company_id=email["company_id"], email_id=email["id"], thread_id=tid,
                               message_id=m.get("message_id", ""),
                               from_email=m["from"], received_at=datetime.fromtimestamp(m["date"], timezone.utc).isoformat(),
                               subject=m["subject"], body=m["body"][:20000], label=c["label"], confidence=c["confidence"],
                               summary=c["summary"], action=c["action"], needs_human=int(c["needs_human"]),
                               return_date=c.get("return_date"), proposed_time=c.get("proposed_time"), method=c["method"])
            if rid:
                new += 1
                apply_label(db, email["company_id"], c["label"], c.get("return_date"))
    return new


def apply_label(db: DB, company_id: int, label: str, return_date: str | None = None):
    company = db.company(cid=company_id)
    if company and company.get("stage") == "booked":
        return                                   # a booked meeting is never undone by a later message
    paused = None
    if label == "out_of_office" and return_date:
        paused = (date.fromisoformat(return_date) + timedelta(days=1)).isoformat()
    db.set_stage(company_id, STAGE_FOR[label], paused)


def follow_ups_due(db: DB, settings: dict, today: date | None = None) -> list[dict]:
    """Companies that got no reply: due for a follow-up, waiting, or finished (stop)."""
    today = today or date.today()
    after, most = int(settings["follow_up"]["after_days"]), int(settings["follow_up"]["max_follow_ups"])
    out = []
    for c in db._q("SELECT * FROM companies WHERE stage IN ('emailed','paused')"):
        if c["stage"] == "paused" and c.get("paused_until") and date.fromisoformat(c["paused_until"]) > today:
            out.append({"company": c, "state": "paused", "text": f"Paused until {date.fromisoformat(c['paused_until']):%a %d %b} (out of office)."})
            continue
        sent = db.sent_emails(c["id"])
        if not sent:
            continue
        if any(d["status"] == "draft" and d["kind"] == "follow_up" for d in db.emails(company_id=c["id"])):
            out.append({"company": c, "state": "drafted", "text": "A follow-up is waiting for your approval."})
            continue
        last = datetime.fromisoformat(sent[-1]["sent_at"]).date()
        n = sum(1 for e in sent if e["kind"] == "follow_up")
        waited = (today - last).days
        if n >= most:
            if waited >= after:
                db.set_stage(c["id"], "no_response")
                out.append({"company": c, "state": "stopped", "text": f"No reply after {n} follow-ups. Stopped."})
            else:
                out.append({"company": c, "state": "waiting", "text": f"Last follow-up sent {waited} day(s) ago."})
        elif waited >= after:
            out.append({"company": c, "state": "due", "n": n + 1, "text": f"No reply for {waited} days. Follow-up {n + 1} of {most} is due."})
        else:
            out.append({"company": c, "state": "waiting", "text": f"Emailed {waited} day(s) ago; follow-up in {after - waited} day(s)."})
    return out
