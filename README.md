# cal.com scheduling assistant

A chatbot that manages a cal.com calendar through plain conversation. You type things like:

- "what's on my calendar tomorrow?"
- "book a 30-min intro with a candidate Thursday afternoon"
- "move my 3pm to later today"
- "cancel the call with Dana"

It books, lists, cancels and reschedules events through the cal.com v2 API. It has a web chat UI and a terminal mode.

## Setup

You need Python 3.12+, a cal.com account, and either an Anthropic API key or a signed-in Claude Code install.

1. **cal.com.** Sign up at cal.com. A new account comes with 15, 30 and 60 minute event types and default working hours. Create an API key under Settings > Developer > API Keys.
2. **Model access.** Pick one:
   - **Anthropic API (default for reviewers).** Run `ant auth login`, or create an API key at console.anthropic.com and put it in `.env`.
   - **Claude Code sign-in.** If you use Claude Code with a Claude subscription, the assistant can run through it instead of an API key. Install the extra with `uv sync --extra claude-code` and leave `ANTHROPIC_API_KEY` unset. This mode is for running the assistant on your own machine.
3. **Install and configure:**

   ```bash
   git clone <this repo> && cd calcom-scheduling-assistant
   cp .env.example .env          # then fill in CAL_API_KEY and ANTHROPIC_API_KEY
   uv sync                       # or: python -m venv .venv && .venv/bin/pip install -r requirements.txt
   uv sync --extra claude-code   # only for the Claude Code sign-in option
   ```

4. **Check the setup.** This reads your profile, event types, open slots and bookings, and changes nothing:

   ```bash
   uv run python -m app.check
   ```

## Run

```bash
uv run uvicorn app.server:app --port 8000     # web UI at http://localhost:8000
uv run python -m app.cli                      # terminal chat
uv run pytest                                 # tests (no network, no keys needed)
```

If you used pip, drop the `uv run` prefix and run the commands inside the virtualenv.

## How it works

```
browser / terminal
      |
  app/server.py (FastAPI)       app/cli.py
      |                              |
  app/agent.py   Claude tool-use loop, one Session per chat
      |
  app/tools.py   tool schemas + ToolExecutor (validation, staging, confirmation)
      |
  app/calcom.py  cal.com v2 client (bookings, slots, event types, me)
```

**Conversation layer.** Each user message is stamped with the current date and time in the user's time zone, which comes from the cal.com profile. That lets the model resolve "Thursday", "tomorrow" and "later today". Two backends share the same tools, system prompt and approval rule:

- `api`: `agent.py` runs its own tool-use loop on the Anthropic Messages API with `claude-opus-5-5`.
- `claude-code`: `claude_code.py` uses the Claude Agent SDK. It exposes the same tools as an in-process MCP server, turns off Claude Code's built-in tools (shell, files, web), ignores local Claude Code settings, and keeps one Claude Code process per chat.

`LLM_BACKEND=api|claude-code` picks one. When it is unset, an `ANTHROPIC_API_KEY` selects `api`. Without one, `claude-code` is used if its SDK is installed.

**Tools.** The model has eight tools:

| Tool | What it does |
| --- | --- |
| `list_event_types` | The user's meeting templates (15, 30, 60 min and any custom ones) |
| `find_available_slots` | Open times for a date range, optionally narrowed to part of a day (for example 12:00-17:00 for "afternoon") |
| `list_bookings` | Bookings by date range, status or search text (title, attendee name or email) |
| `propose_booking` | Stages a new booking after checking the slot is free |
| `propose_cancellation` | Stages a cancellation |
| `propose_reschedule` | Stages a move after checking the new slot is free |
| `confirm_action` | Applies a staged change the user approved |
| `discard_action` | Drops a staged change the user declined |

**Nothing changes without the user's approval.** The model cannot create, cancel or move a booking directly. The `propose_*` tools validate the request: the slot really is open, the email is valid, the booking exists and is not cancelled. They then stage a pending action and the UI shows it as a card with Confirm and Not now buttons. The change reaches cal.com only when the user clicks Confirm or replies "yes", which makes the model call `confirm_action`. The code enforces this, not the prompt: `ToolExecutor` refuses to confirm an action in the same turn it was proposed. So the model cannot propose and confirm on its own, and a confirmed action cannot run twice. The Confirm button applies the staged payload directly, without another model call. The user gets exactly what the card showed.

**Time zones.** The model reads and writes local wall-clock times (`2026-12-17T14:00`). `timeutil.py` converts them to the UTC `...Z` strings cal.com expects, and converts API timestamps back into the user's zone for display. Daylight saving changes are handled by `zoneinfo`.

**cal.com API versions.** cal.com picks a response shape from the `cal-api-version` header, and each endpoint needs its own value. `calcom.py` pins each endpoint to the version on its docs page. The parsing also accepts the older shapes, such as slots returned as plain strings and event types grouped under `eventTypeGroups`.

**Errors.** cal.com errors go back to the model as tool errors with cal.com's own message, so it can explain them or try another time. A taken slot comes back with the other open times that day. Claude API errors and refusals roll the turn back, so the conversation stays usable. The loop stops after 12 tool rounds.

## Design choices

- **Ask little, default a lot.** The prompt tells the model to choose the event type by length, read "afternoon" as 12:00-17:00, and offer 3 or 4 open times instead of asking open questions. For a new booking it only has to ask for the attendee's name and email, and it never makes up an email.

- **Manual loop instead of an agent framework.** A short explicit loop makes the approval step easy to enforce and to test. The SDK's tool runner would call tools as soon as the model asked. The Claude Code backend gets the same guarantee because the rule lives in `ToolExecutor`, not in the loop.

- **Model settings.** `claude-opus-5-5` at effort `medium`. The API backend also enables server-side refusal fallback. All of these can be changed in `.env`.

- **Cancellation reason.** cal.com returns 400 "Cancellation reason is required" when the reason is missing, so a polite default is used when the user gives none. The proposal card shows the reason the attendee will see.

- **In-memory sessions.** Sessions live in the `Assistant.sessions` dict in the server process, which suits a single-user demo. A real deployment would store them in Redis or a database.

## Limits

- It sees bookings made through cal.com. Events on calendars connected to cal.com (for example Google Calendar) block availability, but the bookings API does not list them. When a day looks empty, the assistant says it has no cal.com bookings rather than claiming the user is free.
- One cal.com user per server, authenticated with that user's API key. Multiple users would need cal.com OAuth.
- Seated events, recurring series and team round-robin event types are not handled specially.

## Project layout

```
app/
  agent.py      conversation loop (API backend), sessions, confirm/dismiss buttons
  claude_code.py  Claude Code backend (Claude Agent SDK)
  tools.py      tool schemas and ToolExecutor
  calcom.py     cal.com v2 API client
  timeutil.py   time zone conversion and formatting
  server.py     FastAPI app and JSON API
  cli.py        terminal chat
  config.py     settings from .env, backend selection
  check.py      setup check
  static/       web UI (HTML, CSS, vanilla JS)
tests/          36 tests: API client (mocked HTTP), tools (fake cal.com), agent loop (scripted model), backend selection
```
