from __future__ import annotations

from datetime import timedelta

import pytest
from ucp_sdk.models.schemas import CheckoutCompleteRequest, CheckoutCreateRequest

from ucp_shopping_agent.store.checkout import CheckoutService
from ucp_shopping_agent.store.orders import OrderService
from ucp_shopping_agent.store.policies import RETURN_PROCESSING_DAYS, RETURN_WINDOW_DAYS

from .conftest import ADDRESS, AGENT, demo_payment

DAY = timedelta(seconds=60)  # DEMO_DAY_SECONDS default


@pytest.fixture(autouse=True)
def fixed_demo_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_DAY_SECONDS", "60")


def place(checkouts: CheckoutService, *lines: tuple[str, int], option: str = "standard") -> str:
    checkout = checkouts.create(
        CheckoutCreateRequest.model_validate(
            {
                "line_items": [{"item": {"id": item}, "quantity": qty} for item, qty in lines],
                "buyer": {"email": "demo@example.com"},
                "fulfillment": {
                    "methods": [
                        {"type": "shipping", "destinations": [ADDRESS], "groups": [{"selected_option_id": option}]}
                    ]
                },
            }
        ),
        AGENT,
    )
    done = checkouts.complete(checkout.id, CheckoutCompleteRequest.model_validate(demo_payment()), AGENT, checkout.id)
    assert done.status == "completed"
    return done.order.id


def events(orders: OrderService, order_id: str) -> list[str]:
    return [e.type for e in orders.get(order_id, AGENT).fulfillment.events]


def test_order_is_a_snapshot_of_the_checkout(checkouts: CheckoutService, orders: OrderService) -> None:
    order_id = place(checkouts, ("var_zapatillas_cana_baja_42", 1), ("var_munequeras_rizo_negro", 2))
    order = orders.get(order_id, AGENT)
    assert order.label == "RB-1001"
    assert [(li.item.id, li.quantity.total, li.status) for li in order.line_items] == [
        ("var_zapatillas_cana_baja_42", 1, "processing"),
        ("var_munequeras_rizo_negro", 2, "processing"),
    ]
    assert {t.type: t.amount for t in order.totals} == {"subtotal": 10370, "fulfillment": 0, "total": 10370}
    expectation = order.fulfillment.expectations[0]
    assert expectation.destination.postal_code == "28013"
    assert order.policies[0].type == "dev.ucp.shopping.policy.return"


def test_standard_shipping_timeline(checkouts: CheckoutService, orders: OrderService, clock) -> None:
    order_id = place(checkouts, ("var_balon_mini", 1))
    assert events(orders, order_id) == ["processing"]
    clock.advance(DAY * 1)
    assert events(orders, order_id) == ["processing", "shipped"]
    shipped = orders.get(order_id, AGENT).fulfillment.events[1]
    assert shipped.tracking_number == "DEMO1001ES"
    clock.advance(DAY * 2)
    assert events(orders, order_id) == ["processing", "shipped", "delivered"]
    assert orders.get(order_id, AGENT).line_items[0].quantity.fulfilled == 1


def test_express_is_faster(checkouts: CheckoutService, orders: OrderService, clock) -> None:
    order_id = place(checkouts, ("var_balon_mini", 1), option="express")
    clock.advance(DAY * 1)
    assert events(orders, order_id)[-1] == "delivered"


def test_orders_are_private_to_the_agent_that_placed_them(checkouts: CheckoutService, orders: OrderService) -> None:
    order_id = place(checkouts, ("var_balon_mini", 1))
    assert orders.get(order_id, "https://intruder.example/p.json").messages[0].code == "not_found"


def test_return_flow_ends_in_a_refund(checkouts: CheckoutService, orders: OrderService, clock) -> None:
    order_id = place(checkouts, ("var_munequeras_rizo_rojo", 2))
    line_id = orders.get(order_id, AGENT).line_items[0].id
    assert orders.request_return(order_id, AGENT, line_id, 1, "Talla").messages[0].code == "not_delivered"

    clock.advance(DAY * 3)
    requested = orders.request_return(order_id, AGENT, line_id, 1, "No es el color que esperaba")
    assert requested.messages[0].code == "return_requested"
    assert [(a.type, a.status) for a in requested.adjustments] == [("return", "pending")]

    clock.advance(DAY * RETURN_PROCESSING_DAYS)
    adjustments = orders.get(order_id, AGENT).adjustments
    assert [(a.type, a.status) for a in adjustments] == [("return", "completed"), ("refund", "completed")]
    assert adjustments[1].totals[0].amount == -690  # signed: money back to the buyer


def test_a_return_preview_registers_nothing(checkouts: CheckoutService, orders: OrderService, clock) -> None:
    order_id = place(checkouts, ("var_munequeras_rizo_rojo", 2))
    line_id = orders.get(order_id, AGENT).line_items[0].id
    early = orders.request_return(order_id, AGENT, line_id, 1, "x", preview=True)
    assert early.messages[0].code == "not_delivered"
    clock.advance(DAY * 3)
    assert not orders.request_return(order_id, AGENT, line_id, 2, "x", preview=True).adjustments
    assert not orders.get(order_id, AGENT).adjustments
    too_many = orders.request_return(order_id, AGENT, line_id, 3, "x", preview=True)
    assert too_many.messages[0].code == "invalid_quantity"


def test_return_limits(checkouts: CheckoutService, orders: OrderService, clock) -> None:
    order_id = place(checkouts, ("var_munequeras_rizo_rojo", 2))
    line_id = orders.get(order_id, AGENT).line_items[0].id
    clock.advance(DAY * 3)
    assert orders.request_return(order_id, AGENT, "li_nope", 1, "x").messages[0].code == "not_found"
    assert orders.request_return(order_id, AGENT, line_id, 3, "x").messages[0].code == "invalid_quantity"
    orders.request_return(order_id, AGENT, line_id, 2, "x")
    assert orders.request_return(order_id, AGENT, line_id, 1, "x").messages[0].code == "invalid_quantity"


def test_return_window_closes(checkouts: CheckoutService, orders: OrderService, clock) -> None:
    order_id = place(checkouts, ("var_balon_mini", 1))
    line_id = orders.get(order_id, AGENT).line_items[0].id
    clock.advance(DAY * (3 + RETURN_WINDOW_DAYS + 1))
    assert orders.request_return(order_id, AGENT, line_id, 1, "x").messages[0].code == "return_window_expired"
