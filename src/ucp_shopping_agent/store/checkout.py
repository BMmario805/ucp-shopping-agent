"""Checkout capability with the fulfillment extension and the demo payment handler.

Status follows the UCP lifecycle: `incomplete` while something is missing or
wrong (the messages say what), `ready_for_complete` when the order can be
placed, then `completed` (with `order`) or `canceled`. Stock is checked and
decremented atomically when the order is placed, never earlier.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel
from ucp_sdk.models.schemas import (
    Checkout,
    CheckoutCompleteRequest,
    CheckoutCreateRequest,
    CheckoutUpdateRequest,
    ErrorResponse,
)

from .cart import CartService
from .catalog import CURRENCY, Catalog
from .db import Database
from .idempotency import IdempotencyStore
from .lines import price_lines, validate_lines
from .orders import OrderService
from .payments import authorize, payment_handlers
from .policies import links, policies
from .shipping import DEFAULT_OPTION, OPTIONS, address_problems, clean_destination, free_shipping_note
from .ucp import CAP_CHECKOUT, CAP_FULFILLMENT, envelope, error_response, message

CHECKOUT_TTL = timedelta(hours=24)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DEST_PATH = "$.fulfillment.methods[0].destinations[0]"
_OPTION_PATH = "$.fulfillment.methods[0].groups[0].selected_option_id"


def _now() -> datetime:
    return datetime.now(UTC)


class _StockChanged(Exception):
    """Raised inside the order transaction to roll it back."""


def _dump(model: BaseModel | None) -> dict[str, Any]:
    return model.model_dump(mode="json", exclude_none=True) if model is not None else {}


def _shipping_request(fulfillment: BaseModel | None) -> tuple[dict[str, Any] | None, str | None]:
    """(destination, selected option) from a request's fulfillment, if it has a shipping method."""
    for method in _dump(fulfillment).get("methods", []):
        if method.get("type") != "shipping":
            continue
        destinations = method.get("destinations") or []
        selected = method.get("selected_destination_id")
        destination = next((d for d in destinations if selected and d.get("id") == selected), None)
        if destination is None and destinations:
            destination = destinations[0]
        option = next(
            (g["selected_option_id"] for g in method.get("groups") or [] if g.get("selected_option_id")), None
        )
        return (clean_destination(destination) if destination else None), option
    return None, None


