"""Checkout, order and post-sale tools for the model.

Same rules as the catalog and cart tools, plus these for money and orders:

- The order is only placed with the exact total the customer confirmed. If the
  total changed (stock, shipping), the tool refuses and returns the new total.
- Payment is the store's demo handler. The model never sees or asks for card data.
- Retries of `place_order` after a transport failure reuse the same idempotency
  key, so a lost response can never place the order twice.
- A return is only registered in a later turn than the one that prepared it, so
  the customer has seen the item and units and had a chance to answer.
- The checkout only takes an email address that the customer has written.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from google.adk.tools import ToolContext

from .guardrails import CUSTOMER_EMAILS_KEY
from .store_client import StoreError
from .tools import CART_STATE_KEY, _is_error, _messages, _notes, cart_lock, euros, store

CHECKOUT_STATE_KEY = "checkout_id"
ORDERS_STATE_KEY = "order_ids"
PENDING_COMPLETE_KEY = "pending_complete"
SUPPORT_STATE_KEY = "support_requests"
SHOWN_TOTAL_KEY = "shown_total"
PREPARED_RETURN_KEY = "prepared_return"

DEMO_INSTRUMENT = {
    "id": "pi_demo",
    "handler_id": "demo_pay",
    "type": "demo",
    "credential": {"type": "demo_token", "token": "tok_demo_approved"},
}

EVENT_LABELS = {
    "processing": "preparando el pedido",
    "shipped": "enviado",
    "in_transit": "en camino",
    "delivered": "entregado",
}


def _total(payload: dict[str, Any], kind: str) -> int:
    return next((t["amount"] for t in payload.get("totals", []) if t["type"] == kind), 0)


def _checkout_summary(checkout: dict[str, Any]) -> dict[str, Any]:
    method = (checkout.get("fulfillment") or {}).get("methods", [{}])[0]
    group = (method.get("groups") or [{}])[0]
    options = [
        {
            "option": o["id"],
            "title": o["title"],
            "price": euros(o["totals"][0]["amount"]),
            "description": (o.get("description") or {}).get("plain", ""),
        }
        for o in group.get("options", [])
    ]
    destination = (method.get("destinations") or [None])[0]
    return {
        "status": checkout["status"],
        "ready_to_place_order": checkout["status"] == "ready_for_complete",
        "items": [
            {"title": li["item"]["title"], "quantity": li["quantity"], "line_total": euros(li["totals"][-1]["amount"])}
            for li in checkout["line_items"]
        ],
        "shipping_option": group.get("selected_option_id"),
        "shipping_options": options,
        "ship_to": ", ".join(
            destination[k] for k in ("street_address", "postal_code", "address_locality") if destination.get(k)
        )
        if destination
        else None,
        "subtotal": euros(_total(checkout, "subtotal")),
        "shipping": euros(_total(checkout, "fulfillment")),
        "total": euros(_total(checkout, "total")),
        "problems": _messages(checkout),
        "notes": _notes(checkout),
    }


def _shown(summary: dict[str, Any], checkout_id: str, tool_context: ToolContext) -> dict[str, Any]:
    """Remember the first turn in which this checkout's total reached the agent."""
    shown = tool_context.state.get(SHOWN_TOTAL_KEY) or {}
    if shown.get("checkout_id") != checkout_id or shown.get("total") != summary["total"]:
        tool_context.state[SHOWN_TOTAL_KEY] = {
            "checkout_id": checkout_id,
            "total": summary["total"],
            "invocation_id": getattr(tool_context, "invocation_id", None),
        }
    return summary


async def _current_checkout(tool_context: ToolContext) -> dict[str, Any] | None:
    checkout_id = tool_context.state.get(CHECKOUT_STATE_KEY)
    if not checkout_id:
        return None
    payload = await store().call("get_checkout", id=checkout_id)
    if _is_error(payload) or payload["status"] in ("canceled", "completed"):
        tool_context.state[CHECKOUT_STATE_KEY] = None
        return None
    return payload


# ------------------------------------------------------------------ checkout


