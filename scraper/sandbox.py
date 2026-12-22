"""A stand-in Gmail and Calendar for the eval harness: the real agent runs against it, so evals never send a real
email or create a real event. Failures can be planned per call to test the retry table."""
from __future__ import annotations

import itertools
from datetime import datetime

from .google import GoogleError


def _err(status: int, msg: str) -> GoogleError:
    e = GoogleError(f"Sandbox: {msg} ({status}).")
    e.status = status
    return e


class SandboxGoogle:
    def __init__(self, me: str = "growth@sprinto.test"):
        self.me = me
        self.threads: dict[str, list[dict]] = {}
        self.sent: list[dict] = []
        self.events: dict[str, dict] = {}
        self.busy_slots: list[tuple[str, str]] = []
        self.fail = {"send": [], "busy": [], "event": []}      # planned failures: a list of HTTP statuses, used up in order
        self.calls = {"send": 0, "busy": 0, "event": 0}
        self._ids = itertools.count(1)

    def connected(self) -> bool:
        return True

    def status(self) -> dict:
        return {"client_file": True, "connected": True, "email": self.me}

    def _maybe_fail(self, kind):
        self.calls[kind] += 1
        if self.fail[kind]:
            code = self.fail[kind].pop(0)
            raise _err(code, {"send": "send failed", "busy": "calendar timed out" if code >= 500 else "calendar refused",
                              "event": "calendar permission revoked" if code == 403 else "event failed"}[kind])

    # ---- Gmail
    def send(self, to, subject, body, sender_name="", thread_id="", in_reply_to=""):
        self._maybe_fail("send")
        n = next(self._ids)
        tid = thread_id or f"t{n}"
        msg = {"gmail_id": f"m{n}", "from": self.me, "to": to, "subject": subject, "body": body, "mine": True,
               "date": int(datetime.now().timestamp()) + n, "message_id": f"<m{n}@sandbox>", "thread_id": tid}
        self.threads.setdefault(tid, []).append(msg)
        self.sent.append(msg)
        return {"gmail_id": msg["gmail_id"], "thread_id": tid, "message_id": msg["message_id"]}

    def prospect_says(self, thread_id: str, body: str, frm: str = "info@dayoneconsulting.in", auto: bool = False):
        n = next(self._ids)
        msgs = self.threads.setdefault(thread_id, [])
        subj = "Re: " + (msgs[0]["subject"] if msgs else "")
        msgs.append({"gmail_id": f"p{n}", "from": frm, "to": self.me, "subject": subj, "body": body, "mine": False,
                     "date": int(datetime.now().timestamp()) + 100 + n, "message_id": f"<p{n}@prospect>", "auto": auto})

    def thread(self, thread_id):
        return [dict(m) for m in self.threads.get(thread_id, [])]

    def search(self, query, limit=25):
        return []

    # ---- Calendar
    def busy(self, start_iso, end_iso):
        self._maybe_fail("busy")
        return list(self.busy_slots)

    def create_event(self, event_id, title, description, start_iso, end_iso, attendee, tz="Asia/Kolkata"):
        self._maybe_fail("event")
        if event_id in self.events:
            return {**self.events[event_id], "already": True}
        ev = {"id": event_id, "start": start_iso, "end": end_iso, "attendee": attendee, "title": title, "link": ""}
        self.events[event_id] = ev
        return ev
