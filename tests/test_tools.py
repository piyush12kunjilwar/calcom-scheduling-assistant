import json

import pytest

from app.timeutil import get_zone, parse_local, to_utc_z
from app.tools import DEFAULT_CANCEL_REASON, ToolExecutor
from tests.fakes import NOW, FakeCal

TZ = get_zone("America/New_York")


@pytest.fixture
def cal():
    return FakeCal()


@pytest.fixture
def ex(cal):
    e = ToolExecutor(cal, TZ, cal.me(), now_fn=lambda: NOW)
    e.begin_turn()
    return e


def run(ex, name, **args):
    out, is_error = ex.run(name, args)
    return json.loads(out), is_error


def test_local_time_converts_to_utc_z():
    assert to_utc_z(parse_local("2026-12-17T13:00", TZ)) == "2026-12-17T18:00:00.000Z"
    # Across the March DST change, the offset moves from -5 to -4.
    assert to_utc_z(parse_local("2027-03-15T13:00", TZ)) == "2027-03-15T17:00:00.000Z"


def test_afternoon_window_filters_slots(ex, cal):
    out, err = run(ex, "find_available_slots", event_type_id=12, date_from="2026-12-17",
                   date_to="2026-12-17", earliest_time="12:00", latest_time="17:00")
    assert not err
    labels = [s["label"] for s in out["days"]["2026-12-17 (Thursday)"]]
    assert labels == ["1:00 PM", "2:30 PM", "4:00 PM"]  # 9:00 AM too early, 5:30 PM ends too late
    slot_call = [c for c in cal.calls if c[0] == "slots"][0][1]
    assert slot_call["start"] == "2026-12-17T05:00:00.000Z"  # local midnight in UTC
    assert slot_call["tz"] == "America/New_York"


def test_past_slots_are_hidden(ex):
    out, _ = run(ex, "find_available_slots", event_type_id=12, date_from="2026-12-14", date_to="2026-12-14")
    labels = [s["label"] for s in out["days"]["2026-12-14 (Monday)"]]
    assert labels == ["4:00 PM", "5:00 PM"]  # 9:00 AM already passed at 10:00 AM


def test_propose_booking_checks_availability(ex, cal):
    out, err = run(ex, "propose_booking", event_type_id=12, start="2026-12-17T15:00",
                   attendee_name="Ana", attendee_email="ana@x.com")
    assert err and "not available" in out["error"] and "1:00 PM" in out["error"]
    assert ex.pending() == []


def test_propose_booking_stages_without_writing(ex, cal):
    out, err = run(ex, "propose_booking", event_type_id=12, start="2026-12-17T13:00",
                   attendee_name="Ana Diaz", attendee_email="ana@x.com", notes="Intro with candidate")
    assert not err and out["status"] == "awaiting_user_confirmation"
    assert "create" not in cal.names()
    action = ex.actions[out["action_id"]]
    assert action.payload == {
        "start": "2026-12-17T18:00:00.000Z",
        "eventTypeId": 12,
        "attendee": {"name": "Ana Diaz", "email": "ana@x.com", "timeZone": "America/New_York", "language": "en"},
        "bookingFieldsResponses": {"notes": "Intro with candidate"},
    }
    assert action.card["when"] == "Thu Dec 17, 1:00 PM - 1:30 PM"


@pytest.mark.parametrize("email", ["", "ana", "ana@x", "a b@x.com"])
def test_bad_email_rejected(ex, email):
    out, err = run(ex, "propose_booking", event_type_id=12, start="2026-12-17T13:00",
                   attendee_name="Ana", attendee_email=email)
    assert err and "email" in out["error"]


def test_unsupported_length_rejected(ex):
    out, err = run(ex, "propose_booking", event_type_id=12, start="2026-12-17T13:00",
                   attendee_name="Ana", attendee_email="ana@x.com", duration_minutes=45)
    assert err and "does not offer 45" in out["error"]


def test_past_time_rejected(ex):
    out, err = run(ex, "propose_booking", event_type_id=12, start="2026-12-14T09:00",
                   attendee_name="Ana", attendee_email="ana@x.com")
    assert err and "past" in out["error"]


