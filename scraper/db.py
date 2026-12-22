"""Storage: runs, companies (unique domain), pages, evidence, decisions, contacts, and the outreach tables.

Runs on SQLite locally (data/leads.db) or on Postgres when DATABASE_URL is set (Neon, Render, Supabase),
so a deployed copy keeps its data across restarts. The same SQL is used for both: a small adapter
translates the few SQLite-only bits for Postgres."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import DATA_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT, mode TEXT, status TEXT, total INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS companies (
  id INTEGER PRIMARY KEY, domain TEXT UNIQUE NOT NULL, name TEXT, website TEXT,
  status TEXT, score INTEGER, reason_key TEXT, reason TEXT, funding_round TEXT,
  news_title TEXT, news_url TEXT, note TEXT, method TEXT,
  first_seen TEXT, last_checked TEXT, last_run_id INTEGER
);
CREATE TABLE IF NOT EXISTS pages (
  id INTEGER PRIMARY KEY, company_id INTEGER, run_id INTEGER, kind TEXT, url TEXT,
  ok INTEGER, chars INTEGER, note TEXT, fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY, company_id INTEGER, run_id INTEGER, key TEXT, bad INTEGER, quote TEXT, url TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY, company_id INTEGER, run_id INTEGER, iteration INTEGER, outcome TEXT,
  score INTEGER, signals TEXT, note TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS contacts (
  id INTEGER PRIMARY KEY, company_id INTEGER, run_id INTEGER, email TEXT, name TEXT, title TEXT,
  source TEXT, confidence INTEGER, verification TEXT, level INTEGER, chosen INTEGER
);
CREATE INDEX IF NOT EXISTS ix_ev ON evidence(company_id, run_id);
CREATE INDEX IF NOT EXISTS ix_pg ON pages(company_id, run_id);
CREATE INDEX IF NOT EXISTS ix_ct ON contacts(company_id, run_id);
"""


OUTREACH_SCHEMA = """
CREATE TABLE IF NOT EXISTS emails (
  id INTEGER PRIMARY KEY, company_id INTEGER, kind TEXT, to_email TEXT, to_name TEXT,
  subject TEXT, body TEXT, draft_subject TEXT, draft_body TEXT, status TEXT, method TEXT,
  rules TEXT, examples TEXT, flags TEXT, slots TEXT, reply_id INTEGER,
  thread_id TEXT, gmail_id TEXT, message_id TEXT, in_reply_to TEXT, created_at TEXT, sent_at TEXT
);
CREATE TABLE IF NOT EXISTS edits (
  id INTEGER PRIMARY KEY, email_id INTEGER, company_id INTEGER, before TEXT, after TEXT,
  signals TEXT, evidence_keys TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS rules (
  id INTEGER PRIMARY KEY, key TEXT UNIQUE, text TEXT, source TEXT, count INTEGER DEFAULT 0,
  active INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS replies (
  id INTEGER PRIMARY KEY, gmail_id TEXT UNIQUE, company_id INTEGER, email_id INTEGER, thread_id TEXT, message_id TEXT,
  from_email TEXT, received_at TEXT, subject TEXT, body TEXT, label TEXT, confidence REAL, summary TEXT,
  action TEXT, needs_human INTEGER, return_date TEXT, proposed_time TEXT, method TEXT, handled INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meetings (
  id INTEGER PRIMARY KEY, company_id INTEGER, ext_id TEXT UNIQUE, start_at TEXT, end_at TEXT,
  status TEXT, event_id TEXT, link TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS phrases (
  id INTEGER PRIMARY KEY, text TEXT UNIQUE, source TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY, value TEXT
);
CREATE TABLE IF NOT EXISTS agent_steps (
  id INTEGER PRIMARY KEY, company_id INTEGER, reply_id INTEGER, step INTEGER, tool TEXT, args TEXT,
  result TEXT, reason TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS suppression (
  id INTEGER PRIMARY KEY, domain TEXT UNIQUE, email TEXT, reason TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS status_history (
  id INTEGER PRIMARY KEY, company_id INTEGER, status TEXT, note TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS crm (
  id INTEGER PRIMARY KEY, company_id INTEGER, action TEXT, note TEXT, created_at TEXT
);
"""

NO_ID_TABLES = {"kv"}