class CheckoutService:
    def __init__(
        self,
        db: Database,
        catalog: Catalog,
        carts: CartService,
        orders: OrderService,
        base_url: str,
        now: Callable[[], datetime] = _now,
    ) -> None:
        self.db = db
        self.catalog = catalog
        self.carts = carts
        self.orders = orders
        self.base_url = base_url.rstrip("/")
        self.now = now
        self.idempotency = IdempotencyStore(db, now)
        self._lock = threading.RLock()  # serialises complete/cancel, which must not interleave

    # ------------------------------------------------------------ operations

    def create(self, request: CheckoutCreateRequest, agent: str) -> Checkout | ErrorResponse:
        if request.cart_id and not request.line_items:
            lines = self.carts.lines(request.cart_id)
            if lines is None:
                return error_response(
                    CAP_CHECKOUT, "not_found", f"Cart not found or expired: {request.cart_id}", path="$.cart_id"
                )
        else:
            lines = validate_lines(self.catalog, request.line_items, set(), CAP_CHECKOUT)
            if isinstance(lines, ErrorResponse):
                return lines
        destination, option_id = _shipping_request(request.fulfillment)
        if option_id is not None and option_id not in OPTIONS:
            return self._unknown_option(option_id)
        state = {
            "lines": lines,
            "buyer": _dump(request.buyer),
            "destination": destination,
            "option_id": option_id or DEFAULT_OPTION,
            "context": _dump(request.context),
            "cart_id": request.cart_id,
        }
        checkout_id = f"chk_{uuid.uuid4().hex}"
        created = self.now()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO checkouts (id, agent, state, status, created_at, expires_at) "
                "VALUES (?, ?, ?, 'open', ?, ?)",
                (checkout_id, agent, json.dumps(state), created.isoformat(), (created + CHECKOUT_TTL).isoformat()),
            )
        return self.get(checkout_id, agent)

    def get(self, checkout_id: str, agent: str) -> Checkout | ErrorResponse:
        row = self._row(checkout_id, agent)
        if row is None:
            return self._not_found(checkout_id)
        return self._render(row)

    def update(self, checkout_id: str, request: CheckoutUpdateRequest, agent: str) -> Checkout | ErrorResponse:
        row = self._row(checkout_id, agent)
        if row is None:
            return self._not_found(checkout_id)
        if self._is_closed(row):
            return self._render(row, extra=[self._closed_message(row)])
        state = json.loads(row["state"])
        existing = {line["id"] for line in state["lines"]}
        lines = validate_lines(self.catalog, request.line_items, existing, CAP_CHECKOUT)
        if isinstance(lines, ErrorResponse):
            return lines
        state["lines"] = lines
        if request.buyer is not None:
            state["buyer"] = _dump(request.buyer)
        if request.context is not None:
            state["context"] = _dump(request.context)
        destination, option_id = _shipping_request(request.fulfillment)
        if option_id is not None and option_id not in OPTIONS:
            return self._unknown_option(option_id)
        if destination is not None:
            state["destination"] = destination
        if option_id is not None:
            state["option_id"] = option_id
        with self.db.transaction() as conn:
            conn.execute("UPDATE checkouts SET state = ? WHERE id = ?", (json.dumps(state), checkout_id))
        return self.get(checkout_id, agent)

    def complete(
        self, checkout_id: str, request: CheckoutCompleteRequest, agent: str, idempotency_key: str
    ) -> Checkout | ErrorResponse:
        body = _dump(request)
        with self._lock:
            replay = self.idempotency.replay(idempotency_key, "complete_checkout", checkout_id, body)
            if replay is not None:
                return self._restore(replay)
            result = self._complete(checkout_id, request, agent)
            self.idempotency.save(idempotency_key, "complete_checkout", checkout_id, body, self._store(result))
            return result

    def cancel(self, checkout_id: str, agent: str, idempotency_key: str) -> Checkout | ErrorResponse:
        with self._lock:
            replay = self.idempotency.replay(idempotency_key, "cancel_checkout", checkout_id, {})
            if replay is not None:
                return self._restore(replay)
            result = self._cancel(checkout_id, agent)
            self.idempotency.save(idempotency_key, "cancel_checkout", checkout_id, {}, self._store(result))
            return result

    # --------------------------------------------------------- complete/cancel

    def _complete(self, checkout_id: str, request: CheckoutCompleteRequest, agent: str) -> Checkout | ErrorResponse:
        row = self._row(checkout_id, agent)
        if row is None:
            return self._not_found(checkout_id)
        if self._is_closed(row):
            return self._render(row, extra=[self._closed_message(row)])
        state = json.loads(row["state"])
        if request.buyer is not None:
            state["buyer"] = {**state["buyer"], **_dump(request.buyer)}
        current = self._render(row, state=state)
        if current.status != "ready_for_complete":
            hint = message(
                "error",
                "not_ready_for_complete",
                "The checkout is not ready: resolve the other messages first.",
                severity="recoverable",
            )
            return self._render(row, state=state, extra=[hint])

        instruments = [_dump(i) for i in request.payment.instruments]
        payment = authorize(instruments)
        if not payment.approved:
            failed = message("error", "payment_failed", payment.content, severity="recoverable", path=payment.path)
            return self._render(row, state=state, extra=[failed], status="incomplete")

        final = current.model_dump(mode="json", by_alias=True, exclude_none=True)
        priced_items = final["line_items"]
        totals = {t["type"]: t["amount"] for t in final["totals"]}
        try:
            with self.db.transaction() as conn:
                for line in state["lines"]:
                    updated = conn.execute(
                        "UPDATE variants SET stock = stock - ? WHERE id = ? AND stock >= ?",
                        (line["quantity"], line["variant_id"], line["quantity"]),
                    )
                    if updated.rowcount == 0:
                        raise _StockChanged
                order_id, _label = self.orders.create(
                    conn,
                    checkout_id=checkout_id,
                    agent=agent,
                    line_items=priced_items,
                    destination=state["destination"],
                    option_id=state["option_id"],
                    subtotal=totals["subtotal"],
                    shipping=totals.get("fulfillment", 0),
                )
                for key in ("ucp", "status", "messages", "order", "payment"):
                    final.pop(key, None)
                state["final"] = final
                conn.execute(
                    "UPDATE checkouts SET status = 'completed', order_id = ?, payment = ?, state = ? WHERE id = ?",
                    (order_id, json.dumps(payment.display), json.dumps(state), checkout_id),
                )
        except _StockChanged:
            changed = message(
                "error", "out_of_stock", "Stock changed before the order was placed.", severity="recoverable"
            )
            return self._render(self._row(checkout_id, agent), extra=[changed])
        return self._render(self._row(checkout_id, agent))

    def _cancel(self, checkout_id: str, agent: str) -> Checkout | ErrorResponse:
        row = self._row(checkout_id, agent)
        if row is None:
            return self._not_found(checkout_id)
        if self._is_closed(row):
            return self._render(row, extra=[self._closed_message(row)])
        with self.db.transaction() as conn:
            conn.execute("UPDATE checkouts SET status = 'canceled' WHERE id = ?", (checkout_id,))
        return self._render(self._row(checkout_id, agent))

    # --------------------------------------------------------------- helpers

    def _row(self, checkout_id: str, agent: str) -> Any:
        rows = self.db.query("SELECT * FROM checkouts WHERE id = ?", (checkout_id,))
        if not rows or rows[0]["agent"] != agent:
            return None
        return rows[0]

    def _is_closed(self, row: Any) -> bool:
        return row["status"] != "open" or datetime.fromisoformat(row["expires_at"]) <= self.now()

    @staticmethod
    def _closed_message(row: Any) -> dict[str, Any]:
        if row["status"] == "completed":
            return message(
                "error", "checkout_completed", "This checkout already placed an order.", severity="unrecoverable"
            )
        return message(
            "error",
            "checkout_canceled",
            "This checkout was canceled or expired. Start a new one.",
            severity="unrecoverable",
        )

    @staticmethod
    def _not_found(checkout_id: str) -> ErrorResponse:
        return error_response(CAP_CHECKOUT, "not_found", f"Checkout not found: {checkout_id}")

    @staticmethod
    def _unknown_option(option_id: str) -> ErrorResponse:
        return error_response(
            CAP_CHECKOUT,
            "invalid_option",
            f"Unknown shipping option '{option_id}'. Use one of: {', '.join(OPTIONS)}.",
            severity="recoverable",
            path=_OPTION_PATH,
        )

    @staticmethod
    def _store(result: Checkout | ErrorResponse) -> dict[str, Any]:
        kind = "checkout" if isinstance(result, Checkout) else "error"
        return {"kind": kind, "body": result.model_dump(mode="json", by_alias=True, exclude_none=True)}

    @staticmethod
    def _restore(stored: dict[str, Any]) -> Checkout | ErrorResponse:
        model = Checkout if stored["kind"] == "checkout" else ErrorResponse
        return model.model_validate(stored["body"])

    def _fulfillment(self, line_ids: list[str], state: dict[str, Any], subtotal: int) -> dict[str, Any]:
        destination = state.get("destination")
        now = self.now()
        options = []
        for option in OPTIONS.values():
            earliest, latest = option.window(now)
            options.append(
                {
                    "id": option.id,
                    "title": option.title,
                    "description": {"plain": option.description},
                    "carrier": "Mensajería Demo",
                    "earliest_fulfillment_time": earliest.isoformat(),
                    "latest_fulfillment_time": latest.isoformat(),
                    "totals": [{"type": "total", "amount": option.cost(subtotal)}],
                }
            )
        method: dict[str, Any] = {
            "id": "ship_1",
            "type": "shipping",
            "line_item_ids": line_ids,
            "destinations": [{"type": "shipping_address", "id": "dest_1", **destination}] if destination else [],
            "groups": [
                {"id": "pkg_1", "line_item_ids": line_ids, "options": options, "selected_option_id": state["option_id"]}
            ],
        }
        if destination:
            method["selected_destination_id"] = "dest_1"
        return {"methods": [method]}

    def _render(
        self,
        row: Any,
        *,
        state: dict[str, Any] | None = None,
        extra: list[dict[str, Any]] | None = None,
        status: str | None = None,
    ) -> Checkout:
        state = state or json.loads(row["state"])
        common: dict[str, Any] = {
            "ucp": envelope(CAP_CHECKOUT, CAP_FULFILLMENT, payment_handlers=payment_handlers()),
            "id": row["id"],
            "currency": CURRENCY,
            "links": links(self.base_url),
            "policies": policies(self.base_url),
            "expires_at": row["expires_at"],
        }
        if state.get("buyer"):
            common["buyer"] = state["buyer"]
        if state.get("context"):
            common["context"] = state["context"]
        if state.get("cart_id"):
            common["cart_id"] = state["cart_id"]

        if row["status"] == "completed":
            payload = {**state["final"], **common, "status": "completed"}
            payload["order"] = {
                "id": row["order_id"],
                "label": self._order_label(row["order_id"]),
                "permalink_url": self.orders.permalink(row["order_id"]),
            }
            payload["payment"] = {"instruments": [json.loads(row["payment"])]}
            if extra:
                payload["messages"] = extra
            return Checkout.model_validate(payload)

        priced = price_lines(self.catalog, state["lines"])
        line_ids = [li["id"] for li in priced.line_items]
        option = OPTIONS[state["option_id"]]
        shipping = option.cost(priced.subtotal) if priced.line_items else 0
        messages = list(priced.messages)
        if not priced.line_items:
            messages.append(
                message("error", "empty_checkout", "Add at least one item.", severity="requires_buyer_input")
            )
        email = state.get("buyer", {}).get("email")
        if not email:
            messages.append(
                message(
                    "error",
                    "buyer_email_required",
                    "An email is needed for the order confirmation.",
                    severity="requires_buyer_input",
                    path="$.buyer.email",
                )
            )
        elif not _EMAIL.match(email):
            messages.append(
                message(
                    "error",
                    "invalid_email",
                    "The email address is not valid.",
                    severity="requires_buyer_input",
                    path="$.buyer.email",
                )
            )
        if not state.get("destination"):
            messages.append(
                message(
                    "error",
                    "shipping_address_required",
                    "A shipping address is needed.",
                    severity="requires_buyer_input",
                    path="$.fulfillment.methods[0].destinations",
                )
            )
        else:
            messages.extend(address_problems(state["destination"], _DEST_PATH))
        if priced.line_items:
            messages.append(free_shipping_note(priced.subtotal))

        closed = self._is_closed(row)
        if closed:
            computed, messages = "canceled", []
        elif any(m["type"] == "error" for m in messages):
            computed = "incomplete"
        else:
            computed = "ready_for_complete"

        payload = {
            **common,
            "status": status or computed,
            "line_items": priced.line_items,
            "totals": [
                {"type": "subtotal", "display_text": "Subtotal", "amount": priced.subtotal},
                {"type": "fulfillment", "display_text": "Envío", "amount": shipping},
                {"type": "total", "display_text": "Total (IVA incluido)", "amount": priced.subtotal + shipping},
            ],
            "fulfillment": self._fulfillment(line_ids, state, priced.subtotal),
        }
        if messages or extra:
            payload["messages"] = [*messages, *(extra or [])]
        return Checkout.model_validate(payload)

    def _order_label(self, order_id: str) -> str | None:
        rows = self.db.query("SELECT number FROM orders WHERE id = ?", (order_id,))
        return OrderService.label(rows[0]["number"]) if rows else None
