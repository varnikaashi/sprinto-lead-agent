"""Offline tests. Run: python -m unittest discover -s tests -v"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fakes import FakeSession, Resp, hunter, person, site  # noqa: E402

from scraper.config import Keys, load_map  # noqa: E402
from scraper.contacts import Contact, choose, poc_level  # noqa: E402
from scraper.db import DB  # noqa: E402
from scraper.extract import extract, site_emails, verify  # noqa: E402
from scraper.fetch import Fetcher, html_to_page  # noqa: E402
from scraper.loop import CompanyLoop  # noqa: E402
from scraper.pipeline import Pipeline  # noqa: E402
from scraper.qualify import qualify, why  # noqa: E402
from scraper.run import read_sites, write_outputs  # noqa: E402
from scraper.sources import headline_regex  # noqa: E402

EM = load_map()


def fetcher(routes):
    return Fetcher(FakeSession(routes), min_interval=0, sleep=lambda s: None)


class LoopTests(unittest.TestCase):
    def test_fit_site_loops_from_homepage_to_trust_page(self):
        res = CompanyLoop(EM, fetcher(site("fitco", "fitco.example"))).run("fitco.example")
        self.assertEqual(res.decision.outcome, "fit")
        self.assertEqual([p.kind for p in res.pages], ["home", "trust"])
        self.assertEqual(res.found["active_compliance_intent"]["url"], "https://fitco.example/trust")
        self.assertIn("SOC 2 Type II audit is in progress", res.found["active_compliance_intent"]["quote"])
        self.assertEqual(res.iterations[0][1], "need_more")      # homepage alone: 50/100, not enough
        self.assertEqual(res.decision.score, 75)
        self.assertEqual(why(EM, res.decision),
                         "It sells software to businesses, sells to large companies, is working on its security certification, "
                         "talks about SOC 2, ISO or GDPR but isn't certified yet, is built in the cloud. Score 75/100.")

    def test_already_certified_is_dropped_at_once(self):
        routes = site("fitco", "fitco.example")
        from fakes import Resp as R
        routes["https://fitco.example/"] = R(200, "<h1>Analytics platform for engineering teams</h1><p>" + "Book a demo. " * 40 +
                                             "</p><p>We are SOC 2 Type II certified and audited every year.</p>")
        res = CompanyLoop(EM, fetcher(routes)).run("fitco.example")
        self.assertEqual((res.decision.outcome, res.decision.reason_key), ("not_fit", "already_certified"))
        self.assertEqual(len(res.pages), 1)                       # short-circuit: nothing more is read

    def test_javascript_only_site_is_flagged_for_a_human(self):
        f = fetcher(site("jsonly", "jsonly.example"))
        res = CompanyLoop(EM, f).run("https://jsonly.example")
        self.assertEqual(res.decision.outcome, "check")
        self.assertEqual(res.decision.reason_key, "thin_site")
        self.assertEqual(why(EM, res.decision), "Its website shows too little text to judge.")
        self.assertLessEqual(len(res.attempts), 1 + EM.loop["max_extra_pages"])

    def test_public_company_is_dropped_without_reading_more(self):
        res = CompanyLoop(EM, fetcher(site("bigcorp", "bigcorp.example"))).run("bigcorp.example")
        self.assertEqual(res.decision.outcome, "not_fit")
        self.assertEqual(res.decision.reason_key, "too_large")
        self.assertEqual(why(EM, res.decision), "Too big: a public or late-stage company.")
        self.assertEqual(len(res.pages), 1)

    def test_careers_page_reads_public_greenhouse_board(self):
        routes = site("hireco", "hireco.example")
        routes["https://boards-api.greenhouse.io/v1/boards/hireco/jobs"] = Resp(
            200, json.dumps({"jobs": [{"title": "Senior Security Engineer"}, {"title": "Enterprise Account Executive"}]}),
            ctype="application/json")
        res = CompanyLoop(EM, fetcher(routes)).run("hireco.example")
        self.assertEqual(res.decision.outcome, "fit")
        self.assertIn("jobboard", [p.kind for p in res.pages])
        self.assertTrue(res.found["enterprise_buyer_pressure"]["present"])
        self.assertEqual(res.found["enterprise_buyer_pressure"]["quote"], "Enterprise Account Executive")

    def test_guessed_page_that_redirects_home_is_not_found(self):
        routes = site("fitco", "fitco.example")
        home = routes["https://fitco.example/"]
        routes.pop("https://fitco.example/trust")
        routes["https://fitco.example/security"] = Resp(200, home.text, "https://fitco.example/")
        res = CompanyLoop(EM, fetcher(routes)).run("fitco.example")
        sec = [a for a in res.attempts if a[0] == "security"]
        self.assertTrue(sec and sec[0][2] is False)


class EvidenceTests(unittest.TestCase):
    def test_invented_quote_is_rejected(self):
        page = html_to_page("https://fitco.example/trust", "https://fitco.example/trust", 200,
                            (Path(__file__).parent / "fixtures/fitco/trust.html").read_text())
        page.kind = "trust"

        def fake_model(prompt):
            return {"active_compliance_intent": {"present": True, "quote": "We have been SOC 2 Type II certified since 2019.",
                                       "url": "https://fitco.example/trust"},
                    "certification_gap": {"present": True, "quote": "Our SOC 2 Type II audit is in progress",
                                   "url": "https://fitco.example/trust"}}
        found, method = extract(EM, [page], "FitCo", fake_model)
        self.assertEqual(method, "ai")
        self.assertFalse(found["active_compliance_intent"]["present"])
        self.assertEqual(found["active_compliance_intent"]["rejected"], "We have been SOC 2 Type II certified since 2019.")
        self.assertTrue(found["certification_gap"]["present"])

    def test_quote_check_ignores_case_spaces_and_curly_quotes(self):
        page = html_to_page("https://x.example/", "https://x.example/", 200, "<p>We’re   working towards SOC 2.</p>")
        out = verify({"active_compliance_intent": {"present": True, "quote": "we're working towards soc 2", "url": "https://x.example/"}}, [page])
        self.assertTrue(out["active_compliance_intent"]["present"])

    def test_quote_from_another_page_is_rejected(self):
        page = html_to_page("https://x.example/", "https://x.example/", 200, "<p>We are working towards SOC 2.</p>")
        out = verify({"active_compliance_intent": {"present": True, "quote": "We are working towards SOC 2", "url": "https://x.example/trust"}}, [page])
        self.assertFalse(out["active_compliance_intent"]["present"])

    def test_wrong_funding_stage_is_dropped(self):
        found = {k: {"present": True} for k in ("b2b_software", "active_compliance_intent", "enterprise_buyer_pressure", "certification_gap")}
        self.assertEqual(qualify(EM, found, "Seed").reason_key, "wrong_stage")
        self.assertEqual(qualify(EM, found, "Series E").reason_key, "too_large")
        self.assertEqual(qualify(EM, found, "Series B").outcome, "fit")


class ContactTests(unittest.TestCase):
    def test_poc_hierarchy_uses_word_boundaries(self):
        self.assertEqual(poc_level(EM, "CISO"), 1)
        self.assertEqual(poc_level(EM, "Head of Security"), 1)
        self.assertEqual(poc_level(EM, "Head of IT"), 2)
        self.assertEqual(poc_level(EM, "Director of Infrastructure"), 2)
        self.assertEqual(poc_level(EM, "VP, Engineering"), 3)
        self.assertEqual(poc_level(EM, "Chief Technology Officer"), 3)
        self.assertEqual(poc_level(EM, "Co-founder & CEO"), 4)
        self.assertEqual(poc_level(EM, "Director of Marketing"), 99)   # "Director" must not match CTO
        self.assertEqual(poc_level(EM, "Sales Director"), 99)

    def test_security_lead_beats_more_confident_ceo(self):
        people = [Contact("ceo@x.example", "Ana", "CEO", confidence=99, verification="valid"),
                  Contact("sam@x.example", "Sam", "Head of Security", confidence=83, verification="accept_all"),
                  Contact("mo@x.example", "Mo", "Director of Marketing", confidence=97)]
        chosen, others = choose(EM, people, ["security@x.example"])
        self.assertEqual(chosen.email, "sam@x.example")
        self.assertEqual(others, ["security@x.example"])

    def test_small_company_goes_to_cto_or_founder(self):
        people = [Contact("sam@x.example", "Sam", "Head of Security", confidence=90),
                  Contact("cto@x.example", "Raj", "CTO", confidence=70)]
        self.assertEqual(choose(EM, people, [], headcount="11-50")[0].email, "cto@x.example")
        self.assertEqual(choose(EM, people, [], headcount="201-500")[0].email, "sam@x.example")

    def test_nobody_on_the_ladder_means_no_junior_person(self):
        chosen, _ = choose(EM, [Contact("intern@x.example", "Mo", "Marketing Intern", confidence=99)], [])
        self.assertIsNone(chosen)

    def test_website_email_used_when_hunter_has_nobody(self):
        chosen, _ = choose(EM, [], ["security@x.example", "hello@x.example"])
        self.assertEqual((chosen.email, chosen.source), ("security@x.example", "website"))

    def test_email_extraction_ranks_and_skips_junk(self):
        page = html_to_page("https://x.example/", "https://x.example/", 200,
                            '<a href="mailto:Privacy@x.example?subject=hi">privacy</a> hello@x.example '
                            '<span>logo@2x.png noreply@x.example security@x.example partner@other.example</span>')
        self.assertEqual(site_emails([page], "x.example"),
                         ["security@x.example", "privacy@x.example", "hello@x.example", "partner@other.example"])


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "t.db")
        routes = {**site("fitco", "fitco.example"), **site("bigcorp", "bigcorp.example"), **site("jsonly", "jsonly.example"),
                  **hunter({"fitco.example": [person("ana@fitco.example", "Ana", "Ruiz", "CEO", 99, "valid"),
                                              person("sam@fitco.example", "Sam", "Lee", "Head of Security", 83, "valid")]})}
        self.pipe = Pipeline(self.db, EM, Keys(hunter="test-key"), fetcher(routes))

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_end_to_end_with_fake_hunter(self):
        run_id = self.pipe.run(sites=["fitco.example", "https://bigcorp.example", "jsonly.example", "fitco.example"], ai=False)
        leads = {l["domain"]: l for l in self.db.leads()}
        self.assertEqual(set(leads), {"fitco.example", "bigcorp.example", "jsonly.example"})
        fit = leads["fitco.example"]
        self.assertEqual((fit["status"], fit["email"], fit["contact_name"], fit["verification"]),
                         ("fit", "sam@fitco.example", "Sam Lee", "valid"))
        self.assertIn("security@fitco.example", fit["other_emails"])
        self.assertEqual([p["kind"] for p in fit["pages"]], ["home", "trust"])
        self.assertTrue(all(e["url"].startswith("https://fitco.example") for e in fit["evidence"]))
        self.assertEqual(leads["bigcorp.example"]["status"], "not_fit")
        self.assertTrue(any(e["bad"] for e in leads["bigcorp.example"]["evidence"]))
        self.assertEqual(leads["jsonly.example"]["email"], "")
        state = self.pipe.snapshot()
        self.assertEqual((state["running"], state["done"], state["total"]), (False, 3, 3))
        html_path, csv_path = write_outputs(self.db.leads(run_id), "2026-12-18", Path(self.tmp.name))
        self.assertIn("sam@fitco.example", csv_path.read_text(encoding="utf-8-sig"))
        self.assertIn("Daily record", html_path.read_text())

    def test_rechecking_keeps_one_row_per_domain(self):
        self.pipe.run(sites=["fitco.example"], ai=False)
        self.pipe.run(sites=["fitco.example"], ai=False)
        self.assertEqual(len(self.db.leads()), 1)
        self.assertEqual(len(self.db.leads()[0]["evidence"]), len({e["key"] for e in self.db.leads()[0]["evidence"]}))


class NewsTests(unittest.TestCase):
    def test_funding_news_to_checked_company(self):
        from email.utils import format_datetime
        from datetime import datetime, timedelta, timezone
        recent = format_datetime(datetime.now(timezone.utc) - timedelta(days=1))
        old = format_datetime(datetime.now(timezone.utc) - timedelta(days=30))
        rss = f"""<?xml version="1.0"?><rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
