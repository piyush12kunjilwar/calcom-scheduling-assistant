import httpx
import pytest
import respx

from app.calcom import V_BOOKINGS, V_BOOKINGS_LIST, V_EVENT_TYPES, V_SLOTS, CalComClient, CalComError

BASE = "https://api.cal.com/v2"


@pytest.fixture
def cal():
    c = CalComClient("cal_test_key", BASE)
    yield c
    c.close()


@respx.mock
def test_sends_auth_and_per_endpoint_version_headers(cal):
    et = respx.get(f"{BASE}/event-types").respond(json={"status": "success", "data": []})
    sl = respx.get(f"{BASE}/slots").respond(json={"status": "success", "data": {}})
    bl = respx.get(f"{BASE}/bookings").respond(json={"status": "success", "data": [], "pagination": {"hasMore": False}})
    cr = respx.post(f"{BASE}/bookings").respond(201, json={"status": "success", "data": {"uid": "x"}})
    cal.event_types("pat")
    cal.slots(12, "2026-12-17T05:00:00.000Z", "2026-12-18T05:00:00.000Z", "America/New_York")
    cal.list_bookings(status="upcoming")
    cal.create_booking({"start": "2026-12-17T18:00:00.000Z"})
    for route, version in [(et, V_EVENT_TYPES), (sl, V_SLOTS), (bl, V_BOOKINGS_LIST), (cr, V_BOOKINGS)]:
        req = route.calls.last.request
        assert req.headers["authorization"] == "Bearer cal_test_key"
        assert req.headers["cal-api-version"] == version


@respx.mock
def test_slots_accepts_string_and_object_shapes(cal):
    respx.get(f"{BASE}/slots").respond(json={"status": "success", "data": {
        "2026-12-17": ["2026-12-17T14:00:00.000Z", {"start": "2026-12-17T18:00:00.000Z", "end": "2026-12-17T18:30:00.000Z"}],
    }})
    out = cal.slots(12, "a", "b", "UTC")
    assert out["2026-12-17"] == [
        {"start": "2026-12-17T14:00:00.000Z"},
        {"start": "2026-12-17T18:00:00.000Z", "end": "2026-12-17T18:30:00.000Z"},
    ]
    params = respx.calls.last.request.url.params
    assert params["eventTypeId"] == "12" and params["format"] == "range"


@respx.mock
def test_list_bookings_follows_cursor(cal):
    route = respx.get(f"{BASE}/bookings").mock(side_effect=[
        httpx.Response(200, json={"status": "success", "data": [{"uid": "a"}], "pagination": {"nextCursor": "c1", "hasMore": True}}),
        httpx.Response(200, json={"status": "success", "data": [{"uid": "b"}], "pagination": {"nextCursor": None, "hasMore": False}}),
    ])
    assert [b["uid"] for b in cal.list_bookings()] == ["a", "b"]
    assert route.calls[1].request.url.params["cursor"] == "c1"


@respx.mock
def test_errors_carry_cal_message(cal):
    respx.post(f"{BASE}/bookings/u1/reschedule").respond(
        400, json={"status": "error", "error": {"code": "BadRequestException", "message": "Booking is cancelled"}})
    with pytest.raises(CalComError) as err:
        cal.reschedule_booking("u1", "2026-12-17T18:00:00.000Z")
    assert err.value.status == 400 and err.value.message == "Booking is cancelled"


@respx.mock
def test_network_failure_becomes_calcom_error(cal):
    respx.get(f"{BASE}/me").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(CalComError) as err:
        cal.me()
    assert err.value.status == 0
