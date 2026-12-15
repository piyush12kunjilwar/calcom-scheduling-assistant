"""Thin client for the cal.com v2 REST API.

Only the endpoints the assistant needs: profile, event types, slots, and
bookings (list, get, create, cancel, reschedule). Each endpoint is pinned to
the `cal-api-version` its docs page lists, because cal.com serves an older
response shape when the header is missing or out of date.
"""

from __future__ import annotations

from typing import Any

import httpx

# Version headers per endpoint, from the cal.com v2 API reference.
V_BOOKINGS_LIST = "2026-05-01"
V_BOOKINGS = "2026-02-25"  # get one, create, cancel, reschedule
V_SLOTS = "2024-09-04"
V_EVENT_TYPES = "2026-06-12"


class CalComError(Exception):
    """A cal.com request failed. `message` is safe to show to the user."""

    def __init__(self, status: int, message: str, details: Any = None):
        super().__init__(f"cal.com {status}: {message}")
        self.status = status
        self.message = message
        self.details = details


def _error_message(resp: httpx.Response) -> tuple[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        return (resp.text[:300] or resp.reason_phrase), None
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        msg = err.get("message") or err.get("code") or str(err)
        return str(msg), err.get("details")
    if isinstance(body, dict) and body.get("message"):
        return str(body["message"]), body
    return str(body)[:300], body


class CalComClient:
    def __init__(self, api_key: str, base_url: str = "https://api.cal.com/v2",
                 transport: httpx.BaseTransport | None = None, timeout: float = 20.0):
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    # -- low level -----------------------------------------------------------------

    def _request(self, method: str, path: str, version: str | None = None,
                 params: dict[str, Any] | None = None, json: Any = None) -> Any:
        headers = {"cal-api-version": version} if version else {}
        clean = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        try:
            resp = self._http.request(method, path, params=clean, json=json, headers=headers)
        except httpx.HTTPError as exc:
            raise CalComError(0, f"Could not reach cal.com ({exc.__class__.__name__}).") from exc
        if resp.status_code >= 400:
            msg, details = _error_message(resp)
            raise CalComError(resp.status_code, msg, details)
        if not resp.content:
            return None
        body = resp.json()
        if isinstance(body, dict) and body.get("status") == "error":
            raise CalComError(resp.status_code, str(body.get("error") or body), body)
        return body

    # -- endpoints -----------------------------------------------------------------

    def me(self) -> dict[str, Any]:
        return self._request("GET", "/me")["data"]

    def event_types(self, username: str | None = None) -> list[dict[str, Any]]:
        body = self._request("GET", "/event-types", V_EVENT_TYPES,
                             params={"username": username} if username else None)
        data = body.get("data", [])
        # Older shapes nest groups; flatten defensively.
        if isinstance(data, dict):
            groups = data.get("eventTypeGroups") or []
            return [et for g in groups for et in g.get("eventTypes", [])]
        return data

    def slots(self, event_type_id: int, start_utc: str, end_utc: str, time_zone: str,
              duration: int | None = None, reschedule_uid: str | None = None) -> dict[str, list[dict]]:
        body = self._request("GET", "/slots", V_SLOTS, params={
            "eventTypeId": event_type_id,
            "start": start_utc,
            "end": end_utc,
            "timeZone": time_zone,
            "duration": duration,
            "format": "range",
            "bookingUidToReschedule": reschedule_uid,
        })
        data = body.get("data") or {}
        out: dict[str, list[dict]] = {}
        for day, items in data.items():
            norm = []
            for item in items or []:
                if isinstance(item, str):
                    norm.append({"start": item})
                elif isinstance(item, dict) and item.get("start"):
                    norm.append(item)
            out[day] = norm
        return out

    def list_bookings(self, *, status: str | None = None, after_start: str | None = None,
                      before_end: str | None = None, attendee_email: str | None = None,
                      attendee_name: str | None = None, max_pages: int = 5,
                      limit: int = 100) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            body = self._request("GET", "/bookings", V_BOOKINGS_LIST, params={
                "status": status,
                "afterStart": after_start,
                "beforeEnd": before_end,
                "attendeeEmail": attendee_email,
                "attendeeName": attendee_name,
                "sortStart": "asc",
                "limit": limit,
                "cursor": cursor,
            })
            data = body.get("data") or []
            results.extend(data if isinstance(data, list) else [data])
            pagination = body.get("pagination") or {}
            cursor = pagination.get("nextCursor")
            if not cursor or not pagination.get("hasMore", True):
                break
        return results

    def get_booking(self, uid: str) -> dict[str, Any]:
        data = self._request("GET", f"/bookings/{uid}", V_BOOKINGS)["data"]
        return data[0] if isinstance(data, list) else data

    def create_booking(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = self._request("POST", "/bookings", V_BOOKINGS, json=payload)["data"]
        return data[0] if isinstance(data, list) else data

    def cancel_booking(self, uid: str, reason: str | None = None) -> dict[str, Any]:
        payload = {"cancellationReason": reason} if reason else {}
        return self._request("POST", f"/bookings/{uid}/cancel", V_BOOKINGS, json=payload)["data"]

    def reschedule_booking(self, uid: str, start_utc: str, reason: str | None = None,
                           rescheduled_by: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"start": start_utc}
        if reason:
            payload["reschedulingReason"] = reason
        if rescheduled_by:
            payload["rescheduledBy"] = rescheduled_by
        data = self._request("POST", f"/bookings/{uid}/reschedule", V_BOOKINGS, json=payload)["data"]
        return data[0] if isinstance(data, list) else data
