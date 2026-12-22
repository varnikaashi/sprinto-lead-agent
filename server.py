"""Local web server for the Lead Dashboard: python server.py  ->  http://localhost:8765"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from scraper.agent import DEMO_RECIPIENT, MAX_ROUNDS, recipient, MAX_STEPS, RETRY, TOOLS, ReplyAgent
from scraper.db import DB
from scraper.google import DBStore, Google, GoogleError
from scraper import live
from scraper.evals import Evals
from scraper.llm import make_second_ask, provider
from scraper.pipeline import Pipeline
from scraper.workflow import ActionError, Outreach

# Hosted (Render and similar) sets PORT: listen on all addresses there. Locally: http://localhost:8765 only.
PORT = int(os.environ.get("PORT") or 8765)
HOST = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
LIVE = Path(__file__).resolve().parent / "web" / "live.html"       # the one-page dashboard (/)


def make_handler(pipe: Pipeline, out: Outreach, agent: ReplyAgent | None = None):
    evals = Evals(out.db, agent, out.cfg) if agent else None
    """Routes: (method, path pattern) -> function(match, body, query) returning (status, json)."""
    def body_int(m):
        return int(m.group(1))

    routes = [
        ("GET", r"/api/state", lambda m, b, q: _state(pipe)),
        ("GET", r"/api/live", lambda m, b, q: live.build(out, agent, pipe)),
        ("POST", r"/api/evals", lambda m, b, q: evals.start() if evals else {"started": False}),
        ("POST", r"/api/judgement", lambda m, b, q: _judgement(out.db, b)),
        ("POST", r"/api/approve", lambda m, b, q: out.approve_company(str(b.get("domain", "")).strip().lower(), _contact_finder(pipe))),
        ("GET", r"/api/leads", lambda m, b, q: pipe.db.leads()),
        ("POST", r"/api/run", lambda m, b, q: _run(pipe, b)),
        ("GET", r"/api/google", lambda m, b, q: {**out.google.status(), "gemini": bool(out.ask()), "ai": provider(out.keys),
                                                "admin": bool(ADMIN_KEY), "recipient": recipient(), "dry_run": recipient() != DEMO_RECIPIENT}),
        ("POST", r"/api/google/disconnect", lambda m, b, q: (_admin(q, b), out.google.disconnect(), {"ok": True})[2]),
        ("GET", r"/api/emails", lambda m, b, q: out.emails()),
        ("POST", r"/api/drafts", lambda m, b, q: out.draft(str(b.get("domain", "")))),
        ("POST", r"/api/followups", lambda m, b, q: out.draft_follow_up(str(b.get("domain", "")))),
        ("POST", r"/api/emails/(\d+)", lambda m, b, q: out.save(body_int(m), b.get("to_email", ""), b.get("subject", ""), b.get("body", ""))),
        ("POST", r"/api/emails/(\d+)/send", lambda m, b, q: out.send(body_int(m), b.get("to_email", ""), b.get("subject", ""), b.get("body", ""))),
        ("POST", r"/api/emails/(\d+)/rewrite", lambda m, b, q: out.rewrite(body_int(m))),
        ("POST", r"/api/emails/(\d+)/discard", lambda m, b, q: (out.discard(body_int(m)), {"ok": True})[1]),
        ("POST", r"/api/emails/(\d+)/reject", lambda m, b, q: out.reject(body_int(m), str(b.get("why", "")))),
        ("GET", r"/api/scores", lambda m, b, q: out.scores()),
        ("GET", r"/api/crm", lambda m, b, q: out.db.crm_log()),
        ("GET", r"/api/agent", lambda m, b, q: _agent_view(out, agent)),
        ("POST", r"/api/agent", lambda m, b, q: (out.db.kv_set("agent_enabled", bool(b.get("enabled"))), {"ok": True})[1]),
        ("POST", r"/api/agent/check", lambda m, b, q: {"new": agent.poll() if agent else 0}),
        ("GET", r"/api/replies", lambda m, b, q: out.replies()),
        ("POST", r"/api/replies/check", lambda m, b, q: {"new": agent.poll() if agent else 0, **out.last_check}),
        ("POST", r"/api/replies/(\d+)", lambda m, b, q: out.reply_action(body_int(m), str(b.get("action", "")), str(b.get("label", "")))),
        ("GET", r"/api/meetings", lambda m, b, q: out.meetings()),
        ("POST", r"/api/meetings/check", lambda m, b, q: out.check_time(str(b.get("date", "")), str(b.get("time", "")))),
        ("POST", r"/api/meetings/alternatives", lambda m, b, q: out.times_draft(int(b.get("reply_id") or 0), _dt(b.get("start")))),
        ("POST", r"/api/meetings/book", lambda m, b, q: out.book(str(b.get("domain", "")), str(b.get("start", "")), bool(b.get("agreed")))),
        ("GET", r"/api/learning", lambda m, b, q: out.learning()),
        ("POST", r"/api/rules", lambda m, b, q: {"id": out.db.add_rule(_text(b))}),
        ("POST", r"/api/rules/(\d+)", lambda m, b, q: (out.db.update_rule(body_int(m), b.get("text"), b.get("active")), {"ok": True})[1]),
        ("POST", r"/api/rules/(\d+)/delete", lambda m, b, q: (out.db.delete_rule(body_int(m)), {"ok": True})[1]),
        ("POST", r"/api/phrases", lambda m, b, q: (out.db.add_phrase(_text(b)), {"ok": True})[1]),
        ("POST", r"/api/phrases/delete", lambda m, b, q: (out.db.delete_phrase(_text(b)), {"ok": True})[1]),
    ]
    compiled = [(meth, re.compile("^" + pat + "$"), fn) for meth, pat, fn in routes]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quiet console
            pass

        def _send(self, code: int, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, to: str):
            self.send_response(302)
            self.send_header("Location", to)
            self.end_headers()

        def _dispatch(self, method: str):
            u = urlparse(self.path)
            if method == "GET" and u.path in ("/", "/live"):
                return self._send(200, LIVE.read_bytes(), "text/html; charset=utf-8")
            if method == "GET" and u.path == "/healthz":
                return self._send(200, {"ok": True})
            if method == "GET" and u.path == "/oauth/start":
                if ADMIN_KEY and parse_qs(u.query).get("key", [""])[0] != ADMIN_KEY:
                    return self._send(403, _page("Only the owner can connect Gmail. Open /oauth/start?key=YOUR_ADMIN_KEY."), "text/html; charset=utf-8")
                try:
                    return self._redirect(out.google.auth_url())
                except GoogleError as e:
                    return self._send(400, _page(str(e)), "text/html; charset=utf-8")
            if method == "GET" and u.path == "/oauth/callback":
                q = parse_qs(u.query)
                if q.get("error"):
                    return self._send(400, _page("Google sign-in was cancelled."), "text/html; charset=utf-8")
                try:
                    out.google.finish_sign_in(q.get("code", [""])[0], q.get("state", [""])[0])
                except GoogleError as e:
                    return self._send(400, _page(str(e)), "text/html; charset=utf-8")
                return self._redirect("/")
            body = {}
            if method == "POST":
                origin = urlparse(self.headers.get("Origin") or "").netloc
                if origin and origin != (self.headers.get("Host") or "") and origin not in (f"localhost:{PORT}", f"127.0.0.1:{PORT}"):
                    return self._send(403, {"error": "Requests from other websites are not allowed."})
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(n) or b"{}")
                    if not isinstance(body, dict):
                        raise ValueError
                except ValueError:
                    return self._send(400, {"error": "Body must be a JSON object."})
            for meth, rx, fn in compiled:
                m = rx.match(u.path)
                if meth == method and m:
                    try:
                        res = fn(m, body, parse_qs(u.query))
                    except _Reply as r:
                        return self._send(r.code, r.body)
                    except (ActionError, GoogleError) as e:
                        return self._send(400, {"error": str(e)})
                    except Exception as e:  # keep the dashboard alive, show a plain message
                        print("Error:", repr(e), file=sys.stderr)
                        return self._send(500, {"error": f"Something went wrong ({type(e).__name__})."})
                    return self._send(200, res)
            return self._send(404, {"error": "not found"})

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

    return Handler


def _contact_finder(pipe):
    from scraper.contacts import find_contact

    def find(domain):
        contact, _others, _size = find_contact(pipe.em, pipe.fetcher, pipe.keys.hunter, domain, [])
        return contact
    return find


def _judgement(db, b):
    """Your own ICP call on a company, to measure how often the agent's scoring agrees with you."""
    dom, call = str(b.get("domain", "")).strip().lower(), str(b.get("call", ""))
    if not dom or call not in ("fit", "not_fit", ""):
        raise _Reply(400, {"error": "domain and call (fit / not_fit) are needed."})
    calls = db.kv_get("manual_calls") or {}
    if call:
        calls[dom] = call
    else:
        calls.pop(dom, None)
    db.kv_set("manual_calls", calls)
    return {"ok": True}


