"""Settings loaded from environment variables (and a local .env file)."""

from __future__ import annotations

import importlib.util
import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    cal_api_key: str
    cal_api_base: str = "https://api.cal.com/v2"
    anthropic_model: str = "claude-opus-5-5"
    anthropic_effort: str = "medium"
    anthropic_fallbacks: bool = True
    default_timezone: str | None = None
    max_tool_rounds: int = 12
    llm_backend: str = "api"  # api | claude-code


def load_settings() -> Settings:
    key = os.getenv("CAL_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "CAL_API_KEY is not set. Copy .env.example to .env and add your cal.com API key "
            "(cal.com -> Settings -> Developer -> API Keys)."
        )
    return Settings(
        cal_api_key=key,
        cal_api_base=os.getenv("CAL_API_BASE", "https://api.cal.com/v2").rstrip("/"),
        anthropic_model=os.getenv("ANTHROPIC_MODEL", "claude-opus-5-5"),
        anthropic_effort=os.getenv("ANTHROPIC_EFFORT", "medium"),
        anthropic_fallbacks=os.getenv("ANTHROPIC_FALLBACKS", "true").lower() not in {"0", "false", "no"},
        default_timezone=os.getenv("DEFAULT_TIMEZONE") or None,
        max_tool_rounds=int(os.getenv("MAX_TOOL_ROUNDS", "12")),
        llm_backend=_backend(),
    )


def _backend() -> str:
    """Which model backend to use.

    `api` calls the Anthropic API (ANTHROPIC_API_KEY or `ant auth login`).
    `claude-code` runs through the local Claude Code CLI and its sign-in (needs the
    `claude-code` extra). With LLM_BACKEND unset: the API when a key is set, else
    Claude Code when its SDK is installed, else the API.
    """
    choice = os.getenv("LLM_BACKEND", "auto").strip().lower()
    if choice in {"api", "claude-code"}:
        return choice
    if os.getenv("ANTHROPIC_API_KEY"):
        return "api"
    return "claude-code" if importlib.util.find_spec("claude_agent_sdk") else "api"
