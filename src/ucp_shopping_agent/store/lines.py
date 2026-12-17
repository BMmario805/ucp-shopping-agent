"""Line items shared by carts and checkouts: validation on input, live pricing on output.

Stored lines are only {id, variant_id, quantity}. Titles, prices and stock are
read from the catalog every time a line is rendered.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from ucp_sdk.models.schemas import ErrorResponse

from .catalog import Catalog
from .ucp import error_response, euros, message

MAX_LINES = 30
MAX_QUANTITY = 20


def new_line_id() -> str:
    return f"li_{uuid.uuid4().hex[:12]}"


def validate_lines(
    catalog: Catalog, line_items: list[Any], existing: set[str], capability: str
) -> list[dict[str, Any]] | ErrorResponse:
    """Turn request line items into stored lines, or a business error for the first bad one.

    Line IDs the resource already has are kept, so a platform can follow a line
    across updates; anything else gets a new ID.
    """
    if len(line_items) > MAX_LINES:
        return error_response(
            capability, "too_many_items", f"At most {MAX_LINES} lines are allowed.", severity="recoverable"
        )
    lines = []
    for i, line in enumerate(line_items):
        path = f"$.line_items[{i}]"
        resolved = catalog.variant(line.item.id)
        if resolved is None:
            return error_response(
                capability,
                "not_found",
                f"Unknown item: {line.item.id}. Use a variant ID or SKU from the catalog.",
                severity="recoverable",
                path=path,
            )
        if line.quantity > MAX_QUANTITY:
            return error_response(
                capability,
                "invalid_quantity",
                f"At most {MAX_QUANTITY} units per line.",
                severity="recoverable",
                path=f"{path}.quantity",
            )
        line_id = getattr(line, "id", None)
        lines.append(
            {
                "id": line_id if line_id in existing else new_line_id(),
                "variant_id": resolved[1].id,
                "quantity": line.quantity,
            }
        )
    return lines


@dataclass
class PricedLines:
    line_items: list[dict[str, Any]] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)
    subtotal: int = 0

    @property
    def has_errors(self) -> bool:
        return any(m["type"] == "error" for m in self.messages)


def price_lines(catalog: Catalog, lines: list[dict[str, Any]]) -> PricedLines:
    """Render stored lines with current titles and prices, flagging stock problems.

    Message paths point into the rendered `line_items`, so they stay correct
    even when an item that is no longer sold is dropped from the response.
    """
    priced = PricedLines()
    for line in lines:
        resolved = catalog.variant(line["variant_id"])
        if resolved is None:
            priced.messages.append(
                message(
                    "error",
                    "item_unavailable",
                    f"{line['variant_id']} is no longer sold and was left out.",
                    severity="requires_buyer_review",
                    path="$.line_items",
                )
            )
            continue
        product, variant = resolved
        quantity = line["quantity"]
        amount = variant.price * quantity
        priced.subtotal += amount
        path = f"$.line_items[{len(priced.line_items)}]"
        priced.line_items.append(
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
            priced.messages.append(message("error", "out_of_stock", "This item is out of stock.", path=path))
        elif quantity > variant.stock:
            priced.messages.append(
                message(
                    "error",
                    "insufficient_stock",
                    f"Only {variant.stock} units are available "
                    f"({variant.stock} x {euros(variant.price)} = {euros(variant.stock * variant.price)}).",
                    path=f"{path}.quantity",
                )
            )
    return priced