def _admin(q, b):
    if ADMIN_KEY and (q.get("key", [""])[0] or str(b.get("key", ""))) != ADMIN_KEY:
        raise _Reply(403, {"error": "Only the owner can do this."})


def _agent_view(out: Outreach, agent):
    conv = {}
    for s in out.db.steps():
        conv.setdefault(s["company_id"], {"company": s["company"] or s["domain"], "domain": s["domain"], "steps": []})["steps"].append(s)
    for cid, c in conv.items():
        c["state"] = {k: v for k, v in (agent.state(cid) if agent else {}).items()
                      if k in ("reply_status", "calendar_checked", "times_proposed", "reply_round", "meeting_status", "crm_logged", "escalated")}
    return {"enabled": agent.enabled() if agent else False, "recipient": recipient(), "conversations": list(conv.values())[::-1],
            "tools": TOOLS, "retry": RETRY, "max_steps": MAX_STEPS, "max_rounds": MAX_ROUNDS,
            "every_seconds": out.cfg["replies"].get("check_every_seconds", 10), "last": out.db.kv_get("agent_last_check")}


class _Reply(Exception):
    def __init__(self, code, body):
        self.code, self.body = code, body


def _text(b) -> str:
    t = str(b.get("text", "")).strip()
    if not t:
        raise ActionError("Type something first.")
    return t[:500]


