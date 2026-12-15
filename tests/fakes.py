"""In-memory stand-ins for cal.com and the Claude client."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)  # Mon Dec 14, 10:00 AM in New York

EVENT_TYPES = [
    {"id": 11, "title": "15 Min Meeting", "slug": "15min", "lengthInMinutes": 15},
    {"id": 12, "title": "30 Min Meeting", "slug": "30min", "lengthInMinutes": 30},
    {"id": 13, "title": "Flexible", "slug": "flex", "lengthInMinutes": 30, "lengthInMinutesOptions": [30, 45, 60]},
]


def booking(uid: str, start: str, end: str, title: str = "30 Min Meeting between Pat and Sam",
            status: str = "accepted", name: str = "Sam Lee", email: str = "sam@example.com",
            event_type_id: int = 12) -> dict[str, Any]:
    return {
        "uid": uid, "title": title, "start": start, "end": end, "status": status,
        "duration": 30, "eventType": {"id": event_type_id, "slug": "30min"},
        "attendees": [{"name": name, "email": email, "timeZone": "America/New_York"}],
        "location": "https://app.cal.com/video/abc",
    }


class FakeCal:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.cancel_reasons: dict[str, Any] = {}
        # Open 30-min slots (UTC). Thu Dec 17: 9:00 AM, 1:00 PM, 2:30 PM, 4:00 PM, 5:30 PM New York.
        self.open = {
            "2026-12-17": ["2026-12-17T14:00:00.000Z", "2026-12-17T18:00:00.000Z",
                           "2026-12-17T19:30:00.000Z", "2026-12-17T21:00:00.000Z",
                           "2026-12-17T22:30:00.000Z"],
            # Mon Dec 14: 9:00 AM (past at NOW), 4:00 PM, 5:00 PM New York
            "2026-12-14": ["2026-12-14T14:00:00.000Z", "2026-12-14T21:00:00.000Z",
                           "2026-12-14T22:00:00.000Z"],
        }
        self.bookings = {
            "bk_3pm": booking("bk_3pm", "2026-12-14T20:00:00.000Z", "2026-12-14T20:30:00.000Z",
                              title="Investor sync", name="Dana Ortiz", email="dana@fund.vc"),
            "bk_tom": booking("bk_tom", "2026-12-15T15:00:00.000Z", "2026-12-15T15:30:00.000Z"),
            "bk_gone": booking("bk_gone", "2026-12-15T17:00:00.000Z", "2026-12-15T17:30:00.000Z",
                               title="Old call", status="cancelled"),
        }

    def me(self):
        return {"id": 1, "username": "pat", "name": "Pat Founder", "email": "pat@startup.io",
                "timeZone": "America/New_York"}

    def event_types(self, username=None):
        self.calls.append(("event_types", username))
        return EVENT_TYPES

    def slots(self, event_type_id, start_utc, end_utc, time_zone, duration=None, reschedule_uid=None):
        self.calls.append(("slots", dict(event_type_id=event_type_id, start=start_utc, end=end_utc,
                                         tz=time_zone, duration=duration, reschedule=reschedule_uid)))
        out = {}
        for day, starts in self.open.items():
            picked = [{"start": s} for s in starts if start_utc <= s < end_utc]
            if picked:
                out[day] = picked
        return out

    def list_bookings(self, *, status=None, after_start=None, before_end=None, **kw):
        self.calls.append(("list_bookings", dict(status=status, after=after_start, before=before_end)))
        items = list(self.bookings.values())
        if status == "upcoming":
            items = [b for b in items if b["status"] != "cancelled"]
        if after_start:
            items = [b for b in items if b["start"] >= after_start]
        if before_end:
            items = [b for b in items if b["end"] <= before_end]
        return items

    def get_booking(self, uid):
        from app.calcom import CalComError
        if uid not in self.bookings:
            raise CalComError(404, "Booking not found")
        return self.bookings[uid]

    def create_booking(self, payload):
        self.calls.append(("create", payload))
        return booking("bk_new", payload["start"], payload["start"].replace("T18:00", "T18:30"),
                       name=payload["attendee"]["name"], email=payload["attendee"]["email"])

    def cancel_booking(self, uid, reason=None):
        self.calls.append(("cancel", uid))
        self.cancel_reasons[uid] = reason
        return self.bookings[uid] | {"status": "cancelled"}

    def reschedule_booking(self, uid, start_utc, reason=None, rescheduled_by=None):
        self.calls.append(("reschedule", dict(uid=uid, start=start_utc, by=rescheduled_by)))
        return self.bookings[uid] | {"uid": "bk_moved", "start": start_utc}

    def names(self):
        return [c[0] for c in self.calls]


def text(t: str):
    return SimpleNamespace(type="text", text=t)


def tool_use(name: str, args: dict, id: str = "tu_1"):
    return SimpleNamespace(type="tool_use", name=name, input=args, id=id)


def response(*blocks, stop: str | None = None):
    if stop is None:
        stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    return SimpleNamespace(stop_reason=stop, content=list(blocks))


class FakeLLM:
    """Returns scripted responses and records every request."""

    def __init__(self, script):
        self.script = list(script)
        self.requests: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        item = self.script.pop(0)
        return item(kwargs) if callable(item) else item
