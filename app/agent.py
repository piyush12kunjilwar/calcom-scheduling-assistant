"""The conversation loop: Claude plus the cal.com tools.

One `Session` per chat. Each user message runs a manual tool-use loop on the
Messages API until Claude answers in text. The loop is manual (not the SDK
tool runner) because writes need a human approval step: the model can only
stage changes, and `ToolExecutor` applies them after the user confirms.
"""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

import anthropic

from .calcom import CalComClient
from .config import Settings
from .timeutil import get_zone, human, now_context, parse_api
from .tools import TOOL_LABELS, TOOL_SCHEMAS, PendingAction, ToolExecutor, ToolInputError

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"

SYSTEM_PROMPT = """\
You are a scheduling assistant for a busy founder. They manage their day in cal.com and want to \
type requests like "book a 30-min intro with a candidate Thursday afternoon", "what's on my \
calendar tomorrow?" or "move my 3pm to later today" and have them handled. You act on their \
cal.com account through the tools.

About the user:
- Name: {name}
- cal.com username: {username}
- Email: {email}
- Time zone: {tz}. Every time you read or write is in this zone unless they name another.

Each user message starts with the current date and time. Resolve "today", "tomorrow", \
"Thursday" (the next one, unless they say otherwise), "next week" and "later today" from it.
Parts of the day: morning 08:00-12:00, afternoon 12:00-17:00, evening 17:00-20:00, \
"later today" means after the current time today.

How to work:
- Be brief and decisive. Use sensible defaults and ask only for what you cannot work out. \
For a new booking you always need the attendee's name and email. Never invent an email.
- Booking: choose the event type whose length matches the request (call list_event_types). \
Check availability with find_available_slots, narrowed to the part of the day they asked for. \
If they named an exact time that is free, propose it. Otherwise offer the best 3 or 4 open times. \
If details are missing, offer times and ask for the details in the same message.
- Finding a meeting ("my 3pm", "the call with Sarah"): use list_bookings for the right day or \
search. If more than one matches, ask which, listing them briefly.
- Rescheduling: find the booking, then find_available_slots with reschedule_booking_uid set, \
then propose_reschedule.
- Changes need the user's approval. propose_booking, propose_cancellation and propose_reschedule \
only stage a change. After proposing, give a one-line summary and ask them to confirm. The app \
shows Confirm buttons. Never say something is booked, cancelled or moved until confirm_action \
returns status "done".
- When the user approves a staged action (yes, confirm, do it, book it), call confirm_action with \
its action_id. If they change a detail, propose again. If they say no, call discard_action.
- If a tool returns an error, fix the input or explain the problem in plain words. Do not retry \
the same failing call.
- You can only see bookings made through cal.com, not events on other connected calendars. If a \
day looks empty, say there are no cal.com bookings rather than claiming they are free.

Style: plain, friendly and short. Write times like "Thu Dec 17, 2:00 PM". Use a short bullet list \
when listing several meetings or times. Do not show booking uids, action ids or JSON unless asked.
"""


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


@dataclass
class TurnResult:
    reply: str
    proposals: list[dict[str, Any]] = field(default_factory=list)
    completed: list[dict[str, Any]] = field(default_factory=list)
    trace: list[str] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply": self.reply,
            "proposals": self.proposals,
            "completed": self.completed,
            "trace": self.trace,
            "error": self.error,
        }


@dataclass
class Session:
    id: str
    executor: ToolExecutor
    messages: list[dict[str, Any]] = field(default_factory=list)  # API backend history
    lock: threading.Lock = field(default_factory=threading.Lock)
    notes: list[str] = field(default_factory=list)  # button clicks to tell the Claude Code backend about
    sdk_client: Any = None  # Claude Code backend: one CLI process per chat
    trace: list[str] | None = None