def _dt(s):
    from datetime import datetime
    return datetime.fromisoformat(s) if s else None


def _page(msg: str) -> bytes:
    import html
    return (f"<!DOCTYPE html><meta charset=utf-8><title>Lead Dashboard</title><body style='font:16px system-ui;padding:40px;max-width:640px'>"
            f"<h1>Couldn't connect Google</h1><p>{html.escape(msg)}</p><p><a href='/'>Back to the dashboard</a></p>").encode()


def _state(pipe: Pipeline) -> dict:
    s = pipe.snapshot()
    return {"running": s["running"], "stage": s["stage"], "current": s["current"], "done": s["done"],
            "total": s["total"], "results": s["results"], "error": s["error"]}


def _run(pipe: Pipeline, body: dict):
    sites = [s.strip() for s in body.get("sites") or [] if isinstance(s, str) and s.strip()]
    news = bool(body.get("news"))
    if not sites and not news:
        raise _Reply(400, {"error": "Paste at least one website, or choose funding news."})
    if not pipe.try_start():
        raise _Reply(409, {"error": "A check is already running."})
    limit, ai = body.get("limit", 10), body.get("ai", True)

    def work():
        try:
            pipe.run(sites=sites, news=news and not sites, limit=limit, ai=ai)
        except Exception as e:
            print("Run failed:", e, file=sys.stderr)

    threading.Thread(target=work, daemon=True).start()
    raise _Reply(202, {"started": True})


