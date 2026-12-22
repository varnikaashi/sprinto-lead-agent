"""Gmail and Google Calendar through Google's REST APIs, with plain `requests` (no Google libraries).

Sign-in is the standard flow for desktop apps: the dashboard sends you to Google, Google sends you back
to http://127.0.0.1:8765/oauth/callback, and the token is saved in data/google_token.json on your computer.
The OAuth client comes from config/google_client.json (downloaded from Google Cloud, see README).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from pathlib import Path
from urllib.parse import urlencode

import requests

from .config import DATA_DIR, ROOT

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
CAL = "https://www.googleapis.com/calendar/v3"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events",
]
CLIENT_FILE = ROOT / "config" / "google_client.json"
TOKEN_FILE = DATA_DIR / "google_token.json"
REDIRECT = "http://127.0.0.1:{port}/oauth/callback"


class GoogleError(Exception):
    """A Google call failed. The message is safe to show to the user."""


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class FileStore:
    """Keeps the Google sign-in in a file (local use)."""
    def __init__(self, path: Path):
        self.path = Path(path)

    def get(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else None
        except ValueError:
            return None

    def set(self, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(value, indent=1), encoding="utf-8")

    def delete(self):
        if self.path.exists():
            self.path.unlink()


class DBStore:
    """Keeps the Google sign-in in the database, so a hosted copy survives restarts."""
    def __init__(self, db, key: str = "google_token"):
        self.db, self.key = db, key

    def get(self):
        return self.db.kv_get(self.key)

    def set(self, value):
        self.db.kv_set(self.key, value)

    def delete(self):
        self.db.kv_del(self.key)


class Google:
    def __init__(self, session=None, client_file: Path = CLIENT_FILE, token_file: Path = TOKEN_FILE,
                 port: int = 8765, clock=time.time, store=None, public_url: str = ""):
        self.s = session or requests.Session()
        self.client_file, self.token_file = Path(client_file), Path(token_file)
        self.store = store or FileStore(self.token_file)
        public_url = (public_url or os.environ.get("PUBLIC_URL", "")).rstrip("/")
        self.redirect = f"{public_url}/oauth/callback" if public_url else REDIRECT.format(port=port)
        self.clock = clock
        self._pending = {}           # state -> PKCE verifier, for sign-ins in progress
        self._me = None

    # ------------------------------------------------------------ status
    def has_client(self) -> bool:
        return bool(os.environ.get("GOOGLE_CLIENT_ID")) or self.client_file.exists()

    def _client(self) -> dict:
        if os.environ.get("GOOGLE_CLIENT_ID"):
            return {"client_id": os.environ["GOOGLE_CLIENT_ID"], "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", "")}
        if not self.has_client():
            raise GoogleError("config/google_client.json is missing. See 'Connect Gmail and Calendar' in the README.")
        raw = json.loads(self.client_file.read_text(encoding="utf-8"))
        c = raw.get("installed") or raw.get("web") or raw
        if not c.get("client_id"):
            raise GoogleError("config/google_client.json has no client_id. Download the OAuth client again (type: Desktop app).")
        return c

    def _token(self) -> dict | None:
        return self.store.get()

    def _save_token(self, tok: dict):
        self.store.set(tok)

    def connected(self) -> bool:
        t = self._token()
        return bool(t and t.get("refresh_token"))

    def status(self) -> dict:
        return {"client_file": self.has_client(), "connected": self.connected(),
                "email": (self._token() or {}).get("email", "")}

    def disconnect(self):
        self.store.delete()
        self._me = None

    # ------------------------------------------------------------ sign-in
    def auth_url(self) -> str:
        c = self._client()
        state, verifier = secrets.token_urlsafe(16), secrets.token_urlsafe(48)
        self._pending[state] = verifier
        challenge = b64url(hashlib.sha256(verifier.encode()).digest())
        return AUTH_URL + "?" + urlencode({
            "client_id": c["client_id"], "redirect_uri": self.redirect, "response_type": "code",
            "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256", "include_granted_scopes": "true"})

    def finish_sign_in(self, code: str, state: str):
        verifier = self._pending.pop(state, None)
        if not verifier:
            raise GoogleError("This sign-in link has expired. Press Connect Google again.")
        c = self._client()
        r = self.s.post(TOKEN_URL, data={"code": code, "client_id": c["client_id"], "client_secret": c.get("client_secret", ""),
                                         "redirect_uri": self.redirect, "grant_type": "authorization_code",
                                         "code_verifier": verifier}, timeout=20)
        if r.status_code >= 400:
            raise GoogleError(f"Google refused the sign-in ({r.status_code}).")
        tok = r.json()
        if not tok.get("refresh_token"):
            raise GoogleError("Google did not return a long-lived token. Remove the app's access in your Google account and connect again.")
        tok["expires_at"] = self.clock() + int(tok.get("expires_in", 3600)) - 60
        self._save_token(tok)
        self._me = None
        tok["email"] = self.my_email()
        self._save_token(tok)

    def _access(self) -> str:
        tok = self._token()
        if not tok or not tok.get("refresh_token"):
            raise GoogleError("Gmail and Calendar are not connected. Press Connect Google.")
        if tok.get("access_token") and tok.get("expires_at", 0) > self.clock():
            return tok["access_token"]
        c = self._client()
        r = self.s.post(TOKEN_URL, data={"client_id": c["client_id"], "client_secret": c.get("client_secret", ""),
                                         "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"}, timeout=20)
        if r.status_code >= 400:
            raise GoogleError("Your Google sign-in has expired (test apps must reconnect every 7 days). Press Connect Google.")
        new = r.json()
        tok.update(access_token=new["access_token"], expires_at=self.clock() + int(new.get("expires_in", 3600)) - 60)
        self._save_token(tok)
        return tok["access_token"]

    def _call(self, method: str, url: str, **kw):
        h = {"Authorization": "Bearer " + self._access()}
        r = self.s.request(method, url, headers=h, timeout=30, **kw)
        if r.status_code >= 400:
            try:
                msg = r.json().get("error", {}).get("message", "")
            except ValueError:
                msg = ""
            err = GoogleError(f"Google said no ({r.status_code}){': ' + msg if msg else ''}.")
            err.status = r.status_code
            raise err
        return r.json() if r.text else {}

    # ------------------------------------------------------------ Gmail
    def my_email(self) -> str:
        if not self._me:
            self._me = self._call("GET", GMAIL + "/profile").get("emailAddress", "").lower()
        return self._me

    def send(self, to: str, subject: str, body: str, sender_name: str = "", thread_id: str = "",
             in_reply_to: str = "") -> dict:
        """Send a plain-text email. Returns {gmail_id, thread_id, message_id}."""
        m = EmailMessage()
        me = self.my_email()
        m["To"] = to
        m["From"] = f"{sender_name} <{me}>" if sender_name else me
        m["Subject"] = subject
        if in_reply_to:
            m["In-Reply-To"] = in_reply_to
            m["References"] = in_reply_to
        m.set_content(body)
        payload = {"raw": b64url(m.as_bytes())}
        if thread_id:
            payload["threadId"] = thread_id
        sent = self._call("POST", GMAIL + "/messages/send", json=payload)
        meta = self._call("GET", f"{GMAIL}/messages/{sent['id']}",
                          params={"format": "metadata", "metadataHeaders": "Message-ID"})
        mid = next((h["value"] for h in meta.get("payload", {}).get("headers", []) if h["name"].lower() == "message-id"), "")
        return {"gmail_id": sent["id"], "thread_id": sent.get("threadId", ""), "message_id": mid}

    def thread(self, thread_id: str) -> list[dict]:
        """Messages in a thread, oldest first: {gmail_id, from, to, subject, date, message_id, body, mine}."""
        data = self._call("GET", f"{GMAIL}/threads/{thread_id}", params={"format": "full"})
        me = self.my_email()
        out = []
        for m in data.get("messages", []):
            hdr = {h["name"].lower(): h["value"] for h in m.get("payload", {}).get("headers", [])}
            frm = parseaddr(hdr.get("from", ""))[1].lower()
            out.append({"gmail_id": m["id"], "from": frm, "from_raw": hdr.get("from", ""),
                        "to": [a for _, a in getaddresses([hdr.get("to", "")])],
                        "subject": hdr.get("subject", ""), "date": int(m.get("internalDate", "0")) // 1000,
                        "message_id": hdr.get("message-id", ""), "auto": _looks_automatic(hdr),
                        "body": _plain_text(m.get("payload", {})), "mine": frm == me})
        return out

    def search(self, query: str, limit: int = 25) -> list[dict]:
        """Message ids matching a Gmail search, newest first: [{id, threadId}]."""
        return self._call("GET", GMAIL + "/messages", params={"q": query, "maxResults": limit}).get("messages", [])

    # ------------------------------------------------------------ Calendar
    def busy(self, start_iso: str, end_iso: str) -> list[tuple[str, str]]:
        data = self._call("POST", CAL + "/freeBusy", json={"timeMin": start_iso, "timeMax": end_iso, "items": [{"id": "primary"}]})
        return [(b["start"], b["end"]) for b in data.get("calendars", {}).get("primary", {}).get("busy", [])]

    def create_event(self, event_id: str, title: str, description: str, start_iso: str, end_iso: str,
                     attendee: str, tz: str = "Asia/Kolkata") -> dict:
        """Create the event and email the invite. Re-sending the same event_id never makes a second event."""
        body = {"id": event_id, "summary": title, "description": description,
                "start": {"dateTime": start_iso, "timeZone": tz}, "end": {"dateTime": end_iso, "timeZone": tz},
                "attendees": [{"email": attendee}],
                "conferenceData": {"createRequest": {"requestId": event_id, "conferenceSolutionKey": {"type": "hangoutsMeet"}}}}
        try:
            ev = self._call("POST", CAL + "/calendars/primary/events",
                            params={"sendUpdates": "all", "conferenceDataVersion": 1}, json=body)
        except GoogleError as e:
            if getattr(e, "status", 0) != 409:     # 409 = this event id already exists: it was booked before
                raise
            ev = self._call("GET", f"{CAL}/calendars/primary/events/{event_id}")
            ev["already_existed"] = True
        return ev


# ---------------------------------------------------------------- message helpers
def _looks_automatic(hdr: dict) -> bool:
    return (hdr.get("auto-submitted", "no").lower() != "no" or "x-autoreply" in hdr or "x-autorespond" in hdr
            or hdr.get("precedence", "").lower() in ("auto_reply", "bulk", "junk"))


def _plain_text(payload: dict) -> str:
    """The text/plain body (or stripped HTML), without the quoted earlier messages."""
    def walk(p):
        mt = p.get("mimeType", "")
        data = (p.get("body") or {}).get("data")
        if mt == "text/plain" and data:
            return _unb64(data).decode("utf-8", "replace")
        for part in p.get("parts", []) or []:
            t = walk(part)
            if t:
                return t
        if mt == "text/html" and data:
            from bs4 import BeautifulSoup
            return BeautifulSoup(_unb64(data).decode("utf-8", "replace"), "html.parser").get_text("\n")
        return ""
    return strip_quoted(walk(payload))


def strip_quoted(text: str) -> str:
    lines = []
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        s = line.strip()
        if s.startswith(">"):
            continue
        low = s.lower()
        if (low.startswith("on ") and low.endswith("wrote:")) or low.startswith("-----original message") \
                or (low.startswith("from:") and lines):
            break
        lines.append(line.rstrip())
    return "\n".join(lines).strip()
