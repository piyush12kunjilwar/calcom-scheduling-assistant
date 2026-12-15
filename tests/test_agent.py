from app.agent import Assistant
from app.config import Settings
from tests.fakes import NOW, FakeCal, FakeLLM, response, text, tool_use


def make(script):
    cal = FakeCal()
    llm = FakeLLM(script)
    a = Assistant(Settings(cal_api_key="x"), cal=cal, llm=llm)
    return a, cal, llm


def fix_clock(a, session):
    session.executor.now_fn = lambda: NOW


def test_list_turn_runs_tool_and_returns_text():
    a, cal, llm = make([
        response(tool_use("list_bookings", {"date_from": "2026-12-15", "date_to": "2026-12-15"})),
        response(text("Tomorrow you have one meeting at 10:00 AM.")),
    ])
    s = a.new_session()
    fix_clock(a, s)
    r = a.chat(s, "what's on my calendar tomorrow?")
    assert r.reply == "Tomorrow you have one meeting at 10:00 AM."
    assert r.trace == ["Read bookings"]
    # user, assistant(tool_use), user(tool_result), assistant(text)
    assert [m["role"] for m in s.messages] == ["user", "assistant", "user", "assistant"]
    assert s.messages[0]["content"].startswith("[Now: ")
    tool_result = s.messages[2]["content"][0]
    assert tool_result["type"] == "tool_result" and "bk_tom" in tool_result["content"]
    req = llm.requests[0]
    assert req["model"] == "claude-opus-5-5" and req["fallbacks"] == "default"
    assert "America/New_York" in req["system"]


def test_model_cannot_confirm_its_own_proposal_in_one_turn():
    def confirm_whatever_was_staged(req):
        result = req["messages"][-1]["content"][0]["content"]
        import json
        return response(tool_use("confirm_action", {"action_id": json.loads(result)["action_id"]}, id="tu_2"))

    a, cal, llm = make([
        response(tool_use("propose_booking", {"event_type_id": 12, "start": "2026-12-17T13:00",
                                              "attendee_name": "Ana", "attendee_email": "ana@x.com"})),
        confirm_whatever_was_staged,
        response(text("Shall I book Thu Dec 17, 1:00 PM with Ana?")),
    ])
    s = a.new_session()
    fix_clock(a, s)
    r = a.chat(s, "book 30 min with Ana ana@x.com thursday 1pm")
    assert "create" not in cal.names()
    assert len(r.proposals) == 1 and r.proposals[0]["status"] == "pending"
    assert r.trace == ["Prepared a booking", "Applied the change in cal.com (failed)"]


def test_yes_in_next_turn_confirms():
    a, cal, llm = make([
        response(tool_use("propose_cancellation", {"booking_uid": "bk_tom"})),
        response(text("Cancel your 10:00 AM tomorrow?")),
    ])
    s = a.new_session()
    fix_clock(a, s)
    r1 = a.chat(s, "cancel tomorrow's meeting")
    action_id = r1.proposals[0]["action_id"]
    llm.script += [
        response(tool_use("confirm_action", {"action_id": action_id}, id="tu_9")),
        response(text("Done, it's cancelled.")),
    ]
    r2 = a.chat(s, "yes")
    assert ("cancel", "bk_tom") in cal.calls
    assert r2.completed and r2.completed[0]["kind"] == "cancel"


def test_confirm_button_executes_without_model_call():
    a, cal, llm = make([
        response(tool_use("propose_reschedule", {"booking_uid": "bk_3pm", "new_start": "2026-12-14T16:00"})),
        response(text("Move it to 4:00 PM?")),
    ])
    s = a.new_session()
    fix_clock(a, s)
    r1 = a.chat(s, "move my 3pm to later today")
    calls_before = len(llm.requests)
    r2 = a.confirm(s, r1.proposals[0]["action_id"])
    assert len(llm.requests) == calls_before
    assert "Moved **Investor sync**" in r2.reply
    assert s.messages[-2]["role"] == "user" and s.messages[-1]["role"] == "assistant"
    # Clicking again cannot apply it twice.
    r3 = a.confirm(s, r1.proposals[0]["action_id"])
    assert "Nothing changed" in r3.reply
    assert [c for c in cal.names() if c == "reschedule"] == ["reschedule"]


def test_dismiss_marks_action_discarded():
    a, cal, llm = make([
        response(tool_use("propose_cancellation", {"booking_uid": "bk_tom"})),
        response(text("Cancel it?")),
    ])
    s = a.new_session()
    r1 = a.chat(s, "cancel tomorrow")
    a.dismiss(s, r1.proposals[0]["action_id"])
    assert s.executor.pending() == []


def test_refusal_rolls_back_turn():
    a, cal, llm = make([response(stop="refusal")])
    s = a.new_session()
    r = a.chat(s, "something odd")
    assert s.messages == [] and "can't help" in r.reply


def test_runaway_loop_is_capped():
    a, cal, llm = make([response(tool_use("list_event_types", {}, id=f"t{i}")) for i in range(12)])
    s = a.new_session()
    r = a.chat(s, "loop")
    assert "more steps" in r.reply
    assert s.messages[-1]["role"] == "assistant"
