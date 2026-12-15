"""Check that the cal.com key works and the account is ready:  uv run python -m app.check"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from .calcom import CalComClient, CalComError
from .config import load_settings
from .timeutil import day_bounds_utc, get_zone, human, parse_api


def main() -> int:
    ok = True
    try:
        settings = load_settings()
    except RuntimeError as exc:
        print(f"FAIL  {exc}")
        return 1
    cal = CalComClient(settings.cal_api_key, settings.cal_api_base)
    try:
        me = cal.me()
        tz = get_zone(settings.default_timezone or me.get("timeZone"))
        print(f"ok    cal.com profile: {me.get('name')} (@{me.get('username')}), time zone {tz.key}")
        types = cal.event_types(me.get("username"))
        if not types:
            print("FAIL  No event types. Create one in cal.com (e.g. a 30 min meeting).")
            ok = False
        for et in types:
            print(f"ok    event type {et.get('id')}: {et.get('title')} ({et.get('lengthInMinutes')} min)")
        if types:
            today = datetime.now(timezone.utc).astimezone(tz).date()
            start, end = day_bounds_utc(today, today + timedelta(days=6), tz)
            slots = cal.slots(types[0]["id"], start, end, tz.key)
            count = sum(len(v) for v in slots.values())
            print(f"ok    {count} open slots in the next 7 days for '{types[0].get('title')}'")
            if count == 0:
                print("WARN  No availability. Check your working hours in cal.com > Availability.")
        bookings = cal.list_bookings(status="upcoming", max_pages=1, limit=10)
        print(f"ok    {len(bookings)} upcoming bookings" + (
            f", next: {bookings[0].get('title')} {human(parse_api(bookings[0]['start']), tz)}" if bookings else ""))
    except CalComError as exc:
        print(f"FAIL  cal.com: {exc.status} {exc.message}")
        ok = False

    if settings.llm_backend == "claude-code":
        llm_ok = _check_claude_code()
    else:
        llm_ok = bool(os.getenv("ANTHROPIC_API_KEY"))
        if not llm_ok and shutil.which("ant"):
            status = subprocess.run(["ant", "auth", "status"], capture_output=True, text=True).stdout
            llm_ok = "(active)" in status
        print(("ok    " if llm_ok else "FAIL  ") + "Anthropic credentials " + (
            "found" if llm_ok else "missing: set ANTHROPIC_API_KEY in .env (or run `ant auth login`)"))
    return 0 if ok and llm_ok else 1


def _check_claude_code() -> bool:
    """LLM_BACKEND=claude-code: the Agent SDK is installed and Claude Code is signed in."""
    try:
        import claude_agent_sdk  # noqa: F401
    except ImportError:
        print("FAIL  Claude Code backend: run `uv sync --extra claude-code`")
        return False
    if not shutil.which("claude"):
        print("ok    Claude Code backend (could not find `claude` on PATH to check the sign-in)")
        return True
    out = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True).stdout
    try:
        status = json.loads(out)
    except ValueError:
        status = {}
    if status.get("loggedIn"):
        print(f"ok    Claude Code backend: signed in ({status.get('authMethod', 'unknown method')})")
        return True
    print("FAIL  Claude Code backend: not signed in. Run `claude` and use /login")
    return False


if __name__ == "__main__":
    sys.exit(main())