async def start_checkout(
    first_name: str,
    last_name: str,
    street_address: str,
    city: str,
    postal_code: str,
    tool_context: ToolContext,
    email: str = "",
    province: str = "",
    shipping: str = "standard",
) -> dict[str, Any]:
    """Start the checkout for the current cart with the customer's contact and shipping details.

    Call it again to correct any detail: it starts a fresh checkout from the cart.

    Args:
        first_name: Recipient's first name.
        last_name: Recipient's last name.
        street_address: Street, number, floor and door.
        city: City or town.
        postal_code: 5-digit Spanish postal code.
        email: The email address exactly as the customer wrote it. Leave it out if they have not
            given one; never guess it.
        province: Optional province.
        shipping: "standard" (default, free from 50 €) or "express".
    """
    async with cart_lock(tool_context):  # wait for cart changes made in the same reply
        cart_id = tool_context.state.get(CART_STATE_KEY)
    if not cart_id:
        return {"error": "The cart is empty. Add products before checking out."}
    # Enforced here, not left to the prompt: a made-up address would send the order details to
    # a stranger.
    if email.strip().casefold() not in (tool_context.state.get(CUSTOMER_EMAILS_KEY) or []):
        return {
            "error": "The checkout was not started: the customer has not written that email address. "
            "Ask them only for their email; keep the other details they already gave."
        }
    destination = {
        "street_address": street_address,
        "address_locality": city,
        "postal_code": postal_code,
        "address_country": "ES",
        "first_name": first_name,
        "last_name": last_name,
    }
    if province:
        destination["address_region"] = province
    checkout = {
        "cart_id": cart_id,
        "line_items": [],
        "buyer": {"email": email, "first_name": first_name, "last_name": last_name},
        "fulfillment": {
            "methods": [
                {"type": "shipping", "destinations": [destination], "groups": [{"selected_option_id": shipping}]}
            ]
        },
    }
    try:
        payload = await store().call("create_checkout", checkout=checkout)
    except StoreError as exc:
        return {"error": str(exc)}
    if _is_error(payload):
        return {"error": " ".join(_messages(payload))}
    tool_context.state[CHECKOUT_STATE_KEY] = payload["id"]
    return _shown(_checkout_summary(payload), payload["id"], tool_context)


async def choose_shipping(option: str, tool_context: ToolContext) -> dict[str, Any]:
    """Change the shipping option of the current checkout.

    Args:
        option: "standard" or "express".
    """
    checkout = await _current_checkout(tool_context)
    if checkout is None:
        return {"error": "There is no open checkout. Use start_checkout first."}
    line_ids = [li["id"] for li in checkout["line_items"]]
    update = {
        "line_items": [
            {"id": li["id"], "item": {"id": li["item"]["id"]}, "quantity": li["quantity"]}
            for li in checkout["line_items"]
        ],
        "fulfillment": {
            "methods": [
                {
                    "type": "shipping",
                    "line_item_ids": line_ids,
                    "groups": [{"id": "pkg_1", "selected_option_id": option}],
                }
            ]
        },
    }
    payload = await store().call("update_checkout", id=checkout["id"], checkout=update)
    if _is_error(payload):
        return {"error": " ".join(_messages(payload))}
    return _shown(_checkout_summary(payload), payload["id"], tool_context)


async def review_checkout(tool_context: ToolContext) -> dict[str, Any]:
    """Show the current checkout: items, shipping, total and anything still missing."""
    checkout = await _current_checkout(tool_context)
    if checkout is None:
        return {"error": "There is no open checkout."}
    return _shown(_checkout_summary(checkout), checkout["id"], tool_context)


