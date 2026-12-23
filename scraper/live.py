"""Everything the live results page shows, in one call (/api/live). The page asks for it every few seconds,
so new replies, agent actions and meetings appear without a refresh."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from .agent import DEMO_RECIPIENT, recipient
from .llm import provider
from .profile import poc_research
from .replies import LABELS

IST = timezone(timedelta(hours=5, minutes=30))
SHOW = {"interested": "Interested", "question": "Needs more info", "hesitant": "Hesitant", "not_interested": "Not interested",
        "out_of_office": "Out of office", "wrong_person": "Pointed elsewhere", "ambiguous": "Ambiguous"}
OUTCOME = {"meeting_booked": "meeting booked", "not_interested": "not interested", "interested": "interested"}


def _t(s: str):
    try:
        t = datetime.fromisoformat(s)
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _hms(s: str) -> str:
    t = _t(s)
    return t.astimezone(IST).strftime("%H:%M:%S") if t else ""


def _src(url: str, kind: str = "") -> str:
    host = urlparse(url).netloc.replace("www.", "")
    path = urlparse(url).path.strip("/").split("/")[0]
    return kind or (path.replace("-", " ") if path else host) or "source"


def _first_sentence(s: str) -> str:
    s = (s or "").replace("Good fit:", "").strip()
    cut = s.split(". ")[0].strip()
    return cut if cut.endswith(".") else cut + "."


def build(out, agent, pipe) -> dict:
    db = out.db
    g = out.google.status()
    phrases = {k: r.plain for k, r in pipe.em.signals.items()}
    every = db.leads()
    leads = [l for l in every if l["status"] == "fit"]
    others = [{"name": l["name"] or l["domain"], "domain": l["domain"], "status": l.get("prospect_status") or "",
               "reason": l["reason"], "category": l.get("category") or "", "can_approve": l["status"] not in ("fit", "not_fit")}
              for l in every if l["status"] != "fit"]

    # 1. ICP-fit companies, with the reason and its sources
    fits = []
    for l in leads:
        good = [e for e in l["evidence"] if not e["bad"] and e["key"] in phrases]
        why_bits, sources, seen = [], [], set()
        for e in good:
            if e["key"] not in seen and len(why_bits) < 3 and e["key"] != "b2b_software":
                why_bits.append(phrases[e["key"]])
                seen.add(e["key"])
            if e.get("url") and e["url"] not in [s["url"] for s in sources] and len(sources) < 3:
                sources.append({"url": e["url"], "label": _src(e["url"])})
        if l.get("news") and l["news"].get("url"):
            sources.insert(0, {"url": l["news"]["url"], "label": "funding news"})
        joined = ", ".join(why_bits)
        why = (joined[:1].upper() + joined[1:] + ".") if why_bits else _first_sentence(l["reason"])
        fits.append({"domain": l["domain"], "name": l["name"] or l["domain"], "website": l["website"], "why": why,
                     "sources": sources[:3], "contact": l["contact_name"], "title": l["contact_title"], "email": l["email"],
                     "stage": l.get("stage") or "", "description": l.get("description") or "", "category": l.get("category") or "",
                     "funding": (l.get("funding_round") or "").replace("_", " ").title(), "score": l.get("score"),
                     "status": l.get("prospect_status") or "", "history": [{"status": h["status"], "note": h["note"], "time": _hms(h["created_at"]),
                                                                           "date": (_t(h["created_at"]) or datetime.now(timezone.utc)).astimezone(IST).strftime("%d %b")}
                                                                          for h in l.get("history", [])],
                     "poc": poc_research(l), "verification": l.get("verification") or "", "confidence": l.get("confidence")})

    # 2. drafts waiting for a person
    drafts = [e for e in out.emails()["drafts"] if e["kind"] in ("first", "follow_up")][::-1]

    # conversations: every company that has been emailed
    emails = db.emails()
    replies = db.replies()
    steps = db.steps()
    sent = [e for e in emails if e["status"] == "sent"]
    convs = {}
    for e in sent:
        c = convs.setdefault(e["company_id"], {"company_id": e["company_id"], "name": e["company"] or e["domain"], "domain": e["domain"],
                                                "contact": e.get("to_name") or "", "chain": [], "label": "", "reading": None, "last": ""})
        if e["kind"] == "first" and e.get("to_name"):
            c["contact"] = e["to_name"]
        c["chain"].append({"who": "agent", "at": e["sent_at"], "time": _hms(e["sent_at"]), "subject": e["subject"], "body": e["body"],
                           "note": "approved by a person" if e["kind"] == "first" else ""})
    for r in replies:
        c = convs.get(r["company_id"])
        if not c:
            continue
        c["chain"].append({"who": "prospect", "at": r["received_at"], "time": _hms(r["received_at"]), "subject": r["subject"], "body": r["body"]})
    for c in convs.values():
        c["chain"].sort(key=lambda m: _t(m["at"]) or datetime.min.replace(tzinfo=timezone.utc))
        c["emails"] = len(c["chain"])
        c["last"] = c["chain"][-1]["at"] if c["chain"] else ""
        mine = [r for r in replies if r["company_id"] == c["company_id"]]
        if mine:
            r = mine[0]                                          # newest first
            try:
                other = json.loads(r.get("other_labels") or "[]")
            except ValueError:
                other = []
            c["label"] = SHOW.get(r["label"], r["label"])
            c["label_key"] = r["label"]
            c["reading"] = {"label": c["label"], "label_key": r["label"], "other": [SHOW.get(x, x) for x in other],
                            "reason": r.get("reason") or r.get("summary") or "", "quote": r.get("quote") or "",
                            "confidence": r.get("confidence"), "method": r.get("method"),
                            "second": SHOW.get(r.get("second_label") or "", ""), "disagreement": r.get("disagreement")}
        st = agent.state(c["company_id"]) if agent else {}
        if st.get("meeting_status") == "confirmed":
            c["label"], c["label_key"] = "Meeting booked", "booked"
        elif not c["label"]:
            c["label"], c["label_key"] = "Waiting for reply", "waiting"
        c["escalated"] = bool(st.get("escalated"))
    conversations = sorted(convs.values(), key=lambda c: _t(c["last"]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

    # counters
    meetings = [{**m, "label": out.scheduler().label(datetime.fromisoformat(m["start_at"]))} for m in db.meetings()]
    # reply time: from the moment a reply arrived to the agent's answer to THAT reply (replies it chose not to answer,
    # like a clear no, are not counted)
    answered = {}
    for st in steps:
        t = _t(st["created_at"])
        if st["tool"] == "send_email" and (st["result"] or {}).get("status") == "sent" and t:
            answered[st["reply_id"]] = min(t, answered.get(st["reply_id"]) or t)
    gaps = []
    for r in replies:
        rt, at = _t(r["received_at"]), answered.get(r["id"])
        if rt and at and at >= rt:
            gaps.append((at - rt).total_seconds())
    counters = {"sent": len(sent), "replies": len(replies), "meetings": len(meetings),
                "avg_reply": round(sum(gaps) / len(gaps)) if gaps else None}

    # action log, newest first
    log = []
    for e in sent:
        if e["kind"] == "first":
            log.append((e["sent_at"], f"Sent first email to {e['company'] or e['domain']}" + (f" ({e['to_name']})" if e.get("to_name") else "")))
        elif e["kind"] == "follow_up":
            log.append((e["sent_at"], f"Sent a follow-up to {e['company'] or e['domain']}"))
    for r in replies:
        log.append((r["received_at"], f"Read {r['company'] or r['domain']} reply: {SHOW.get(r['label'], r['label'])}"))
    by_reply = {}
    for s in steps:
        by_reply.setdefault(s["reply_id"], []).append(s)
    for rid, ss in by_reply.items():
        name = ss[0]["company"] or ss[0]["domain"]
        tools = [s["tool"] for s in ss]
        for s in ss:
            res, args, t = s["result"] or {}, s["args"] or {}, s["created_at"]
            if s["tool"] == "send_email" and res.get("status") == "sent":
                p = args.get("purpose", "")
                txt = {"propose_times": f"Replied to {name} and offered times", "confirm": f"Confirmed the meeting with {name}",
                       "close": f"Sent a polite close to {name}", "hold": f"Sent {name} a short holding reply (ambiguous: no times pushed)"}.get(p, f"Replied to {name}")
                log.append((t, txt))
            elif s["tool"] == "check_calendar" and res.get("status") in ("slots", "free", "busy"):
                log.append((t, f"Checked the calendar for {name}"))
            elif s["tool"] == "book_meeting" and res.get("status") in ("booked", "already_booked"):
                who = next((c["contact"] for c in conversations if c["name"] == name and c["contact"]), "")
                log.append((t, f"Sent invite to {who + ' (' + name + ')' if who else name}: {res.get('label', '')}"))
            elif s["tool"] == "update_crm" and res.get("status") == "logged":
                log.append((t, f"Logged '{OUTCOME.get(args.get('outcome'), args.get('outcome', ''))}' for {name} in the CRM"))
            elif s["tool"] == "escalate_to_human":
                log.append((t, f"Flagged {name} for a person: {args.get('why', '')}".rstrip(": ")))
            elif s["tool"] == "finish" and "send_email" not in tools and s["step"] > 0:
                why = (s["reason"] or "").lower()
                if "clear no" in why or "deliberately" in why:
                    log.append((t, f"Deliberately did not reply to {name} (clear no; added to the suppression list)"))
                elif "automatic" in why or "out" in why:
                    log.append((t, f"Did not reply to {name} (automatic out-of-office)"))
            elif s["tool"] == "book_meeting" and res.get("status") == "refused":
                log.append((t, f"Did not book for {name}: {'; '.join(res.get('reasons', []))[:120]}"))
            elif res.get("status") in ("failed", "skipped", "aborted"):
                how = {"skipped": "skipped after retries; the rest carries on", "aborted": "aborted at once, no retry",
                       "failed": f"failed after {res.get('retries', 0)} retries"}[res["status"]]
                log.append((t, f"{s['tool']} for {name}: {how} ({res.get('error', '')[:80]})"))
    log.sort(key=lambda x: _t(x[0]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

    # disagreement score: agent's reading vs an independent second reading, per reply (oldest first)
    pts = [{"n": i + 1, "value": float(r["disagreement"]), "company": r["company"] or r["domain"],
            "agent": SHOW.get(r["label"], r["label"]), "second": SHOW.get(r.get("second_label") or "", "")}
           for i, r in enumerate(reversed([r for r in replies if r.get("disagreement") is not None]))]
    avg = round(sum(p["value"] for p in pts) / len(pts), 2) if pts else None
    worst = max(pts, key=lambda p: p["value"]) if pts else None

    # disagreement, Session 3 / slide 32: how much each draft differed from the version you sent (0 untouched, 100 rejected)
    names = {c["id"]: (c.get("name") or c["domain"]) for c in db._q("SELECT id, name, domain FROM companies")}
    eds = [e for e in reversed(db.edits(1000)) if e.get("score") is not None]
    dpts = [{"n": i + 1, "value": round(e["score"] / 100, 2), "score": e["score"], "company": names.get(e["company_id"], ""),
             "review": e.get("review") or ""} for i, e in enumerate(eds)]
    davg = round(sum(p["score"] for p in dpts) / len(dpts)) if dpts else None
    first_half = dpts[: max(1, len(dpts) // 2)] if len(dpts) >= 4 else []
    second_half = dpts[len(dpts) // 2:] if len(dpts) >= 4 else []

    # scoring alignment (slide 24): the agent's ICP decision vs your own call
    approved = set(db.kv_get("human_approved") or [])
    for f in fits:
        f["approved_by_person"] = f["domain"] in approved
    calls = db.kv_get("manual_calls") or {}
    judged = [l for l in every if l["domain"] in calls]
    agree = sum(1 for l in judged if ((l["status"] == "fit") and l["domain"] not in approved) == (calls[l["domain"]] == "fit"))
    for f in fits:
        f["your_call"] = calls.get(f["domain"], "")
    for o in others:
        o["your_call"] = calls.get(o["domain"], "")

    # outcome attribution (Session 3): which opening angle led to replies, interest and meetings
    from .outreach import PRIORITY
    attr = {}
    booked_ids = {m["company_id"] for m in db.meetings()}
    by_cid = {}
    for r in replies:
        by_cid.setdefault(r["company_id"], []).append(r["label"])
    for l in every:
        first = next((e for e in sent if e["kind"] == "first" and e["domain"] == l["domain"]), None)
        if not first:
            continue
        keys = [e["key"] for e in l["evidence"] if not e["bad"] and e["key"] in phrases and e["key"] != "b2b_software"]
        keys.sort(key=lambda k: PRIORITY.index(k) if k in PRIORITY else 99)
        angle = phrases[keys[0]] if keys else "general"
        a = attr.setdefault(angle, {"angle": angle, "sent": 0, "replied": 0, "positive": 0, "meetings": 0})
        a["sent"] += 1
        labels = by_cid.get(first["company_id"], [])
        a["replied"] += bool(labels)
        a["positive"] += any(x in ("interested", "question", "hesitant") for x in labels)
        a["meetings"] += first["company_id"] in booked_ids
    learning = out.learning()
    learned = {"rules": [{k: r.get(k) for k in ("id", "text", "active", "count", "source")} for r in learning["rules"]],
               "phrases": learning["phrases"], "own": list(learning["own_phrases"]), "repeats": learning["repeats"],
               "attribution": sorted(attr.values(), key=lambda a: -a["sent"])}

    from .replies import follow_ups_due
    fups = [{"company": f["company"].get("name") or f["company"]["domain"], "domain": f["company"]["domain"], "state": f["state"], "text": f["text"]}
            for f in follow_ups_due(db, out.cfg, out._today())]
    crm = [{"company": c["company"] or c["domain"], "action": c["action"], "note": c["note"], "time": _hms(c["created_at"]),
            "date": (_t(c["created_at"]) or datetime.now(timezone.utc)).astimezone(IST).strftime("%d %b")} for c in db.crm_log()[:40]]

    p = pipe.snapshot()
    return {
        "student": os.environ.get("STUDENT_NAME") or out.cfg["sender"]["name"],
        "sending_as": g.get("email") or "", "connected": g["connected"], "google_ready": g["client_file"],
        "recipient": recipient(), "dry_run": recipient() != DEMO_RECIPIENT, "ai": provider(out.keys),
        "agent_on": agent.enabled() if agent else False, "last_check": db.kv_get("agent_last_check"),
        "run": {"running": p["running"], "stage": p["stage"], "current": p["current"], "done": p["done"], "total": p["total"], "error": p["error"]},
        "fits": fits, "others": others, "drafts": drafts, "evals": db.kv_get("evals_last"), "evals_history": db.kv_get("evals_history") or [],
        "draft_dis": {"avg": davg, "points": dpts,
                      "trend": [round(sum(p["score"] for p in first_half) / len(first_half)), round(sum(p["score"] for p in second_half) / len(second_half))] if first_half else None},
        "alignment": {"agree": agree, "total": len(judged)}, "suppressed": len(db.suppression_list()),
        "learned": learned, "follow_ups": fups, "crm": crm, "auto_run": db.kv_get("auto_run"), "daily_on": os.environ.get("DAILY_RUN", "on").lower() not in ("off", "0", "no"), "counters": counters, "conversations": conversations,
        "log": [{"time": _hms(a), "text": b} for a, b in log[:60]],
        "meetings": [{"company": m["company"] or m["domain"], "label": m["label"], "invite": "Sent", "link": m.get("link") or ""} for m in meetings],
        "disagreement": {"avg": avg, "points": pts, "threshold": 0.5,
                         "review": worst if worst and worst["value"] >= 0.5 else None},
        "labels": {k: v[0] for k, v in LABELS.items()},
    }
