"""Order capability (get_order) plus a store-specific return request.

Orders are snapshots: the prices and lines at the moment of purchase. Shipping
is simulated: events appear as simulated days pass (see shipping.demo_day), so
a demo order goes processing -> shipped -> delivered within a few minutes.

UCP 2026-08-25 has no operation for a buyer to request a return, so
`request_return` is a Rebote extension. The result is still reported the UCP
way: a `return` adjustment, then a `refund` adjustment with a negative total.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ucp_sdk.models.schemas import ErrorResponse, Order

from .catalog import CURRENCY
from .db import Database
from .policies import RETURN_PROCESSING_DAYS, RETURN_WINDOW_DAYS, policies
from .shipping import OPTIONS, demo_day
from .ucp import CAP_ORDER, envelope, error_response, message

CARRIER = "Mensajería Demo"


class OrderService:
    def __init__(self, db: Database, base_url: str, now: Callable[[], datetime]) -> None:
        self.db = db
        self.base_url = base_url.rstrip("/")
        self.now = now

    def permalink(self, order_id: str) -> str:
        return f"{self.base_url}/orders/{order_id}"

    def create(
        self,
        conn: sqlite3.Connection,
        *,
        checkout_id: str,
        agent: str,
        line_items: list[dict[str, Any]],
        destination: dict[str, Any],
        option_id: str,
        subtotal: int,
        shipping: int,
    ) -> tuple[str, str]:
        """Persist an order inside the caller's transaction. Returns (id, label)."""
        number = conn.execute("SELECT COALESCE(MAX(number), 1000) + 1 FROM orders").fetchone()[0]
        order_id = f"order_{uuid.uuid4().hex}"
        data = {
            "line_items": [{"id": li["id"], "item": li["item"], "quantity": li["quantity"]} for li in line_items],
            "destination": destination,
            "option_id": option_id,
            "subtotal": subtotal,
            "shipping": shipping,
        }
        conn.execute(
            "INSERT INTO orders (id, number, agent, checkout_id, data, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (order_id, number, agent, checkout_id, json.dumps(data, ensure_ascii=False), self.now().isoformat()),
        )
        return order_id, self.label(number)

    @staticmethod
    def label(number: int) -> str:
        return f"RB-{number}"

    def get(self, order_id: str, agent: str) -> Order | ErrorResponse:
        row = self._row(order_id, agent)
        if row is None:
            return self._not_found(order_id)
        return self._render(row)

    def status_page(self, order_id: str) -> tuple[str, str] | None:
        """(label, latest event) for the public permalink page; no personal data."""
        rows = self.db.query("SELECT * FROM orders WHERE id = ?", (order_id,))
        if not rows:
            return None
        order = self._render(rows[0])
        events = order.fulfillment.events or []
        return order.label or order.id, events[-1].type if events else "processing"

    def request_return(
        self, order_id: str, agent: str, line_item_id: str, quantity: int, reason: str, preview: bool = False
    ) -> Order | ErrorResponse:
        """Register a return, or with `preview` only check that it would be accepted."""
        row = self._row(order_id, agent)
        if row is None:
            return self._not_found(order_id)
        data = json.loads(row["data"])
        lines = {li["id"]: li for li in data["line_items"]}
        if line_item_id not in lines:
            return error_response(
                CAP_ORDER,
                "not_found",
                f"Line item {line_item_id} is not in this order.",
                severity="recoverable",
                path="$.line_item_id",
            )
        created = datetime.fromisoformat(row["created_at"])
        delivered_at = created + demo_day() * OPTIONS[data["option_id"]].delivered_after_days
        now = self.now()
        if now < delivered_at:
            return error_response(
                CAP_ORDER,
                "not_delivered",
                "Returns open once the order is delivered.",
                severity="requires_buyer_review",
            )
        if now > delivered_at + demo_day() * RETURN_WINDOW_DAYS:
            return error_response(
                CAP_ORDER,
                "return_window_expired",
                f"The {RETURN_WINDOW_DAYS}-day return window for this order has closed.",
                severity="unrecoverable",
            )
        returns = json.loads(row["returns"])
        already = sum(r["quantity"] for r in returns if r["line_item_id"] == line_item_id)
        available = lines[line_item_id]["quantity"] - already
        if not 1 <= quantity <= available:
            return error_response(
                CAP_ORDER,
                "invalid_quantity",
                f"You can return between 1 and {available} units of this item.",
                severity="recoverable",
                path="$.quantity",
            )
        if preview:
            return self._render(row)
        returns.append(
            {
                "id": f"ret_{uuid.uuid4().hex[:12]}",
                "line_item_id": line_item_id,
                "quantity": quantity,
                "reason": reason.strip()[:200] or "Sin motivo",
                "requested_at": now.isoformat(),
                "amount": lines[line_item_id]["item"]["price"] * quantity,
            }
        )
        with self.db.transaction() as conn:
            conn.execute("UPDATE orders SET returns = ? WHERE id = ?", (json.dumps(returns), order_id))
        notice = message(
            "info",
            "return_requested",
            f"Return registered. The refund is issued about {RETURN_PROCESSING_DAYS} days after we receive it.",
        )
        return self._render(self._row(order_id, agent), extra_messages=[notice])

    # --------------------------------------------------------------- helpers

    def _row(self, order_id: str, agent: str) -> Any:
        rows = self.db.query("SELECT * FROM orders WHERE id = ?", (order_id,))
        # Orders are only visible to the platform that placed them (UCP: platform credentials
        # give access to orders the platform originated). Another agent gets not_found.
        if not rows or rows[0]["agent"] != agent:
            return None
        return rows[0]

    @staticmethod
    def _not_found(order_id: str) -> ErrorResponse:
        return error_response(CAP_ORDER, "not_found", f"Order not found: {order_id}")

    def _render(self, row: Any, extra_messages: list[dict[str, Any]] | None = None) -> Order:
        data = json.loads(row["data"])
        option = OPTIONS[data["option_id"]]
        created = datetime.fromisoformat(row["created_at"])
        day = demo_day()
        now = self.now()
        shipped_at = created + day * option.ships_after_days
        delivered_at = created + day * option.delivered_after_days
        delivered = now >= delivered_at
        everything = [{"id": li["id"], "quantity": li["quantity"]} for li in data["line_items"]]

        events = [{"id": "evt_processing", "occurred_at": created, "type": "processing", "line_items": everything}]
        if now >= shipped_at:
            events.append(
                {
                    "id": "evt_shipped",
                    "occurred_at": shipped_at,
                    "type": "shipped",
                    "line_items": everything,
                    "carrier": CARRIER,
                    "tracking_number": f"DEMO{row['number']}ES",
                }
            )
        if delivered:
            events.append(
                {"id": "evt_delivered", "occurred_at": delivered_at, "type": "delivered", "line_items": everything}
            )

        earliest, latest = option.window(created)
        adjustments = []
        for r in json.loads(row["returns"]):
            requested = datetime.fromisoformat(r["requested_at"])
            refunded_at = requested + day * RETURN_PROCESSING_DAYS
            done = now >= refunded_at
            affected = [{"id": r["line_item_id"], "quantity": r["quantity"]}]
            adjustments.append(
                {
                    "id": r["id"],
                    "type": "return",
                    "occurred_at": requested,
                    "status": "completed" if done else "pending",
                    "line_items": affected,
                    "description": r["reason"],
                }
            )
            if done:
                adjustments.append(
                    {
                        "id": f"{r['id']}_refund",
                        "type": "refund",
                        "occurred_at": refunded_at,
                        "status": "completed",
                        "line_items": affected,
                        "totals": [{"type": "total", "amount": -r["amount"]}],
                        "description": "Reembolso al medio de pago original (demo: no se mueve dinero).",
                    }
                )

        payload: dict[str, Any] = {
            "ucp": envelope(CAP_ORDER),
            "id": row["id"],
            "label": self.label(row["number"]),
            "checkout_id": row["checkout_id"],
            "permalink_url": self.permalink(row["id"]),
            "line_items": [
                {
                    "id": li["id"],
                    "item": li["item"],
                    "quantity": {
                        "original": li["quantity"],
                        "total": li["quantity"],
                        "fulfilled": li["quantity"] if delivered else 0,
                    },
                    "totals": [
                        {"type": "subtotal", "amount": li["item"]["price"] * li["quantity"]},
                        {"type": "total", "amount": li["item"]["price"] * li["quantity"]},
                    ],
                    "status": "fulfilled" if delivered else "processing",
                }
                for li in data["line_items"]
            ],
            "fulfillment": {
                "expectations": [
                    {
                        "id": "exp_1",
                        "line_items": everything,
                        "method_type": "shipping",
                        "destination": data["destination"],
                        "description": f"{option.title}: entrega estimada entre "
                        f"{earliest:%d/%m %H:%M} y {latest:%d/%m %H:%M} (UTC).",
                    }
                ],
                "events": events,
            },
            "currency": CURRENCY,
            "totals": [
                {"type": "subtotal", "display_text": "Subtotal", "amount": data["subtotal"]},
                {"type": "fulfillment", "display_text": "Envío", "amount": data["shipping"]},
                {
                    "type": "total",
                    "display_text": "Total (IVA incluido)",
                    "amount": data["subtotal"] + data["shipping"],
                },
            ],
            "policies": policies(self.base_url),
        }
        if adjustments:
            payload["adjustments"] = adjustments
        if delivered:
            closes = delivered_at + day * RETURN_WINDOW_DAYS
            returns_note = (
                f"Returns are open until {closes:%d/%m %H:%M} (UTC): free, {RETURN_WINDOW_DAYS} days from delivery."
                if now <= closes
                else f"The {RETURN_WINDOW_DAYS}-day return window for this order has closed."
            )
        else:
            returns_note = f"Returns open once the order is delivered: free, {RETURN_WINDOW_DAYS} days from delivery."
        payload["messages"] = [*(extra_messages or []), message("info", "returns", returns_note)]
        return Order.model_validate(payload)
