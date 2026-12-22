"""Runs the whole flow for a list of websites or this week's funding news, reporting progress as it goes."""
from __future__ import annotations

import threading

from .config import EvidenceMap, Keys, load_map
from .contacts import find_contact, size_check
from .db import DB
from .extract import site_emails
from .llm import make_ask
from .fetch import Fetcher, domain_of
from .loop import CompanyLoop
from .qualify import FIT, why
from .sources import NewsItem, find_website, label_headlines, read_news


class Pipeline:
    def __init__(self, db: DB, em: EvidenceMap | None = None, keys: Keys | None = None, fetcher: Fetcher | None = None, ask=None):
        self.db = db
        self.em = em or load_map()
        self.keys = keys or Keys.from_env()
        self.fetcher = fetcher or Fetcher()
        self._ask = ask            # tests can inject a fake model
        self.lock = threading.Lock()
        self.on_fit = None            # called with the domain of each good fit (the server drafts the email)
        self.state = {"running": False, "stage": "", "current": "", "done": 0, "total": 0, "results": [], "error": ""}

    # ------------------------------------------------------------ helpers
    def ask_fn(self, ai: bool):
        if not ai:
            return None
        if self._ask:
            return self._ask
        if self.keys.gemini or self.keys.deepseek:
            return make_ask(self.keys)
        return None

    def _set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def snapshot(self) -> dict:
        with self.lock:
            s = dict(self.state)
            s["results"] = list(self.state["results"])
            return s

    def try_start(self) -> bool:
        with self.lock:
            if self.state["running"]:
                return False
            self.state.update(running=True, stage="Starting", current="", done=0, total=0, results=[], error="")
            return True

    # ------------------------------------------------------------ steps
    def _candidates_from_news(self, ask, limit: int):
        s1 = self.em.stage1
        self._set(stage="Reading this week's funding news")
        items = read_news(self.em, self.fetcher)
        label_headlines(items, ask)
        allowed = s1["funding_rounds_allowed"]
        picked, seen = [], set()
        stats = {"named": 0, "tried": 0, "recent": 0}
        self._news_stats = stats
        for it in items:
            if not it.name or it.round not in allowed:
                continue
            stats["named"] += 1
            key = it.name.lower()
            if key in seen or self.db.recently_checked(name=it.name, days=int(s1["dedupe_window_days"])):
                continue
            seen.add(key)
            self._set(stage="Finding company websites", current=it.name)
            stats["tried"] += 1
            if stats["tried"] > limit * 3:
                break                                 # don't spend forever guessing websites
            find_website(self.fetcher, it, self.keys.hunter)
            if not it.website or self.db.recently_checked(domain=it.website, days=int(s1["dedupe_window_days"])):
                continue
            picked.append(it)
            if len(picked) >= limit:
                break
        return picked

    def check_one(self, run_id: int, website: str, ask, news: NewsItem | None = None):
        loop = CompanyLoop(self.em, self.fetcher, ask)
        res = loop.run(website, name=news.name if news else "", funding_round=news.round if news else None)
        d = res.decision
        contact, others = None, []
        emails = site_emails(res.pages, res.domain)
        size_note = ""
        if d.outcome == FIT:
            self._set(stage="Finding who to email")
            contact, others, headcount = find_contact(self.em, self.fetcher, self.keys.hunter, res.domain, emails)
            verdict, size_note = size_check(self.em.raw, headcount)
            if verdict == "reject":
                d.outcome, d.reason_key = "not_fit", "wrong_size"
                contact, others = None, []
        reason = why(self.em, d) if d.reason_key != "wrong_size" else size_note
        if size_note and d.outcome == FIT and not size_note.startswith("Size unknown"):
            reason = reason.rstrip() + " " + size_note
        self.db.save(run_id, res, d.outcome, reason, contact, others, news, note=(news.note if news else ""),
                     bad_keys=set(self.em.disqualifiers))
        return {"domain": res.domain, "status": d.outcome, "reason": reason, "email": contact.email if contact else ""}

    # ------------------------------------------------------------ whole run
    def run(self, sites=None, news: bool = False, limit: int = 10, ai: bool = True) -> int:
        """Blocking. Call try_start() first when running from the server."""
        with self.lock:
            self.state["running"] = True
        ask = self.ask_fn(ai)
        run_id = self.db.start_run("news" if news and not sites else "sites")
        status = "done"
        try:
            limit = max(1, min(int(limit or 10), 50))
            if sites:
                seen, jobs = set(), []
                for s in sites:
                    d = domain_of(s)
                    if d and "." in d and d not in seen:
                        seen.add(d)
                        jobs.append((s if "://" in s else d, None))
                jobs = jobs[:limit]
            else:   # take extra candidates, so the run can keep going until enough companies fit
                jobs = [(it.website, it) for it in self._candidates_from_news(ask, min(limit * 2, 25))]
                if not jobs:
                    from .sources import LAST_READ
                    st = getattr(self, "_news_stats", {})
                    self._set(error=(f"Funding news found no new companies to check: {LAST_READ.get('feeds_ok', 0)} of "
                                     f"{LAST_READ.get('feeds', 0)} news feeds answered, {LAST_READ.get('headlines', 0)} headlines this week, "
                                     f"{st.get('named', 0)} named a Series A–C company, websites found for none"
                                     + (f" (problems: {'; '.join(LAST_READ.get('errors', [])[:3])})" if LAST_READ.get("errors") else "")
                                     + ". Use '+ Find companies → Check these websites' instead."))
            min_fits = int(self.em.stage1.get("min_fits", 3)) if not sites else 0
            fits = 0
            self._set(total=min(len(jobs), limit) if not sites else len(jobs))
            for i, (site, item) in enumerate(jobs):
                if i >= limit and fits >= min_fits:
                    break                     # checked the shortlist and kept enough good fits
                if i >= limit:
                    self._set(total=i + 1)    # fewer than min_fits so far: check one more candidate
                self._set(stage="Checking websites", current=domain_of(site), done=i)
                try:
                    r = self.check_one(run_id, site, ask, item)
                except Exception as e:  # one bad site must not stop the run
                    r = {"domain": domain_of(site), "status": "error", "reason": f"Something went wrong ({type(e).__name__}).", "email": ""}
                if r["status"] == "fit":
                    fits += 1
                    if self.on_fit:
                        try:
                            self._set(stage="Drafting the email")
                            self.on_fit(r["domain"])
                        except Exception as e:     # a draft can be written later from the dashboard
                            r["reason"] += f" (No draft yet: {e})"
                with self.lock:
                    self.state["results"].append(r)
                    self.state["done"] = i + 1
            return run_id
        except Exception as e:
            status = "failed"
            self._set(error=f"{type(e).__name__}: {e}")
            raise
        finally:
            self.db.finish_run(run_id, status, self.snapshot()["done"])
            self._set(running=False, stage="Finished", current="")
