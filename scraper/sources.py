"""Funding news -> candidate companies (name, round, website), Series A–C only."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus, urlparse

from bs4 import BeautifulSoup

from .config import EvidenceMap
from .contacts import hunter_company_domain
from .fetch import Fetcher, domain_of
from .qualify import round_key

GOOGLE_NEWS = "https://news.google.com/rss/search?q={q}+when:{d}d&hl=en-US&gl=US&ceid=US:en"
NEWS_HOSTS = ("techcrunch.com", "news.google.com", "google.com", "twitter.com", "x.com", "linkedin.com",
              "facebook.com", "crunchbase.com", "youtube.com", "wordpress.com", "wp.com", "gravatar.com",
              "bloomberg.com", "reuters.com", "forbes.com", "businesswire.com", "prnewswire.com")

HEADLINE_RX = re.compile(
    r"^(?P<name>[A-Z0-9][\w.&'’\-]*(?:\s+[A-Z0-9][\w.&'’\-]*){0,3})\s*,?\s+"
    r"(?:raises|lands|secures|closes|bags|nabs|gets|snags|scores|picks up|announces)\b"
    r".*?\bSeries\s+(?P<round>[A-H])\b", re.I)


@dataclass
class NewsItem:
    title: str
    link: str
    published: datetime | None
    body: str = ""            # description / content HTML
    name: str = ""
    round: str | None = None  # 'series_b'
    website: str = ""
    note: str = ""


def parse_rss(xml_text: str) -> list[NewsItem]:
    items = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        body = it.findtext("description") or ""
        for child in it:
            if child.tag.endswith("encoded"):
                body += " " + (child.text or "")
        pub = None
        if it.findtext("pubDate"):
            try:
                pub = parsedate_to_datetime(it.findtext("pubDate"))
            except Exception:
                pub = None
        items.append(NewsItem(title=title, link=link, published=pub, body=body))
    return items


def headline_regex(title: str):
    t = re.sub(r"\s+-\s+[^-]+$", "", title)  # drop Google News " - Publisher"
    m = HEADLINE_RX.search(t)
    if not m:
        return None, None
    return m.group("name").strip(" ,"), round_key(m.group("round"))


FEED_UA = "Mozilla/5.0 (compatible; SprintoLeadDashboard/1.0; RSS reader)"
LAST_READ: dict = {}      # what the last news read saw, shown when a run finds nothing


def read_news(em: EvidenceMap, fetcher: Fetcher, now: datetime | None = None) -> list[NewsItem]:
    s1 = em.stage1
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=int(s1["news_days"]))
    urls = list(s1.get("rss_feeds", [])) + [GOOGLE_NEWS.format(q=quote_plus(q), d=s1["news_days"]) for q in s1.get("google_news_queries", [])]
    items, seen = [], set()
    LAST_READ.clear()
    LAST_READ.update(feeds_ok=0, feeds=len(urls), headlines=0, errors=[])
    for u in urls:
        status, text = fetcher.raw(u)
        if status != 200:                      # some feeds refuse unknown agents: try once as a feed reader
            try:
                r = fetcher.session.get(u, headers={"User-Agent": FEED_UA, "Accept": "application/rss+xml, application/xml, text/xml"}, timeout=20)
                status, text = r.status_code, r.text
            except Exception as e:
                status, text = 0, ""
                LAST_READ["errors"].append(f"{urlparse(u).netloc}: {type(e).__name__}")
        if status != 200:
            LAST_READ["errors"].append(f"{urlparse(u).netloc}: HTTP {status}")
            continue
        LAST_READ["feeds_ok"] += 1
        for it in parse_rss(text):
            if it.published and it.published < since:
                continue
            k = it.title.lower()
            if k not in seen:
                seen.add(k)
                items.append(it)
    LAST_READ["headlines"] = len(items)
    return items


def label_headlines(items: list[NewsItem], ask=None) -> None:
    """Fill name + round on each item. Gemini if available (in batches), and the headline pattern for anything
    the AI left blank, so a bad AI answer never empties the run."""
    if ask and items:
        for start in range(0, len(items), 40):
            batch = items[start:start + 40]
            try:
                prompt = ("For each funding headline, give the company that raised money and its round. "
                          'Reply JSON: {"items": [{"i": 0, "company": "...", "round": "Series B" or null}]}. '
                          "Use null if the headline is not one company raising a round.\n\n"
                          + "\n".join(f"{i}. {it.title}" for i, it in enumerate(batch)))
                data = ask(prompt) or {}
                for row in data.get("items", []) or []:
                    i = int(row.get("i", -1))
                    if 0 <= i < len(batch) and row.get("company"):
                        batch[i].name = str(row["company"]).strip()
                        batch[i].round = round_key(row.get("round"))
            except Exception:
                pass
    for it in items:
        if not it.name or not it.round:
            name, rnd = headline_regex(it.title)
            if name and rnd:
                it.name, it.round = name, rnd


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def name_on_page(fetcher: Fetcher, url: str, name: str):
    page = fetcher.page(url, "home")
    if not page.ok:
        return None
    hay = (page.title + " " + page.text[:5000]).lower()
    return page if (name.lower() in hay or _slug(name) in _slug(hay)) else None


def find_website(fetcher: Fetcher, item: NewsItem, hunter_key: str = "") -> None:
    """News links -> Hunter company lookup -> name.com/.io/.ai/.co, each confirmed on the homepage."""
    slug = _slug(item.name)
    if not slug:
        return
    links = [a["href"] for a in BeautifulSoup(item.body or "", "html.parser").find_all("a", href=True)]
    for href in links:
        d = domain_of(href)
        if d and not any(d == h or d.endswith("." + h) for h in NEWS_HOSTS) and slug[:5] in _slug(d):
            if name_on_page(fetcher, f"https://{d}/", item.name):
                item.website = d
                return
    d = hunter_company_domain(fetcher, hunter_key, item.name)
    if d and name_on_page(fetcher, f"https://{d}/", item.name):
        item.website = d
        return
    for tld in (".com", ".io", ".ai", ".co"):
        d = slug + tld
        if name_on_page(fetcher, f"https://{d}/", item.name):
            item.website = d
            item.note = "Website guessed from the company name — check this is the right company."
            return