def reply_watcher(agent: ReplyAgent, out: Outreach, stop: threading.Event):
    """The reply agent's loop: checks Gmail every few seconds and answers new replies on its own."""
    every = max(3, int(out.cfg["replies"].get("check_every_seconds", 10)))
    while not stop.wait(every):
        if out.google.connected() and out.db.emails(status="sent"):
            try:
                n = agent.poll()
                out.db.kv_set("agent_last_check", {"at": __import__("scraper.db", fromlist=["now_iso"]).now_iso(), "new": n, "error": ""})
            except Exception as e:  # shown on the Agent tab
                out.db.kv_set("agent_last_check", {"at": "", "new": 0, "error": str(e)[:200]})
                print("Reply check failed:", e, file=sys.stderr)


def daily_discovery(pipe: Pipeline, stop: threading.Event):
    """The brief's 8:00 AM weekday discovery run (IST), inside the server: Render's free plan has no cron jobs.
    Runs once per weekday; keep the service awake (cron-job.org pinging /healthz) so it is up at 8."""
    from datetime import datetime, timedelta, timezone
    ist = timezone(timedelta(hours=5, minutes=30))
    while not stop.wait(60):
        now = datetime.now(ist)
        today = now.date().isoformat()
        if now.weekday() >= 5 or now.hour < 8 or (now.hour, now.minute) > (11, 0):
            continue                                  # weekdays, from 08:00 (catches up until 11:00 if it was asleep)
        if (pipe.db.kv_get("auto_run") or {}).get("date") == today or not pipe.try_start():
            continue
        pipe.db.kv_set("auto_run", {"date": today, "at": now.isoformat(timespec="seconds"), "status": "running"})
        try:
            pipe.run(news=True, limit=10)
            pipe.db.kv_set("auto_run", {"date": today, "at": now.isoformat(timespec="seconds"), "status": "done"})
        except Exception as e:
            pipe.db.kv_set("auto_run", {"date": today, "at": now.isoformat(timespec="seconds"), "status": f"failed: {e}"[:200]})


def main():
    db = DB()
    pipe = Pipeline(db)
    google = Google(store=DBStore(db), port=PORT)
    out = Outreach(db, pipe.keys, google=google)
    agent = ReplyAgent(db, google, out.cfg, ask=out.ask(), ask2=make_second_ask(pipe.keys))

    def draft_fit(domain):          # every good fit gets a draft waiting for review
        out.draft(domain)
    pipe.on_fit = draft_fit
    k = pipe.keys
    g = google.status()
    print(f"Lead Dashboard on {os.environ.get('PUBLIC_URL') or f'http://localhost:{PORT}'}  (database: {'Postgres' if db.pg else 'SQLite'})")
    print(f"  Hunter key: {'yes' if k.hunter else 'no (emails only from websites)'}   AI: {provider(k) or 'none (keyword rules and templates)'}")
    print(f"  Google: {'connected as ' + g['email'] if g['connected'] else ('not connected yet' if g['client_file'] else 'not set up (see README)')}")
    print(f"  Every email goes to {recipient()}" + (" (DRY RUN: remove DRY_RUN_RECIPIENT before Demo Day)" if recipient() != DEMO_RECIPIENT else " (hard-coded for the demo)."))
    threading.Thread(target=reply_watcher, args=(agent, out, threading.Event()), daemon=True).start()
    if os.environ.get("DAILY_RUN", "on").lower() not in ("off", "0", "no"):
        threading.Thread(target=daily_discovery, args=(pipe, threading.Event()), daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), make_handler(pipe, out, agent))
    if "--no-browser" not in sys.argv and not os.environ.get("PORT"):
        threading.Timer(0.8, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
