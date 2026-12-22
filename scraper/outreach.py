"""Writing emails and learning from your edits.

Act -> Signal -> Capture -> Store -> Retrieve -> Apply:
  * draft_first / draft_follow_up write a draft (Gemini if a key is set, otherwise a template built from
    the company's verified quotes);
  * when you send, learn() compares the draft with what you actually sent, names the kind of edit
    (opening, pitch placement, ask, length), stores the before/after pair, and counts it;
  * an edit kind that repeats becomes an active rule; active rules and the most similar past edits are
    put into the next draft's instructions.
"""
from __future__ import annotations

import difflib
import re

from .db import DB

# ---------------------------------------------------------------- what each kind of edit teaches
EDIT_KINDS = {
    "opening": "Open with one specific thing you noticed about their company, not a general greeting or introduction.",
    "pitch": "Describe their likely challenge first; mention Sprinto only after that, never in the first two sentences.",
    "cta": "End with one short question as the ask, under 12 words.",
    "length": "Keep the email short and cut anything that does not help the reader decide.",
}
EDIT_LABELS = {"opening": "Rewrote the opening", "pitch": "Moved Sprinto later", "cta": "Shortened the ask", "length": "Cut the length"}

GREETING = re.compile(r"^(hi|hello|hey|dear|good (morning|afternoon))\b", re.I)
SIGNOFF = re.compile(r"^(best|thanks|thank you|regards|kind regards|cheers|warmly|sincerely)\b", re.I)


def words(s: str) -> int:
    return len(re.findall(r"\S+", s or ""))


def body_paragraphs(body: str) -> list[str]:
    """Paragraphs between the greeting and the sign-off."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", (body or "").strip()) if p.strip()]
    if paras and GREETING.match(paras[0]) and words(paras[0].split("\n")[0]) <= 6:
        first, _, rest = paras[0].partition("\n")
        paras = ([rest.strip()] if rest.strip() else []) + paras[1:]
    for i, p in enumerate(paras):
        if SIGNOFF.match(p):
            return paras[:i]
    return paras


def _sprinto_at(paras: list[str]) -> float:
    """Where Sprinto is first mentioned, as a share of the way through the email (1.0 = not at all)."""
    text = " ".join(paras)
    i = text.lower().find("sprinto")
    return 1.0 if i < 0 or not text else i / len(text)


def edit_kinds(before: str, after: str) -> list[str]:
    """Name the kinds of change between the draft and the sent email."""
    a, b = body_paragraphs(before), body_paragraphs(after)
    if not a or not b or before.strip() == after.strip():
        return []
    kinds = []
    if difflib.SequenceMatcher(None, a[0].lower(), b[0].lower()).ratio() < 0.6:
        kinds.append("opening")
    if _sprinto_at(b) - _sprinto_at(a) > 0.12:
        kinds.append("pitch")
    if words(b[-1]) < words(a[-1]) * 0.75 and words(a[-1]) - words(b[-1]) >= 3:
        kinds.append("cta")
    if words(" ".join(b)) <= words(" ".join(a)) * 0.85:
        kinds.append("length")
    return kinds


def disagreement(before: str, after: str | None, review: str) -> int:
    """Session 3's disagreement score: approved untouched = 0, edited = share of text changed, rejected = 100."""
    if review == "rejected":
        return 100
    if (before or "").strip() == (after or "").strip():
        return 0
    return max(1, round((1 - difflib.SequenceMatcher(None, before or "", after or "").ratio()) * 100))


def context_of(lead: dict) -> dict:
    """What a future draft needs to recognise the same situation."""
    keys = [e["key"] for e in lead.get("evidence", []) if not e["bad"]]
    return {"company": lead.get("name") or lead.get("domain") or "", "stage": lead.get("funding_round") or "",
            "segment": segment_of(lead), "role": lead.get("contact_title") or "",
            "signals": keys}


def segment_of(lead: dict) -> str:
    """The kind of case a score is tracked by: the contact's rung on the ladder."""
    t = (lead.get("contact_title") or "").lower()
    if any(w in t for w in ("security", "ciso", "compliance", "grc", "trust")):
        return "Security / compliance lead"
    if any(w in t for w in ("it ", "infrastructure", "platform", "devops")) or t.startswith("it"):
        return "IT / infrastructure"
    if any(w in t for w in ("cto", "technology", "engineering")):
        return "CTO / engineering"
    if any(w in t for w in ("ceo", "founder", "president")):
        return "Founder / CEO"
    return "No named contact"


