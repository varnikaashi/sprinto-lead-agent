"""Turns fetched pages into evidence: {key: {present, quote, url}} for every signal and disqualifier.

Two extractors produce the same structure:
  * Gemini (when GEMINI_API_KEY is set): JSON output, temperature 0.1.
  * Keyword rules from the Evidence Map (always available).
Every quote is then VERIFIED against the text of the page it claims to come from; quotes that
are not found there are thrown away.
"""
from __future__ import annotations

import json
import re

import requests

from .config import EvidenceMap

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
PAGE_CHARS_FOR_AI = 12000


# ---------------------------------------------------------------- quote checking
_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'",
                         "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"',
                         "\u2013": "-", "\u2014": "-", "\u00a0": " "})


def norm(s: str) -> str:
    s = (s or "").translate(_QUOTES).lower()
    s = re.sub(r"\s+", " ", s).strip()
    return s.strip(" .\"'")


def quote_on_page(quote: str, page_text: str) -> bool:
    q = norm(quote)
    return len(q) >= 3 and q in norm(page_text)


def verify(found: dict, pages: list) -> dict:
    """Keep a 'present' finding only if its quote really appears on the page it names."""
    by_url = {}
    for p in pages:
        by_url[p.url] = p.text
        by_url[p.final_url] = p.text
    out = {}
    for key, f in found.items():
        f = dict(f or {})
        quote, url = f.get("quote") or "", f.get("url") or ""
        ok = bool(f.get("present")) and quote and url in by_url and quote_on_page(quote, by_url[url])
        if f.get("present") and not ok:
            f = {"present": False, "quote": "", "url": "", "rejected": quote}
        out[key] = {"present": bool(ok), "quote": quote if ok else "", "url": url if ok else "",
                    **({"rejected": f["rejected"]} if f.get("rejected") else {})}
    return out


# ---------------------------------------------------------------- keyword extractor
def _sentence_around(text: str, start: int, end: int, limit: int = 220) -> str:
    lo = max(0, start - limit // 2)
    hi = min(len(text), end + limit // 2)
    for i in range(start - 1, lo - 1, -1):
        if text[i] in ".!?|\n" and i < start:
            lo = i + 1
            break
    for i in range(end, hi):
        if text[i] in ".!?|\n":
            hi = i + 1
            break
    return text[lo:hi].strip()


def keyword_extract(em: EvidenceMap, pages: list) -> dict:
    found = {}
    for rule in em.rules():
        hit = {"present": False, "quote": "", "url": ""}
        # look on the most relevant page kinds first (look_on is listed best first)
        for p in sorted(pages, key=lambda p: rule.look_on.index(p.kind) if p.kind in rule.look_on else 99):
            if not p.ok or p.kind not in rule.look_on:
                continue
            for rx in rule.patterns:
                m = rx.search(p.text)
                if m:
                    hit = {"present": True, "quote": _sentence_around(p.text, m.start(), m.end()), "url": p.url}
                    break
            if hit["present"]:
                break
        found[rule.key] = hit
    return found


# ---------------------------------------------------------------- Gemini extractor
def _prompt(em: EvidenceMap, pages: list, company: str) -> str:
    lines = [
        f"You are checking whether the company '{company}' could need compliance automation software.",
        "Read the web pages below. For EACH key, decide if the pages show it.",
        "If present, copy an EXACT quote (one sentence or phrase, under 30 words) from the page text and give that page's URL.",
        "Never paraphrase or invent a quote. If you are not sure, set present to false.",
        "",
        "Keys (signals are good, disqualifiers are bad):",
    ]
    for r in em.rules():
        lines.append(f"- {r.key} ({'disqualifier' if r.bad else 'signal'}): {r.description} Look on: {', '.join(r.look_on)} pages.")
    lines += ["", 'Reply with JSON only: {"<key>": {"present": true|false, "quote": "...", "url": "..."}, ...} with every key.', ""]
    for p in pages:
        if p.ok:
            lines.append(f"=== PAGE kind={p.kind} url={p.url}\n{p.text[:PAGE_CHARS_FOR_AI]}\n")
    return "\n".join(lines)


from .llm import gemini_json  # noqa: E402,F401  (kept for older imports)


def ai_extract(em: EvidenceMap, pages: list, company: str, ask) -> dict:
    """`ask(prompt) -> dict` calls the model; kept separate so tests can fake it."""
    raw = ask(_prompt(em, pages, company)) or {}
    found = {}
    for r in em.rules():
        f = raw.get(r.key) or {}
        found[r.key] = {"present": bool(f.get("present")), "quote": str(f.get("quote") or ""), "url": str(f.get("url") or "")}
    return found


def extract(em: EvidenceMap, pages: list, company: str = "", ask=None) -> tuple[dict, str]:
    """Returns (verified findings, method). Falls back to keyword rules if the AI call fails."""
    if ask:
        try:
            return verify(ai_extract(em, pages, company, ask), pages), "ai"
        except Exception:
            pass
    return verify(keyword_extract(em, pages), pages), "rules"


# ---------------------------------------------------------------- emails printed on the site
EMAIL_RX = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
JUNK_TLDS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".ico", ".css", ".js")
JUNK_PARTS = ("@2x", "@3x", "example.com", "sentry", "wixpress", "noreply", "no-reply", "donotreply", "yourdomain", "domain.com", "email.com")
EMAIL_RANK = ["security", "compliance", "privacy", "trust", "legal", "dpo", "gdpr", "founders", "hello", "contact", "info", "sales", "team", "support"]


def site_emails(pages: list, domain: str = "") -> list:
    seen = []
    for p in pages:
        if not p.ok:
            continue
        for e in list(p.emails) + EMAIL_RX.findall(p.text):
            e = e.strip().strip(".,;:()<>[]").lower()
            if not EMAIL_RX.fullmatch(e) or e.endswith(JUNK_TLDS) or any(j in e for j in JUNK_PARTS):
                continue
            if e not in seen:
                seen.append(e)

    def rank(e):
        local, _, dom = e.partition("@")
        own = 0 if (domain and (dom == domain or dom.endswith("." + domain))) else 1
        r = next((i for i, w in enumerate(EMAIL_RANK) if local.startswith(w)), len(EMAIL_RANK))
        return (own, r, e)

    return sorted(seen, key=rank)
