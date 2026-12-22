"""Company profile (one-line description and business category), the brief's prospect statuses, and research
on the point of contact. Everything here is either read from the company's own pages (verified) or marked as
inferred from the contact's role."""
from __future__ import annotations

import re

from bs4 import BeautifulSoup

# ------------------------------------------------------------------ company description and category
CATEGORIES = [   # first match wins; checked against the homepage title, description and text
    ("Fintech / payments", r"\b(payments?|fintech|banking|lending|card issuing|payroll|invoic\w+|treasury|wallet|neobank)\b"),
    ("Healthtech", r"\b(health ?tech|healthcare|clinic\w*|patients?|hospital\w*|EHR|telehealth|HIPAA)\b"),
    ("HR tech", r"\b(HR tech|human resources|HRIS|recruit\w+|hiring platform|talent|workforce|employee experience)\b"),
    ("Security", r"\b(cyber ?security|threat|SIEM|endpoint|zero trust|identity (?:and|&) access|vulnerabilit\w+)\b"),
    ("Developer tools", r"\b(developers?|API platform|SDK|devops|CI/CD|observability|open[- ]source|infrastructure as code)\b"),
    ("Data and AI", r"\b(data platform|analytics|machine learning|\bAI\b|LLM|data warehouse|ETL)\b"),
    ("Logistics / supply chain", r"\b(logistics|supply chain|freight|shipping|fleet|warehouse management)\b"),
    ("Sales and marketing tech", r"\b(CRM|sales engagement|marketing automation|revenue operations|customer success)\b"),
    ("E-commerce tech", r"\b(e-?commerce|storefront|checkout|merchants?|retail tech)\b"),
    ("Edtech", r"\b(ed ?tech|learning platform|students?|LMS|courses?)\b"),
    ("Legal and compliance tech", r"\b(legal ?tech|contracts? management|e-?signature)\b"),
    ("Collaboration / productivity", r"\b(collaboration|workspace|productivity|project management|workflow automation)\b"),
]
B2B = re.compile(r"\b(B2B|SaaS|for (?:teams|businesses|companies|enterprises)|book a demo|request a demo|per (?:user|seat))\b", re.I)


def describe(pages) -> tuple[str, str]:
    """(one-line description, business category) from the homepage. Empty strings when nothing usable is found."""
    home = next((p for p in pages if getattr(p, "kind", "") == "home" and p.ok), None) or next((p for p in pages if p.ok), None)
    if not home:
        return "", ""
    desc = ""
    try:
        soup = BeautifulSoup(home.html or "", "html.parser")
        for attrs in ({"name": "description"}, {"property": "og:description"}, {"name": "twitter:description"}):
            m = soup.find("meta", attrs=attrs)
            if m and (m.get("content") or "").strip():
                desc = m["content"].strip()
                break
    except Exception:
        pass
    if not desc:
        desc = next((ln for ln in (home.text or "").split("\n") if 50 <= len(ln) <= 240 and not ln.lower().startswith(("cookie", "we use"))), "")
    desc = " ".join(desc.split())[:240]
    hay = " ".join([home.title or "", desc, (home.text or "")[:4000]])
    cat = next((name for name, rx in CATEGORIES if re.search(rx, hay, re.I)), "")
    b2b = bool(B2B.search(hay))
    if cat:
        cat = f"B2B SaaS · {cat}" if b2b else cat
    elif b2b:
        cat = "B2B SaaS"
    return desc, cat


# ------------------------------------------------------------------ the brief's prospect statuses
LIFECYCLE = ["Discovered", "Researching", "ICP Qualified", "Contact Identified", "Outreach Pending Approval", "Email Sent",
             "Replied", "Interested", "Meeting Scheduling", "Meeting Booked"]
OTHER = ["Not a Fit", "Rejected", "No Response", "Follow-up Due", "Contact Unavailable", "Needs Human Review"]
FOR_STAGE = {"emailed": "Email Sent", "interested": "Interested", "times_offered": "Meeting Scheduling", "booked": "Meeting Booked",
             "not_interested": "Rejected", "no_response": "No Response", "needs_you": "Needs Human Review",
             "paused": "Replied", "hesitant": "Replied"}
FOR_OUTCOME = {"fit": "ICP Qualified", "not_fit": "Not a Fit"}       # anything else waits for a person


def outcome_status(outcome: str) -> str:
    return FOR_OUTCOME.get(outcome, "Needs Human Review")


# ------------------------------------------------------------------ research on the point of contact
CARES = {   # inferred from the role, not read about the person
    1: "Passing audits and customer security reviews without weeks of manual evidence collection.",
    2: "Keeping cloud and IT controls in shape for audits without pulling engineers off their work.",
    3: "Engineering time: audits and security questionnaires pull engineers away from the product.",
    4: "Closing bigger deals: missing certifications slow down or block enterprise contracts.",
}
LADDER = {1: "Head of Security / CISO / Compliance", 2: "Head of IT / Infrastructure", 3: "CTO / VP Engineering", 4: "Founder / CEO"}
UPDATE_KEYS = ("growth_momentum", "active_compliance_intent", "certification_gap", "enterprise_buyer_pressure")


def poc_research(lead: dict) -> dict:
    """Why this person, what their role usually cares about (inferred), and the company's latest update (verified)."""
    lvl = lead.get("contact_level")
    lvl = lvl if lvl in (1, 2, 3, 4) else None
    if lead.get("contact_name") or lead.get("contact_title"):
        why = (f"Highest available rung on the contact ladder: {LADDER.get(lvl, lead.get('contact_title') or 'named contact')}"
               + (f" (rung {lvl} of 4)." if lvl else "."))
    elif lead.get("email"):
        why = "No named person found for the ladder roles; using the best address published on the company's website."
    else:
        why = "No suitable contact found: needs manual research."
    src = lead.get("contact_source") or ""
    found = ("Email found through Hunter.io" + (f", {lead['confidence']}% confidence" if lead.get("confidence") else "")
             + (f", verification: {lead['verification']}" if lead.get("verification") else "") + ".") if src == "hunter" else \
            ("Email published on the company's website." if lead.get("email") else "")
    recent = None
    if lead.get("news") and lead["news"].get("title"):
        recent = {"text": lead["news"]["title"], "url": lead["news"].get("url") or "", "source": "funding news"}
    else:
        ev = {e["key"]: e for e in lead.get("evidence", []) if not e["bad"]}
        k = next((k for k in UPDATE_KEYS if k in ev), None)
        if k:
            recent = {"text": ev[k]["quote"], "url": ev[k]["url"], "source": "their website"}
    return {"why": why, "found": found, "cares": CARES.get(lvl, CARES[4] if not lvl else ""), "cares_inferred": True,
            "recent": recent, "level": lvl}
