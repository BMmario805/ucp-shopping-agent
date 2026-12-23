"""The demo store as a UCP business: MCP tools plus the /.well-known/ucp profile.

Run it with `uv run ucp-store` and point any MCP client at
http://localhost:8080/ucp/mcp. Besides the UCP tools there are two store
extensions: `rebote_request_return`, because UCP has no return operation yet,
and `rebote_get_policies`, because UCP only links to policy pages.
"""

from __future__ import annotations

import functools
import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import uvicorn
from mcp import MCPError
from mcp.server.mcpserver import MCPServer
from mcp_types import INVALID_PARAMS, CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from ucp_sdk.models.schemas import (
    CartCreateRequest,
    CartUpdateRequest,
    CatalogGetProductRequest,
    CatalogLookupRequest,
    CatalogSearchRequest,
    CheckoutCompleteRequest,
    CheckoutCreateRequest,
    CheckoutUpdateRequest,
    Meta,
)

from .. import __version__
from .cart import CartService
from .catalog import Catalog
from .checkout import CheckoutService
from .db import Database, open_database
from .orders import OrderService
from .policies import policy_pages, render_page
from .profile import MCP_PATH, business_profile
from .ucp import PROTOCOL_ERROR, InvalidParams, ProtocolError

logger = logging.getLogger(__name__)


READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

INSTRUCTIONS = (
    "Rebote is a fictional basketball shop used to demo the Universal Commerce Protocol. "
    "Every tool takes meta['ucp-agent'].profile. Prices are integers in euro cents. "
    "Add variant IDs (not product IDs) to carts and checkouts. Payments use the demo "
    "handler 'demo_pay' with token 'tok_demo_approved'; real card data is always refused. "
    "Nothing is shipped or charged."
)


def ucp_result(payload: BaseModel) -> CallToolResult:
    """UCP dual output: the payload in structuredContent, plus JSON text for older clients."""
    data = payload.model_dump(mode="json", by_alias=True, exclude_none=True)
    text = json.dumps(data, ensure_ascii=False)
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=data)


def ucp_tool[**P](fn: Callable[P, Any]) -> Callable[P, CallToolResult]:
    """Check the UCP request metadata and map invalid input to JSON-RPC -32602.

    The wrapped functions are annotated `-> CallToolResult` because that is what
    MCP sees; they return the UCP model and this wrapper serializes it.
    """

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> CallToolResult:
        meta = kwargs.get("meta")
        if not isinstance(meta, Meta) or meta.ucp_agent is None or not meta.ucp_agent.profile:
            raise MCPError(INVALID_PARAMS, "meta['ucp-agent'].profile is required on every UCP request")
        try:
            return ucp_result(fn(*args, **kwargs))
        except InvalidParams as exc:
            raise MCPError(INVALID_PARAMS, str(exc)) from exc
        except ProtocolError as exc:
            raise MCPError(PROTOCOL_ERROR, str(exc)) from exc

    return wrapper


def agent_of(meta: Meta) -> str:
    """The calling platform, as declared in meta['ucp-agent'].profile."""
    return str(meta.ucp_agent.profile)