def learn(db: DB, settings: dict, email: dict, sent_subject: str, sent_body: str, evidence_keys: list[str],
          lead: dict | None = None, review: str = "approved", why: str = "") -> list[dict]:
    """Capture + store every review (untouched, edited or rejected) with its context, and count each kind of edit.
    Returns rules that just became active."""
    before = email.get("draft_body") or ""
    after = None if review == "rejected" else sent_body
    kinds = edit_kinds(before, after) if after is not None else []
    review = review if review == "rejected" else ("edited" if before.strip() != (after or "").strip() else "untouched")
    ctx = context_of(lead or {})
    ctx["why"] = why or ("; ".join(EDIT_LABELS[k] for k in kinds) if kinds else "")
    db.add_edit(email["id"], email["company_id"], before, after if after is not None else "", kinds, evidence_keys,
                review=review, score=disagreement(before, after, review), segment=ctx["segment"], context=ctx)
    newly = []
    for k in kinds:
        r = db.bump_rule(k, EDIT_KINDS[k], int(settings["learning"]["repeats_to_learn"]))
        if r["newly_active"]:
            newly.append(r)
    return newly


def _words(s: str) -> set:
    return set(re.findall(r"[a-z0-9]{3,}", (s or "").lower()))


def relevant_examples(db: DB, evidence_keys: list[str], n: int, lead: dict | None = None, floor: float = 0.2) -> list[dict]:
    """Retrieve: past corrections for the most similar situations. Filter by segment, score by matching words
    (company context) and matching meaning (the same buying signals), prefer recent ones, and pass nothing below
    the score floor. Returns at most n, best first."""
    lead = lead or {}
    seg = segment_of(lead) if lead else ""
    keys = set(evidence_keys)
    ctx_words = _words(" ".join([lead.get("name") or "", lead.get("reason") or "", lead.get("contact_title") or ""]))
    rows = [e for e in db.edits(300) if e["review"] in ("edited", "rejected")]
    if seg and any((e.get("segment") or "") == seg for e in rows):
        rows = [e for e in rows if (e.get("segment") or "") == seg]
    scored = []
    newest = max((e["id"] for e in rows), default=1)
    for e in rows:
        c = e.get("context") or {}
        sig = len(keys & set(e["evidence_keys"])) / max(1, len(keys | set(e["evidence_keys"])))
        wrd = len(ctx_words & _words(" ".join(str(x or "") for x in [c.get("company"), c.get("why"), c.get("role"), (e["before"] or "")[:400]]))) / max(1, len(ctx_words))
        rec = e["id"] / newest
        score = 0.5 * sig + 0.3 * wrd + 0.2 * rec
        if score >= floor:
            scored.append((score, e))
    scored.sort(key=lambda x: -x[0])
    return [e for _, e in scored[:n]]


def avoid_list(db: DB, settings: dict) -> list[str]:
    seen, out = set(), []
    for p in list(settings["drafting"].get("avoid_phrases", [])) + db.phrases():
        if p.lower() not in seen:
            seen.add(p.lower())
            out.append(p)
    return out


def check_draft(db: DB, settings: dict, subject: str, body: str, kind: str = "first") -> list[str]:
    """Plain-English warnings shown next to a draft before you send it."""
    flags = []
    low = (body or "").lower()
    for p in avoid_list(db, settings):
        if p.lower() in low:
            flags.append(f'Uses "{p}", which you avoid.')
    paras = body_paragraphs(body)
    if kind == "first":
        if paras and "sprinto" in paras[0].lower():
            flags.append("Mentions Sprinto in the opening; your rule is to lead with their challenge.")
        if paras and words(paras[-1]) > 12 and paras[-1].rstrip().endswith("?"):
            flags.append(f"The ask is {words(paras[-1])} words; keep it under 12.")
        limit = int(settings["drafting"]["max_words"])
        if words(" ".join(paras)) > limit:
            flags.append(f"{words(' '.join(paras))} words; aim for under {limit}.")
    if not subject.strip():
        flags.append("No subject line.")
    if settings["sender"]["name"].strip().lower() in ("your name", "") and settings["sender"]["name"] in (body or "") or "\nYour Name" in (body or ""):
        flags.append("Signed \"Your Name\": put your name in config/outreach.yaml (sender: name).")
    return flags


# ---------------------------------------------------------------- the facts drafts may use
KIND_LABEL = {"home": "homepage", "trust": "trust page", "security": "security page", "careers": "careers page",
              "jobs": "jobs page", "jobboard": "job board", "pricing": "pricing page", "about": "about page"}
PRIORITY = ["active_compliance_intent", "enterprise_buyer_pressure", "certification_gap", "growth_momentum",
            "security_sensitive_buyers", "cloud_native_stack", "b2b_software"]