def test_confirm_refused_in_same_turn_then_allowed_next_turn(ex, cal):
    staged, _ = run(ex, "propose_booking", event_type_id=12, start="2026-12-17T13:00",
                    attendee_name="Ana", attendee_email="ana@x.com")
    out, err = run(ex, "confirm_action", action_id=staged["action_id"])
    assert err and "not seen" in out["error"]
    assert "create" not in cal.names()

    ex.begin_turn()  # user replied "yes"
    out, err = run(ex, "confirm_action", action_id=staged["action_id"])
    assert not err and out["status"] == "done"
    assert cal.names().count("create") == 1

    out, err = run(ex, "confirm_action", action_id=staged["action_id"])  # no double booking
    assert err and cal.names().count("create") == 1


def test_new_proposal_supersedes_older_turns(ex):
    a, _ = run(ex, "propose_booking", event_type_id=12, start="2026-12-17T13:00",
               attendee_name="Ana", attendee_email="ana@x.com")
    ex.begin_turn()
    b, _ = run(ex, "propose_booking", event_type_id=12, start="2026-12-17T14:30",
               attendee_name="Ana", attendee_email="ana@x.com")
    assert ex.actions[a["action_id"]].status == "superseded"
    assert [p.id for p in ex.pending()] == [b["action_id"]]


def test_list_bookings_today_and_search(ex):
    out, _ = run(ex, "list_bookings", date_from="2026-12-14", date_to="2026-12-14")
    assert [b["when"] for b in out["bookings"]] == ["Mon Dec 14, 3:00 PM"]
    out, _ = run(ex, "list_bookings", search="dana")
    assert [b["uid"] for b in out["bookings"]] == ["bk_3pm"]


def test_list_bookings_hides_cancelled_by_default(ex):
    out, _ = run(ex, "list_bookings", date_from="2026-12-15", date_to="2026-12-15")
    assert [b["uid"] for b in out["bookings"]] == ["bk_tom"]
    out, _ = run(ex, "list_bookings", date_from="2026-12-15", date_to="2026-12-15", status="cancelled")
    assert [b["uid"] for b in out["bookings"]] == ["bk_gone"]


def test_reschedule_uses_booking_event_type_and_frees_own_slot(ex, cal):
    out, err = run(ex, "propose_reschedule", booking_uid="bk_3pm", new_start="2026-12-14T16:00")
    assert not err
    slot_call = [c for c in cal.calls if c[0] == "slots"][-1][1]
    assert slot_call["reschedule"] == "bk_3pm" and slot_call["event_type_id"] == 12
    assert ex.actions[out["action_id"]].card["when"] == "Mon Dec 14, 3:00 PM  ->  Mon Dec 14, 4:00 PM"
    ex.begin_turn()
    done, err = run(ex, "confirm_action", action_id=out["action_id"])
    assert not err
    call = [c for c in cal.calls if c[0] == "reschedule"][0][1]
    assert call == {"uid": "bk_3pm", "start": "2026-12-14T21:00:00.000Z", "by": "pat@startup.io"}


def test_reschedule_to_same_time_or_cancelled_rejected(ex):
    out, err = run(ex, "propose_reschedule", booking_uid="bk_3pm", new_start="2026-12-14T15:00")
    assert err and "current time" in out["error"]
    out, err = run(ex, "propose_reschedule", booking_uid="bk_gone", new_start="2026-12-17T13:00")
    assert err and "cancelled" in out["error"]


def test_cancel_flow(ex, cal):
    out, err = run(ex, "propose_cancellation", booking_uid="bk_tom", reason="Conflict")
    assert not err and "cancel" not in cal.names()
    ex.begin_turn()
    run(ex, "confirm_action", action_id=out["action_id"])
    assert ("cancel", "bk_tom") in cal.calls


def test_cancel_without_reason_sends_default(ex, cal):
    # cal.com returns 400 "Cancellation reason is required" when it is missing.
    out, _ = run(ex, "propose_cancellation", booking_uid="bk_tom")
    ex.begin_turn()
    run(ex, "confirm_action", action_id=out["action_id"])
    assert cal.cancel_reasons["bk_tom"] == DEFAULT_CANCEL_REASON


def test_unknown_booking_reports_calcom_error(ex):
    out, err = run(ex, "propose_cancellation", booking_uid="nope")
    assert err and "Booking not found" in out["error"]
