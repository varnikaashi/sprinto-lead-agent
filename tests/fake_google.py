"""An offline stand-in for Google's sign-in, Gmail and Calendar APIs, used by the tests."""
from __future__ import annotations

import base64
import json
from email import message_from_bytes

from fakes import Resp

from scraper.google import CAL, GMAIL, TOKEN_URL


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


class FakeGoogle:
    def __init__(self, me="me@test.example"):
        self.me = me
        self.messages = {}           # id -> gmail-style message
        self.threads = {}            # thread id -> [message ids]
        self.events = {}             # event id -> event
        self.busy_blocks = []        # [(start_iso, end_iso)]
        self.token_calls = []
        self.fail_send = []          # status codes to return for the next sends, e.g. [503, 503]
        self.n = 0

    # ------------------------------------------------------------ helpers for tests
    def _id(self, p):
        self.n += 1
        return f"{p}{self.n}"

    def add_message(self, thread_id, frm, to, subject, body, date_s, headers=None):
        mid = self._id("m")
        hdrs = [{"name": "From", "value": frm}, {"name": "To", "value": to}, {"name": "Subject", "value": subject},
                {"name": "Message-ID", "value": f"<{mid}@mail.test>"}] + [{"name": k, "value": v} for k, v in (headers or {}).items()]
        self.messages[mid] = {"id": mid, "threadId": thread_id, "internalDate": str(int(date_s) * 1000),
                              "payload": {"mimeType": "text/plain", "headers": hdrs, "body": {"data": _b64(body)}}}
        self.threads.setdefault(thread_id, []).append(mid)
        return mid

    def reply(self, thread_id, frm, body, date_s, headers=None):
        first = self.messages[self.threads[thread_id][0]]
        subj = next(h["value"] for h in first["payload"]["headers"] if h["name"] == "Subject")
        return self.add_message(thread_id, frm, self.me, "Re: " + subj, body, date_s, headers)

    # ------------------------------------------------------------ the HTTP surface Google() uses
    def post(self, url, data=None, timeout=None):
        self.token_calls.append(dict(data or {}))
        if url != TOKEN_URL:
            return Resp(404, "{}", url, "application/json")
        if data.get("grant_type") == "authorization_code":
            if data.get("code") != "good-code" or not data.get("code_verifier"):
                return Resp(400, '{"error":"invalid_grant"}', url, "application/json")
            return Resp(200, json.dumps({"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600}), url, "application/json")
        if data.get("grant_type") == "refresh_token":
            return Resp(200, json.dumps({"access_token": "at-2", "expires_in": 3600}), url, "application/json")
        return Resp(400, "{}", url, "application/json")

    def request(self, method, url, headers=None, params=None, json=None, timeout=None, **kw):
        import json as J
        if not (headers or {}).get("Authorization", "").startswith("Bearer "):
            return Resp(401, '{"error":{"message":"no token"}}', url, "application/json")
        ok = lambda d: Resp(200, J.dumps(d), url, "application/json")  # noqa: E731
        path = url
        if method == "GET" and path == GMAIL + "/profile":
            return ok({"emailAddress": self.me})
        if method == "POST" and path == GMAIL + "/messages/send" and self.fail_send:
            return Resp(self.fail_send.pop(0), '{"error":{"message":"simulated failure"}}', url, "application/json")
        if method == "GET" and path == GMAIL + "/messages":
            who = (params or {}).get("q", "").split("from:")[-1].split()[0].lower()
            hits = [{"id": m["id"], "threadId": m["threadId"]} for m in self.messages.values()
                    if who in next(h["value"] for h in m["payload"]["headers"] if h["name"] == "From").lower()]
            return ok({"messages": hits[::-1]})
        if method == "POST" and path == GMAIL + "/messages/send":
            raw = base64.urlsafe_b64decode(json["raw"] + "=" * (-len(json["raw"]) % 4))
            msg = message_from_bytes(raw)
            tid = json.get("threadId") or self._id("t")
            mid = self._id("m")
            hdrs = [{"name": k, "value": v} for k, v in msg.items()] + [{"name": "Message-ID", "value": f"<{mid}@mail.test>"}]
            self.messages[mid] = {"id": mid, "threadId": tid, "internalDate": "1797800000000",
                                  "payload": {"mimeType": "text/plain", "headers": hdrs,
                                              "body": {"data": _b64(msg.get_payload(decode=True).decode())}}}
            self.threads.setdefault(tid, []).append(mid)
            return ok({"id": mid, "threadId": tid})
        if method == "GET" and path.startswith(GMAIL + "/messages/"):
            m = self.messages.get(path.rsplit("/", 1)[1])
            return ok(m) if m else Resp(404, "{}", url, "application/json")
        if method == "GET" and path.startswith(GMAIL + "/threads/"):
            tid = path.rsplit("/", 1)[1]
            return ok({"id": tid, "messages": [self.messages[i] for i in self.threads.get(tid, [])]})
        if method == "POST" and path == CAL + "/freeBusy":
            return ok({"calendars": {"primary": {"busy": [{"start": a, "end": b} for a, b in self.busy_blocks]}}})
        if method == "POST" and path == CAL + "/calendars/primary/events":
            if json["id"] in self.events:
                return Resp(409, '{"error":{"message":"The requested identifier already exists."}}', url, "application/json")
            ev = {**json, "htmlLink": f"https://calendar.test/{json['id']}", "hangoutLink": f"https://meet.test/{json['id'][:8]}"}
            self.events[json["id"]] = ev
            self.busy_blocks.append((json["start"]["dateTime"], json["end"]["dateTime"]))
            return ok(ev)
        if method == "GET" and path.startswith(CAL + "/calendars/primary/events/"):
            ev = self.events.get(path.rsplit("/", 1)[1])
            return ok(ev) if ev else Resp(404, "{}", url, "application/json")
        return Resp(404, '{"error":{"message":"not found"}}', url, "application/json")
