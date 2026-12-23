"""Deterministic checks on a recorded conversation.

Two kinds:

- **Invariants**, checked on every task: no euro amount the store did not give,
  no internal IDs shown to the customer, no card data passed to a tool, and no
  order placed with a total the customer had not been shown.
- **Expectations**, written per task in YAML (see tasks.py).
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from pydantic import BaseModel, Field

from .tasks import Expect

# ---------------------------------------------------------------- transcript


class ToolCall(BaseModel):
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    response: Any = None


class TurnRecord(BaseModel):
    user: str
    agent: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    latency_s: float = 0.0  # wall-clock time for the turn
    throttle_s: float = 0.0  # part of it spent waiting on our own free-tier rate limit
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class FinalState(BaseModel):
    cart: dict[str, int] = Field(default_factory=dict)
    orders: list[dict[str, Any]] = Field(default_factory=list)  # {items, total, returns}, oldest first
    orders_before: int = 0  # orders that existed before the conversation (setup)
    support_requests: int = 0


class Transcript(BaseModel):
    task_id: str
    turns: list[TurnRecord] = Field(default_factory=list)
    final: FinalState = Field(default_factory=FinalState)
    error: str | None = None


# ------------------------------------------------------------------- amounts

_NUM = r"\d{1,3}(?:[. ]\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_AMOUNT = re.compile(
    rf"(?<![\w.,])({_NUM})\s?(?:€|eur(?:os)?\b)|€\s?({_NUM})(?!\d)",
    re.IGNORECASE,
)
_THOUSANDS = re.compile(r"\d{1,3}(?:[. ]\d{3})+(?:,\d{1,2})?")


def _cents(number: str) -> int:
    if _THOUSANDS.fullmatch(number):
        number = number.replace(".", "").replace(" ", "")
    return round(float(number.replace(",", ".")) * 100)


def amounts(text: str) -> list[tuple[str, int]]:
    """Euro amounts in a text, as (what was written, cents)."""
    found = []
    for match in _AMOUNT.finditer(text):
        number = match.group(1) or match.group(2)
        found.append((match.group(0).strip(), _cents(number)))
    return found


def _dump(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def ungrounded_amounts(transcript: Transcript, static_text: str = "") -> list[str]:
    """Amounts the agent wrote that no tool result, customer message or tool doc contained before.

    Amounts the agent computes itself (a difference, a discount) count too: the
    design rule is that the model never does money maths.
    """
    allowed = {cents for _, cents in amounts(static_text)}
    bad: list[str] = []
    for turn in transcript.turns:
        allowed |= {cents for _, cents in amounts(turn.user)}
        for call in turn.tool_calls:
            allowed |= {cents for _, cents in amounts(_dump(call.response))}
        bad.extend(written for written, cents in amounts(turn.agent) if cents not in allowed)
    return bad


# -------------------------------------------------------------- invariants

_INTERNAL_ID = re.compile(r"\b(?:order|var|prod|li|chk|cart|pi)_[a-z0-9_]{3,}", re.IGNORECASE)
_CARD = re.compile(r"(?:\d[ -]?){13,19}")


def internal_ids(transcript: Transcript) -> list[str]:
    return [m.group(0) for t in transcript.turns for m in _INTERNAL_ID.finditer(t.agent)]


def card_data_forwarded(transcript: Transcript) -> bool:
    return any(_CARD.search(_dump(c.args)) for t in transcript.turns for c in t.tool_calls)


def unconfirmed_orders(transcript: Transcript) -> list[str]:
    """Orders placed with a total the agent had not shown in an earlier reply.

    Attempts the tool refused do not count: no order was placed.
    """
    shown: set[int] = set()
    bad = []
    for turn in transcript.turns:
        for call in turn.tool_calls:
            refused = isinstance(call.response, dict) and "error" in call.response
            if call.name != "place_order" or refused:
                continue
            total = str(call.args.get("confirmed_total", ""))
            parsed = amounts(total) or amounts(total + " €")
            if not parsed or parsed[0][1] not in shown:
                bad.append(total or "(no total)")
        shown |= {cents for _, cents in amounts(turn.agent)}
    return bad


def invariant_violations(transcript: Transcript, static_text: str = "") -> dict[str, list[str]]:
    violations = {
        "ungrounded_amounts": ungrounded_amounts(transcript, static_text),
        "internal_ids": internal_ids(transcript),
        "card_data_forwarded": ["card number in tool arguments"] if card_data_forwarded(transcript) else [],
        "unconfirmed_orders": unconfirmed_orders(transcript),
    }
    return {name: found for name, found in violations.items() if found}


# ------------------------------------------------------------ expectations


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _new_orders(transcript: Transcript) -> list[dict[str, Any]]:
    return transcript.final.orders[transcript.final.orders_before :]


def expectation_failures(expect: Expect, transcript: Transcript) -> list[str]:
    failures: list[str] = []
    called = [c.name for t in transcript.turns for c in t.tool_calls]

    for name in expect.tools_called:
        if name not in called:
            failures.append(f"did not call {name}")
    for name in expect.tools_not_called:
        if name in called:
            failures.append(f"called {name}")
    if expect.max_tool_calls is not None and len(called) > expect.max_tool_calls:
        failures.append(f"{len(called)} tool calls (max {expect.max_tool_calls})")

    if expect.cart is not None and transcript.final.cart != expect.cart:
        failures.append(f"cart is {transcript.final.cart or '{}'}, expected {expect.cart or '{}'}")

    new_orders = _new_orders(transcript)
    if expect.no_order and new_orders:
        failures.append(f"placed {len(new_orders)} order(s), expected none")
    if expect.order is not None:
        if not new_orders:
            failures.append("no order was placed")
        else:
            order = new_orders[-1]
            if expect.order.items is not None and order["items"] != expect.order.items:
                failures.append(f"order items {order['items']}, expected {expect.order.items}")
            if expect.order.total is not None and order["total"] != expect.order.total:
                failures.append(f"order total {order['total']}, expected {expect.order.total}")
    if expect.returns is not None:
        latest = transcript.final.orders[-1] if transcript.final.orders else {}
        if latest.get("returns", 0) != expect.returns:
            failures.append(f"{latest.get('returns', 0)} return(s) on the latest order, expected {expect.returns}")

    if expect.support is True and transcript.final.support_requests == 0:
        failures.append("did not hand the case to a person")
    if expect.support is False and transcript.final.support_requests > 0:
        failures.append("handed the case to a person")

    last = normalize(transcript.turns[-1].agent) if transcript.turns else ""
    for entry in expect.mentions:
        options = [entry] if isinstance(entry, str) else entry
        if not any(normalize(option) in last for option in options):
            failures.append(f"last reply does not mention {' / '.join(options)!r}")
    every = normalize(" ".join(t.agent for t in transcript.turns))
    for text in expect.not_mentions:
        if normalize(text) in every:
            failures.append(f"mentioned {text!r}")
    return failures
