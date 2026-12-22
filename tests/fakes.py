"""Offline stand-ins: a fake HTTP session serving the fixture websites, and a fake Hunter API."""
from __future__ import annotations

import json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class Resp:
    def __init__(self, status=200, text="", url="", ctype="text/html; charset=utf-8"):
        self.status_code, self.text, self.url = status, text, url
        self.headers = {"Content-Type": ctype}

    def json(self):
        return json.loads(self.text)


class FakeSession:
    """routes: {url: Resp or callable(url, params, headers) -> Resp}. Unknown URLs return 404."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None, allow_redirects=True):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        r = self.routes.get(url) or self.routes.get(url.rstrip("/"))
        if callable(r):
            r = r(url, params or {}, headers or {})
        if r is None:
            return Resp(404, "not found", url)
        if not r.url:
            r.url = url
        return r


def site(folder: str, host: str) -> dict:
    """Serve tests/fixtures/<folder>/*.html at https://<host>/ ; index.html is the homepage."""
    routes = {}
    for f in (FIXTURES / folder).glob("*.html"):
        path = "/" if f.stem == "index" else "/" + f.stem
        routes[f"https://{host}{path}"] = Resp(200, f.read_text(encoding="utf-8"), f"https://{host}{path}")
    return routes


def hunter(emails_by_domain: dict, key: str = "test-key"):
    """A fake Hunter domain-search endpoint keyed by domain."""
    def handler(url, params, headers):
        if headers.get("X-API-KEY") != key:
            return Resp(401, '{"errors":[{"details":"bad key"}]}', url, "application/json")
        people = emails_by_domain.get(params.get("domain"), [])
        return Resp(200, json.dumps({"data": {"domain": params.get("domain"), "emails": people}}), url, "application/json")
    return {"https://api.hunter.io/v2/domain-search": handler}


def person(email, first, last, position, confidence, status):
    return {"value": email, "first_name": first, "last_name": last, "position": position,
            "confidence": confidence, "verification": {"status": status}}
