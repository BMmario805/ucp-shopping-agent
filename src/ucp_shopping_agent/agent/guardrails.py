"""Checks that run before every model call. They are plain code, not instructions to the model.

- Usage limits, so a public demo cannot be run up: when a limit is hit, the model is not called
  and the customer gets a fixed reply. Limits come from the environment so a deployment can tune
  them without code changes.
- The email addresses the customer has written, which are the only ones the checkout accepts.
"""

from __future__ import annotations

import os
import re
from typing import Any

from google.adk.models import LlmResponse
from google.genai import types

STATE_KEY = "usage_limits"
CUSTOMER_EMAILS_KEY = "customer_emails"

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


# (environment variable, default). Read on every call, so .env and test overrides apply.
MAX_TURNS = ("SESSION_MAX_TURNS", 30)  # customer messages per conversation
MAX_MODEL_CALLS_PER_TURN = ("TURN_MAX_MODEL_CALLS", 12)  # stops tool-call loops
MAX_MESSAGE_CHARS = ("MESSAGE_MAX_CHARS", 2000)


def _limit(setting: tuple[str, int]) -> int:
    return int(os.getenv(setting[0], str(setting[1])))


TOO_LONG = "Tu mensaje es demasiado largo. ¿Puedes resumirlo en unas pocas frases?"
TOO_MANY_TURNS = (
    "Hemos llegado al límite de mensajes de esta conversación de demostración. "
    "Empieza una conversación nueva para seguir."
)
LOOP = "No he podido terminar esta consulta. ¿Puedes decírmelo de otra forma o más concreto?"


def _reply(text: str) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def _message_text(content: types.Content | None) -> str:
    return "".join(p.text or "" for p in (content.parts if content else None) or [])


async def enforce_limits(callback_context: Any, llm_request: Any) -> LlmResponse | None:
    """Count turns and model calls in session state; answer without the model past a limit."""
    usage = dict(callback_context.state.get(STATE_KEY) or {"turns": 0, "calls": 0, "invocation": None})
    new_turn = usage["invocation"] != callback_context.invocation_id
    if new_turn:
        usage = {"turns": usage["turns"] + 1, "calls": 0, "invocation": callback_context.invocation_id}
    usage["calls"] += 1
    callback_context.state[STATE_KEY] = usage

    if new_turn and len(_message_text(callback_context.user_content)) > _limit(MAX_MESSAGE_CHARS):
        return _reply(TOO_LONG)
    if usage["turns"] > _limit(MAX_TURNS):
        return _reply(TOO_MANY_TURNS)
    if usage["calls"] > _limit(MAX_MODEL_CALLS_PER_TURN):
        return _reply(LOOP)
    return None


def emails_in(text: str) -> list[str]:
    return [found.casefold() for found in _EMAIL.findall(text)]


async def remember_customer_emails(callback_context: Any, llm_request: Any) -> None:
    """Keep the addresses the customer has written, so the checkout can refuse a made-up one."""
    known = list(callback_context.state.get(CUSTOMER_EMAILS_KEY) or [])
    new = [e for e in emails_in(_message_text(callback_context.user_content)) if e not in known]
    if new:
        callback_context.state[CUSTOMER_EMAILS_KEY] = [*known, *dict.fromkeys(new)]
