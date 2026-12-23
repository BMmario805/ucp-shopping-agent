"""Tools the model can call.

They wrap the store's UCP tools with small, typed inputs and compact outputs.
Design rules, because they are what keeps the agent honest:

- Prices are formatted here, from integer cents. The model never does money maths.
- Stock comes from the store on every call; nothing is cached in the prompt.
- The cart ID lives in session state, not in the conversation, so the model
  cannot mistype it or mix two carts up.
- Cart changes run one at a time per conversation. The model can call several
  tools at once, and each change reads the cart and writes it back whole.
"""

from __future__ import annotations

import asyncio
from typing import Any
from weakref import WeakValueDictionary

from google.adk.tools import ToolContext

from .store_client import StoreClient, StoreError

CART_STATE_KEY = "cart_id"
SEARCH_PAGE_SIZE = 8

_store: StoreClient | None = None


def configure_store(client: StoreClient | None) -> None:
    """Point the tools at a store (tests pass an in-process server)."""
    global _store
    _store = client


def store() -> StoreClient:
    global _store
    if _store is None:
        _store = StoreClient.from_env()
    return _store


def euros(cents: int) -> str:
    """1290 -> '12,90 €' (Spanish format)."""
    whole, frac = divmod(abs(cents), 100)
    sign = "-" if cents < 0 else ""
    return f"{sign}{whole:,}".replace(",", ".") + f",{frac:02d} €"


def _messages(payload: dict[str, Any]) -> list[str]:
    """Errors and warnings: what is wrong or needs the customer."""
    return [m["content"] for m in payload.get("messages", []) if m.get("type") != "info"]


def _notes(payload: dict[str, Any]) -> list[str]:
    """Informational store messages, such as the shipping rule worked out for this cart."""
    return [m["content"] for m in payload.get("messages", []) if m.get("type") == "info"]


def _is_error(payload: dict[str, Any]) -> bool:
    return payload.get("ucp", {}).get("status") == "error"


# ------------------------------------------------------------------ catalog


async def search_products(
    query: str, max_price_euros: float | None = None, category: str | None = None
) -> dict[str, Any]:
    """Search the store catalog.

    Args:
        query: What the customer is looking for, e.g. "zapatillas de caña alta".
        max_price_euros: Optional maximum price per unit, in euros.
        category: Optional category: "Balones", "Calzado", "Ropa", "Protecciones",
            "Canastas" or "Accesorios".
    """
    catalog: dict[str, Any] = {"query": query, "pagination": {"limit": SEARCH_PAGE_SIZE}}
    filters: dict[str, Any] = {}
    if max_price_euros is not None:
        filters["price"] = {"max": round(max_price_euros * 100)}
    if category:
        filters["categories"] = [category]
    if filters:
        catalog["filters"] = filters
        catalog["context"] = {"currency": "EUR"}

    payload = await store().call("search_catalog", catalog=catalog)
    if _is_error(payload):
        return {"error": " ".join(_messages(payload))}
    results = []
    for p in payload["products"]:
        # Prices of the variants that matched (a price filter drops the rest),
        # not the product's full price_range.
        amounts = [v["price"]["amount"] for v in p["variants"]]
        low, high = min(amounts), max(amounts)
        result = {
            "product_id": p["id"],
            "title": p["title"],
            "price": euros(low) if low == high else f"{euros(low)} – {euros(high)}",
            "in_stock": any(v.get("availability", {}).get("available") for v in p["variants"]),
            "rating": p.get("rating", {}).get("value"),
        }
        before = {v["list_price"]["amount"] for v in p["variants"] if "list_price" in v}
        if len(before) == 1 and low == high:
            result["price_before_discount"] = euros(before.pop())
            result["discount"] = euros(min(v["list_price"]["amount"] for v in p["variants"]) - low)
        results.append(result)
    return {"results": results, "total_matches": payload.get("pagination", {}).get("total_count")}


async def get_product_details(product_id: str) -> dict[str, Any]:
    """Get a product's description, options and every variant with its price and stock.

    Args:
        product_id: A product ID from search_products (or a variant ID).
    """
    payload = await store().call("get_product", catalog={"id": product_id})
    if _is_error(payload):
        return {"error": " ".join(_messages(payload))}
    p = payload["product"]
    variants = []
    for v in p["variants"]:
        variant = {
            "variant_id": v["id"],
            "options": {o["name"]: o["label"] for o in v.get("options", [])},
            "price": euros(v["price"]["amount"]),
            "in_stock": v.get("availability", {}).get("available", False),
            "low_stock": v.get("metadata", {}).get("low_stock", False),
        }
        if "list_price" in v:
            variant["price_before_discount"] = euros(v["list_price"]["amount"])
            variant["discount"] = euros(v["list_price"]["amount"] - v["price"]["amount"])
        variants.append(variant)
    return {
        "product_id": p["id"],
        "title": p["title"],
        "description": p["description"].get("plain", ""),
        "options": {o["name"]: [v["label"] for v in o["values"]] for o in p.get("options", [])},
        "variants": variants,
    }


