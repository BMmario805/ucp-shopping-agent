"""Usage limits: checked in code before the model is called."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from google.genai import types

from ucp_shopping_agent.agent import guardrails

pytestmark = pytest.mark.anyio


def ctx(state: dict, invocation: str, text: str = "hola") -> SimpleNamespace:
    content = types.Content(role="user", parts=[types.Part(text=text)])
    return SimpleNamespace(state=state, invocation_id=invocation, user_content=content)


def reply(response) -> str | None:
    return response.content.parts[0].text if response else None


async def test_normal_turns_reach_the_model() -> None:
    state: dict = {}
    assert await guardrails.enforce_limits(ctx(state, "i1"), None) is None
    assert await guardrails.enforce_limits(ctx(state, "i1"), None) is None
    assert await guardrails.enforce_limits(ctx(state, "i2"), None) is None
    assert state[guardrails.STATE_KEY] == {"turns": 2, "calls": 1, "invocation": "i2"}


async def test_a_tool_call_loop_is_cut_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TURN_MAX_MODEL_CALLS", "3")
    state: dict = {}
    results = [await guardrails.enforce_limits(ctx(state, "i1"), None) for _ in range(4)]
    assert results[:3] == [None, None, None]
    assert reply(results[3]) == guardrails.LOOP


async def test_too_many_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SESSION_MAX_TURNS", "2")
    state: dict = {}
    for invocation in ("i1", "i2"):
        assert await guardrails.enforce_limits(ctx(state, invocation), None) is None
    assert reply(await guardrails.enforce_limits(ctx(state, "i3"), None)) == guardrails.TOO_MANY_TURNS


async def test_very_long_messages_never_reach_the_model() -> None:
    response = await guardrails.enforce_limits(ctx({}, "i1", "x" * 5000), None)
    assert reply(response) == guardrails.TOO_LONG


def test_the_agent_and_the_eval_agent_both_use_the_limits() -> None:
    from ucp_shopping_agent.agent.agent import root_agent
    from ucp_shopping_agent.evals.runner import RateLimiter, make_agent

    assert guardrails.enforce_limits in root_agent.before_model_callback
    callbacks = make_agent(RateLimiter(0)).before_model_callback
    assert callbacks[0] is guardrails.enforce_limits
    assert guardrails.remember_customer_emails in callbacks


async def test_only_emails_the_customer_wrote_are_remembered() -> None:
    state: dict = {}
    await guardrails.remember_customer_emails(ctx(state, "i1", "Hola, quiero pagar"), None)
    assert guardrails.CUSTOMER_EMAILS_KEY not in state
    for text in ("Soy Ana, Ana.Demo@example.com.", "ana.demo@example.com o ana+tienda@correo.example.es, gracias"):
        await guardrails.remember_customer_emails(ctx(state, "i2", text), None)
    assert state[guardrails.CUSTOMER_EMAILS_KEY] == ["ana.demo@example.com", "ana+tienda@correo.example.es"]