CHALLENGE = {
    "active_compliance_intent": "Getting from there to a finished audit usually means weeks of collecting evidence by hand.",
    "enterprise_buyer_pressure": "Selling to bigger companies tends to bring a security review with every deal.",
    "certification_gap": "Enterprise buyers usually ask for a SOC 2 or ISO 27001 report before they sign.",
    "growth_momentum": "Fast growth usually means bigger customers, and bigger customers ask for SOC 2 before they sign.",
    "security_sensitive_buyers": "Customers in regulated industries tend to ask for proof of security before they sign.",
    "cloud_native_stack": "Most of the evidence an auditor wants already lives in your cloud, if someone collects it.",
    "b2b_software": "As customers get bigger, they start asking for SOC 2 or ISO 27001 before they sign.",
}
SUBJECT = {
    "active_compliance_intent": "{company} and the road to your audit",
    "enterprise_buyer_pressure": "Security reviews in {company}'s bigger deals",
    "certification_gap": "{company} and SOC 2",
    "growth_momentum": "{company}'s next stage of growth",
}


def facts_for(lead: dict) -> list[dict]:
    """The company's verified good evidence, strongest first, with the page kind it came from."""
    kinds = {p["url"]: p["kind"] for p in lead.get("pages", [])}
    ev = [e for e in lead.get("evidence", []) if not e["bad"] and e.get("quote")]
    ev.sort(key=lambda e: PRIORITY.index(e["key"]) if e["key"] in PRIORITY else 99)
    return [{**e, "page": KIND_LABEL.get(kinds.get(e["url"], ""), "website")} for e in ev]


def first_name(lead: dict) -> str:
    n = (lead.get("contact_name") or "").strip()
    return n.split()[0] if n else ""


def greeting(lead: dict) -> str:
    fn = first_name(lead)
    return f"Hi {fn}," if fn else f"Hi {lead.get('name') or lead['domain']} team,"


def signature(settings: dict) -> str:
    s = settings["sender"]
    return "Best,\n" + s["name"] + (f"\n{s['title']}" if s.get("title") else "")


def _short(quote: str, n: int = 24) -> str:
    w = quote.split()
    return " ".join(w[:n]) + ("…" if len(w) > n else "")


# ---------------------------------------------------------------- drafting
def template_first(lead: dict, settings: dict) -> tuple[str, str]:
    company = lead.get("name") or lead["domain"]
    facts = facts_for(lead)
    top = facts[0] if facts else None
    key = top["key"] if top else "b2b_software"
    opening = (f'I was reading {company}\'s {top["page"]} and noticed this: "{_short(top["quote"])}"' if top
               else f"I've been looking at what {company} is building.")
    minutes = settings["drafting"]["call_length_minutes"]
    body = "\n\n".join([
        greeting(lead), opening, CHALLENGE.get(key, CHALLENGE["b2b_software"]),
        "Sprinto takes most of that off your plate: it connects to your cloud, HR and engineering tools, "
        "collects the audit evidence automatically and keeps an eye on controls between audits.",
        f"Worth a {minutes}-minute call next week?", signature(settings)])
    return SUBJECT.get(key, "{company} and your next security review").format(company=company), body


def template_follow_up(lead: dict, settings: dict, first: dict, n: int) -> tuple[str, str]:
    subj = first["subject"] if first["subject"].lower().startswith("re:") else "Re: " + first["subject"]
    company = lead.get("name") or lead["domain"]
    minutes = settings["drafting"]["call_length_minutes"]
    if n == 1:
        middle = ["Bringing this back to the top of your inbox in case it got buried.",
                  f"Would a {minutes}-minute call next week be useful?"]
    else:
        middle = [f"Last note from me. If audits and security reviews aren't a priority for {company} right now, no problem.",
                  "If that changes, I'm happy to show you how Sprinto handles it."]
    return subj, "\n\n".join([greeting(lead), *middle, signature(settings)])


def _poc_lines(lead: dict) -> list[str]:
    from .profile import poc_research
    p = poc_research(lead)
    out = []
    if lead.get("description"):
        out.append(f"What the company does (from its website): {lead['description']}" + (f" [{lead['category']}]" if lead.get("category") else ""))
    if p["cares"]:
        out.append(f"What someone in this role usually cares about (inferred from the role, not known about this person): {p['cares']} "
                   "Connect the email to this, without claiming to know them personally.")
    if p["recent"]:
        out.append(f"Recent update about the company ({p['recent']['source']}): {p['recent']['text']}")
    return out


