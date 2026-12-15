"""Web server: a single-page chat UI plus a small JSON API.

Run with:  uv run uvicorn app.server:app --reload
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .agent import Assistant
from .calcom import CalComError
from .config import load_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
STATIC = Path(__file__).parent / "static"

app = FastAPI(title="cal.com scheduling assistant")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@lru_cache(maxsize=1)
def assistant() -> Assistant:
    return Assistant(load_settings())


class ChatIn(BaseModel):
    session_id: str | None = None
    message: str


class ActionIn(BaseModel):
    session_id: str
    action_id: str


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/api/me")
def me() -> dict:
    try:
        a = assistant()
    except (RuntimeError, CalComError) as exc:
        raise HTTPException(500, str(exc)) from exc
    session = a.new_session()
    return {
        "session_id": session.id,
        "name": a.profile.get("name"),
        "username": a.profile.get("username"),
        "time_zone": a.tz.key,
        "model": a.settings.anthropic_model + (" via Claude Code" if a.backend == "claude-code" else ""),
    }


# Plain `def` endpoints run in FastAPI's thread pool, so blocking API calls are fine here.
@app.post("/api/chat")
def chat(body: ChatIn) -> dict:
    if not body.message.strip():
        raise HTTPException(400, "Empty message")
    a = assistant()
    session = a.get_session(body.session_id)
    return {"session_id": session.id, **a.chat(session, body.message).to_dict()}


@app.post("/api/confirm")
def confirm(body: ActionIn) -> dict:
    a = assistant()
    if body.session_id not in a.sessions:
        raise HTTPException(404, "Session expired. Reload the page.")
    session = a.sessions[body.session_id]
    return {"session_id": session.id, **a.confirm(session, body.action_id).to_dict()}


@app.post("/api/dismiss")
def dismiss(body: ActionIn) -> dict:
    a = assistant()
    if body.session_id not in a.sessions:
        raise HTTPException(404, "Session expired. Reload the page.")
    session = a.sessions[body.session_id]
    return {"session_id": session.id, **a.dismiss(session, body.action_id).to_dict()}


@app.get("/api/upcoming")
def upcoming() -> dict:
    try:
        return {"bookings": assistant().upcoming()}
    except CalComError as exc:
        raise HTTPException(502, exc.message) from exc
