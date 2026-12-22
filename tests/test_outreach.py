"""Offline tests for drafting, learning, Gmail, replies, follow-ups and meetings.
Run: python -m unittest discover -s tests -v"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_google import FakeGoogle  # noqa: E402
from fakes import FakeSession, hunter, person, site  # noqa: E402

from scraper import outreach as ow  # noqa: E402
from scraper.config import Keys, load_map, load_outreach  # noqa: E402
from scraper.db import DB  # noqa: E402
from scraper.fetch import Fetcher  # noqa: E402
from scraper.google import Google  # noqa: E402
from scraper.pipeline import Pipeline  # noqa: E402
from scraper.replies import classify, parse_return_date  # noqa: E402
from scraper.scheduling import Scheduler  # noqa: E402
from scraper.workflow import ActionError, Outreach  # noqa: E402

EM = load_map()
IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 12, 21, 9, 0, tzinfo=IST)            # Monday 09:00 IST


def settings():
    s = load_outreach()
    s["sender"]["name"] = "Kavya"
    return s


class Base(unittest.TestCase):
    """A database with FitCo checked (Good fit, Sam Lee, Head of Security) and a fake Google."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.db = DB(d / "t.db")
        routes = {**site("fitco", "fitco.example"),
                  **hunter({"fitco.example": [person("sam@fitco.example", "Sam", "Lee", "Head of Security", 83, "valid")]})}
        Pipeline(self.db, EM, Keys(hunter="test-key"), Fetcher(FakeSession(routes), min_interval=0, sleep=lambda s: None)).run(
            sites=["fitco.example"], ai=False)
        self.fg = FakeGoogle()
        (d / "client.json").write_text(json.dumps({"installed": {"client_id": "cid", "client_secret": "cs"}}))
        self.google = Google(session=self.fg, client_file=d / "client.json", token_file=d / "token.json")
        self.today = date(2026, 12, 21)
        self.out = Outreach(self.db, Keys(), settings(), self.google, now=lambda: NOW, today=lambda: self.today)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def connect(self):
        url = self.google.auth_url()
        state = url.split("state=")[1].split("&")[0]
        self.google.finish_sign_in("good-code", state)

    def send_first(self, edit=None):
        e = self.out.draft("fitco.example")
        body = edit(e["body"]) if edit else e["body"]
        self.out.send(e["id"], e["to_email"], e["subject"], body)
        return self.db.email(e["id"])


# ==================================================================== learning
class LearningTests(Base):
    DRAFT = ("Hi Sam,\n\nI hope this email finds you well. I'm writing from Sprinto, a compliance platform.\n\n"
             "Your SOC 2 Type II audit is in progress.\n\nSprinto automates evidence collection.\n\n"
             "I'd love to find some time over the coming weeks to walk you through how we might be able to help your team?\n\nBest,\nKavya")
    SENT = ("Hi Sam,\n\nSaw that FitCo's SOC 2 Type II audit is underway.\n\nThat usually means weeks of evidence collection.\n\n"
            "Sprinto automates that.\n\nWorth a call next week?\n\nBest,\nKavya")

    def test_names_the_kinds_of_edit(self):
        self.assertEqual(set(ow.edit_kinds(self.DRAFT, self.SENT)), {"opening", "pitch", "cta", "length"})
        self.assertEqual(ow.edit_kinds(self.DRAFT, self.DRAFT), [])
        typo = self.DRAFT.replace("compliance platform", "compliance platfrom")
        self.assertEqual(ow.edit_kinds(self.DRAFT, typo), [])     # a one-word fix is not a pattern

    def test_repeated_edit_becomes_a_rule_and_reaches_the_next_prompt(self):
        s = settings()
        for i in range(3):
            eid = self.db.add_email(company_id=1, kind="first", to_email="x@y.z", subject="s", body=self.DRAFT,
                                    draft_subject="s", draft_body=self.DRAFT)
            newly = ow.learn(self.db, s, self.db.email(eid), "s", self.SENT, ["compliance_gap"])
            self.assertEqual(bool(newly), i == 2)                # active only on the third repeat
        active = {r["key"] for r in self.db.rules(active_only=True)}
        self.assertEqual(active, {"opening", "pitch", "cta", "length"})
        prompts = []
        lead = self.db.lead("fitco.example")
        f = ow.draft_first(self.db, s, lead, lambda p: (prompts.append(p), {"subject": "Hi", "body": "Body"})[1])
        self.assertEqual(f["method"], "ai")
        self.assertIn(ow.EDIT_KINDS["cta"], prompts[0])            # Apply: the learned rule is in the instructions
        self.assertIn("Worth a call next week?", prompts[0])      # Retrieve: a past edit is shown as an example
        self.assertIn("SOC 2 Type II audit is in progress", prompts[0])   # verified evidence is offered
        self.assertIn(s["product_facts"][0], prompts[0])

    def test_turning_a_rule_off_sticks(self):
        for _ in range(3):
            self.db.bump_rule("cta", ow.EDIT_KINDS["cta"], 3)
        rid = self.db.rules()[0]["id"]
        self.db.update_rule(rid, active=False)
        self.db.bump_rule("cta", ow.EDIT_KINDS["cta"], 3)          # more edits do not switch it back on
        self.assertEqual(self.db.rules(active_only=True), [])

    def test_template_draft_uses_verified_evidence_and_flags(self):
        e = self.out.draft("fitco.example")
        self.assertEqual(e["method"], "template")
        self.assertTrue(e["body"].startswith("Hi Sam,"))
        self.assertIn("SOC 2 Type II audit is in progress", e["body"])
        self.assertIn("trust page", e["body"])
        self.assertEqual(e["flags"], [])
        flagged = ow.check_draft(self.db, settings(), "s", "Hi Sam,\n\nSprinto is great. I hope this email finds you well.\n\nBest,\nK")
        self.assertTrue(any("finds you well" in f for f in flagged))
        self.assertTrue(any("opening" in f for f in flagged))

    def test_only_good_fits_with_an_email_get_drafts(self):
        self.db._x("UPDATE companies SET status='check'")
        with self.assertRaises(ActionError):
            self.out.draft("fitco.example")