class _PgCursor:
    def __init__(self, cur, lastrowid=None):
        self.cur, self.lastrowid, self.rowcount = cur, lastrowid, cur.rowcount

    def fetchone(self):
        return self.cur.fetchone() if self.cur.description else None

    def fetchall(self):
        return self.cur.fetchall() if self.cur.description else []

    def __iter__(self):
        return iter(self.fetchall())


class PgConn:
    """Just enough of sqlite3.Connection on top of Postgres, for the SQL this app uses."""

    def __init__(self, url: str):
        import psycopg2
        import psycopg2.extras
        self.url, self.pg = url, psycopg2
        self._connect()

    def _connect(self):
        self.c = self.pg.connect(self.url, cursor_factory=self.pg.extras.RealDictCursor, connect_timeout=15)
        self.c.autocommit = True

    @staticmethod
    def translate(sql: str) -> str:
        s = sql.replace("%", "%%").replace("?", "%s")
        ignore = "INSERT OR IGNORE INTO" in s
        s = s.replace("INSERT OR IGNORE INTO", "INSERT INTO")
        if ignore:
            s += " ON CONFLICT DO NOTHING"
        m = re.match(r"\s*INSERT INTO (\w+)", s, re.I)
        if m and m.group(1).lower() not in NO_ID_TABLES:
            s += " RETURNING id"
        return s

    def execute(self, sql, args=()):
        s = self.translate(sql)
        for attempt in (1, 2):
            try:
                cur = self.c.cursor()
                cur.execute(s, tuple(args))
                last = None
                if " RETURNING id" in s and cur.description:
                    row = cur.fetchone()
                    last = row["id"] if row else None
                return _PgCursor(cur, last)
            except (self.pg.OperationalError, self.pg.InterfaceError):
                if attempt == 2:
                    raise
                self._connect()           # free databases drop idle connections: reconnect once

    def executescript(self, script: str):
        for part in script.split(";"):
            if part.strip():
                self.c.cursor().execute(part.replace("INTEGER PRIMARY KEY", "SERIAL PRIMARY KEY"))

    def commit(self):
        pass

    def close(self):
        self.c.close()



