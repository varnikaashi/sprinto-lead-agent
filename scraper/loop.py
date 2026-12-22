"""The per-company scraping loop.

homepage -> extract evidence -> qualify -> if more proof is needed, fetch the next most useful page
(one that could show a still-missing signal) -> repeat, at most `max_extra_pages` extra pages.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from .config import EvidenceMap
from .extract import extract
from .fetch import Fetcher, Page, domain_of, host_of
from .qualify import CHECK, FIT, MORE, NOT_FIT, Decision, qualify


@dataclass
class CompanyResult:
    domain: str
    website: str
    name: str = ""
    decision: Decision | None = None
    found: dict = field(default_factory=dict)
    pages: list = field(default_factory=list)       # Page objects, in the order read
    attempts: list = field(default_factory=list)    # [(kind, url, ok, note)] including misses
    iterations: list = field(default_factory=list)  # [(iteration, outcome, score, signals, note)]
    method: str = "rules"


def _same(a: str, b: str) -> bool:
    return re.sub(r"\W+", "", a.lower()) == re.sub(r"\W+", "", b.lower())


def _is_home(url: str) -> bool:
    return urlparse(url).path.strip("/") == ""


class CompanyLoop:
    def __init__(self, em: EvidenceMap, fetcher: Fetcher, ask=None):
        self.em, self.f, self.ask = em, fetcher, ask
        L = em.loop
        self.priority = L["page_priority"]
        self.link_rx = {k: [re.compile(p, re.I) for p in v] for k, v in L["link_patterns"].items()}
        self.guesses = L["path_guesses"]
        self.trust_hosts = L["trust_hosts"]
        self.boards = L.get("job_board_hosts", {})

    # ------------------------------------------------------------ link discovery
    def _board_of(self, url: str):
        h = host_of(url)
        for kind, hosts in self.boards.items():
            if any(h == x or h.endswith("." + x) for x in hosts):
                parts = [p for p in urlparse(url).path.split("/") if p]
                if parts:
                    return kind, parts[0]
        return None

    def _classify(self, url: str, text: str, site_host: str):
        h = host_of(url)
        if self._board_of(url):
            return "jobs"
        if any(t in h for t in self.trust_hosts):
            return "trust"
        if h != site_host and not h.endswith("." + domain_of(site_host)):
            return None
        hay = urlparse(url).path.lower() + " " + text.lower()
        for kind in self.priority:
            if any(rx.search(hay) for rx in self.link_rx.get(kind, [])):
                return kind
        return None

    def _candidates(self, pages, site_root: str):
        site_host = host_of(site_root)
        found = {}
        for p in pages:
            for url, text in p.links:
                k = self._classify(url, text, site_host)
                if k and url.split("#")[0].rstrip("/") != site_root.rstrip("/"):
                    found.setdefault(k, [])
                    if url not in found[k]:
                        found[k].append(url)
        return found

    def _next(self, res: CompanyResult, site_root: str):
        missing = [k for k in self.em.signals if not res.found.get(k, {}).get("present")]
        wanted = [k for k in self.priority if any(k in self.em.signals[s].look_on or (k == "jobs" and "jobboard" in self.em.signals[s].look_on) for s in missing)]
        tried_urls = {a[1] for a in res.attempts}
        tried_kinds = {a[0] for a in res.attempts if a[2]}
        links = self._candidates(res.pages, site_root)
        for kind in wanted:
            if kind in tried_kinds:
                continue
            for url in links.get(kind, []):
                if url not in tried_urls:
                    return kind, url, False
            for path in self.guesses.get(kind, []):
                url = site_root.rstrip("/") + path
                if url not in tried_urls:
                    return kind, url, True
        return None

    # ------------------------------------------------------------ job boards
    def _job_board_page(self, url: str):
        b = self._board_of(url)
        if not b:
            return None
        kind, token = b
        titles = []
        if kind == "greenhouse":
            data = self.f.json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")
            titles = [j.get("title", "") for j in (data or {}).get("jobs", [])]
            api = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
        elif kind == "lever":
            api = f"https://api.lever.co/v0/postings/{token}?mode=json"
            data = self.f.json(api)
            titles = [j.get("text", "") for j in (data or [])] if isinstance(data, list) else []
        else:
            api = f"https://api.ashbyhq.com/posting-api/job-board/{token}"
            data = self.f.json(api)
            titles = [j.get("title", "") for j in (data or {}).get("jobs", [])]
        titles = [t for t in titles if t]
        if not titles:
            return Page(url, api, 0, kind="jobboard", ok=False, note="no open roles listed")
        return Page(url, api, 200, text="\n".join(titles), title=f"{kind} job board", kind="jobboard")

    # ------------------------------------------------------------ main loop
    def run(self, website: str, name: str = "", funding_round: str | None = None) -> CompanyResult:
        if "://" not in website:
            website = "https://" + website
        site_root = f"{urlparse(website).scheme}://{urlparse(website).netloc}/"
        res = CompanyResult(domain=domain_of(website), website=site_root, name=name)
        L = self.em.loop
        home = self.f.page(site_root, "home")
        res.attempts.append(("home", site_root, home.ok, home.note))
        if not home.ok:
            res.decision = Decision(outcome=CHECK, reason_key="unreachable")
            res.iterations.append((0, CHECK, 0, [], home.note or "homepage could not be opened"))
            return res
        res.pages.append(home)
        if not res.name:
            res.name = (re.split(r"\s+[|\-–—:·]\s+|\s*\|\s*", home.title)[0].strip() or res.domain)[:60]

        extra = 0
        it = 0
        while True:
            res.found, res.method = extract(self.em, res.pages, res.name, self.ask)
            thin = len(home.text) < int(L["min_homepage_chars"]) and not any(
                len(p.text) >= int(L["min_homepage_chars"]) for p in res.pages[1:] if p.kind != "jobboard")
            nxt = self._next(res, site_root) if extra < int(L["max_extra_pages"]) else None
            d = qualify(self.em, res.found, funding_round, can_fetch_more=nxt is not None, thin=thin)
            res.iterations.append((it, d.outcome, d.score, d.signals, f"{len(res.pages)} page(s) read"))
            res.decision = d
            if d.outcome != MORE:
                return res
            kind, url, guessed = nxt
            extra += 1
            it += 1
            if self._board_of(url):
                page = self._job_board_page(url)
            else:
                page = self.f.page(url, kind)
                if page.ok and guessed and (_is_home(page.final_url) or _same(page.text, home.text)):
                    page.ok, page.note = False, "guessed page redirected home or repeated the homepage"
            if page.ok and page.kind not in ("jobboard",) and _same(page.text, home.text):
                page.ok, page.note = False, "same text as the homepage"
            res.attempts.append((kind, url, page.ok, page.note))
            if page.ok:
                res.pages.append(page)
                # a careers page that links to a public job board: read the board's API too (same step)
                if kind in ("careers", "jobs"):
                    for link, _ in page.links:
                        if self._board_of(link) and link not in {a[1] for a in res.attempts}:
                            jb = self._job_board_page(link)
                            res.attempts.append(("jobboard", link, jb.ok, jb.note))
                            if jb.ok:
                                res.pages.append(jb)
                            break
