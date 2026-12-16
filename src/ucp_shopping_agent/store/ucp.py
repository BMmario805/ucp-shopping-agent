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
}


class InvalidParams(ValueError):
    """A request the transport must reject (JSON-RPC -32602), not a business outcome."""


def envelope(capability: str, *, status: str = "success") -> dict[str, Any]:
    """The `ucp` metadata object every response carries."""
    return {
        "version": UCP_VERSION,
        "status": status,
        "capabilities": {capability: [{"version": UCP_VERSION}]},
    }


def error_response(
    capability: str,
    code: str,
    content: str,
    *,
    severity: str = "unrecoverable",
    path: str | None = None,
) -> ErrorResponse:
    """A business-outcome error: returned as a successful tool result, per the spec."""
    message: dict[str, Any] = {
        "type": "error",
        "code": code,
        "content": content,
        "severity": severity,
    }
    if path:
        message["path"] = path
    return ErrorResponse.model_validate({"ucp": envelope(capability, status="error"), "messages": [message]})
