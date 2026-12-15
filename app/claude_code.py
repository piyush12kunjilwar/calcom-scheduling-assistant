"""Optional backend: run the conversation through the local Claude Code CLI.

This uses the Claude Agent SDK, so the model calls are billed to whatever
Claude Code is signed in with (for example a Claude Pro or Max plan) instead
of an Anthropic API key. It is meant for running the assistant on your own
machine. The tools, the system prompt and the confirmation rule are the same
as the API backend: the tools wrap the same ToolExecutor.

The SDK is async and keeps one Claude Code process per chat session, so this
module runs its own event loop on a background thread and the (sync) server
code submits work to it.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import threading
from typing import TYPE_CHECKING, Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    ResultMessage,
    TextBlock,
    create_sdk_mcp_server,
    tool,
)

from .tools import TOOL_LABELS, TOOL_SCHEMAS

if TYPE_CHECKING:
    from .agent import Session, TurnResult
    from .config import Settings

log = logging.getLogger(__name__)
SERVER_NAME = "calcom"
ISOLATION_ENV = {
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
}


class ClaudeCodeBackend:
    def __init__(self, settings: Settings, system_prompt: str):
        self.settings = settings
        self.system_prompt = system_prompt
        # An empty working directory, so the CLI picks up no project files.
        self._cwd = tempfile.mkdtemp(prefix="calcom-assistant-")
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="claude-code-loop", daemon=True)
        self._thread.start()

    # -- sync entry point ---------------------------------------------------------------

    def turn(self, session: Session, text: str, result: TurnResult) -> None:
        future = asyncio.run_coroutine_threadsafe(self._turn(session, text, result), self._loop)
        future.result(timeout=300)

    # -- per-session client ---------------------------------------------------------------

    def _build_tools(self, session: Session) -> list[Any]:
        ex = session.executor
        tools = []
        for schema in TOOL_SCHEMAS:
            name = schema["name"]

            async def handler(args: dict[str, Any], _name: str = name) -> dict[str, Any]:
                output, is_error = await asyncio.to_thread(ex.run, _name, args)
                log.info("tool %s %s -> %s%s", _name, args, "ERROR " if is_error else "", output[:300])
                if session.trace is not None:
                    session.trace.append(TOOL_LABELS.get(_name, _name) + (" (failed)" if is_error else ""))
                return {"content": [{"type": "text", "text": output}], "is_error": is_error}

            tools.append(tool(name, schema["description"], schema["input_schema"])(handler))
        return tools

    async def _client(self, session: Session) -> ClaudeSDKClient:
        if session.sdk_client is None:
            server = create_sdk_mcp_server(SERVER_NAME, tools=self._build_tools(session))
            options = ClaudeAgentOptions(
                system_prompt=self.system_prompt,
                mcp_servers={SERVER_NAME: server},
                tools=[],  # no built-in Claude Code tools (Bash, files, web)
                allowed_tools=[f"mcp__{SERVER_NAME}__{s['name']}" for s in TOOL_SCHEMAS],
                setting_sources=[],  # ignore the user's CLAUDE.md, hooks and settings
                model=self.settings.anthropic_model,
                effort=self.settings.anthropic_effort,
                max_turns=self.settings.max_tool_rounds,
                cwd=self._cwd,
                # Keep the assistant to its own prompt: no claude.ai connectors, memory or CLAUDE.md.
                env=ISOLATION_ENV,
            )
            client = ClaudeSDKClient(options=options)
            await client.connect()
            session.sdk_client = client
        return session.sdk_client

    async def _turn(self, session: Session, text: str, result: TurnResult) -> None:
        session.trace = result.trace
        texts: list[str] = []
        try:
            client = await self._client(session)
            await client.query(text)
            async for message in client.receive_response():
                if isinstance(message, AssistantMessage):
                    parts = [b.text for b in message.content if isinstance(b, TextBlock) and b.text.strip()]
                    if parts:
                        texts.append("\n".join(parts))
                elif isinstance(message, ResultMessage):
                    if message.is_error:
                        result.error = f"{message.subtype}: {message.errors or message.result or ''}"
                    elif message.result:
                        texts.append(message.result)
        except ClaudeSDKError as exc:
            log.exception("Claude Code error")
            result.error = f"{exc.__class__.__name__}: {exc}"
        finally:
            session.trace = None
        # The final assistant text is the answer; earlier ones are progress notes.
        result.reply = texts[-1].strip() if texts else ""
        if not result.reply:
            result.reply = (
                "That took more steps than I expected. Could you rephrase it?"
                if result.error and "max_turns" in result.error
                else "I couldn't reach Claude Code just now. Is it installed and signed in? Try again in a moment."
            )