class Assistant:
    def __init__(self, settings: Settings, cal: CalComClient | None = None, llm: Any | None = None):
        self.settings = settings
        self.cal = cal or CalComClient(settings.cal_api_key, settings.cal_api_base)
        self.profile = self.cal.me()
        self.tz = get_zone(settings.default_timezone or self.profile.get("timeZone"))
        self.system = SYSTEM_PROMPT.format(
            name=self.profile.get("name") or "the user",
            username=self.profile.get("username") or "unknown",
            email=self.profile.get("email") or "unknown",
            tz=self.tz.key,
        )
        self._fallbacks = settings.anthropic_fallbacks
        self.sessions: dict[str, Session] = {}
        self.backend = "api" if llm is not None else settings.llm_backend
        self.llm = None
        self.claude_code = None
        if self.backend == "api":
            self.llm = llm or anthropic.Anthropic()
        else:
            try:
                from .claude_code import ClaudeCodeBackend
            except ImportError as exc:
                raise RuntimeError(
                    "LLM_BACKEND=claude-code needs the Claude Agent SDK: run `uv sync --extra claude-code`"
                ) from exc
            self.claude_code = ClaudeCodeBackend(settings, self.system)

    # -- sessions ------------------------------------------------------------------------

    def new_session(self) -> Session:
        session = Session(id=uuid.uuid4().hex, executor=ToolExecutor(self.cal, self.tz, self.profile))
        self.sessions[session.id] = session
        return session

    def get_session(self, session_id: str | None) -> Session:
        if session_id and session_id in self.sessions:
            return self.sessions[session_id]
        return self.new_session()

    # -- model call ------------------------------------------------------------------------

    def _create(self, messages: list[dict[str, Any]]) -> Any:
        kwargs: dict[str, Any] = dict(
            model=self.settings.anthropic_model,
            max_tokens=16000,
            system=self.system,
            tools=TOOL_SCHEMAS,
            messages=messages,
            output_config={"effort": self.settings.anthropic_effort},
            cache_control={"type": "ephemeral"},
        )
        if self._fallbacks:
            kwargs.update(betas=[FALLBACK_BETA], fallbacks="default")
        try:
            return self.llm.beta.messages.create(**kwargs)
        except anthropic.BadRequestError as exc:
            # Some accounts or proxies don't accept server-side fallbacks. Retry once without them.
            if self._fallbacks and "fallback" in str(exc).lower():
                log.warning("Server-side fallbacks rejected; continuing without them.")
                self._fallbacks = False
                kwargs.pop("betas", None)
                kwargs.pop("fallbacks", None)
                return self.llm.beta.messages.create(**kwargs)
            raise

    # -- turns -------------------------------------------------------------------------------

    def chat(self, session: Session, text: str) -> TurnResult:
        with session.lock:
            ex = session.executor
            ex.begin_turn()
            stamp = f"[Now: {now_context(self.tz)}]"
            checkpoint = len(session.messages)
            session.messages.append({"role": "user", "content": f"{stamp}\n{text.strip()}"})
            result = TurnResult(reply="")
            if self.claude_code is not None:
                notes = "".join(f"(Earlier, via the buttons: {n})\n" for n in session.notes)
                session.notes.clear()
                self.claude_code.turn(session, f"{stamp}\n{notes}{text.strip()}", result)
                del session.messages[checkpoint:]
                self._collect_actions(ex, result)
                return result
            try:
                self._loop(session, result)
            except anthropic.APIError as exc:
                log.exception("Claude API error")
                del session.messages[checkpoint:]
                result.reply = "I couldn't reach the language model just now. Please try again in a moment."
                result.error = f"{exc.__class__.__name__}: {getattr(exc, 'message', exc)}"
                return result
            if result.error == "refusal":
                # Drop the declined turn so the conversation stays usable.
                del session.messages[checkpoint:]
            self._collect_actions(ex, result)
            return result

    def _loop(self, session: Session, result: TurnResult) -> None:
        ex = session.executor
        for _ in range(self.settings.max_tool_rounds):
            response = self._create(session.messages)
            stop = _get(response, "stop_reason")
            content = list(_get(response, "content") or [])

            if stop == "refusal":
                result.error = "refusal"
                result.reply = "Sorry, I can't help with that one. I can book, list, cancel or move meetings."
                return

            session.messages.append({"role": "assistant", "content": content})
            tool_uses = [b for b in content if _get(b, "type") == "tool_use"]
            if stop == "pause_turn":
                continue
            if not tool_uses:
                result.reply = "\n".join(
                    _get(b, "text", "") for b in content if _get(b, "type") == "text"
                ).strip()
                if stop == "max_tokens" and not result.reply:
                    result.reply = "That got too long for me. Could you narrow the request?"
                return

            tool_results = []
            for block in tool_uses:
                name, args = _get(block, "name"), _get(block, "input") or {}
                output, is_error = ex.run(name, args)
                log.info("tool %s %s -> %s%s", name, args, "ERROR " if is_error else "", output[:300])
                label = TOOL_LABELS.get(name, name)
                result.trace.append(label + (" (failed)" if is_error else ""))
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": _get(block, "id"),
                    "content": output,
                    **({"is_error": True} if is_error else {}),
                })
            session.messages.append({"role": "user", "content": tool_results})

        result.reply = "That took more steps than I expected. Could you rephrase or break it into smaller requests?"
        # Leave history ending with an assistant message so the next turn is valid.
        session.messages.append({"role": "assistant", "content": [{"type": "text", "text": result.reply}]})

    @staticmethod
    def _collect_actions(ex: ToolExecutor, result: TurnResult) -> None:
        for action in ex.actions.values():
            if action.turn == ex.turn and action.status == "pending":
                result.proposals.append(action.public())
            if action.status == "done" and not action.reported:
                result.completed.append(action.public() | {"booking": action.result or {}})
                action.reported = True

    # -- buttons -------------------------------------------------------------------------------

    def confirm(self, session: Session, action_id: str) -> TurnResult:
        """The user clicked Confirm. Apply the change without another model call."""
        with session.lock:
            ex = session.executor
            ex.begin_turn()
            action = ex.actions.get(action_id)
            if action is None:
                return TurnResult(reply="I couldn't find that proposal. Could you ask again?")
            result = TurnResult(reply="")
            try:
                ex.execute(action)
                result.reply = self._done_message(action)
            except ToolInputError as exc:
                result.reply = f"Nothing changed: {exc}"
            except Exception as exc:  # CalComError and network errors
                msg = getattr(exc, "message", str(exc))
                result.reply = f"cal.com didn't accept that change: {msg}. Nothing was changed."
                result.error = msg
            self._record_button_turn(session, f"Confirm: {action.card.get('title')} ({action.card.get('when')})",
                                     result.reply)
            self._collect_actions(ex, result)
            return result

    def dismiss(self, session: Session, action_id: str) -> TurnResult:
        with session.lock:
            ex = session.executor
            ex.begin_turn()
            action = ex.actions.get(action_id)
            if action and action.status == "pending":
                action.status = "discarded"
            reply = "Okay, I won't make that change."
            title = action.card.get("title") if action else "proposal"
            self._record_button_turn(session, f"No, don't do that: {title}", reply)
            return TurnResult(reply=reply)

    def _record_button_turn(self, session: Session, user_text: str, reply: str) -> None:
        if self.claude_code is not None:
            session.notes.append(f"{user_text} -> {reply}")
            return
        stamp = f"[Now: {now_context(self.tz)}]"
        session.messages.append({"role": "user", "content": f"{stamp}\n{user_text}"})
        session.messages.append({"role": "assistant", "content": [{"type": "text", "text": reply}]})

    def _done_message(self, action: PendingAction) -> str:
        b = action.result or {}
        when = b.get("when") or action.card.get("when")
        if action.kind == "create":
            who = ", ".join(a.get("name") or a.get("email") for a in b.get("attendees", [])) or action.card.get("with")
            extra = f" Meeting link: {b['location']}" if b.get("location", "").startswith("http") else ""
            return f"Booked **{b.get('title') or action.card['title']}** for {when} with {who}. They'll get a calendar invite.{extra}"
        if action.kind == "cancel":
            return f"Cancelled **{action.card['title'].removeprefix('Cancel ')}** ({action.card['when']}). Attendees are notified."
        if action.kind == "reschedule":
            return f"Moved **{action.card['title'].removeprefix('Move ')}** to {when}. Attendees get the updated invite."
        return "Done."

    # -- sidebar -------------------------------------------------------------------------------

    def upcoming(self, limit: int = 8) -> list[dict[str, Any]]:
        raw = self.cal.list_bookings(status="upcoming", max_pages=1, limit=50)
        items = []
        for b in sorted((b for b in raw if b.get("start")), key=lambda b: b["start"]):
            if b.get("status") in {"cancelled", "rejected"}:
                continue
            start = parse_api(b["start"])
            items.append({
                "title": b.get("title"),
                "when": human(start, self.tz),
                "status": b.get("status"),
                "attendees": [a.get("name") or a.get("email") for a in b.get("attendees") or []],
            })
        return items[:limit]