def idempotency_key(meta: Meta, tool: str) -> str:
    key = meta.idempotency_key
    if not key:
        raise InvalidParams(f"meta['idempotency-key'] is required for {tool}")
    return str(key)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def build_server(
    db: Database | None = None,
    base_url: str | None = None,
    now: Callable[[], datetime] = _utc_now,
) -> MCPServer:
    db = db or open_database(os.getenv("STORE_DB_PATH", ":memory:"))
    base_url = base_url or os.getenv("STORE_BASE_URL", "http://localhost:8080")
    catalog_service = Catalog(db)
    carts = CartService(db, catalog_service, now)
    orders = OrderService(db, base_url, now)
    checkouts = CheckoutService(db, catalog_service, carts, orders, base_url, now)

    mcp = MCPServer(
        name="rebote-ucp-store",
        title="Rebote demo store (UCP)",
        instructions=INSTRUCTIONS,
        version=__version__,
    )

    @mcp.tool(annotations=READ_ONLY)
    @ucp_tool
    def search_catalog(meta: Meta, catalog: CatalogSearchRequest) -> CallToolResult:
        """Search the catalog by free text, category and price (in cents). Paginated."""
        return catalog_service.search(catalog)

    @mcp.tool(annotations=READ_ONLY)
    @ucp_tool
    def lookup_catalog(meta: Meta, catalog: CatalogLookupRequest) -> CallToolResult:
        """Resolve product IDs, variant IDs, SKUs or handles to products (one featured variant each)."""
        return catalog_service.lookup(catalog)

    @mcp.tool(annotations=READ_ONLY)
    @ucp_tool
    def get_product(meta: Meta, catalog: CatalogGetProductRequest) -> CallToolResult:
        """Full detail of one product, with option selection and live availability per option value."""
        return catalog_service.get_product(catalog)

    @mcp.tool(annotations=WRITE)
    @ucp_tool
    def create_cart(meta: Meta, cart: CartCreateRequest) -> CallToolResult:
        """Create a cart. line_items[].item.id must be a variant ID or SKU."""
        return carts.create(cart)

    @mcp.tool(annotations=READ_ONLY)
    @ucp_tool
    def get_cart(meta: Meta, id: str) -> CallToolResult:
        """Get a cart with prices, totals and stock messages recomputed from the catalog."""
        return carts.get(id)

    @mcp.tool(annotations=WRITE)
    @ucp_tool
    def update_cart(meta: Meta, id: str, cart: CartUpdateRequest) -> CallToolResult:
        """Replace a cart's line items (full replacement, not a patch)."""
        return carts.update(id, cart)

    @mcp.tool(annotations=DESTRUCTIVE)
    @ucp_tool
    def cancel_cart(meta: Meta, id: str) -> CallToolResult:
        """Cancel a cart. Returns its final state; later calls with this ID return not_found."""
        return carts.cancel(id)

    @mcp.tool(annotations=WRITE)
    @ucp_tool
    def create_checkout(meta: Meta, checkout: CheckoutCreateRequest) -> CallToolResult:
        """Start a checkout from line_items or from a cart_id (with empty line_items).

        Optional: buyer (email is required before completing) and a shipping
        fulfillment method with one destination in Spain. Shipping options:
        "standard" (default, free from 50 €) and "express".
        """
        return checkouts.create(checkout, agent_of(meta))

    @mcp.tool(annotations=READ_ONLY)
    @ucp_tool
    def get_checkout(meta: Meta, id: str) -> CallToolResult:
        """Get a checkout: status, totals with shipping, and messages saying what is missing."""
        return checkouts.get(id, agent_of(meta))

    @mcp.tool(annotations=WRITE)
    @ucp_tool
    def update_checkout(meta: Meta, id: str, checkout: CheckoutUpdateRequest) -> CallToolResult:
        """Update a checkout. line_items are fully replaced; buyer and fulfillment only when given."""
        return checkouts.update(id, checkout, agent_of(meta))

    @mcp.tool(annotations=WRITE)
    @ucp_tool
    def complete_checkout(meta: Meta, id: str, checkout: CheckoutCompleteRequest) -> CallToolResult:
        """Place the order (needs status ready_for_complete and meta['idempotency-key']).

        Only the demo payment handler is accepted: instrument
        {handler_id: "demo_pay", type: "demo", credential: {type: "demo_token",
        token: "tok_demo_approved"}}. "tok_demo_declined" simulates a decline.
        """
        return checkouts.complete(id, checkout, agent_of(meta), idempotency_key(meta, "complete_checkout"))

    @mcp.tool(annotations=DESTRUCTIVE)
    @ucp_tool
    def cancel_checkout(meta: Meta, id: str) -> CallToolResult:
        """Cancel an open checkout (needs meta['idempotency-key'])."""
        return checkouts.cancel(id, agent_of(meta), idempotency_key(meta, "cancel_checkout"))

    @mcp.tool(annotations=READ_ONLY)
    @ucp_tool
    def get_order(meta: Meta, id: str) -> CallToolResult:
        """Current state of an order this agent placed: shipping events, returns and refunds."""
        return orders.get(id, agent_of(meta))

    @mcp.tool(annotations=WRITE)
    @ucp_tool
    def rebote_request_return(
        meta: Meta, id: str, line_item_id: str, quantity: int, reason: str, preview: bool = False
    ) -> CallToolResult:
        """Rebote extension, not part of UCP: request a return for a delivered order line.

        Free returns within 30 days of delivery. The order then shows a `return`
        adjustment and, once processed, a `refund` adjustment. With `preview`, the
        return is only checked and nothing is registered.
        """
        return orders.request_return(id, agent_of(meta), line_item_id, quantity, reason, preview)

    @mcp.tool(annotations=READ_ONLY)
    @ucp_tool
    def rebote_get_policies(meta: Meta) -> CallToolResult:
        """Rebote extension, not part of UCP: the text of the store's policy pages."""
        return policy_pages()

    @mcp.custom_route("/.well-known/ucp", methods=["GET"])
    async def ucp_profile(request: Request) -> JSONResponse:
        return JSONResponse(business_profile(base_url))

    @mcp.custom_route("/policies/{name}", methods=["GET"])
    async def policy_page(request: Request) -> HTMLResponse:
        page = render_page(request.path_params["name"])
        return HTMLResponse(page or "Not found", status_code=200 if page else 404)

    @mcp.custom_route("/orders/{order_id}", methods=["GET"])
    async def order_page(request: Request) -> HTMLResponse:
        status = orders.status_page(request.path_params["order_id"])
        if status is None:
            return HTMLResponse("Not found", status_code=404)
        label, latest = status
        return HTMLResponse(
            f'<!DOCTYPE html><html lang="es"><meta charset="utf-8"><title>Pedido {label}</title>'
            f"<h1>Pedido {label}</h1><p>Estado: {latest}</p>"
            "<p><small>Rebote es una tienda ficticia de demostración.</small></p></html>"
        )

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "version": __version__})

    return mcp


def create_app(host: str = "127.0.0.1", **kwargs: Any) -> Starlette:
    """ASGI app: MCP over streamable HTTP at /ucp/mcp, stateless so it scales on Cloud Run."""
    return build_server(**kwargs).streamable_http_app(streamable_http_path=MCP_PATH, stateless_http=True, host=host)


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(create_app(host=host), host=host, port=port)


if __name__ == "__main__":
    main()