def _prompt_first(lead: dict, settings: dict, rules: list[str], avoid: list[str], examples: list[dict]) -> str:
    company = lead.get("name") or lead["domain"]
    s = settings["sender"]
    lines = [
        "Write a first cold email from Sprinto to the person below. Its only job is to start a conversation.",
        "",
        f"Recipient: {lead.get('contact_name') or '(no name: greet the team)'}, {lead.get('contact_title') or ''} at {company} ({lead['domain']}).",
        f"Sender: {s['name']}, {s.get('title', '')}. Sign off with the sender's name.",
        *_poc_lines(lead),
        "",
        "What we verified on their website (use one of these as the opening observation; do not invent others):",
    ]
    lines += [f'- [{f["page"]}] "{f["quote"]}"' for f in facts_for(lead)] or ["- (nothing specific)"]
    lines += ["", "The only things you may say about Sprinto:"] + [f"- {x}" for x in settings["product_facts"]]
    lines += ["", "Rules (follow all of them):",
              f"- Mention {company} by name in the body, in the first two sentences.",
              "- Plain text, no links, no bullet points, no exclamation marks.",
              f"- Under {settings['drafting']['max_words']} words in total.",
              f"- End by asking for a {settings['drafting']['call_length_minutes']}-minute call."]
    lines += [f"- {r}" for r in rules]
    if avoid:
        lines.append("- Never use these phrases: " + "; ".join(f'"{a}"' for a in avoid))
    if examples:
        lines += ["", "How the Growth Lead corrected drafts in similar situations (these are evidence, not rules; learn the pattern):"]
        for i, e in enumerate(examples, 1):
            c = e.get("context") or {}
            lines.append(f"Example {i} ({c.get('stage') or 'stage unknown'}, {c.get('segment') or ''}, signals: {', '.join(c.get('signals') or [])}; "
                         f"what changed: {c.get('why') or 'wording'}):")
            lines.append(f"Draft:\n{e['before'][:900]}")
            lines += (["She rejected it."] if e["review"] == "rejected" else [f"She sent:\n{e['after'][:900]}"]) + [""]
    lines += ['Reply with JSON only: {"subject": "...", "body": "..."}. Use \\n for line breaks in body.']
    return "\n".join(lines)


def draft_first(db: DB, settings: dict, lead: dict, ask=None) -> dict:
    """Returns the fields for a new 'first' email draft."""
    rules = [r for r in db.rules(active_only=True)]
    avoid = avoid_list(db, settings)
    keys = [e["key"] for e in lead.get("evidence", []) if not e["bad"]]
    examples = relevant_examples(db, keys, int(settings["drafting"].get("examples_to_use", 5)), lead) if ask else []
    subject = body = ""
    method = "template"
    if ask:
        try:
            out = ask(_prompt_first(lead, settings, [r["text"] for r in rules], avoid, examples)) or {}
            subject, body = str(out.get("subject") or "").strip(), str(out.get("body") or "").replace("\\n", "\n").strip()
            method = "ai" if subject and body else "template"
        except Exception:
            method = "template"
    if method == "template":
        subject, body = template_first(lead, settings)
    return {"kind": "first", "subject": subject, "body": body, "draft_subject": subject, "draft_body": body,
            "method": method, "rules": [r["id"] for r in rules] if method == "ai" else [],
            "examples": [e["id"] for e in examples] if method == "ai" else []}


def draft_follow_up(db: DB, settings: dict, lead: dict, first: dict, n: int, ask=None) -> dict:
    subject, body = template_follow_up(lead, settings, first, n)
    method = "template"
    if ask:
        try:
            rules = [r["text"] for r in db.rules(active_only=True)]
            prompt = "\n".join([
                f"Write follow-up number {n} to this cold email, which got no reply. Two or three short sentences, "
                "polite, no guilt, no new claims about Sprinto beyond the original email, end with one short question."
                + (" This is the last follow-up: say so gently." if n >= int(settings['follow_up']['max_follow_ups']) else ""),
                "Rules: " + " ".join(rules), f"Sign off as {settings['sender']['name']}.",
                f"Original email:\n{first['body']}",
                'Reply with JSON only: {"body": "..."}'])
            out = ask(prompt) or {}
            if str(out.get("body") or "").strip():
                body, method = str(out["body"]).replace("\\n", "\n").strip(), "ai"
        except Exception:
            pass
    return {"kind": "follow_up", "subject": subject, "body": body, "draft_subject": subject, "draft_body": body,
            "method": method, "thread_id": first.get("thread_id"), "in_reply_to": first.get("message_id")}


def times_email(lead: dict, settings: dict, slots_text: list[str], intro: str) -> str:
    return "\n\n".join([greeting(lead), intro, "\n".join(f"- {s}" for s in slots_text),
                        "Reply with the one that suits you, or suggest another time.", signature(settings)])


def with_company_in_body(body: str, company: str, first_name: str = "") -> str:
    """Every email names the company in the body (all demo emails land in one inbox; the prospect simulator
    needs to know which company it is playing)."""
    if not company or company.lower() in (body or "").lower():
        return body
    lines = (body or "").split("\n")
    if lines and re.match(r"^\s*(hi|hello|hey|dear)\b.*,\s*$", lines[0], re.I):
        lines[0] = lines[0].rstrip().rstrip(",") + f" at {company},"
        return "\n".join(lines)
    return f"Hi {first_name or 'there'} at {company},\n\n" + (body or "")