async def place_order(confirmed_total: str, tool_context: ToolContext) -> dict[str, Any]:
    """Place the order. Only after the customer explicitly confirmed the final total.

    Payment is simulated by the store's demo handler: nothing is charged.

    Args:
        confirmed_total: The exact total the customer confirmed, as shown to them
            (same format as the checkout summary, e.g. "12,34 €").
    """
    checkout = await _current_checkout(tool_context)
    if checkout is None:
        return {"error": "There is no open checkout. Use start_checkout first."}
    total = euros(_total(checkout, "total"))
    if confirmed_total.strip() != total:
        return {
            "error": f"The total is {total}, not {confirmed_total}. Show the customer the current total "
            "and ask them to confirm it before placing the order.",
            "checkout": _checkout_summary(checkout),
        }
    if checkout["status"] != "ready_for_complete":
        return {"error": "The checkout is not ready.", "checkout": _checkout_summary(checkout)}
    # Enforced here, not left to the prompt: the customer must have had a turn to answer after
    # this total was shown. "Confirm whatever it costs" before seeing it is not a confirmation.
    shown = tool_context.state.get(SHOWN_TOTAL_KEY) or {}
    if (
        shown.get("checkout_id") != checkout["id"]
        or shown.get("total") != total
        or shown.get("invocation_id") == getattr(tool_context, "invocation_id", None)
    ):
        summary = _shown(_checkout_summary(checkout), checkout["id"], tool_context)
        return {
            "error": "The customer has not seen this total yet. Show them the summary with the total "
            "and wait for them to confirm it in their next message; do not place the order in this reply.",
            "checkout": summary,
        }

    # Reuse the key only to retry the same checkout after a transport failure.
    pending = tool_context.state.get(PENDING_COMPLETE_KEY) or {}
    if pending.get("checkout_id") != checkout["id"]:
        pending = {"checkout_id": checkout["id"], "key": str(uuid.uuid4())}
        tool_context.state[PENDING_COMPLETE_KEY] = pending
    try:
        payload = await store().call(
            "complete_checkout",
            idempotency_key=pending["key"],
            id=checkout["id"],
            checkout={"payment": {"instruments": [DEMO_INSTRUMENT]}},
        )
    except StoreError as exc:
        return {"error": f"The store did not answer ({exc}). It is safe to call place_order again."}
    tool_context.state[PENDING_COMPLETE_KEY] = None

    if payload.get("status") != "completed":
        if _is_error(payload):
            return {"error": " ".join(_messages(payload))}
        return {"error": "The order was not placed.", "checkout": _checkout_summary(payload)}

    order = payload["order"]
    tool_context.state[ORDERS_STATE_KEY] = [*(tool_context.state.get(ORDERS_STATE_KEY) or []), order["id"]]
    tool_context.state[CART_STATE_KEY] = None
    tool_context.state[CHECKOUT_STATE_KEY] = None
    return {
        "order_number": order.get("label"),
        "total": euros(_total(payload, "total")),
        "items": [f"{li['quantity']} x {li['item']['title']}" for li in payload["line_items"]],
        "note": "Pago de demostración: no se ha cobrado nada y no se enviará nada.",
    }


# --------------------------------------------------------------- post-sale


async def _order_id(order_number: str, tool_context: ToolContext) -> str | None:
    """The store's order ID for an order number the customer knows (RB-1001), or the latest order.

    The customer and the model only ever see order numbers; internal IDs stay in session state.
    """
    placed = tool_context.state.get(ORDERS_STATE_KEY) or []
    wanted = order_number.strip().upper()
    if not wanted:
        return placed[-1] if placed else None
    if order_number in placed:
        return order_number
    for order_id in placed:
        payload = await store().call("get_order", id=order_id)
        if not _is_error(payload) and str(payload.get("label", "")).upper() == wanted:
            return order_id
    return None


def _order_summary(order: dict[str, Any]) -> dict[str, Any]:
    events = order["fulfillment"].get("events", [])
    latest = events[-1] if events else {"type": "processing"}
    shipped = next((e for e in events if e["type"] == "shipped"), None)
    titles = {li["id"]: li["item"]["title"] for li in order["line_items"]}
    returns = []
    for adj in order.get("adjustments", []):
        line = adj.get("line_items", [{}])[0]
        if adj["type"] == "return":
            returns.append(
                {"item": titles.get(line.get("id"), ""), "quantity": line.get("quantity"), "status": adj["status"]}
            )
        elif adj["type"] == "refund":
            returns.append({"refund": euros(-adj["totals"][0]["amount"]), "status": adj["status"]})
    return {
        "order_number": order.get("label"),
        "status": EVENT_LABELS.get(latest["type"], latest["type"]),
        "last_update": datetime.fromisoformat(latest["occurred_at"]).strftime("%d/%m %H:%M") if events else None,
        "tracking": {"carrier": shipped.get("carrier"), "number": shipped.get("tracking_number")} if shipped else None,
        "delivery_estimate": order["fulfillment"]["expectations"][0].get("description"),
        "items": [
            {
                "line_item_id": li["id"],
                "title": li["item"]["title"],
                "quantity": li["quantity"]["total"],
                "unit_price": euros(li["item"]["price"]),
            }
            for li in order["line_items"]
        ],
        "total": euros(_total(order, "total")),
        "returns_and_refunds": returns,
        "notices": _messages(order),
        "notes": _notes(order),
    }


