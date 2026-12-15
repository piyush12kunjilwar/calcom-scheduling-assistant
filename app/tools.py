"""Tools the model can call, and the code that runs them.

Read tools (event types, availability, bookings) run immediately.

Write tools never touch cal.com directly. `propose_booking`,
`propose_cancellation` and `propose_reschedule` validate the request (the slot
is really free, the booking exists and can be changed) and stage a
PendingAction. The change happens only when the user confirms it in a later
turn, either by clicking Confirm in the UI or by saying yes, which makes the
model call `confirm_action`. The executor refuses to confirm an action in the
same turn it was proposed, so the model cannot skip the user's approval.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .calcom import CalComClient, CalComError
from .timeutil import (
    day_bounds_utc,
    human,
    human_time,
    local_iso,
    parse_api,
    parse_day,
    parse_local,
    to_utc_z,
)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_SLOT_RANGE_DAYS = 14
MAX_SLOTS_RETURNED = 40

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "list_event_types",
        "description": (
            "List the user's cal.com event types (meeting templates such as a 15, 30 or 60 minute "
            "meeting). Every booking needs an event type id. Pick the one whose length matches what "
            "the user asked for."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "find_available_slots",
        "description": (
            "Find open times on the user's calendar for an event type. Dates are in the user's time "
            "zone. Use earliest_time/latest_time to narrow to part of a day (e.g. afternoon = "
            "12:00-17:00). Pass reschedule_booking_uid when looking for a new time for an existing "
            "booking, so its current slot counts as free."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "event_type_id": {"type": "integer", "description": "Event type id. Optional when reschedule_booking_uid is given."},
                "date_from": {"type": "string", "description": "First local date, YYYY-MM-DD."},
                "date_to": {"type": "string", "description": "Last local date, YYYY-MM-DD (inclusive). Max 14 days after date_from."},
                "earliest_time": {"type": "string", "description": "Optional local time HH:MM. Only slots starting at or after this."},
                "latest_time": {"type": "string", "description": "Optional local time HH:MM. Only slots ending at or before this."},
                "duration_minutes": {"type": "integer", "description": "Optional length, for event types that allow several lengths."},
                "reschedule_booking_uid": {"type": "string", "description": "Optional uid of a booking being moved."},
            },
            "required": ["date_from", "date_to"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_bookings",
        "description": (
            "List the user's bookings. Use it for 'what's on my calendar', and to find the booking the "
            "user means before cancelling or moving it ('my 3pm', 'the call with Sarah'). status "
            "'active' (default) means not cancelled or rejected, past or future. Without dates, "
            "'active' returns upcoming bookings."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "date_from": {"type": "string", "description": "Optional first local date, YYYY-MM-DD."},
                "date_to": {"type": "string", "description": "Optional last local date, YYYY-MM-DD (inclusive)."},
                "status": {"type": "string", "enum": ["active", "upcoming", "past", "cancelled", "unconfirmed"]},
                "search": {"type": "string", "description": "Optional text matched against title, attendee names and emails."},
                "limit": {"type": "integer", "description": "Max bookings to return (default 25)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_booking",
        "description": (
            "Stage a new booking for the user's confirmation. Checks that the time is free. Does NOT "
            "book: the user must confirm first. Requires the attendee's name and email."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "event_type_id": {"type": "integer"},
                "start": {"type": "string", "description": "Local start time in the user's zone, YYYY-MM-DDTHH:MM."},
                "attendee_name": {"type": "string"},
                "attendee_email": {"type": "string"},
                "attendee_time_zone": {"type": "string", "description": "Optional IANA zone of the attendee. Defaults to the user's zone."},
                "duration_minutes": {"type": "integer", "description": "Optional, only if the event type allows several lengths."},
                "guests": {"type": "array", "items": {"type": "string"}, "description": "Optional extra guest emails."},
                "notes": {"type": "string", "description": "Optional short purpose, e.g. 'Intro call with candidate'."},
            },
            "required": ["event_type_id", "start", "attendee_name", "attendee_email"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_cancellation",
        "description": "Stage cancelling a booking for the user's confirmation. Does NOT cancel until confirmed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "booking_uid": {"type": "string"},
                "reason": {"type": "string", "description": "Reason shared with attendees. If the user gave none, leave it out and a polite default is used."},
            },
            "required": ["booking_uid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_reschedule",
        "description": (
            "Stage moving a booking to a new time for the user's confirmation. Checks that the new time "
            "is free. Does NOT move it until confirmed."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "booking_uid": {"type": "string"},
                "new_start": {"type": "string", "description": "Local start time in the user's zone, YYYY-MM-DDTHH:MM."},
                "reason": {"type": "string", "description": "Optional reason shared with attendees."},
            },
            "required": ["booking_uid", "new_start"],
            "additionalProperties": False,
        },
    },
    {
        "name": "confirm_action",
        "description": (
            "Carry out a staged action after the user has explicitly approved it in their latest "
            "message (yes, confirm, go ahead, book it). Never call it in the same turn as the proposal."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"action_id": {"type": "string"}},
            "required": ["action_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "discard_action",
        "description": "Drop a staged action the user declined or no longer wants.",
        "input_schema": {
            "type": "object",
            "properties": {"action_id": {"type": "string"}},
            "required": ["action_id"],
            "additionalProperties": False,
        },
    },
]

TOOL_LABELS = {
    "list_event_types": "Looked up event types",
    "find_available_slots": "Checked availability",
    "list_bookings": "Read bookings",
    "propose_booking": "Prepared a booking",
    "propose_cancellation": "Prepared a cancellation",
    "propose_reschedule": "Prepared a reschedule",
    "confirm_action": "Applied the change in cal.com",
    "discard_action": "Dropped the proposal",
}


DEFAULT_CANCEL_REASON = "Sorry, I need to cancel this meeting."


class ToolInputError(Exception):
    """Bad or impossible input. The message goes back to the model so it can recover."""


@dataclass
class PendingAction:
    id: str
    kind: str  # create | cancel | reschedule
    turn: int
    card: dict[str, Any]
    payload: dict[str, Any]
    status: str = "pending"  # pending | done | failed | discarded | superseded
    result: dict[str, Any] | None = None
    error: str | None = None
    reported: bool = False  # completion already sent to the UI

    def public(self) -> dict[str, Any]:
        return {"action_id": self.id, "kind": self.kind, "status": self.status, **self.card}


@dataclass
class ToolExecutor:
    cal: CalComClient
    tz: ZoneInfo
    profile: dict[str, Any]
    now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    turn: int = 0
    actions: dict[str, PendingAction] = field(default_factory=dict)
    _event_types: list[dict[str, Any]] | None = None

    # -- dispatch ------------------------------------------------------------------

    def run(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        """Run a tool. Returns (json result, is_error)."""
        handler = getattr(self, f"tool_{name}", None)
        if handler is None:
            return json.dumps({"error": f"Unknown tool {name}"}), True
        try:
            return json.dumps(handler(**(args or {})), default=str), False
        except ToolInputError as exc:
            return json.dumps({"error": str(exc)}), True
        except CalComError as exc:
            return json.dumps({"error": f"cal.com rejected the request: {exc.message}", "status": exc.status}), True
        except TypeError as exc:
            return json.dumps({"error": f"Bad arguments: {exc}"}), True

    def begin_turn(self) -> None:
        self.turn += 1

    def pending(self) -> list[PendingAction]:
        return [a for a in self.actions.values() if a.status == "pending"]

    # -- formatting ------------------------------------------------------------------

    def _booking_view(self, b: dict[str, Any]) -> dict[str, Any]:
        start = parse_api(b["start"])
        end = parse_api(b["end"]) if b.get("end") else None
        attendees = [{"name": a.get("name"), "email": a.get("email")} for a in b.get("attendees") or []]
        event_type = b.get("eventType") or {}
        location = b.get("location") or b.get("meetingUrl")
        return {
            "uid": b.get("uid"),
            "title": b.get("title"),
            "when": human(start, self.tz),
            "start": local_iso(start, self.tz),
            "end": local_iso(end, self.tz) if end else None,
            "duration_minutes": b.get("duration") or (int((end - start).total_seconds() // 60) if end else None),
            "status": b.get("status"),
            "attendees": attendees,
            "guests": b.get("guests") or [],
            "event_type_id": event_type.get("id") or b.get("eventTypeId"),
            "location": location if isinstance(location, str) else None,
        }

    def _event_type_view(self, et: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": et.get("id"),
            "title": et.get("title"),
            "slug": et.get("slug"),
            "length_minutes": et.get("lengthInMinutes") or et.get("length"),
            "length_options": et.get("lengthInMinutesOptions") or [],
            "hidden": bool(et.get("hidden")),
        }

    def event_types(self) -> list[dict[str, Any]]:
        if self._event_types is None:
            raw = self.cal.event_types(self.profile.get("username"))
            self._event_types = [self._event_type_view(et) for et in raw]
        return self._event_types

    def _event_type(self, event_type_id: int) -> dict[str, Any]:
        for et in self.event_types():
            if et["id"] == event_type_id:
                return et
        ids = ", ".join(f"{e['id']} ({e['title']})" for e in self.event_types())
        raise ToolInputError(f"No event type with id {event_type_id}. Available: {ids}")

    def _parse_start(self, value: str) -> datetime:
        try:
            dt = parse_local(value, self.tz)
        except ValueError as exc:
            raise ToolInputError(f"Could not read start time {value!r}; use YYYY-MM-DDTHH:MM.") from exc
        if dt <= self.now_fn():
            raise ToolInputError(f"{human(dt, self.tz)} is in the past.")
        return dt

    def _open_slots(self, event_type_id: int, day_from, day_to, duration: int | None = None,
                    reschedule_uid: str | None = None) -> list[tuple[datetime, datetime | None]]:
        start_utc, end_utc = day_bounds_utc(day_from, day_to, self.tz)
        by_day = self.cal.slots(event_type_id, start_utc, end_utc, self.tz.key, duration, reschedule_uid)
        out = []
        for items in by_day.values():
            for s in items:
                st = parse_api(s["start"])
                en = parse_api(s["end"]) if s.get("end") else None
                out.append((st, en))
        out.sort(key=lambda p: p[0])
        return out

    def _require_free(self, event_type_id: int, start: datetime, duration: int | None,
                      reschedule_uid: str | None = None) -> None:
        day = start.astimezone(self.tz).date()
        slots = self._open_slots(event_type_id, day, day, duration, reschedule_uid)
        if any(abs((s - start).total_seconds()) < 60 for s, _ in slots):
            return
        later = [s for s, _ in slots if s > self.now_fn()]
        options = ", ".join(human_time(s, self.tz) for s in later[:8]) or "none"
        raise ToolInputError(
            f"{human(start, self.tz)} is not available. Open start times that day: {options}."
        )

    def _supersede_older(self) -> None:
        for a in self.actions.values():
            if a.status == "pending" and a.turn < self.turn:
                a.status = "superseded"

    def _stage(self, kind: str, card: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        self._supersede_older()
        action = PendingAction(id=f"act_{uuid.uuid4().hex[:8]}", kind=kind, turn=self.turn, card=card, payload=payload)
        self.actions[action.id] = action
        return {
            "action_id": action.id,
            "status": "awaiting_user_confirmation",
            "summary": card,
            "next_step": "Show the user this summary in one or two lines and ask them to confirm. "
                         "Do not say it is done.",
        }

    # -- read tools --------------------------------------------------------------------

    def tool_list_event_types(self) -> dict[str, Any]:
        types = self.event_types()
        return {"event_types": types, "count": len(types)}

    def tool_find_available_slots(self, date_from: str, date_to: str, event_type_id: int | None = None,
                                  earliest_time: str | None = None, latest_time: str | None = None,
                                  duration_minutes: int | None = None,
                                  reschedule_booking_uid: str | None = None) -> dict[str, Any]:
        try:
            d_from, d_to = parse_day(date_from), parse_day(date_to)
        except ValueError as exc:
            raise ToolInputError("Dates must be YYYY-MM-DD.") from exc
        if d_to < d_from:
            d_from, d_to = d_to, d_from
        if (d_to - d_from).days > MAX_SLOT_RANGE_DAYS:
            raise ToolInputError(f"Search at most {MAX_SLOT_RANGE_DAYS} days at a time.")

        if reschedule_booking_uid:
            booking = self.cal.get_booking(reschedule_booking_uid)
            view = self._booking_view(booking)
            event_type_id = event_type_id or view["event_type_id"]
            duration_minutes = duration_minutes or view["duration_minutes"]
        if not event_type_id:
            raise ToolInputError("event_type_id is required (call list_event_types).")

        et = self._event_type(event_type_id)
        if duration_minutes and duration_minutes == et["length_minutes"]:
            duration_minutes = None  # default length; some event types reject an explicit duration

        def hhmm(v: str | None) -> time | None:
            if not v:
                return None
            try:
                return time.fromisoformat(v.strip()[:5])
            except ValueError as exc:
                raise ToolInputError(f"Times must be HH:MM, got {v!r}.") from exc

        lo, hi = hhmm(earliest_time), hhmm(latest_time)
        length = timedelta(minutes=duration_minutes or et["length_minutes"] or 30)
        now = self.now_fn()

        days: dict[str, list[dict[str, str]]] = {}
        total = 0
        for start, end in self._open_slots(event_type_id, d_from, d_to, duration_minutes, reschedule_booking_uid):
            if start <= now:
                continue
            local_start = start.astimezone(self.tz)
            local_end = (end or start + length).astimezone(self.tz)
            if lo and local_start.time() < lo:
                continue
            if hi and (local_end.time() > hi or local_end.date() > local_start.date()):
                continue
            key = local_start.strftime("%Y-%m-%d (%A)")
            days.setdefault(key, [])
            if total < MAX_SLOTS_RETURNED:
                days[key].append({"start": local_iso(start, self.tz), "label": human_time(start, self.tz)})
            total += 1

        result: dict[str, Any] = {
            "event_type": {"id": et["id"], "title": et["title"]},
            "duration_minutes": int(length.total_seconds() // 60),
            "time_zone": self.tz.key,
            "days": days,
            "total_open_slots": total,
        }
        if total > MAX_SLOTS_RETURNED:
            result["note"] = f"Showing the first {MAX_SLOTS_RETURNED}. Narrow the range to see more."
        if total == 0:
            result["note"] = "No open slots in this range."
        return result

    def tool_list_bookings(self, date_from: str | None = None, date_to: str | None = None,
                           status: str = "active", search: str | None = None,
                           limit: int = 25) -> dict[str, Any]:
        status = status or "active"
        after = before = None
        if date_from or date_to:
            try:
                d_from = parse_day(date_from or date_to)
                d_to = parse_day(date_to or date_from)
            except ValueError as exc:
                raise ToolInputError("Dates must be YYYY-MM-DD.") from exc
            if d_to < d_from:
                d_from, d_to = d_to, d_from
            after, before = day_bounds_utc(d_from, d_to, self.tz)

        api_status = None if status == "active" else status
        if status == "active" and not after:
            api_status = "upcoming"
        raw = self.cal.list_bookings(status=api_status, after_start=after, before_end=before)

        views = [self._booking_view(b) for b in raw if b.get("start")]
        # Re-check the status filter locally so the result is right even if the API is loose.
        now_local = local_iso(self.now_fn(), self.tz)
        keep = {
            "active": lambda v: v["status"] not in {"cancelled", "rejected"},
            "upcoming": lambda v: v["status"] not in {"cancelled", "rejected"} and (v["end"] or v["start"]) >= now_local,
            "past": lambda v: v["status"] not in {"cancelled", "rejected"} and (v["end"] or v["start"]) < now_local,
            "cancelled": lambda v: v["status"] in {"cancelled", "rejected"},
            "unconfirmed": lambda v: v["status"] in {"pending", "awaiting_host"},
        }.get(status)
        if keep:
            views = [v for v in views if keep(v)]
        if search:
            needle = search.lower()
            views = [
                v for v in views
                if needle in (v["title"] or "").lower()
                or any(needle in (a.get("name") or "").lower() or needle in (a.get("email") or "").lower()
                       for a in v["attendees"])
            ]
        views.sort(key=lambda v: v["start"], reverse=(status in {"past", "cancelled"}))
        limit = max(1, min(int(limit or 25), 100))
        return {"time_zone": self.tz.key, "count": len(views), "bookings": views[:limit]}

    # -- write tools (staged) -------------------------------------------------------------

    def tool_propose_booking(self, event_type_id: int, start: str, attendee_name: str, attendee_email: str,
                             attendee_time_zone: str | None = None, duration_minutes: int | None = None,
                             guests: list[str] | None = None, notes: str | None = None) -> dict[str, Any]:
        et = self._event_type(event_type_id)
        name = (attendee_name or "").strip()
        email = (attendee_email or "").strip()
        if not name:
            raise ToolInputError("Ask the user for the attendee's name.")
        if not EMAIL_RE.match(email):
            raise ToolInputError(f"{email!r} is not a valid email. Ask the user for the attendee's email.")
        bad_guests = [g for g in guests or [] if not EMAIL_RE.match(g)]
        if bad_guests:
            raise ToolInputError(f"Invalid guest emails: {', '.join(bad_guests)}")

        if duration_minutes and duration_minutes != et["length_minutes"]:
            if duration_minutes not in et["length_options"]:
                raise ToolInputError(
                    f"'{et['title']}' is {et['length_minutes']} minutes and does not offer {duration_minutes}. "
                    "Pick an event type with that length."
                )
        else:
            duration_minutes = None
        length = duration_minutes or et["length_minutes"]

        start_dt = self._parse_start(start)
        self._require_free(event_type_id, start_dt, duration_minutes)

        attendee_tz = attendee_time_zone or self.tz.key
        payload: dict[str, Any] = {
            "start": to_utc_z(start_dt),
            "eventTypeId": event_type_id,
            "attendee": {"name": name, "email": email, "timeZone": attendee_tz, "language": "en"},
        }
        if duration_minutes:
            payload["lengthInMinutes"] = duration_minutes
        if guests:
            payload["guests"] = guests
        if notes:
            payload["bookingFieldsResponses"] = {"notes": notes[:500]}

        end_dt = start_dt + timedelta(minutes=length or 0)
        card = {
            "title": f"Book {et['title']}",
            "when": f"{human(start_dt, self.tz)} - {human_time(end_dt, self.tz)}",
            "with": f"{name} <{email}>" + (f" + {len(guests)} guest(s)" if guests else ""),
            "details": notes or "",
        }
        return self._stage("create", card, payload)

    def tool_propose_cancellation(self, booking_uid: str, reason: str | None = None) -> dict[str, Any]:
        # cal.com rejects a cancellation without a reason, and attendees see it.
        reason = (reason or "").strip() or DEFAULT_CANCEL_REASON
        view = self._booking_view(self.cal.get_booking(booking_uid))
        if view["status"] in {"cancelled", "rejected"}:
            raise ToolInputError(f"That booking is already {view['status']}.")
        card = {
            "title": f"Cancel {view['title']}",
            "when": view["when"],
            "with": ", ".join(a["name"] or a["email"] for a in view["attendees"]),
            "details": f"Reason: {reason}",
        }
        return self._stage("cancel", card, {"uid": booking_uid, "reason": reason})

    def tool_propose_reschedule(self, booking_uid: str, new_start: str, reason: str | None = None) -> dict[str, Any]:
        view = self._booking_view(self.cal.get_booking(booking_uid))
        if view["status"] not in {"accepted", "pending"}:
            raise ToolInputError(f"A {view['status']} booking cannot be rescheduled.")
        start_dt = self._parse_start(new_start)
        if local_iso(start_dt, self.tz) == view["start"]:
            raise ToolInputError("That is the booking's current time.")
        if view["event_type_id"]:
            self._require_free(view["event_type_id"], start_dt, None, booking_uid)
        card = {
            "title": f"Move {view['title']}",
            "when": f"{view['when']}  ->  {human(start_dt, self.tz)}",
            "with": ", ".join(a["name"] or a["email"] for a in view["attendees"]),
            "details": f"Reason: {reason}" if reason else "",
        }
        payload = {"uid": booking_uid, "start": to_utc_z(start_dt), "reason": reason}
        return self._stage("reschedule", card, payload)

    # -- confirmation -------------------------------------------------------------------

    def tool_confirm_action(self, action_id: str) -> dict[str, Any]:
        action = self.actions.get(action_id)
        if action is None:
            raise ToolInputError(f"No staged action {action_id}.")
        if action.turn >= self.turn:
            raise ToolInputError(
                "The user has not seen this proposal yet. Show it and wait for their reply before confirming."
            )
        return self.execute(action)

    def tool_discard_action(self, action_id: str) -> dict[str, Any]:
        action = self.actions.get(action_id)
        if action is None:
            raise ToolInputError(f"No staged action {action_id}.")
        if action.status == "pending":
            action.status = "discarded"
        return {"action_id": action_id, "status": action.status}

    def execute(self, action: PendingAction) -> dict[str, Any]:
        """Apply a staged action to cal.com. Called after the user approved it."""
        if action.status != "pending":
            raise ToolInputError(f"This action is {action.status}; nothing to do.")
        p = action.payload
        try:
            if action.kind == "create":
                booking = self.cal.create_booking(p)
            elif action.kind == "cancel":
                booking = self.cal.cancel_booking(p["uid"], p.get("reason"))
            elif action.kind == "reschedule":
                booking = self.cal.reschedule_booking(
                    p["uid"], p["start"], p.get("reason"), self.profile.get("email"))
            else:  # pragma: no cover
                raise ToolInputError(f"Unknown action kind {action.kind}")
        except CalComError as exc:
            action.status = "failed"
            action.error = exc.message
            raise
        action.status = "done"
        view = self._booking_view(booking) if isinstance(booking, dict) and booking.get("start") else {}
        action.result = view
        return {"action_id": action.id, "status": "done", "kind": action.kind, "booking": view}