# ==================================================================== Google and sending
class SendTests(Base):
    def test_sign_in_uses_pkce_and_saves_the_token(self):
        url = self.google.auth_url()
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("access_type=offline", url)
        self.connect()
        self.assertTrue(self.google.connected())
        self.assertEqual(self.google.status()["email"], "me@test.example")
        verifier = self.fg.token_calls[0]["code_verifier"]
        self.assertTrue(len(verifier) >= 43)

    def test_expired_token_is_refreshed(self):
        self.connect()
        tok = json.loads(self.google.token_file.read_text())
        tok["expires_at"] = 0
        self.google.token_file.write_text(json.dumps(tok))
        self.google._me = None
        self.google.my_email()
        self.assertEqual(self.fg.token_calls[-1]["grant_type"], "refresh_token")

    def test_nothing_sends_without_google(self):
        e = self.out.draft("fitco.example")
        with self.assertRaises(ActionError):
            self.out.send(e["id"], e["to_email"], e["subject"], e["body"])
        self.assertEqual(self.fg.messages, {})

    def test_approve_and_send_once(self):
        self.connect()
        e = self.out.draft("fitco.example")
        r = self.out.send(e["id"], e["to_email"], e["subject"], e["body"] + "\n")
        self.assertTrue(r["sent"])
        sent = self.db.email(e["id"])
        self.assertEqual((sent["status"], bool(sent["thread_id"])), ("sent", True))
        self.assertEqual(self.db.company("fitco.example")["stage"], "emailed")
        self.assertEqual(len(self.fg.messages), 1)
        with self.assertRaises(ActionError):                     # a second click never sends twice
            self.out.send(e["id"], e["to_email"], e["subject"], e["body"])
        self.assertEqual(len(self.fg.messages), 1)
        with self.assertRaises(ActionError):                     # and no second first email
            self.out.draft("fitco.example")


