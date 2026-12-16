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
from .ucp import CAP_CART, envelope, error_response

CART_TTL = timedelta(days=7)
MAX_LINES = 30
MAX_QUANTITY = 20


def _now() -> datetime:
    return datetime.now(UTC)


class CartService:
    def __init__(self, db: Database, catalog: Catalog, now: Callable[[], datetime] = _now) -> None:
        self.db = db
        self.catalog = catalog
        self.now = now

    def create(self, request: CartCreateRequest) -> Cart | ErrorResponse:
        lines = self._validate_lines(request.line_items, existing=set())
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
        lines = self._validate_lines(request.line_items, existing=existing)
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

    def _validate_lines(self, line_items: list[Any], existing: set[str]) -> list[dict[str, Any]] | ErrorResponse:
        if len(line_items) > MAX_LINES:
            return error_response(
                CAP_CART, "too_many_items", f"A cart can hold at most {MAX_LINES} lines.", severity="recoverable"
            )
        lines = []
        for i, line in enumerate(line_items):
            path = f"$.line_items[{i}]"
            resolved = self.catalog.variant(line.item.id)
            if resolved is None:
                return error_response(
                    CAP_CART,
                    "not_found",
                    f"Unknown item: {line.item.id}. Use a variant ID or SKU from the catalog.",
                    severity="recoverable",
                    path=path,
                )
            if line.quantity > MAX_QUANTITY:
                return error_response(
                    CAP_CART,
                    "invalid_quantity",
                    f"At most {MAX_QUANTITY} units per line.",
                    severity="recoverable",
                    path=f"{path}.quantity",
                )
            line_id = getattr(line, "id", None)
            lines.append(
                {
                    "id": line_id if line_id in existing else f"li_{uuid.uuid4().hex[:12]}",
                    "variant_id": resolved[1].id,
                    "quantity": line.quantity,
                }
            )
        return lines

    def _render(self, row: Any) -> Cart:
        line_items: list[dict[str, Any]] = []
        messages: list[dict[str, Any]] = []
        subtotal = 0
        for i, line in enumerate(json.loads(row["lines"])):
            path = f"$.line_items[{i}]"
            resolved = self.catalog.variant(line["variant_id"])
            if resolved is None:
                messages.append(
                    {
                        "type": "error",
                        "code": "item_unavailable",
                        "content": "This item is no longer sold.",
                        "severity": "requires_buyer_review",
                        "path": path,
                    }
                )
                continue
            product, variant = resolved
            quantity = line["quantity"]
            amount = variant.price * quantity
            subtotal += amount
            line_items.append(
                {
                    "id": line["id"],
                    "item": {
                        "id": variant.id,
                        "title": f"{product.title} ({variant.title})" if variant.title else product.title,
                        "price": variant.price,
                    },
                    "quantity": quantity,
                    "totals": [
                        {"type": "subtotal", "amount": amount},
                        {"type": "total", "amount": amount},
                    ],
                }
            )
            if not variant.in_stock:
                messages.append(
                    {
                        "type": "error",
                        "code": "out_of_stock",
                        "content": "This item is out of stock.",
                        "severity": "requires_buyer_input",
                        "path": path,
                    }
                )
            elif quantity > variant.stock:
                messages.append(
                    {
                        "type": "error",
                        "code": "insufficient_stock",
                        "content": f"Only {variant.stock} units are available.",
                        "severity": "recoverable",
                        "path": f"{path}.quantity",
                    }
                )

        payload: dict[str, Any] = {
            "ucp": envelope(CAP_CART),
            "id": row["id"],
            "line_items": line_items,
            "currency": CURRENCY,
            "totals": [
                {"type": "subtotal", "display_text": "Subtotal", "amount": subtotal},
                {"type": "total", "display_text": "Total (IVA incluido)", "amount": subtotal},
            ],
            "expires_at": row["expires_at"],
        }
        if row["context"]:
            payload["context"] = json.loads(row["context"])
        if messages:
            payload["messages"] = messages
        return Cart.model_validate(payload)
