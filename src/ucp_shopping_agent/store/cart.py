"""Cart capability: create_cart, get_cart, update_cart and cancel_cart.

Carts store only variant IDs and quantities. Prices, titles and stock are read
from the catalog on every response, so a cart never shows a stale price.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from ucp_sdk.models.schemas import Cart, CartCreateRequest, CartUpdateRequest, ErrorResponse

from .catalog import CURRENCY, Catalog
from .db import Database
from .lines import MAX_LINES, MAX_QUANTITY, price_lines, validate_lines
from .shipping import free_shipping_note
from .ucp import CAP_CART, envelope, error_response

CART_TTL = timedelta(days=7)

__all__ = ["CART_TTL", "MAX_LINES", "MAX_QUANTITY", "CartService"]


def _now() -> datetime:
    return datetime.now(UTC)


class CartService:
    def __init__(self, db: Database, catalog: Catalog, now: Callable[[], datetime] = _now) -> None:
        self.db = db
        self.catalog = catalog
        self.now = now

    def create(self, request: CartCreateRequest) -> Cart | ErrorResponse:
        lines = validate_lines(self.catalog, request.line_items, set(), CAP_CART)
        if isinstance(lines, ErrorResponse):
            return lines
        created = self.now()
        cart_id = f"cart_{uuid.uuid4().hex}"
        context = request.context.model_dump(mode="json", exclude_none=True) if request.context else None
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO carts VALUES (?, ?, ?, ?, ?)",
                (
                    cart_id,
                    json.dumps(lines),
                    json.dumps(context) if context else None,
                    created.isoformat(),
                    (created + CART_TTL).isoformat(),
                ),
            )
        return self.get(cart_id)

    def get(self, cart_id: str) -> Cart | ErrorResponse:
        row = self._row(cart_id)
        if row is None:
            return self._not_found(cart_id)
        return self._render(row)

    def update(self, cart_id: str, request: CartUpdateRequest) -> Cart | ErrorResponse:
        row = self._row(cart_id)
        if row is None:
            return self._not_found(cart_id)
        existing = {line["id"] for line in json.loads(row["lines"])}
        lines = validate_lines(self.catalog, request.line_items, existing, CAP_CART)
        if isinstance(lines, ErrorResponse):
            return lines
        context = (
            json.dumps(request.context.model_dump(mode="json", exclude_none=True))
            if request.context
            else row["context"]
        )
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE carts SET lines = ?, context = ? WHERE id = ?",
                (json.dumps(lines), context, cart_id),
            )
        return self.get(cart_id)

    def cancel(self, cart_id: str) -> Cart | ErrorResponse:
        row = self._row(cart_id)
        if row is None:
            return self._not_found(cart_id)
        final_state = self._render(row)
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM carts WHERE id = ?", (cart_id,))
        return final_state

    # --------------------------------------------------------------- helpers

    def _row(self, cart_id: str) -> Any:
        rows = self.db.query("SELECT * FROM carts WHERE id = ?", (cart_id,))
        if not rows:
            return None
        if datetime.fromisoformat(rows[0]["expires_at"]) <= self.now():
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM carts WHERE id = ?", (cart_id,))
            return None
        return rows[0]

    @staticmethod
    def _not_found(cart_id: str) -> ErrorResponse:
        return error_response(CAP_CART, "not_found", f"Cart not found or expired: {cart_id}")

    def lines(self, cart_id: str) -> list[dict[str, Any]] | None:
        """The stored lines of a live cart, for converting it into a checkout."""
        row = self._row(cart_id)
        return json.loads(row["lines"]) if row else None

    def _render(self, row: Any) -> Cart:
        priced = price_lines(self.catalog, json.loads(row["lines"]))
        payload: dict[str, Any] = {
            "ucp": envelope(CAP_CART),
            "id": row["id"],
            "line_items": priced.line_items,
            "currency": CURRENCY,
            "totals": [
                {"type": "subtotal", "display_text": "Subtotal", "amount": priced.subtotal},
                {"type": "total", "display_text": "Total (IVA incluido)", "amount": priced.subtotal},
            ],
            "expires_at": row["expires_at"],
        }
        if row["context"]:
            payload["context"] = json.loads(row["context"])
        messages = list(priced.messages)
        if priced.line_items:
            messages.append(free_shipping_note(priced.subtotal))
        if messages:
            payload["messages"] = messages
        return Cart.model_validate(payload)
