"""The outreach half of the workflow, one method per button on the dashboard.

Nothing is sent without your click: drafts, follow-ups and meeting-time emails all wait in "Emails to
approve", and a meeting is only booked when you confirm the prospect agreed to that time."""
from __future__ import annotations

import threading
from datetime import date, datetime

from . import outreach as ow
from .config import Keys, load_outreach
from .db import DB, now_iso
from .llm import make_ask
from .google import Google, GoogleError
from .replies import LABELS, apply_label, check_replies, follow_ups_due
from .agent import recipient
from .scheduling import Scheduler


class ActionError(Exception):
    """Shown to the user as is."""


class Outreach:
    def __init__(self, db: DB, keys: Keys | None = None, settings: dict | None = None, google: Google | None = None,
                 ask=None, now=None, today=None):
        self.db = db
        self.keys = keys or Keys.from_env()
        self.cfg = settings or load_outreach()
        self.google = google or Google()
        self._ask = ask
        self._now = now
        self._today = today or date.today
        self.lock = threading.Lock()
        self.last_check = {"at": "", "new": 0, "error": ""}

    # ------------------------------------------------------------ helpers
    def ask(self):
        if self._ask:
            return self._ask
        return make_ask(self.keys)

    def scheduler(self) -> Scheduler:
        return Scheduler(self.cfg, self.db, self.google if self.google.connected() else None, self._now)

    def _lead(self, domain: str) -> dict:
        lead = self.db.lead(domain)
        if not lead:
            raise ActionError("That company isn't in the list.")
        return lead

    def _never_email(self, domain: str):
        """Fixed rules: always enforced in code, never learned. Existing customers are never cold-emailed,
        and anyone who said no or asked to be removed is on the suppression list."""
        sup = self.db.suppressed(domain)
        if sup:
            raise ActionError(f"{domain} is on the suppression list ({sup['reason']}). No more emails.")
        blocked = {d.strip().lower() for d in self.cfg.get("fixed_rules", {}).get("never_email_domains", []) or []}
        if domain.lower() in blocked or any(domain.lower().endswith("." + b) for b in blocked):
            raise ActionError(f"{domain} is on the never-email list (an existing customer). Fixed rule: no outreach.")

    def _email(self, eid: int) -> dict:
        e = self.db.email(eid)
        if not e:
            raise ActionError("That email no longer exists.")
        return e

    def _view(self, e: dict) -> dict:
        e["flags"] = ow.check_draft(self.db, self.cfg, e["subject"] or "", e["body"] or "", e["kind"]) if e["status"] == "draft" else []
        e["demo_to"] = recipient()
        e["edited"] = (e["body"] or "") != (e["draft_body"] or "") or (e["subject"] or "") != (e["draft_subject"] or "")
        rules = {r["id"]: r["text"] for r in self.db.rules()}
        e["rules_used"] = [rules[i] for i in e["rules"] if i in rules]
        return e

    # ------------------------------------------------------------ drafting
    def approve_company(self, domain: str, find_contact=None) -> dict:
        """A person promotes a 'Needs Human Review' company to a fit after reading its evidence (the brief's
        human check on company qualification). The agent's own reading is kept, and the draft is written."""
        lead = self._lead(domain)
        if lead["status"] == "fit":
            raise ActionError("It is already a fit.")
        if lead["status"] == "not_fit":
            raise ActionError("The agent rejected this one for a clear reason. Only companies that need a review can be approved.")
        self._never_email(domain)
        c = self.db.company(domain)
        self.db._x("UPDATE companies SET status='fit', reason=? WHERE id=?",
                   ("Approved as a fit by a person after review. The agent's reading: " + (lead["reason"] or ""), c["id"]))
        self.db.add_status(c["id"], "ICP Qualified", "Approved by a person after review (the agent had flagged it for review)")
        approved = self.db.kv_get("human_approved") or []
        if domain not in approved:
            self.db.kv_set("human_approved", approved + [domain])
        if find_contact and not lead.get("email"):
            try:
                contact = find_contact(domain)
                if contact:
                    self.db._x("INSERT INTO contacts(company_id, run_id, email, name, title, source, confidence, verification, level, chosen) "
                               "VALUES (?,?,?,?,?,?,?,?,?,1)", (c["id"], c.get("last_run_id"), contact.email, contact.name, contact.title,
                                                                contact.source, contact.confidence, contact.verification, contact.level))
                    self.db.add_status(c["id"], "Contact Identified", f"{contact.name or contact.email}, {contact.title or contact.source}")
                else:
                    self.db.add_status(c["id"], "Contact Unavailable", "Needs manual research")
            except Exception:
                pass
        return self.draft(domain)

    def draft(self, domain: str) -> dict:
        lead = self._lead(domain)
        self._never_email(domain)
        if lead["status"] != "fit":
            raise ActionError("Emails are only written for Good fits.")
        company = self.db.company(domain)
        for e in self.db.emails(company_id=company["id"]):
            if e["kind"] == "first" and e["status"] in ("draft", "sending", "sent"):
                if e["status"] == "draft":
                    return self._view(e)
                raise ActionError("The first email to this company was already sent. Use follow-ups instead.")
        f = ow.draft_first(self.db, self.cfg, lead, self.ask())
        f["subject"] = with_company(f.get("subject") or "", lead.get("name") or lead["domain"])
        f["draft_subject"] = f["subject"]
        eid = self.db.add_email(company_id=company["id"], to_email=lead["email"], to_name=lead["contact_name"], **f)
        self.db.add_status(company["id"], "Outreach Pending Approval", "Draft written; waiting for a person to approve it.")
        return self._view(self.db.email(eid))

    def draft_follow_up(self, domain: str) -> dict:
        lead = self._lead(domain)
        company = self.db.company(domain)
        due = next((d for d in follow_ups_due(self.db, self.cfg, self._today()) if d["company"]["id"] == company["id"]), None)
        if not due or due["state"] != "due":
            raise ActionError("No follow-up is due for this company.")
        sent = self.db.sent_emails(company["id"])
        first = next(e for e in sent if e["kind"] == "first")
        f = ow.draft_follow_up(self.db, self.cfg, lead, {**first, "message_id": sent[-1]["message_id"]}, due["n"], self.ask())
        eid = self.db.add_email(company_id=company["id"], to_email=first["to_email"], to_name=first["to_name"], **f)
        return self._view(self.db.email(eid))

    def save(self, eid: int, to: str, subject: str, body: str) -> dict:
        e = self._email(eid)
        if e["status"] != "draft":
            raise ActionError("Only drafts can be changed.")
        self.db.update_email(eid, to_email=to.strip(), subject=subject, body=body)
        return self._view(self.db.email(eid))

    def rewrite(self, eid: int) -> dict:
        e = self._email(eid)
        if e["status"] != "draft" or e["kind"] != "first":
            raise ActionError("Only first-email drafts can be rewritten.")
        lead = self._lead(e["domain"])
        f = ow.draft_first(self.db, self.cfg, lead, self.ask())
        self.db.update_email(eid, subject=f["subject"], body=f["body"], draft_subject=f["subject"], draft_body=f["body"],
                             method=f["method"], rules=f["rules"], examples=f["examples"])
        return self._view(self.db.email(eid))

    def reject(self, eid: int, why: str = "") -> dict:
        """Reject a first-email draft. Counts as disagreement 100 and is kept as a correction with your reason."""
        e = self._email(eid)
        if e["status"] != "draft":
            raise ActionError("Only drafts can be rejected.")
        lead = self.db.lead(e["domain"]) or {}
        keys = [x["key"] for x in lead.get("evidence", []) if not x["bad"]]
        ow.learn(self.db, self.cfg, {**e, "id": eid}, e["subject"], "", keys, lead=lead, review="rejected", why=why.strip()[:300])
        self.db.update_email(eid, status="rejected")
        return {"ok": True}

    def scores(self) -> dict:
        """Disagreement score per contact role per week (Session 3): untouched 0, edited = share changed, rejected 100.
        Lower is better. Shown once a cell has enough reviews; flagged above the limit."""
        c = self.cfg["learning"]
        min_n, flag = int(c.get("score_min_reviews", 3)), int(c.get("score_flag_above", 40))
        cells = {}
        for e in self.db.edits(1000):
            if e.get("score") is None:
                continue
            d = datetime.fromisoformat(e["created_at"])
            wk = f"{d.isocalendar().year}-W{d.isocalendar().week:02d}"
            cells.setdefault((e.get("segment") or "No named contact", wk), []).append(e["score"])
        rows = []
        for (seg, wk), vals in sorted(cells.items(), key=lambda x: (x[0][1], x[0][0]), reverse=True):
            avg = round(sum(vals) / len(vals))
            rows.append({"segment": seg, "week": wk, "n": len(vals), "score": avg if len(vals) >= min_n else None,
                         "flag": len(vals) >= min_n and avg > flag,
                         "edited": sum(1 for v in vals if 0 < v < 100), "rejected": sum(1 for v in vals if v == 100)})
        return {"rows": rows, "min_n": min_n, "flag_above": flag}

    def discard(self, eid: int):
        e = self._email(eid)
        if e["status"] != "draft":
            raise ActionError("Only drafts can be discarded.")
        self.db.update_email(eid, status="discarded")

    def emails(self) -> dict:
        out = {"drafts": [], "sent": []}
        for e in self.db.emails():
            if e["status"] == "draft":
                out["drafts"].append(self._view(e))
            elif e["status"] in ("sent", "sending"):
                out["sent"].append(self._view(e))
        return out

    # ------------------------------------------------------------ sending (only on your click)
    def send(self, eid: int, to: str, subject: str, body: str) -> dict:
        e = self._email(eid)
        self._never_email(e["domain"])
        if not self.google.connected():
            raise ActionError("Connect Google first, so the email goes from your Gmail.")
        to = recipient()             # course rule: every email from this build goes to the demo inbox
        if not subject.strip() or not body.strip():
            raise ActionError("The email needs a subject and a message.")
        c = self.db.company(cid=e["company_id"]) or {}
        cname = c.get("name") or c.get("domain") or ""
        if e["kind"] == "first":       # every email goes to one demo inbox: the company name tells them apart
            subject = with_company(subject, cname)
        body = ow.with_company_in_body(body, cname, (e.get("to_name") or "").split(" ")[0])
        self.db.update_email(eid, to_email=to.strip(), subject=subject, body=body)
        if not self.db.claim_email_for_sending(eid):
            raise ActionError("This email was already sent.")
        try:
            r = self.google.send(to, subject, body, self.cfg["sender"]["name"], e.get("thread_id") or "", e.get("in_reply_to") or "")
        except GoogleError as err:
            self.db.update_email(eid, status="draft")
            raise ActionError(str(err)) from err
        self.db.update_email(eid, status="sent", sent_at=now_iso(), gmail_id=r["gmail_id"], thread_id=r["thread_id"], message_id=r["message_id"])
        self.db.add_crm(e["company_id"], f"Email sent ({e['kind'].replace('_', ' ')})", f"To {to}: {subject}")
        learned = []
        if e["kind"] == "first":
            lead = self.db.lead(e["domain"]) or {}
            keys = [x["key"] for x in lead.get("evidence", []) if not x["bad"]]
            learned = ow.learn(self.db, self.cfg, {**e, "id": eid}, subject, body, keys, lead=lead)
            self.db.set_stage(e["company_id"], "emailed")
        elif e["kind"] == "times":
            self.db.set_stage(e["company_id"], "times_offered")
        if e.get("reply_id"):
            self.db.update_reply(e["reply_id"], handled=1)
        return {"sent": True, "learned": [r["text"] for r in learned]}

    # ------------------------------------------------------------ replies and follow-ups
    def check(self) -> dict:
        if not self.google.connected():
            raise ActionError("Connect Google first, so replies can be read from your Gmail.")
        with self.lock:
            try:
                n = check_replies(self.db, self.google, self.cfg, self.ask())
                self.last_check = {"at": now_iso(), "new": n, "error": ""}
            except GoogleError as err:
                self.last_check = {"at": now_iso(), "new": 0, "error": str(err)}
                raise ActionError(str(err)) from err
        return self.last_check

    def replies(self) -> dict:
        rows = []
        for r in self.db.replies():
            r["label_text"] = LABELS.get(r["label"], (r["label"], ""))[0]
            r["proposed"] = None
            if r.get("proposed_time") and r["label"] == "interested":
                try:
                    s = self.scheduler()
                    t = datetime.fromisoformat(r["proposed_time"]).replace(tzinfo=s.tz)
                    r["proposed"] = {"label": s.label(t), "start": t.isoformat(), "problems": s.problems(t)}
                except (ValueError, GoogleError):
                    pass
            rows.append(r)
        due = [{"domain": d["company"]["domain"], "name": d["company"]["name"], "state": d["state"], "text": d["text"]}
               for d in follow_ups_due(self.db, self.cfg, self._today())]
        return {"replies": rows, "follow_ups": due, "last_check": self.last_check, "labels": {k: v[0] for k, v in LABELS.items()}}

    def reply_action(self, rid: int, action: str, label: str = "") -> dict:
        r = self.db.reply(rid)
        if not r:
            raise ActionError("That reply no longer exists.")
        if action == "done":
            self.db.update_reply(rid, handled=1)
        elif action == "relabel":
            if label not in LABELS:
                raise ActionError("Unknown label.")
            self.db.update_reply(rid, label=label, confidence=1.0, needs_human=int(label in ("question", "wrong_person", "ambiguous")),
                                 action=LABELS[label][1], summary=(r["summary"] or "") + " (relabelled by you)")
            apply_label(self.db, r["company_id"], label, r.get("return_date"))
        elif action == "offer_times":
            return {"email": self.times_draft(rid)}
        else:
            raise ActionError("Unknown action.")
        return {"ok": True}

    def times_draft(self, rid: int, alternatives_to: datetime | None = None) -> dict:
        """A reply in the same thread offering free slots (checked against every rule)."""
        r = self.db.reply(rid)
        lead = self._lead(r["domain"])
        s = self.scheduler()
        slots = s.nearest(alternatives_to, int(self.cfg["scheduling"]["offer_count"])) if alternatives_to else s.offer()
        if not slots:
            raise ActionError("No free slots in the next week that follow the rules. Free up some calendar time and try again.")
        minutes = self.cfg["scheduling"]["call_minutes"]
        intro = (f"That time doesn't work on my side, unfortunately. Could one of these work instead (all {self.cfg['scheduling']['timezone_name']})?"
                 if alternatives_to else f"Great, thank you. Here are a few times for a {minutes}-minute call (all {self.cfg['scheduling']['timezone_name']}):")
        first = next((e for e in self.db.sent_emails(r["company_id"]) if e["thread_id"] == r["thread_id"]), None)
        subj = (first["subject"] if first else "Intro call")
        subj = subj if subj.lower().startswith("re:") else "Re: " + subj
        body = ow.times_email(lead, self.cfg, [s.label(t) for t in slots], intro)
        eid = self.db.add_email(company_id=r["company_id"], kind="times", to_email=r["from_email"], to_name=lead["contact_name"],
                                subject=subj, body=body, draft_subject=subj, draft_body=body, method="template",
                                slots=[t.isoformat() for t in slots], reply_id=rid, thread_id=r["thread_id"], in_reply_to=r.get("message_id") or "")
        return self._view(self.db.email(eid))

    # ------------------------------------------------------------ meetings
    def meetings(self) -> dict:
        s = self.scheduler()
        c = self.cfg["scheduling"]
        upcoming = [{**m, "label": s.label(datetime.fromisoformat(m["start_at"]))} for m in self.db.meetings()]
        waiting = []
        for co in self.db._q("SELECT * FROM companies WHERE stage IN ('interested','times_offered') ORDER BY stage_at DESC"):
            offered = []
            for e in self.db.emails(company_id=co["id"]):
                if e["kind"] == "times" and e["status"] == "sent":
                    offered = e["slots"]
            opts = []
            for iso in offered:
                t = datetime.fromisoformat(iso)
                opts.append({"start": iso, "label": s.label(t), "problems": s.problems(t)})
            lead = self.db.lead(co["domain"]) or {}
            last = next((r for r in self.db.replies() if r["company_id"] == co["id"]), None)
            waiting.append({"domain": co["domain"], "name": co["name"], "stage": co["stage"], "email": (last or {}).get("from_email") or lead.get("email"),
                            "contact": lead.get("contact_name", ""), "offered": opts, "reply_id": (last or {}).get("id")})
        return {"rules": [f"{c['call_minutes']} minutes", f"{', '.join(d.title() for d in c['weekdays'])}",
                          f"{c['day_start']}–{c['day_end']} {c['timezone_name']}",
                          f"At least {c['gap_between_intros_minutes']} minutes between two intro calls",
                          "No clash with your calendar", f"At least {c['min_notice_hours']} hours' notice"],
                "upcoming": upcoming, "waiting": waiting, "connected": self.google.connected()}

    def check_time(self, date_str: str, time_str: str) -> dict:
        s = self.scheduler()
        try:
            t = s.parse(date_str, time_str)
        except ValueError as err:
            raise ActionError("Pick a date and a time.") from err
        problems = s.problems(t)
        return {"start": t.isoformat(), "label": s.label(t), "problems": problems,
                "alternatives": [] if not problems else [{"start": x.isoformat(), "label": s.label(x)} for x in s.nearest(t)]}

    def book(self, domain: str, start_iso: str, agreed: bool) -> dict:
        if not agreed:
            raise ActionError("Only book once they have agreed to this exact time.")
        company = self.db.company(domain)
        if not company:
            raise ActionError("That company isn't in the list.")
        attendee = recipient()
        try:
            start = datetime.fromisoformat(start_iso)
            res = self.scheduler().book(company, attendee, start,
                                        f"Intro call between Sprinto and {company['name'] or domain}.")
        except GoogleError as err:
            raise ActionError(str(err)) from err
        except ValueError as err:
            raise ActionError("That time could not be read.") from err
        if not res["ok"]:
            raise ActionError(" ".join(res["problems"]))
        self.db.set_stage(company["id"], "booked")
        self.db.add_crm(company["id"], "Meeting booked (by you)", start_iso)
        for r in self.db.replies():
            if r["company_id"] == company["id"]:
                self.db.update_reply(r["id"], handled=1)
        return res

    # ------------------------------------------------------------ learning
    def learning(self) -> dict:
        return {"rules": self.db.rules(), "edits": [{**e, "labels": [ow.EDIT_LABELS[k] for k in e["signals"]]} for e in self.db.edits(30)],
                "phrases": ow.avoid_list(self.db, self.cfg), "own_phrases": self.db.phrases(),
                "repeats": self.cfg["learning"]["repeats_to_learn"], "ai": bool(self.ask())}


def with_company(subject: str, company: str) -> str:
    """Subject lines always name the company (all demo emails land in one inbox)."""
    subject = subject.strip()
    if not company or company.lower() in subject.lower():
        return subject
    return f"{company}: {subject}" if subject else company