def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class DB:
    def __init__(self, path: str | Path | None = None):
        """path: a SQLite file, ':memory:', or a postgres:// URL. Default: DATABASE_URL, else data/leads.db."""
        path = path or os.environ.get("DATABASE_URL") or DATA_DIR / "leads.db"
        if os.environ.get("LEADS_TEST_PG") and str(path) != ":memory:":   # test hook: tests run against a throwaway Postgres
            path = os.environ["LEADS_TEST_PG"]
            import psycopg2
            with psycopg2.connect(path) as c, c.cursor() as cur:
                cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        self.lock = threading.Lock()
        self.pg = str(path).startswith(("postgres://", "postgresql://"))
        if self.pg:
            self.conn = PgConn(str(path))
        else:
            path = Path(path)
            if str(path) != ":memory:":
                path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(path), check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
        extra = {"companies": (("stage", "TEXT DEFAULT ''"), ("paused_until", "TEXT"), ("stage_at", "TEXT"),
                               ("description", "TEXT"), ("category", "TEXT")),
                 "edits": (("review", "TEXT DEFAULT 'edited'"), ("score", "INTEGER"), ("segment", "TEXT"), ("context", "TEXT")),
                 "replies": (("reason", "TEXT"), ("quote", "TEXT"), ("other_labels", "TEXT"), ("second_label", "TEXT"),
                             ("second_method", "TEXT"), ("disagreement", "REAL"))}
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.executescript(OUTREACH_SCHEMA)
            for table, cols_ in extra.items():   # older databases: add newer columns
                if self.pg:
                    for col, typ in cols_:
                        self.conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {typ}")
                else:
                    have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
                    for col, typ in cols_:
                        if col not in have:
                            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            self.conn.commit()

    # ---------------------------------------------------------------- small settings store (Google sign-in, state)
    def kv_get(self, key: str):
        rows = self._q("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else None

    def kv_set(self, key: str, value):
        self._x("INSERT INTO kv(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def kv_del(self, key: str):
        self._x("DELETE FROM kv WHERE key=?", (key,))

    def _x(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur

    def _q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # ---------------------------------------------------------------- runs
    def start_run(self, mode: str) -> int:
        return self._x("INSERT INTO runs(started_at, mode, status) VALUES (?,?, 'running')", (now_iso(), mode)).lastrowid

    def finish_run(self, run_id: int, status: str, total: int):
        self._x("UPDATE runs SET finished_at=?, status=?, total=? WHERE id=?", (now_iso(), status, total, run_id))

    # ---------------------------------------------------------------- dedupe
    def recently_checked(self, domain: str = "", name: str = "", days: int = 60) -> bool:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = self._q("SELECT 1 FROM companies WHERE last_checked >= ? AND (domain = ? OR lower(name) = lower(?)) LIMIT 1",
                       (cutoff, domain or "\u2400none", name or "\u2400none"))
        return bool(rows)

    # ---------------------------------------------------------------- save one company
    def save(self, run_id: int, res, status: str, reason: str, contact=None, other_emails=(), news=None, note="", bad_keys=()):
        """res is a loop.CompanyResult. news is a sources.NewsItem or None."""
        from .profile import describe, outcome_status
        t = now_iso()
        d = res.decision
        description, category = describe(res.pages)
        with self.lock:
            c = self.conn
            row = c.execute("SELECT id, first_seen FROM companies WHERE domain=?", (res.domain,)).fetchone()
            vals = dict(name=res.name, website=res.website, status=status, score=d.score if d else 0,
                        reason_key=d.reason_key if d else "", reason=reason,
                        funding_round=(news.round if news else None), news_title=(news.title if news else None),
                        news_url=(news.link if news else None), note=note, method=res.method,
                        last_checked=t, last_run_id=run_id, description=description, category=category)
            if row:
                cid = row["id"]
                if not news:  # keep the news a company originally came from
                    for k in ("funding_round", "news_title", "news_url"):
                        vals.pop(k)
                for k in ("description", "category"):     # keep what an earlier check found if this one found nothing
                    if not vals[k]:
                        vals.pop(k)
                sets = ", ".join(f"{k}=?" for k in vals)
                c.execute(f"UPDATE companies SET {sets} WHERE id=?", (*vals.values(), cid))
            else:
                vals.update(domain=res.domain, first_seen=t)
                cols = ", ".join(vals)
                cid = c.execute(f"INSERT INTO companies({cols}) VALUES ({','.join('?' * len(vals))})", tuple(vals.values())).lastrowid
            for kind, url, ok, pnote in res.attempts:
                chars = next((len(p.text) for p in res.pages if p.url == url), 0)
                c.execute("INSERT INTO pages(company_id, run_id, kind, url, ok, chars, note, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
                          (cid, run_id, kind, url, int(bool(ok)), chars, pnote or "", t))
            for key, f in (res.found or {}).items():
                if f.get("present"):
                    bad = int(key in bad_keys)
                    c.execute("INSERT INTO evidence(company_id, run_id, key, bad, quote, url) VALUES (?,?,?,?,?,?)",
                              (cid, run_id, key, bad, f["quote"], f["url"]))
            for i, outcome, score, signals, dnote in res.iterations:
                c.execute("INSERT INTO decisions(company_id, run_id, iteration, outcome, score, signals, note, created_at) VALUES (?,?,?,?,?,?,?,?)",
                          (cid, run_id, i, outcome, score, json.dumps(signals), dnote, t))
            if contact:
                c.execute("INSERT INTO contacts(company_id, run_id, email, name, title, source, confidence, verification, level, chosen) VALUES (?,?,?,?,?,?,?,?,?,1)",
                          (cid, run_id, contact.email, contact.name, contact.title, contact.source, contact.confidence, contact.verification, contact.level))
            for e in other_emails:
                c.execute("INSERT INTO contacts(company_id, run_id, email, source, chosen) VALUES (?,?,?, 'website', 0)", (cid, run_id, e))
            c.commit()
        src = f"From funding news: {news.title}" if news else f"Website given: {res.website or res.domain}"
        if not row:
            self.add_status(cid, "Discovered", src, t)
        self.add_status(cid, "Researching", f"{len(res.pages)} pages read", t)
        self.add_status(cid, outcome_status(status), reason, t)
        if status == "fit":
            self.add_status(cid, "Contact Identified" if contact else "Contact Unavailable",
                            (f"{contact.name or contact.email}, {contact.title or contact.source}" if contact else "Needs manual research"), t)
        return cid

    # ---------------------------------------------------------------- suppression list (never email again)
    def suppress(self, domain: str, email: str = "", reason: str = "") -> bool:
        cur = self._x("INSERT OR IGNORE INTO suppression(domain, email, reason, created_at) VALUES (?,?,?,?)",
                      (domain.lower(), email, reason[:300], now_iso()))
        return cur.rowcount == 1

    def suppressed(self, domain: str) -> dict | None:
        rows = self._q("SELECT * FROM suppression WHERE domain=?", ((domain or "").lower(),))
        return rows[0] if rows else None

    def suppression_list(self) -> list[dict]:
        return self._q("SELECT * FROM suppression ORDER BY id DESC")

    # ---------------------------------------------------------------- the brief's prospect statuses, with history
    def add_status(self, cid: int, status: str, note: str = "", at: str | None = None):
        last = self._q("SELECT status FROM status_history WHERE company_id=? ORDER BY id DESC LIMIT 1", (cid,))
        if last and last[0]["status"] == status:
            return
        self._x("INSERT INTO status_history(company_id, status, note, created_at) VALUES (?,?,?,?)",
                (cid, status, (note or "")[:300], at or now_iso()))

    def status_history(self, cid: int) -> list[dict]:
        return self._q("SELECT status, note, created_at FROM status_history WHERE company_id=? ORDER BY id", (cid,))

    # ---------------------------------------------------------------- read for the dashboard
    def leads(self, run_id: int | None = None) -> list[dict]:
        where, args = ("WHERE last_run_id=?", (run_id,)) if run_id else ("", ())
        out = []
        for c in self._q(f"SELECT * FROM companies {where} ORDER BY last_checked DESC, id DESC", args):
            cid, rid = c["id"], c["last_run_id"]
            ev = self._q("SELECT key, bad, quote, url FROM evidence WHERE company_id=? AND run_id=? ORDER BY id", (cid, rid))
            pages = self._q("SELECT kind, url, ok, note FROM pages WHERE company_id=? AND run_id=? ORDER BY id", (cid, rid))
            cts = self._q("SELECT * FROM contacts WHERE company_id=? AND run_id=? ORDER BY chosen DESC, id", (cid, rid))
            chosen = next((x for x in cts if x["chosen"]), None)
            out.append({
                "domain": c["domain"], "name": c["name"], "website": c["website"], "status": c["status"],
                "reason": c["reason"], "checked": (c["last_checked"] or "")[:10], "checked_at": c["last_checked"],
                "email": chosen["email"] if chosen else "", "contact_name": (chosen or {}).get("name") or "",
                "contact_title": (chosen or {}).get("title") or "", "contact_source": (chosen or {}).get("source") or "",
                "contact_level": (chosen or {}).get("level"),
                "description": c.get("description") or "", "category": c.get("category") or "",
                "funding_round": c.get("funding_round") or "", "score": c.get("score"),
                "confidence": (chosen or {}).get("confidence"), "verification": (chosen or {}).get("verification") or "",
                "other_emails": [x["email"] for x in cts if not x["chosen"]],
                "evidence": [{"key": e["key"], "bad": bool(e["bad"]), "quote": e["quote"], "url": e["url"]} for e in ev],
                "pages": [{"kind": p["kind"], "url": p["url"]} for p in pages if p["ok"]],
                "news": {"title": c["news_title"], "url": c["news_url"]} if c["news_title"] else None,
                "note": c["note"] or "",
                "stage": c.get("stage") or "", "paused_until": c.get("paused_until") or "",
                "history": self.status_history(cid),
            })
            out[-1]["prospect_status"] = out[-1]["history"][-1]["status"] if out[-1]["history"] else ""
        return out

    # ================================================================ outreach
    def company(self, domain: str = "", cid: int | None = None) -> dict | None:
        rows = self._q("SELECT * FROM companies WHERE id=?", (cid,)) if cid else self._q("SELECT * FROM companies WHERE domain=?", (domain,))
        return rows[0] if rows else None

    def lead(self, domain: str) -> dict | None:
        return next((l for l in self.leads() if l["domain"] == domain), None)

    def set_stage(self, cid: int, stage: str, paused_until: str | None = None):
        from .profile import FOR_STAGE
        self._x("UPDATE companies SET stage=?, paused_until=?, stage_at=? WHERE id=?", (stage, paused_until, now_iso(), cid))
        if stage in FOR_STAGE:
            self.add_status(cid, FOR_STAGE[stage], f"Out of office until {paused_until}" if stage == "paused" and paused_until else "")

    # ---------------------------------------------------------------- emails
    def add_email(self, **f) -> int:
        f.setdefault("created_at", now_iso())
        f.setdefault("status", "draft")
        for k in ("rules", "examples", "flags", "slots"):
            if k in f and not isinstance(f[k], str):
                f[k] = json.dumps(f[k])
        cols = ", ".join(f)
        return self._x(f"INSERT INTO emails({cols}) VALUES ({','.join('?' * len(f))})", tuple(f.values())).lastrowid

    def update_email(self, eid: int, **f):
        for k in ("rules", "examples", "flags", "slots"):
            if k in f and not isinstance(f[k], str):
                f[k] = json.dumps(f[k])
        sets = ", ".join(f"{k}=?" for k in f)
        self._x(f"UPDATE emails SET {sets} WHERE id=?", (*f.values(), eid))

    def claim_email_for_sending(self, eid: int) -> bool:
        """Atomically move a draft to 'sending'. False if it was already sent or being sent."""
        return self._x("UPDATE emails SET status='sending' WHERE id=? AND status='draft'", (eid,)).rowcount == 1

    def _email_row(self, e: dict) -> dict:
        for k in ("rules", "examples", "flags", "slots"):
            e[k] = json.loads(e[k]) if e.get(k) else []
        return e

    def email(self, eid: int) -> dict | None:
        rows = self._q("SELECT e.*, c.name AS company, c.domain FROM emails e JOIN companies c ON c.id=e.company_id WHERE e.id=?", (eid,))
        return self._email_row(rows[0]) if rows else None

    def emails(self, status: str | None = None, company_id: int | None = None) -> list[dict]:
        sql, args = "SELECT e.*, c.name AS company, c.domain FROM emails e JOIN companies c ON c.id=e.company_id WHERE 1=1", []
        if status:
            sql += " AND e.status=?"
            args.append(status)
        if company_id:
            sql += " AND e.company_id=?"
            args.append(company_id)
        return [self._email_row(e) for e in self._q(sql + " ORDER BY e.id DESC", args)]

    def sent_emails(self, company_id: int) -> list[dict]:
        return [self._email_row(e) for e in self._q(
            "SELECT * FROM emails WHERE company_id=? AND status='sent' ORDER BY sent_at", (company_id,))]

    # ---------------------------------------------------------------- edits and rules
    def add_edit(self, email_id, company_id, before, after, signals, evidence_keys, review="edited", score=None,
                 segment="", context=None):
        """One reviewed draft: what the system wrote, what the human sent (or why they rejected it), and the
        context needed to recognise the next situation it applies to. Kept together in one record."""
        self._x("INSERT INTO edits(email_id, company_id, before, after, signals, evidence_keys, created_at, review, score, segment, context) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (email_id, company_id, before, after, json.dumps(signals), json.dumps(evidence_keys), now_iso(), review, score,
                 segment, json.dumps(context or {})))

    def edits(self, limit: int = 50) -> list[dict]:
        out = self._q("SELECT d.*, c.name AS company FROM edits d LEFT JOIN companies c ON c.id=d.company_id ORDER BY d.id DESC LIMIT ?", (limit,))
        for d in out:
            d["signals"], d["evidence_keys"] = json.loads(d["signals"] or "[]"), json.loads(d["evidence_keys"] or "[]")
            d["context"] = json.loads(d.get("context") or "{}")
            d["review"] = d.get("review") or "edited"
        return out

    def rules(self, active_only: bool = False) -> list[dict]:
        return self._q("SELECT * FROM rules" + (" WHERE active=1" if active_only else "") + " ORDER BY active DESC, count DESC, id")

    def bump_rule(self, key: str, text: str, activate_at: int) -> dict:
        """Count one more edit of this kind; it becomes an active rule once it has repeated enough."""
        t = now_iso()
        with self.lock:
            c = self.conn
            row = c.execute("SELECT * FROM rules WHERE key=?", (key,)).fetchone()
            if row:
                n = row["count"] + 1
                newly = n >= activate_at and not row["active"] and row["source"] == "learned_pending"
                c.execute("UPDATE rules SET count=?, active=CASE WHEN ?=1 THEN 1 ELSE active END, source=CASE WHEN ?=1 THEN 'learned' ELSE source END, updated_at=? WHERE key=?",
                          (n, int(newly), int(newly), t, key))
            else:
                n, newly = 1, activate_at <= 1
                c.execute("INSERT INTO rules(key, text, source, count, active, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                          (key, text, "learned" if newly else "learned_pending", 1, int(newly), t, t))
            c.commit()
            return dict(c.execute("SELECT * FROM rules WHERE key=?", (key,)).fetchone()) | {"newly_active": bool(newly)}

    def add_rule(self, text: str) -> int:
        t = now_iso()
        return self._x("INSERT INTO rules(key, text, source, count, active, created_at, updated_at) VALUES (NULL,?, 'you', 0, 1, ?, ?)",
                       (text, t, t)).lastrowid

    def update_rule(self, rid: int, text: str | None = None, active: bool | None = None):
        if text is not None:
            self._x("UPDATE rules SET text=?, updated_at=? WHERE id=?", (text, now_iso(), rid))
        if active is not None:
            # turning a learned rule on or off is your decision from now on
            self._x("UPDATE rules SET active=?, source=CASE WHEN source='learned_pending' THEN 'learned' ELSE source END, updated_at=? WHERE id=?",
                    (int(active), now_iso(), rid))

    def delete_rule(self, rid: int):
        self._x("DELETE FROM rules WHERE id=?", (rid,))

    def phrases(self) -> list[str]:
        return [r["text"] for r in self._q("SELECT text FROM phrases ORDER BY id")]

    def add_phrase(self, text: str, source: str = "you"):
        self._x("INSERT OR IGNORE INTO phrases(text, source, created_at) VALUES (?,?,?)", (text, source, now_iso()))

    def delete_phrase(self, text: str):
        self._x("DELETE FROM phrases WHERE text=?", (text,))

    # ---------------------------------------------------------------- replies
    def add_reply(self, **f) -> int | None:
        cols = ", ".join(f)
        cur = self._x(f"INSERT OR IGNORE INTO replies({cols}) VALUES ({','.join('?' * len(f))})", tuple(f.values()))
        return cur.lastrowid if cur.rowcount else None

    def update_reply(self, rid: int, **f):
        sets = ", ".join(f"{k}=?" for k in f)
        self._x(f"UPDATE replies SET {sets} WHERE id=?", (*f.values(), rid))

    def reply(self, rid: int) -> dict | None:
        rows = self._q("SELECT r.*, c.name AS company, c.domain FROM replies r JOIN companies c ON c.id=r.company_id WHERE r.id=?", (rid,))
        return rows[0] if rows else None

    def replies(self) -> list[dict]:
        return self._q("SELECT r.*, c.name AS company, c.domain FROM replies r JOIN companies c ON c.id=r.company_id ORDER BY r.received_at DESC, r.id DESC")

    def known_message(self, gmail_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM replies WHERE gmail_id=? UNION SELECT 1 FROM emails WHERE gmail_id=?", (gmail_id, gmail_id)))

    # ---------------------------------------------------------------- meetings
    def add_meeting(self, company_id, ext_id, start_at, end_at, event_id, link) -> bool:
        cur = self._x("INSERT OR IGNORE INTO meetings(company_id, ext_id, start_at, end_at, status, event_id, link, created_at) VALUES (?,?,?,?, 'booked', ?,?,?)",
                      (company_id, ext_id, start_at, end_at, event_id, link, now_iso()))
        return cur.rowcount == 1

    def meetings(self) -> list[dict]:
        return self._q("SELECT m.*, c.name AS company, c.domain FROM meetings m JOIN companies c ON c.id=m.company_id WHERE m.status='booked' ORDER BY m.start_at")

    # ---------------------------------------------------------------- agent log and CRM
    def add_step(self, company_id, reply_id, step, tool, args, result, reason):
        self._x("INSERT INTO agent_steps(company_id, reply_id, step, tool, args, result, reason, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (company_id, reply_id, step, tool, json.dumps(args)[:4000], json.dumps(result)[:4000], (reason or "")[:500], now_iso()))

    def steps(self, company_id: int | None = None) -> list[dict]:
        sql = "SELECT s.*, c.name AS company, c.domain FROM agent_steps s JOIN companies c ON c.id=s.company_id"
        rows = self._q(sql + (" WHERE s.company_id=?" if company_id else "") + " ORDER BY s.id", (company_id,) if company_id else ())
        for r in rows:
            r["args"], r["result"] = json.loads(r["args"] or "{}"), json.loads(r["result"] or "{}")
        return rows

    def add_crm(self, company_id: int, action: str, note: str = ""):
        self._x("INSERT INTO crm(company_id, action, note, created_at) VALUES (?,?,?,?)", (company_id, action, note, now_iso()))

    def crm_log(self) -> list[dict]:
        return self._q("SELECT r.*, c.name AS company, c.domain FROM crm r JOIN companies c ON c.id=r.company_id ORDER BY r.id DESC LIMIT 300")
