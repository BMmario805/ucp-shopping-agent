"""Public chat page for the deployed demo.

`adk web` is a developer tool: every visitor would share one user and could list the others'
sessions. This app gives each visitor an unguessable session ID instead, and puts cheap limits in
front of the agent so a public link cannot run up the model bill:

- per-visitor rate limit (messages per minute, by client IP);
- a daily cap on messages for the whole instance;
- the agent's own limits (turns, model calls and message length; see agent/guardrails.py).

The limits live in memory, which is right for a demo that runs on at most one instance.
"""

from __future__ import annotations

import os
import time
import uuid
from collections import defaultdict, deque
from datetime import UTC, datetime
from importlib.resources import files
from typing import Any

import uvicorn
from google.adk.runners import InMemoryRunner
from google.genai import types
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from ..agent.agent import root_agent

APP_NAME = "rebote_demo"
MAX_SESSIONS = 2000


def _setting(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


class Limits:
    """Per-IP messages per minute and a daily cap for the instance, in memory."""

    def __init__(self, per_minute: int, per_day: int) -> None:
        self.per_minute = per_minute
        self.per_day = per_day
        self.recent: dict[str, deque[float]] = defaultdict(deque)
        self.day = ""
        self.today = 0

    def check(self, client: str, now: float | None = None) -> str | None:
        """None if the message may go through, else the reason it may not."""
        now = time.monotonic() if now is None else now
        today = datetime.now(UTC).date().isoformat()
        if today != self.day:
            self.day, self.today = today, 0
        if self.today >= self.per_day:
            return "La demo ha llegado a su límite de mensajes por hoy. Vuelve a probar mañana."
        window = self.recent[client]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= self.per_minute:
            return "Vas muy rápido. Espera un minuto y vuelve a escribir."
        window.append(now)
        self.today += 1
        return None


def client_ip(request: Request) -> str:
    # Cloud Run puts the caller first in X-Forwarded-For.
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def create_app(runner: InMemoryRunner | None = None, limits: Limits | None = None) -> Starlette:
    runner = runner or InMemoryRunner(agent=root_agent, app_name=APP_NAME)
    limits = limits or Limits(_setting("WEB_MESSAGES_PER_MINUTE", 8), _setting("WEB_MESSAGES_PER_DAY", 300))
    page = files("ucp_shopping_agent.web").joinpath("index.html").read_text(encoding="utf-8")
    sessions: deque[str] = deque()

    async def index(_: Request) -> Response:
        return HTMLResponse(page)

    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def chat(request: Request) -> Response:
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return JSONResponse({"error": "JSON body expected."}, status_code=400)
        message = str(body.get("message") or "").strip()
        if not message:
            return JSONResponse({"error": "Empty message."}, status_code=400)
        refused = limits.check(client_ip(request))
        if refused:
            return JSONResponse({"error": refused}, status_code=429)

        session_id = str(body.get("session_id") or "")
        session = None
        if session_id:
            session = await runner.session_service.get_session(
                app_name=APP_NAME, user_id=session_id, session_id=session_id
            )
        if session is None:
            session_id = uuid.uuid4().hex
            await runner.session_service.create_session(app_name=APP_NAME, user_id=session_id, session_id=session_id)
            sessions.append(session_id)
            while len(sessions) > MAX_SESSIONS:
                old = sessions.popleft()
                await runner.session_service.delete_session(app_name=APP_NAME, user_id=old, session_id=old)

        texts: list[str] = []
        content = types.Content(role="user", parts=[types.Part(text=message)])
        try:
            async for event in runner.run_async(user_id=session_id, session_id=session_id, new_message=content):
                if event.author != root_agent.name or not event.content:
                    continue
                texts.append("".join(p.text for p in event.content.parts or [] if p.text and not p.thought))
        except Exception:
            return JSONResponse(
                {"session_id": session_id, "error": "El asistente no está disponible ahora mismo. Prueba más tarde."},
                status_code=503,
            )
        return JSONResponse({"session_id": session_id, "reply": "\n".join(t.strip() for t in texts if t.strip())})

    return Starlette(
        routes=[
            Route("/", index),
            Route("/healthz", health),
            Route("/api/chat", chat, methods=["POST"]),
        ]
    )


def main() -> None:
    """Serve the chat page (uv run ucp-web)."""
    host = os.getenv("HOST", "127.0.0.1")
    # Cloud Run (K_SERVICE is set) assigns PORT. Locally, PORT in .env belongs to the store.
    port = int(os.getenv("PORT", "8080") if os.getenv("K_SERVICE") else os.getenv("WEB_PORT", "8000"))
    uvicorn.run(create_app(), host=host, port=port)
