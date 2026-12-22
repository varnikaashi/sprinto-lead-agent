"""Finding and booking 30-minute intro calls. The rules are enforced here, in code, every time:
weekdays only, 10:00-18:00 IST, exactly 30 minutes, never back-to-back with another intro call,
no clash with anything on your calendar, and a minimum notice period."""
from __future__ import annotations

import hashlib
from datetime import datetime, time, timedelta, timezone

from .db import DB

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def tz_from(offset: str) -> timezone:
    sign = -1 if offset.strip().startswith("-") else 1
    h, m = offset.strip().lstrip("+-").split(":")
    return timezone(sign * timedelta(hours=int(h), minutes=int(m)))


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


class Scheduler:
    def __init__(self, settings: dict, db: DB, google=None, now=None):
        c = settings["scheduling"]
        self.c, self.db, self.g = c, db, google
        self.tz = tz_from(c["utc_offset"])
        self.length = timedelta(minutes=int(c["call_minutes"]))
        self.gap = timedelta(minutes=int(c["gap_between_intros_minutes"]))
        self.start_t, self.end_t = _hm(c["day_start"]), _hm(c["day_end"])
        self.days = {DAYS.index(d.lower()[:3]) for d in c["weekdays"]}
        self.notice = timedelta(hours=float(c["min_notice_hours"]))
        self._now = now or (lambda: datetime.now(self.tz))

    def now(self) -> datetime:
        return self._now().astimezone(self.tz)

    # ------------------------------------------------------------ what is already taken
    def intros(self) -> list[tuple[datetime, datetime, str]]:
        return [(datetime.fromisoformat(m["start_at"]), datetime.fromisoformat(m["end_at"]), m["company"] or m["domain"])
                for m in self.db.meetings()]

    def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        if not self.g:
            return []
        return [(datetime.fromisoformat(a), datetime.fromisoformat(b))
                for a, b in self.g.busy(start.isoformat(), end.isoformat())]

    # ------------------------------------------------------------ the rules
    def problems(self, start: datetime, busy=None, intros=None) -> list[str]:
        """Every reason this start time can't be booked. Empty list = allowed."""
        start = start.astimezone(self.tz)
        end = start + self.length
        out = []
        if start.weekday() not in self.days:
            out.append(f"{start:%A} is not a working day; calls are {', '.join(d.title() for d in self.c['weekdays'])} only.")
        if start.time() < self.start_t or end.time() > self.end_t or end.date() != start.date():
            out.append(f"Outside {self.c['day_start']}–{self.c['day_end']} IST.")
        if start < self.now() + self.notice:
            out.append(f"Less than {self.c['min_notice_hours']} hours from now.")
        if start.minute % 15 or start.second:
            out.append("Please pick a start on the quarter hour.")
        for a, b in (busy if busy is not None else self.busy(start, end)):
            if start < b and end > a:
                out.append(f"Clashes with something on your calendar ({a.astimezone(self.tz):%H:%M}–{b.astimezone(self.tz):%H:%M}).")
                break
        for a, b, who in (intros if intros is not None else self.intros()):
            if start < b + self.gap and end > a - self.gap:
                out.append(f"Too close to the intro call with {who} at {a.astimezone(self.tz):%H:%M}; "
                           f"intros need a {int(self.gap.total_seconds() // 60)}-minute gap.")
                break
        return out

    # ------------------------------------------------------------ finding slots
    def candidates(self, days: int | None = None, around: datetime | None = None) -> list[datetime]:
        """Every allowed start in the search window, earliest first."""
        days = int(days or self.c["search_days"])
        first = (around or self.now()).astimezone(self.tz).date()
        if around:
            first = max(self.now().date(), first - timedelta(days=2))
        window_start = datetime.combine(first, time(0), self.tz)
        window_end = window_start + timedelta(days=days + 1)
        busy, intros = self.busy(window_start, window_end), self.intros()
        out = []
        for d in range(days + 1):
            day = first + timedelta(days=d)
            t = datetime.combine(day, self.start_t, self.tz)
            while t + self.length <= datetime.combine(day, self.end_t, self.tz):
                if not self.problems(t, busy, intros):
                    out.append(t)
                t += timedelta(minutes=30)
        return out

    def offer(self, n: int | None = None) -> list[datetime]:
        """n slots on different days, alternating morning and afternoon, so the prospect has a real choice."""
        n = int(n or self.c["offer_count"])
        allc = self.candidates()
        by_day = {}
        for t in allc:
            by_day.setdefault(t.date(), []).append(t)
        picked = []
        for i, day in enumerate(sorted(by_day)):
            if len(picked) >= n:
                break
            want_pm = i % 2 == 1
            match = [t for t in by_day[day] if (t.hour >= 14) == want_pm]
            picked.append((match or by_day[day])[0])
        for t in allc:                          # fewer free days than slots wanted: fill with what is left
            if len(picked) >= n:
                break
            if t not in picked:
                picked.append(t)
        return sorted(picked[:n])

    def nearest(self, wanted: datetime, n: int = 3) -> list[datetime]:
        c = self.candidates(around=wanted)
        return sorted(sorted(c, key=lambda t: abs((t - wanted).total_seconds()))[:n])

    def label(self, t: datetime) -> str:
        t = t.astimezone(self.tz)
        return f"{t:%a} {t.day} {t:%b}, {t:%H:%M}–{(t + self.length):%H:%M} IST"

    def parse(self, date_str: str, time_str: str) -> datetime:
        d = datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
        return datetime.combine(d, _hm(time_str.strip()), self.tz)

    # ------------------------------------------------------------ booking
    def book(self, company: dict, attendee: str, start: datetime, description: str = "") -> dict:
        """Re-checks every rule against the live calendar, then creates the event and sends the invite.
        Safe to retry: the same company and time always map to the same event."""
        start = start.astimezone(self.tz)
        problems = self.problems(start)
        same = [m for m in self.db.meetings() if m["company_id"] == company["id"] and datetime.fromisoformat(m["start_at"]) == start]
        if same:
            return {"ok": True, "already": True, "meeting": same[0]}
        if problems:
            return {"ok": False, "problems": problems}
        if not self.g:
            return {"ok": False, "problems": ["Connect Google first, so the invite can be sent from your calendar."]}
        end = start + self.length
        ext = hashlib.sha1(f"{company['domain']}|{start.isoformat()}".encode()).hexdigest()   # 0-9a-f: valid event id
        ev = self.g.create_event(ext, self.c["event_title"].format(company=company.get("name") or company["domain"]),
                                 description, start.isoformat(), end.isoformat(), attendee)
        link = ev.get("hangoutLink") or ev.get("htmlLink") or ""
        self.db.add_meeting(company["id"], ext, start.isoformat(), end.isoformat(), ev.get("id", ext), link)
        return {"ok": True, "already": bool(ev.get("already_existed")), "link": link}