# ==================================================================== replies and follow-ups
class ReplyTests(Base):
    def thread_with(self, body, headers=None):
        self.connect()
        first = self.send_first()
        self.fg.reply(first["thread_id"], "Sam Lee <sam@fitco.example>", body, 1797900000, headers)
        self.assertEqual(self.out.check()["new"], 1)
        return self.db.replies()[0]

    def test_out_of_office_pauses_follow_ups_until_return(self):
        r = self.thread_with("I'm out of the office and back on 4 January with limited access to email.")
        self.assertEqual((r["label"], r["return_date"], r["needs_human"]), ("out_of_office", "2027-01-04", 0))
        c = self.db.company("fitco.example")
        self.assertEqual((c["stage"], c["paused_until"]), ("paused", "2027-01-05"))

    def test_automatic_header_is_never_read_as_interest(self):
        r = self.thread_with("Yes", {"Auto-Submitted": "auto-replied"})
        self.assertEqual(r["label"], "out_of_office")

    def test_one_word_yes_uses_the_thread(self):
        r = self.thread_with("Yes")                               # our email ended with "Worth a ...-minute call next week?"
        self.assertEqual((r["label"], r["needs_human"]), ("interested", 0))
        self.assertEqual(self.db.company("fitco.example")["stage"], "interested")

    def test_product_question_goes_to_a_person(self):
        r = self.thread_with("Interesting. Do you also run the penetration test for us?")
        self.assertEqual((r["label"], r["needs_human"]), ("question", 1))
        self.assertIn("does not answer", r["action"])

    def test_rejection_stops_emails(self):
        r = self.thread_with("Thanks, but not right now. We renewed with another vendor.")
        self.assertEqual(r["label"], "not_interested")
        self.assertEqual(self.db.company("fitco.example")["stage"], "not_interested")
        self.assertEqual(self.out.replies()["follow_ups"], [])

    def test_ai_label_cannot_skip_the_safety_rules(self):
        msg = {"gmail_id": "x", "from": "a@b.c", "subject": "Re", "body": "Sounds good, what does it cost?", "date": 1797900000, "mine": False}
        c = classify([msg], msg, settings(), ask=lambda p: {"label": "interested", "confidence": 0.99, "summary": "keen"})
        self.assertEqual((c["label"], c["needs_human"]), ("question", True))

    def test_return_date_parsing(self):
        self.assertEqual(parse_return_date("Back on Monday, January 4th", date(2026, 12, 21)), date(2027, 1, 4))
        self.assertEqual(parse_return_date("away until 28 Dec", date(2026, 12, 21)), date(2026, 12, 28))
        self.assertIsNone(parse_return_date("I'm away for a while", date(2026, 12, 21)))

    def test_follow_up_timing_and_stop(self):
        self.connect()
        first = self.send_first()
        f = self.out.replies()["follow_ups"]
        self.assertEqual(f[0]["state"], "waiting")
        self.today = date.today() + timedelta(days=3)
        self.assertEqual(self.out.replies()["follow_ups"][0]["state"], "due")
        fu = self.out.draft_follow_up("fitco.example")
        self.assertEqual((fu["kind"], fu["thread_id"], fu["in_reply_to"]), ("follow_up", first["thread_id"], first["message_id"]))
        self.assertTrue(fu["subject"].startswith("Re: "))
        self.out.send(fu["id"], fu["to_email"], fu["subject"], fu["body"])
        self.assertEqual(len(self.fg.threads[first["thread_id"]]), 2)          # same Gmail thread
        fu2 = self.out.draft_follow_up("fitco.example")
        self.out.send(fu2["id"], fu2["to_email"], fu2["subject"], fu2["body"])
        self.assertEqual(self.out.replies()["follow_ups"][0]["state"], "stopped")
        self.assertEqual(self.db.company("fitco.example")["stage"], "no_response")


