"""The demo store as a UCP business: MCP tools plus the /.well-known/ucp profile.

Run it with `uv run ucp-store` and point any MCP client at
http://localhost:8080/ucp/mcp.
"""

from __future__ import annotations

import functools
import json
import logging
import os
from collections.abc import Callable
from typing import Any

import uvicorn
from mcp import MCPError
from mcp.server.mcpserver import MCPServer
from mcp_types import INVALID_PARAMS, CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from ucp_sdk.models.schemas import (
    CartCreateRequest,
    CartUpdateRequest,
    CatalogGetProductRequest,
    CatalogLookupRequest,
    CatalogSearchRequest,
    Meta,
)

from .. import __version__
from .cart import CartService
from .catalog import Catalog
from .db import Database, open_database
from .profile import MCP_PATH, business_profile
from .ucp import InvalidParams

logger = logging.getLogger(__name__)


READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)

INSTRUCTIONS = (
    "Rebote is a fictional basketball shop used to demo the Universal Commerce Protocol. "
    "Every tool takes meta['ucp-agent'].profile. Prices are integers in euro cents. "
    "Add variant IDs (not product IDs) to carts."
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

    return wrapper


def build_server(db: Database | None = None, base_url: str | None = None) -> MCPServer:
    db = db or open_database(os.getenv("STORE_DB_PATH", ":memory:"))
    base_url = base_url or os.getenv("STORE_BASE_URL", "http://localhost:8080")
    catalog_service = Catalog(db)
    carts = CartService(db, catalog_service)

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

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
    @ucp_tool
    def cancel_cart(meta: Meta, id: str) -> CallToolResult:
        """Cancel a cart. Returns its final state; later calls with this ID return not_found."""
        return carts.cancel(id)

    @mcp.custom_route("/.well-known/ucp", methods=["GET"])
    async def ucp_profile(request: Request) -> JSONResponse:
        return JSONResponse(business_profile(base_url))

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
