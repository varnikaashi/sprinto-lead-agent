"""Finds who to email: Hunter.io domain search ranked by the POC hierarchy, else an email printed on the site."""
from __future__ import annotations

from dataclasses import dataclass

from .config import EvidenceMap
from .fetch import Fetcher

HUNTER_SEARCH = "https://api.hunter.io/v2/domain-search"
DEPARTMENTS = "executive,it,legal,management"


@dataclass
class Contact:
    email: str
    name: str = ""
    title: str = ""
    source: str = "hunter"         # "hunter" or "website"
    confidence: int | None = None  # Hunter's 0-100
    verification: str = ""         # Hunter's verification status, e.g. "valid", "accept_all", "unknown"
    level: int = 99                # POC hierarchy level, 99 = no match


def poc_level(em: EvidenceMap, title: str) -> int:
    t = title or ""
    for level, _label, pats in em.poc_levels:
        if any(rx.search(t) for rx in pats):
            return level
    return 99


def hunter_people(fetcher: Fetcher, key: str, domain: str) -> tuple[list[Contact], str]:
    """People Hunter knows at this domain, and the company headcount band it reports (e.g. "11-50")."""
    if not key:
        return [], ""
    out, headcount = [], ""
    for params in ({"domain": domain, "department": DEPARTMENTS, "limit": 50}, {"domain": domain, "limit": 50}):
        data = ((fetcher.json(HUNTER_SEARCH, headers={"X-API-KEY": key}, params=params) or {}).get("data") or {})
        headcount = headcount or str(data.get("headcount") or "")
        for e in data.get("emails") or []:
            if not e.get("value"):
                continue
            name = " ".join(x for x in [e.get("first_name"), e.get("last_name")] if x)
            ver = (e.get("verification") or {}).get("status") or ""
            out.append(Contact(email=e["value"].lower(), name=name, title=e.get("position") or "",
                               confidence=e.get("confidence"), verification=ver))
        if out:
            break
    return out, headcount


def hunter_company_domain(fetcher: Fetcher, key: str, company: str) -> str:
    if not key or not company:
        return ""
    data = fetcher.json(HUNTER_SEARCH, headers={"X-API-KEY": key}, params={"company": company, "limit": 1})
    return (((data or {}).get("data") or {}).get("domain") or "").lower()


def is_early_stage(em: EvidenceMap, headcount: str) -> bool:
    """'1-10' / '11-50' -> True when the top of the band is at or under the early-stage limit."""
    import re
    nums = [int(n) for n in re.findall(r"\d+", headcount or "")]
    return bool(nums) and max(nums) <= int(em.poc_rules.get("early_stage_max_people", 50))


def choose(em: EvidenceMap, people: list[Contact], site_emails: list[str], headcount: str = "") -> tuple[Contact | None, list[str]]:
    """Rubric 3: the best person on the ladder, then Hunter's confidence. Small companies skip the security
    titles and go to the CTO or founder. Nobody on the ladder: never a junior person; use a company email
    printed on the site if there is one, else nobody (a human picks)."""
    for p in people:
        p.level = poc_level(em, p.title)
    order = em.poc_rules.get("early_stage_order", [3, 4, 1, 2]) if is_early_stage(em, headcount) else [1, 2, 3, 4]
    rank = {lvl: i for i, lvl in enumerate(order)}
    ladder = sorted((p for p in people if p.level < 99), key=lambda p: (rank.get(p.level, 99), -(p.confidence or 0)))
    chosen = ladder[0] if ladder else (Contact(email=site_emails[0], source="website") if site_emails else None)
    others = [e for e in site_emails if not chosen or e != chosen.email]
    return chosen, others


def find_contact(em: EvidenceMap, fetcher: Fetcher, hunter_key: str, domain: str, site_emails: list[str]):
    """(chosen contact, other emails, headcount band as Hunter reports it)."""
    people, headcount = hunter_people(fetcher, hunter_key, domain)
    chosen, others = choose(em, people, site_emails, headcount)
    return chosen, others, headcount


def size_check(raw: dict, headcount: str) -> tuple[str, str]:
    """('ok' | 'soft' | 'reject' | 'unknown', note). headcount is a number or a band like '51-200' or '201-500'.
    A band counts as inside when it overlaps the range; a soft-zone overlap is accepted with a note."""
    import re
    nums = [int(n) for n in re.findall(r"\d+", str(headcount or ""))]
    cfg = (raw or {}).get("size") or {}
    lo, hi = (cfg.get("band") or [50, 200])
    slo, shi = (cfg.get("soft") or [35, 260])
    if not nums:
        return "unknown", "Size unknown: not used against the company."
    a, b = min(nums), max(nums)
    if b >= lo and a <= hi:
        return "ok", f"Size {headcount} people: inside the {lo}-{hi} band."
    if b >= slo and a <= shi:
        return "soft", f"Size {headcount} people: just outside {lo}-{hi}, close enough to keep (soft edge)."
    return "reject", f"Size {headcount} people: far outside the {lo}-{hi} band."
