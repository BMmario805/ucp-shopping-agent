"""UCP protocol constants and helpers shared by the store."""

from __future__ import annotations

from typing import Any

from ucp_sdk.models.schemas import ErrorResponse

UCP_VERSION = "2026-08-25"
SPEC_BASE = f"https://ucp.dev/{UCP_VERSION}"

SERVICE_SHOPPING = "dev.ucp.shopping"
CAP_CATALOG_SEARCH = "dev.ucp.shopping.catalog.search"
CAP_CATALOG_LOOKUP = "dev.ucp.shopping.catalog.lookup"
CAP_CART = "dev.ucp.shopping.cart"
CAP_CHECKOUT = "dev.ucp.shopping.checkout"
CAP_FULFILLMENT = "dev.ucp.shopping.fulfillment"
CAP_ORDER = "dev.ucp.shopping.order"

CAPABILITY_DOCS: dict[str, tuple[str, str]] = {
    CAP_CATALOG_SEARCH: (
        f"{SPEC_BASE}/specification/shopping/catalog/search",
        f"{SPEC_BASE}/schemas/shopping/catalog_search.json",
    ),
    CAP_CATALOG_LOOKUP: (
        f"{SPEC_BASE}/specification/shopping/catalog/lookup",
        f"{SPEC_BASE}/schemas/shopping/catalog_lookup.json",
    ),
    CAP_CART: (
        f"{SPEC_BASE}/specification/shopping/cart",
        f"{SPEC_BASE}/schemas/shopping/cart.json",
    ),
    CAP_CHECKOUT: (
        f"{SPEC_BASE}/specification/shopping/checkout",
        f"{SPEC_BASE}/schemas/shopping/checkout.json",
    ),
    CAP_FULFILLMENT: (
        f"{SPEC_BASE}/specification/shopping/extensions/fulfillment",
        f"{SPEC_BASE}/schemas/shopping/fulfillment.json",
    ),
    CAP_ORDER: (
        f"{SPEC_BASE}/specification/shopping/order",
        f"{SPEC_BASE}/schemas/shopping/order.json",
    ),
}

# Extensions declare the capability they extend in the business profile.
EXTENDS: dict[str, str] = {CAP_FULFILLMENT: CAP_CHECKOUT}

# JSON-RPC code UCP uses for protocol errors such as an idempotency conflict.
PROTOCOL_ERROR = -32000


class InvalidParams(ValueError):
    """A request the transport must reject (JSON-RPC -32602), not a business outcome."""


class ProtocolError(RuntimeError):
    """A protocol-level failure (JSON-RPC -32000), e.g. an idempotency key reused with another payload."""


def envelope(
    *capabilities: str,
    status: str = "success",
    payment_handlers: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The `ucp` metadata object every response carries."""
    ucp: dict[str, Any] = {
        "version": UCP_VERSION,
        "status": status,
        "capabilities": {capability: [{"version": UCP_VERSION}] for capability in capabilities},
    }
    if payment_handlers is not None:
        ucp["payment_handlers"] = payment_handlers
    return ucp


def euros(cents: int) -> str:
    """1290 -> '12,90 €', so amounts the store writes in messages match the agent's format."""
    whole, frac = divmod(abs(cents), 100)
    sign = "-" if cents < 0 else ""
    return f"{sign}{whole:,}".replace(",", ".") + f",{frac:02d} €"


def message(
    kind: str,
    code: str,
    content: str,
    *,
    severity: str | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """A UCP message dict (error, warning or info)."""
    data: dict[str, Any] = {"type": kind, "code": code, "content": content}
    if kind == "error":
        data["severity"] = severity or "recoverable"
    if path:
        data["path"] = path
    return data


def error_response(
    capability: str,
    code: str,
    content: str,
    *,
    severity: str = "unrecoverable",
    path: str | None = None,
) -> ErrorResponse:
    """A business-outcome error: returned as a successful tool result, per the spec."""
    return ErrorResponse.model_validate(
        {
            "ucp": envelope(capability, status="error"),
            "messages": [message("error", code, content, severity=severity, path=path)],
        }
    )
