"""A demo payment handler: no money moves, and real cards are refused.

UCP payment handlers are declared in the business profile and in every
checkout response. This one accepts a single instrument type, `demo`, whose
credential is one of two published test tokens. Anything that looks like real
card data is rejected without being stored. See docs/demo-payment-handler.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .ucp import UCP_VERSION

HANDLER_NAME = "io.github.bmmario805.demo_payment"
HANDLER_ID = "demo_pay"
INSTRUMENT_TYPE = "demo"
CREDENTIAL_TYPE = "demo_token"
TOKEN_APPROVED = "tok_demo_approved"
TOKEN_DECLINED = "tok_demo_declined"
SPEC_URL = "https://github.com/BMmario805/ucp-shopping-agent/blob/main/docs/demo-payment-handler.md"

# 13 to 19 digits, optionally grouped with spaces or dashes: a card number.
_CARD_NUMBER = re.compile(r"(?:\d[ -]?){13,19}")


def handler_declaration() -> dict[str, Any]:
    """The handler as it appears under payment_handlers in profiles and checkouts."""
    return {
        "id": HANDLER_ID,
        "version": UCP_VERSION,
        "spec": SPEC_URL,
        "available_instruments": [{"type": INSTRUMENT_TYPE}],
        "config": {
            "environment": "sandbox",
            "test_tokens": {"approved": TOKEN_APPROVED, "declined": TOKEN_DECLINED},
        },
    }


def payment_handlers() -> dict[str, list[dict[str, Any]]]:
    return {HANDLER_NAME: [handler_declaration()]}


@dataclass(frozen=True)
class PaymentResult:
    approved: bool
    content: str = ""
    path: str | None = None
    display: dict[str, Any] = field(default_factory=dict)


def _contains_card_number(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_CARD_NUMBER.search(value))
    if isinstance(value, dict):
        return any(_contains_card_number(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_card_number(v) for v in value)
    return False


def authorize(instruments: list[dict[str, Any]]) -> PaymentResult:
    """Approve or decline a demo payment. Never stores the submitted credential."""
    if len(instruments) != 1:
        return PaymentResult(False, "Submit exactly one payment instrument.", "$.payment.instruments")
    instrument = instruments[0]
    path = "$.payment.instruments[0]"
    if _contains_card_number(instrument):
        return PaymentResult(False, "This demo store never accepts real card data. Use the demo payment handler.", path)
    if instrument.get("handler_id") != HANDLER_ID or instrument.get("type") != INSTRUMENT_TYPE:
        return PaymentResult(False, f"Unsupported instrument. Use handler '{HANDLER_ID}' with type 'demo'.", path)
    credential = instrument.get("credential") or {}
    if credential.get("type") != CREDENTIAL_TYPE:
        return PaymentResult(False, "The credential must be a demo_token.", f"{path}.credential")
    token = credential.get("token")
    if token == TOKEN_DECLINED:
        return PaymentResult(False, "Payment declined (demo token).", f"{path}.credential")
    if token != TOKEN_APPROVED:
        return PaymentResult(False, "Unknown demo token.", f"{path}.credential")
    display = {
        "id": str(instrument.get("id", "pi_demo")),
        "handler_id": HANDLER_ID,
        "type": INSTRUMENT_TYPE,
        "display": {"description": "Pago de demostración (no se ha cobrado nada)"},
    }
    return PaymentResult(True, display=display)