# ==================================================================== meetings
class MeetingTests(Base):
    def sched(self, intros=()):
        for i, (d, h, m) in enumerate(intros):
            s = datetime(*d, h, m, tzinfo=IST)
            self.db.add_meeting(1, f"x{i}", s.isoformat(), (s + timedelta(minutes=30)).isoformat(), "e", "")
        return Scheduler(settings(), self.db, self.google if self.google.connected() else None, lambda: NOW)

    def test_rules_are_enforced(self):
        s = self.sched(intros=[((2026, 12, 22), 15, 0)])
        at = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=IST)  # noqa: E731
        self.assertEqual(s.problems(at(22, 11)), [])
        self.assertIn("not a working day", s.problems(at(26, 11))[0])                # Saturday
        self.assertIn("Outside 10:00", s.problems(at(22, 9, 30))[0])
        self.assertIn("Outside 10:00", s.problems(at(22, 17, 45))[0])                # would end at 18:15
        self.assertIn("Less than 12 hours", s.problems(at(21, 15))[0])              # today
        self.assertIn("gap", s.problems(at(22, 15, 30))[0])                          # right after the 15:00 intro
        self.assertIn("gap", s.problems(at(22, 14, 30))[0])                          # right before it
        self.assertEqual(s.problems(at(22, 14)), [])                                 # 30-minute gap is fine
        self.assertEqual(s.problems(at(22, 16)), [])

    def test_calendar_clash_and_offers(self):
        self.connect()
        self.fg.busy_blocks = [("2026-12-22T05:00:00Z", "2026-12-22T07:00:00Z")]    # 10:30-12:30 IST Tuesday
        s = self.sched()
        self.assertIn("Clashes", s.problems(datetime(2026, 12, 22, 11, 0, tzinfo=IST))[0])
        offers = s.offer()
        self.assertEqual(len(offers), 3)
        self.assertEqual(len({o.date() for o in offers}), 3)                         # different days
        self.assertTrue(all(not s.problems(o) for o in offers))
        near = s.nearest(datetime(2026, 12, 22, 11, 0, tzinfo=IST))
        self.assertTrue(all(not s.problems(o) for o in near))

    def test_interested_to_booked_without_duplicates(self):
        self.connect()
        first = self.send_first()
        self.fg.reply(first["thread_id"], "sam@fitco.example", "Sure, happy to chat. Send me some times.", 1797900000)
        self.out.check()
        rid = self.db.replies()[0]["id"]
        times = self.out.reply_action(rid, "offer_times")["email"]
        self.assertEqual((times["kind"], times["thread_id"]), ("times", first["thread_id"]))
        self.assertEqual(len(times["slots"]), 3)
        self.assertIn("IST", times["body"])
        self.out.send(times["id"], times["to_email"], times["subject"], times["body"])
        self.assertEqual(self.db.company("fitco.example")["stage"], "times_offered")
        waiting = self.out.meetings()["waiting"][0]
        start = waiting["offered"][1]["start"]
        with self.assertRaises(ActionError):                                         # must confirm they agreed
            self.out.book("fitco.example", start, agreed=False)
        r = self.out.book("fitco.example", start, agreed=True)
        self.assertTrue(r["ok"])
        ev = next(iter(self.fg.events.values()))
        self.assertEqual(ev["attendees"], [{"email": "info@dayoneconsulting.in"}])   # course rule: the demo inbox
        self.assertEqual(self.db.company("fitco.example")["stage"], "booked")
        again = self.out.book("fitco.example", start, agreed=True)                  # retry: nothing new
        self.assertTrue(again["already"])
        self.assertEqual(len(self.fg.events), 1)
        self.assertEqual(len(self.db.meetings()), 1)

    def test_lost_database_row_still_does_not_double_book(self):
        self.connect()
        s = self.sched()
        co = self.db.company("fitco.example")
        t = datetime(2026, 12, 23, 11, 0, tzinfo=IST)
        s.book(co, "sam@fitco.example", t)
        self.db._x("DELETE FROM meetings")                    # e.g. the app crashed right after Google said yes
        self.fg.busy_blocks = []
        r = s.book(co, "sam@fitco.example", t)
        self.assertTrue(r["already"])
        self.assertEqual(len(self.fg.events), 1)

    def test_rule_breaking_time_is_refused_at_booking(self):
        self.connect()
        with self.assertRaises(ActionError):
            self.out.book("fitco.example", datetime(2026, 12, 26, 11, 0, tzinfo=IST).isoformat(), agreed=True)
        self.assertEqual(self.fg.events, {})


# ==================================================================== the server
class ServerTests(Base):
    def setUp(self):
        super().setUp()
        import server
        pipe = Pipeline(self.db, EM, Keys(), Fetcher(FakeSession({}), min_interval=0))
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(pipe, self.out))
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def call(self, path, body=None, origin=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **({"Origin": origin} if origin else {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_full_flow_over_http(self):
        self.assertEqual(self.call("/api/google")[1]["connected"], False)
        code, e = self.call("/api/drafts", {"domain": "fitco.example"})
        self.assertEqual(code, 200)
        code, err = self.call(f"/api/emails/{e['id']}/send", {"to_email": e["to_email"], "subject": e["subject"], "body": e["body"]})
        self.assertEqual((code, "Connect Google" in err["error"]), (400, True))
        self.connect()
        code, r = self.call(f"/api/emails/{e['id']}/send", {"to_email": e["to_email"], "subject": e["subject"], "body": e["body"]})
        self.assertEqual((code, r["sent"]), (200, True))
        self.assertEqual(self.call("/api/emails")[1]["sent"][0]["status"], "sent")
        code, chk = self.call("/api/meetings/check", {"date": "2026-12-26", "time": "11:00"})
        self.assertTrue(chk["problems"] and chk["alternatives"])
        code, rule = self.call("/api/rules", {"text": "Never use exclamation marks"})
        self.assertEqual(self.call("/api/learning")[1]["rules"][0]["text"], "Never use exclamation marks")

    def test_other_websites_cannot_post(self):
        code, _ = self.call("/api/drafts", {"domain": "fitco.example"}, origin="https://evil.example")
        self.assertEqual(code, 403)


if __name__ == "__main__":
    unittest.main()
