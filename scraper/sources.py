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


def read_news(em: EvidenceMap, fetcher: Fetcher, now: datetime | None = None) -> list[NewsItem]:
    s1 = em.stage1
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=int(s1["news_days"]))
    urls = list(s1.get("rss_feeds", [])) + [GOOGLE_NEWS.format(q=quote_plus(q), d=s1["news_days"]) for q in s1.get("google_news_queries", [])]
    items, seen = [], set()
    for u in urls:
        status, text = fetcher.raw(u)
        if status != 200:
            continue
        for it in parse_rss(text):
            if it.published and it.published < since:
                continue
            k = it.title.lower()
            if k not in seen:
                seen.add(k)
                items.append(it)
    return items


def label_headlines(items: list[NewsItem], ask=None) -> None:
    """Fill name + round on each item. Gemini if available, otherwise the headline regex."""
    if ask and items:
        try:
            prompt = ("For each funding headline, give the company that raised money and its round. "
                      'Reply JSON: {"items": [{"i": 0, "company": "...", "round": "Series B" or null}]}. '
                      "Use null if the headline is not one company raising a round.\n\n"
                      + "\n".join(f"{i}. {it.title}" for i, it in enumerate(items)))
            data = ask(prompt) or {}
            for row in data.get("items", []):
                i = int(row.get("i", -1))
                if 0 <= i < len(items) and row.get("company"):
                    items[i].name = str(row["company"]).strip()
                    items[i].round = round_key(row.get("round"))
            return
        except Exception:
            pass
    for it in items:
        it.name, it.round = headline_regex(it.title)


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
