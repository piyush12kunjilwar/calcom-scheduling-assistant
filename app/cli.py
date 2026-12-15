"""Terminal chat:  uv run python -m app.cli"""

from __future__ import annotations

import logging
import sys

from .agent import Assistant
from .config import load_settings

YES = {"y", "yes", "confirm", "ok", "okay", "sure", "do it", "go ahead"}


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    assistant = Assistant(load_settings())
    session = assistant.new_session()
    name = (assistant.profile.get("name") or "").split(" ")[0] or "there"
    print(f"Hi {name}! I manage your cal.com calendar ({assistant.tz.key}). Ctrl+C or 'quit' to exit.\n")
    pending: list[dict] = []
    while True:
        try:
            text = input("you > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not text:
            continue
        if text.lower() in {"quit", "exit"}:
            return
        # A bare "yes" with exactly one proposal on screen confirms it directly.
        if len(pending) == 1 and text.lower().rstrip(".!") in YES:
            result = assistant.confirm(session, pending[0]["action_id"])
        else:
            result = assistant.chat(session, text)
        print(f"\nassistant > {result.reply}\n")
        pending = result.proposals
        for p in pending:
            print(f"  [{p['title']}] {p['when']}  {p.get('with', '')}")
        if pending:
            print("  Reply 'yes' to confirm.\n")


if __name__ == "__main__":
    sys.exit(main())