# --------------------------------------------------------------------- cart


_cart_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def cart_lock(tool_context: ToolContext) -> asyncio.Lock:
    """The conversation's cart lock. Hold it for the whole read-change-write.

    ADK runs the tool calls of one model reply concurrently, so two add_to_cart calls would
    otherwise read the same cart and the second write would drop the first item.
    """
    session_id = tool_context.session.id
    lock = _cart_locks.get(session_id)
    if lock is None:
        lock = _cart_locks[session_id] = asyncio.Lock()
    return lock


async def _current_lines(tool_context: ToolContext) -> list[dict[str, Any]]:
    """The cart's lines as {variant_id, quantity}; empty if there is no live cart."""
    cart_id = tool_context.state.get(CART_STATE_KEY)
    if not cart_id:
        return []
    payload = await store().call("get_cart", id=cart_id)
    if _is_error(payload):  # expired or cancelled
        tool_context.state[CART_STATE_KEY] = None
        return []
    return [{"variant_id": li["item"]["id"], "quantity": li["quantity"]} for li in payload["line_items"]]


async def _save_lines(lines: list[dict[str, Any]], tool_context: ToolContext) -> dict[str, Any]:
    cart_id = tool_context.state.get(CART_STATE_KEY)
    cart = {"line_items": [{"item": {"id": li["variant_id"]}, "quantity": li["quantity"]} for li in lines]}
    if cart_id:
        payload = await store().call("update_cart", id=cart_id, cart=cart)
    else:
        payload = await store().call("create_cart", cart=cart)
    if _is_error(payload):
        return {"error": " ".join(_messages(payload))}
    tool_context.state[CART_STATE_KEY] = payload["id"]
    return _summary(payload)


def _summary(cart: dict[str, Any]) -> dict[str, Any]:
    titles = {f"$.line_items[{i}]": li["item"]["title"] for i, li in enumerate(cart["line_items"])}
    problems = []
    for m in cart.get("messages", []):
        if m.get("type") == "info":
            continue
        line = (m.get("path") or "").removesuffix(".quantity")
        problems.append(f"{titles.get(line, 'Carrito')}: {m['content']}")
    total = next(t["amount"] for t in cart["totals"] if t["type"] == "total")
    return {
        "items": [
            {
                "variant_id": li["item"]["id"],
                "title": li["item"]["title"],
                "quantity": li["quantity"],
                "unit_price": euros(li["item"]["price"]),
                "line_total": euros(li["item"]["price"] * li["quantity"]),
            }
            for li in cart["line_items"]
        ],
        "total": euros(total),
        "problems": problems,
        "notes": _notes(cart),
    }


async def add_to_cart(variant_id: str, tool_context: ToolContext, quantity: int = 1) -> dict[str, Any]:
    """Add a variant to the customer's cart (creates the cart if needed).

    Args:
        variant_id: The exact variant_id from get_product_details. Not a product ID.
        quantity: How many units to add (1-20).
    """
    if not 1 <= quantity <= 20:
        return {"error": "quantity must be between 1 and 20"}
    try:
        async with cart_lock(tool_context):
            lines = await _current_lines(tool_context)
            for line in lines:
                if line["variant_id"] == variant_id:
                    line["quantity"] += quantity
                    break
            else:
                lines.append({"variant_id": variant_id, "quantity": quantity})
            return await _save_lines(lines, tool_context)
    except StoreError as exc:
        return {"error": str(exc)}


async def remove_from_cart(variant_id: str, tool_context: ToolContext) -> dict[str, Any]:
    """Remove a variant from the cart entirely.

    Args:
        variant_id: The variant_id of the cart item to remove.
    """
    async with cart_lock(tool_context):
        lines = await _current_lines(tool_context)
        remaining = [line for line in lines if line["variant_id"] != variant_id]
        if len(remaining) == len(lines):
            return {"error": f"{variant_id} is not in the cart"}
        return await _save_lines(remaining, tool_context)


async def view_cart(tool_context: ToolContext) -> dict[str, Any]:
    """Show the cart with current prices, total and any stock problems."""
    async with cart_lock(tool_context):
        cart_id = tool_context.state.get(CART_STATE_KEY)
        if not cart_id:
            return {"items": [], "total": euros(0), "problems": []}
        payload = await store().call("get_cart", id=cart_id)
        if _is_error(payload):
            tool_context.state[CART_STATE_KEY] = None
            return {"items": [], "total": euros(0), "problems": ["The previous cart expired."]}
        return _summary(payload)


ALL_TOOLS = [search_products, get_product_details, add_to_cart, remove_from_cart, view_cart]
