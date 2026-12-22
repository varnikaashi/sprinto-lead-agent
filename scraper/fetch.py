"""A polite fetcher: robots.txt, 1 second between requests to the same site, 15 s timeout.

The HTTP session can be swapped for a fake one, which is how the offline tests run.
"""
from __future__ import annotations

import time
import urllib.robotparser
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

USER_AGENT = "SprintoLeadDashboard/1.0 (+outbound research; respects robots.txt)"
# Sites this tool must never scrape, whatever a page links to.
NEVER_SCRAPE = ("g2.com", "indeed.com", "wellfound.com", "angel.co", "dealroom.co")


def never_scrape(url: str) -> bool:
    h = (urlparse(url).hostname or "").lower()
    return any(h == d or h.endswith("." + d) for d in NEVER_SCRAPE)


@dataclass
class Page:
    url: str                 # the URL we asked for
    final_url: str           # after redirects
    status: int
    html: str = ""
    text: str = ""           # visible text: one line per block, spaces collapsed
    title: str = ""
    links: list = field(default_factory=list)   # [(absolute_url, link_text)]
    emails: list = field(default_factory=list)  # raw mailto targets
    kind: str = "home"
    ok: bool = True
    note: str = ""


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def domain_of(url_or_domain: str) -> str:
    """'https://www.Example.com/x' -> 'example.com'."""
    s = url_or_domain.strip()
    if "://" not in s:
        s = "https://" + s
    h = host_of(s)
    return h[4:] if h.startswith("www.") else h


BLOCKS = ["p", "div", "section", "article", "main", "aside", "header", "footer", "nav", "ul", "ol", "li", "table", "tr",
          "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "br", "hr", "form", "label", "button", "dd", "dt", "blockquote", "pre"]


def html_to_page(url: str, final_url: str, status: int, html: str, kind: str = "home") -> Page:
    soup = BeautifulSoup(html or "", "html.parser")
    links, mails = [], []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            mails.append(href[7:].split("?")[0].strip())
            continue
        if href.startswith(("#", "javascript:", "tel:")):
            continue
        links.append((urljoin(final_url, href), " ".join(a.get_text(" ", strip=True).split())))
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for t in soup(["head", "script", "style", "noscript", "svg", "template", "iframe"]):
        t.decompose()
    for t in soup.find_all(BLOCKS):          # keep block boundaries so quotes don't run into the menu
        t.insert_before("\n")
        t.insert_after("\n")
    lines = (" ".join(line.split()) for line in soup.get_text(" ").split("\n"))
    text = "\n".join(line for line in lines if line)
    return Page(url=url, final_url=final_url, status=status, html=html, text=text, title=title,
                links=links, emails=mails, kind=kind)


class Fetcher:
    def __init__(self, session=None, min_interval: float = 1.0, timeout: float = 15.0, sleep=time.sleep, clock=time.monotonic):
        self.session = session or requests.Session()
        self.min_interval = min_interval
        self.timeout = timeout
        self.sleep = sleep
        self.clock = clock
        self._last = {}
        self._robots = {}

    def _wait(self, host: str):
        last = self._last.get(host)
        if last is not None:
            gap = self.clock() - last
            if gap < self.min_interval:
                self.sleep(self.min_interval - gap)
        self._last[host] = self.clock()

    def _get(self, url: str, accept_json: bool = False):
        self._wait(host_of(url))
        headers = {"User-Agent": USER_AGENT,
                   "Accept": "application/json" if accept_json else "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"}
        return self.session.get(url, headers=headers, timeout=self.timeout, allow_redirects=True)

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        rp = self._robots.get(base)
        if rp is None:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = self._get(base + "/robots.txt")
                if r.status_code >= 400:
                    rp.parse([])            # no robots.txt: everything allowed
                else:
                    rp.parse(r.text.splitlines())
            except Exception:
                rp.parse([])
            self._robots[base] = rp
        return rp.can_fetch(USER_AGENT, url)

    def page(self, url: str, kind: str = "home") -> Page:
        if never_scrape(url):
            return Page(url, url, 0, kind=kind, ok=False, note="this site is never scraped")
        if not self.allowed(url):
            return Page(url, url, 0, kind=kind, ok=False, note="blocked by robots.txt")
        try:
            r = self._get(url)
        except Exception as e:  # network error, timeout, bad TLS
            return Page(url, url, 0, kind=kind, ok=False, note=f"could not open ({type(e).__name__})")
        ctype = (r.headers.get("Content-Type") or "text/html").lower()
        if r.status_code >= 400:
            return Page(url, r.url or url, r.status_code, kind=kind, ok=False, note=f"HTTP {r.status_code}")
        if "html" not in ctype and "xml" not in ctype:
            return Page(url, r.url or url, r.status_code, kind=kind, ok=False, note="not a web page")
        return html_to_page(url, r.url or url, r.status_code, r.text, kind)

    def json(self, url: str, headers: dict | None = None, params: dict | None = None):
        """GET JSON (job-board APIs, Hunter). Returns None on any failure."""
        if never_scrape(url):
            return None
        self._wait(host_of(url))
        h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        h.update(headers or {})
        try:
            r = self.session.get(url, headers=h, params=params, timeout=self.timeout)
            if r.status_code >= 400:
                return None
            return r.json()
        except Exception:
            return None

    def raw(self, url: str):
        """GET any text (RSS feeds). Returns (status, text) or (0, '')."""
        try:
            r = self._get(url)
            return r.status_code, r.text
        except Exception:
            return 0, ""