<item><title>FitCo raises $18M Series B to bring analytics to every engineering team</title><link>https://techcrunch.com/fitco</link>
<pubDate>{recent}</pubDate><content:encoded><![CDATA[<p><a href="https://fitco.example/">FitCo</a> said...</p>]]></content:encoded></item>
<item><title>LateCo raises $300M Series E</title><link>https://techcrunch.com/lateco</link><pubDate>{recent}</pubDate></item>
<item><title>OldCo raises $5M Series A</title><link>https://techcrunch.com/oldco</link><pubDate>{old}</pubDate></item>
</channel></rss>"""
        routes = {**site("fitco", "fitco.example"),
                  EM.stage1["rss_feeds"][0]: Resp(200, rss, ctype="application/rss+xml")}
        with tempfile.TemporaryDirectory() as d:
            db = DB(Path(d) / "n.db")
            Pipeline(db, EM, Keys(), fetcher(routes)).run(news=True, ai=False)
            leads = db.leads()
            self.assertEqual([l["domain"] for l in leads], ["fitco.example"])
            self.assertEqual(leads[0]["status"], "fit")
            self.assertEqual(leads[0]["news"]["url"], "https://techcrunch.com/fitco")
            self.assertEqual([p["kind"] for p in leads[0]["pages"]], ["home", "trust"])
            self.assertEqual(leads[0]["email"], "security@fitco.example")   # no Hunter key: email printed on the site
            # a second run within 60 days skips the same company
            p2 = Pipeline(db, EM, Keys(), fetcher(routes))
            p2.run(news=True, ai=False)
            self.assertEqual(p2.snapshot()["total"], 0)
            db.conn.close()


class SmallTests(unittest.TestCase):
    def test_headline_regex(self):
        self.assertEqual(headline_regex("Acme Cloud raises $20M Series B to automate payroll - TechCrunch"), ("Acme Cloud", "series_b"))
        self.assertEqual(headline_regex("Why founders should skip the Series A"), (None, None))

    def test_robots_txt_is_respected(self):
        routes = site("fitco", "fitco.example")
        routes["https://fitco.example/robots.txt"] = Resp(200, "User-agent: *\nDisallow: /trust", ctype="text/plain")
        page = fetcher(routes).page("https://fitco.example/trust", "trust")
        self.assertFalse(page.ok)
        self.assertIn("robots", page.note)

    def test_g2_indeed_wellfound_dealroom_are_never_fetched(self):
        session = FakeSession({"https://www.g2.com/products/fitco": Resp(200, "<p>reviews</p>")})
        f = Fetcher(session, min_interval=0, sleep=lambda s: None)
        for url in ("https://www.g2.com/products/fitco", "https://indeed.com/cmp/fitco", "https://wellfound.com/company/fitco",
                    "https://app.dealroom.co/companies/fitco"):
            self.assertFalse(f.page(url, "about").ok)
        self.assertEqual(session.calls, [])

    def test_one_second_between_requests_to_same_site(self):
        slept, t = [], [0.0]
        f = Fetcher(FakeSession(site("fitco", "fitco.example")), min_interval=1.0, sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)), clock=lambda: t[0])
        f.page("https://fitco.example/")
        f.page("https://fitco.example/trust")
        self.assertTrue(slept and all(abs(s - 1.0) < 1e-9 for s in slept))

    def test_read_sites_from_csv(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "l.csv"
            p.write_text("Name,Website\nPostHog,posthog.com\nCal,https://cal.com\n")
            self.assertEqual(read_sites(str(p)), ["posthog.com", "https://cal.com"])


if __name__ == "__main__":
    unittest.main()