async def get_order_status(tool_context: ToolContext, order_number: str = "") -> dict[str, Any]:
    """Status of an order placed in this conversation: shipping, tracking, returns and refunds.

    It changes over time: call it again on every question about it, even if you already have a result.

    Args:
        order_number: Optional order number, like "RB-1001". Defaults to the most recent order.
    """
    target = await _order_id(order_number, tool_context)
    if target is None:
        return {"error": _no_order(order_number)}
    payload = await store().call("get_order", id=target)
    if _is_error(payload):
        return {"error": " ".join(_messages(payload))}
    return _order_summary(payload)


async def request_return(
    line_item_id: str, quantity: int, reason: str, tool_context: ToolContext, order_number: str = ""
) -> dict[str, Any]:
    """Return a delivered item, in two steps with the customer's answer in between.

    The first call registers nothing: it checks with the store that the return is possible and
    gives you what to ask the customer to confirm. Once they say yes in their next message, call it
    again with the same item and quantity to register it.

    Args:
        line_item_id: The line_item_id from get_order_status.
        quantity: Units to return, as the customer asked. Do not change it on your own.
        reason: The customer's reason, in their words.
        order_number: Optional order number, like "RB-1001". Defaults to the most recent order.
    """
    target = await _order_id(order_number, tool_context)
    if target is None:
        return {"error": _no_order(order_number)}
    request = {"id": target, "line_item_id": line_item_id, "quantity": quantity, "reason": reason}
    # Enforced here, not left to the prompt: the customer must have had a turn to answer after
    # this exact return was prepared.
    wanted = {"order_id": target, "line_item_id": line_item_id, "quantity": quantity}
    prepared = tool_context.state.get(PREPARED_RETURN_KEY) or {}
    known = all(prepared.get(k) == v for k, v in wanted.items())
    if not known or prepared.get("invocation_id") == tool_context.invocation_id:
        payload = await store().call("rebote_request_return", preview=True, **request)
        if _is_error(payload):
            return {"error": " ".join(_messages(payload))}
        tool_context.state[PREPARED_RETURN_KEY] = {**wanted, "invocation_id": tool_context.invocation_id}
        line = next(li for li in payload["line_items"] if li["id"] == line_item_id)
        return {
            "status": "needs_confirmation",
            "item": line["item"]["title"],
            "quantity": quantity,
            "refund": euros(line["item"]["price"] * quantity),
            "next_step": "Nothing is registered yet. Tell the customer the item and the units, and ask them to "
            "confirm the return. Call request_return again only after they say yes in their next message.",
        }
    payload = await store().call("rebote_request_return", **request)
    tool_context.state[PREPARED_RETURN_KEY] = None
    if _is_error(payload):
        return {"error": " ".join(_messages(payload))}
    return _order_summary(payload)


def _no_order(order_number: str) -> str:
    if order_number.strip():
        return f"No order {order_number} was placed in this conversation."
    return "No order has been placed in this conversation."


async def get_store_policies() -> dict[str, Any]:
    """The store's own rules: delivery times, shipping costs and areas, returns, terms and privacy."""
    payload = await store().call("rebote_get_policies")
    if _is_error(payload):
        return {"error": " ".join(_messages(payload))}
    return {page["title"]: page["rules"] for page in payload["policies"]}


async def contact_human_support(summary: str, tool_context: ToolContext) -> dict[str, Any]:
    """Hand the case to a person when you cannot solve it (damaged item, complaint, special request).

    Args:
        summary: A short summary of the problem and what the customer wants.
    """
    reference = f"SUP-{uuid.uuid4().hex[:6].upper()}"
    requests = tool_context.state.get(SUPPORT_STATE_KEY) or []
    tool_context.state[SUPPORT_STATE_KEY] = [*requests, {"reference": reference, "summary": summary[:500]}]
    return {
        "reference": reference,
        "note": "Demo: there is no real support team; the case is recorded in this session only. "
        "Tell the customer a person would contact them by email within 24 hours.",
    }


POSTSALE_TOOLS = [
    start_checkout,
    choose_shipping,
    review_checkout,
    place_order,
    get_order_status,
    request_return,
    get_store_policies,
    contact_human_support,
]
