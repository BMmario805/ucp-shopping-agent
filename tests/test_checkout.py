from __future__ import annotations

from datetime import timedelta

import pytest
from ucp_sdk.models.schemas import (
    Checkout,
    CheckoutCompleteRequest,
    CheckoutCreateRequest,
    CheckoutUpdateRequest,
    ErrorResponse,
)

from ucp_shopping_agent.store.cart import CartService
from ucp_shopping_agent.store.checkout import CHECKOUT_TTL, CheckoutService
from ucp_shopping_agent.store.db import Database
from ucp_shopping_agent.store.payments import HANDLER_NAME
from ucp_shopping_agent.store.ucp import ProtocolError

from .conftest import ADDRESS, AGENT, demo_payment


def create(checkouts: CheckoutService, *lines: tuple[str, int], **extra) -> Checkout | ErrorResponse:
    body = {"line_items": [{"item": {"id": item}, "quantity": qty} for item, qty in lines], **extra}
    return checkouts.create(CheckoutCreateRequest.model_validate(body), AGENT)


def ready(checkouts: CheckoutService, *lines: tuple[str, int], option: str | None = None) -> Checkout:
    shipping = {"type": "shipping", "destinations": [ADDRESS]}
    if option:
        shipping["groups"] = [{"selected_option_id": option}]
    return create(
        checkouts,
        *lines,
        buyer={"email": "demo@example.com", "first_name": "Ana"},
        fulfillment={"methods": [shipping]},
    )


def complete(checkouts: CheckoutService, checkout_id: str, key: str, token: str = "tok_demo_approved"):
    request = CheckoutCompleteRequest.model_validate(demo_payment(token))
    return checkouts.complete(checkout_id, request, AGENT, key)


def totals(checkout: Checkout) -> dict[str, int]:
    return {t.type: t.amount for t in checkout.totals}


def codes(response) -> list[str]:
    """Error and warning codes; the informational shipping note is tested on its own."""
    return [m.code for m in response.messages or [] if m.type != "info"]


def stock(db: Database, variant_id: str) -> int:
    return db.query("SELECT stock FROM variants WHERE id = ?", (variant_id,))[0][0]


# ------------------------------------------------------------ status rules


def test_new_checkout_says_what_is_missing(checkouts: CheckoutService) -> None:
    checkout = create(checkouts, ("var_red_repuesto", 1))
    assert checkout.status == "incomplete"
    assert codes(checkout) == ["buyer_email_required", "shipping_address_required"]
    assert {m.path for m in checkout.messages if m.type != "info"} == {
        "$.buyer.email",
        "$.fulfillment.methods[0].destinations",
    }
    assert HANDLER_NAME in checkout.ucp.payment_handlers


def test_checkout_with_everything_is_ready(checkouts: CheckoutService) -> None:
    checkout = ready(checkouts, ("var_balon_exterior_6", 1))
    assert checkout.status == "ready_for_complete"
    assert codes(checkout) == []
    assert totals(checkout) == {"subtotal": 2190, "fulfillment": 499, "total": 2689}
    notes = [m.content for m in checkout.messages if m.type == "info"]
    assert notes == [
        "Standard shipping costs 4,99 €; it is free from 50,00 €. Add 28,10 € more for free shipping. "
        "Express shipping costs 9,99 €."
    ]
    method = checkout.fulfillment.methods[0]
    assert method.selected_destination_id == "dest_1"
    assert [o.id for o in method.groups[0].options] == ["standard", "express"]


def test_standard_shipping_is_free_from_50_euros(checkouts: CheckoutService) -> None:
    assert totals(ready(checkouts, ("var_balon_interior_7", 1)))["fulfillment"] == 0  # 59,90 €
    assert totals(ready(checkouts, ("var_balon_interior_7", 1), option="express"))["fulfillment"] == 999


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"postal_code": "35001"}, "address_undeliverable"),  # Canarias
        ({"postal_code": "07001"}, None),  # Baleares is fine
        ({"postal_code": "2801"}, "address_incomplete"),
        ({"address_country": "FR"}, "address_undeliverable"),
        ({"street_address": ""}, "address_incomplete"),
    ],
)
def test_address_rules(checkouts: CheckoutService, change: dict, code: str | None) -> None:
    checkout = create(
        checkouts,
        ("var_red_repuesto", 1),
        buyer={"email": "demo@example.com"},
        fulfillment={"methods": [{"type": "shipping", "destinations": [ADDRESS | change]}]},
    )
    assert codes(checkout) == ([code] if code else [])


def test_invalid_email_and_unknown_option(checkouts: CheckoutService) -> None:
    checkout = create(checkouts, ("var_red_repuesto", 1), buyer={"email": "not-an-email"})
    assert "invalid_email" in codes(checkout)
    response = create(
        checkouts,
        ("var_red_repuesto", 1),
        fulfillment={"methods": [{"type": "shipping", "groups": [{"selected_option_id": "drone"}]}]},
    )
    assert isinstance(response, ErrorResponse)
    assert codes(response) == ["invalid_option"]


def test_stock_problems_block_completion(checkouts: CheckoutService) -> None:
    checkout = ready(checkouts, ("var_canasta_portatil", 5))  # only 3 left
    assert checkout.status == "incomplete"
    assert codes(checkout) == ["insufficient_stock"]


def test_checkout_from_cart(checkouts: CheckoutService, carts: CartService) -> None:
    from ucp_sdk.models.schemas import CartCreateRequest

    cart = carts.create(
        CartCreateRequest.model_validate({"line_items": [{"item": {"id": "BAL-MIN-3"}, "quantity": 2}]})
    )
    checkout = checkouts.create(CheckoutCreateRequest.model_validate({"cart_id": cart.id, "line_items": []}), AGENT)
    assert checkout.cart_id == cart.id
    assert [(li.item.id, li.quantity) for li in checkout.line_items] == [("var_balon_mini", 2)]
    unknown = checkouts.create(CheckoutCreateRequest.model_validate({"cart_id": "cart_x", "line_items": []}), AGENT)
    assert codes(unknown) == ["not_found"]


def test_update_keeps_line_ids_and_selects_express(checkouts: CheckoutService) -> None:
    checkout = ready(checkouts, ("var_balon_mini", 1))
    line_id = checkout.line_items[0].id
    updated = checkouts.update(
        checkout.id,
        CheckoutUpdateRequest.model_validate(
            {
                "line_items": [{"id": line_id, "item": {"id": "var_balon_mini"}, "quantity": 2}],
                "fulfillment": {
                    "methods": [
                        {
                            "type": "shipping",
                            "line_item_ids": [line_id],
                            "groups": [{"id": "pkg_1", "selected_option_id": "express"}],
                        }
                    ]
                },
            }
        ),
        AGENT,
    )
    assert updated.line_items[0].id == line_id
    assert totals(updated) == {"subtotal": 2580, "fulfillment": 999, "total": 3579}
    assert updated.status == "ready_for_complete"  # address and email were kept


def test_other_agents_cannot_see_a_checkout(checkouts: CheckoutService) -> None:
    checkout = ready(checkouts, ("var_balon_mini", 1))
    assert codes(checkouts.get(checkout.id, "https://intruder.example/p.json")) == ["not_found"]


def test_expired_checkout_is_canceled(checkouts: CheckoutService, clock) -> None:
    checkout = ready(checkouts, ("var_balon_mini", 1))
    clock.advance(CHECKOUT_TTL + timedelta(seconds=1))
    assert checkouts.get(checkout.id, AGENT).status == "canceled"
    assert codes(complete(checkouts, checkout.id, "k-late")) == ["checkout_canceled"]


# ---------------------------------------------------------------- complete


def test_complete_places_the_order_and_takes_stock(checkouts: CheckoutService, db: Database) -> None:
    before = stock(db, "var_balon_interior_7")
    checkout = ready(checkouts, ("var_balon_interior_7", 2))
    done = complete(checkouts, checkout.id, "key-1")
    assert done.status == "completed"
    assert done.order.label == "RB-1001"
    assert str(done.order.permalink_url) == f"https://shop.example/orders/{done.order.id}"
    assert done.payment.instruments[0].handler_id == "demo_pay"
    assert stock(db, "var_balon_interior_7") == before - 2
    # A completed checkout keeps its final state and refuses changes.
    assert checkouts.get(checkout.id, AGENT).status == "completed"
    assert codes(complete(checkouts, checkout.id, "key-2")) == ["checkout_completed"]


def test_incomplete_checkout_cannot_be_completed(checkouts: CheckoutService) -> None:
    checkout = create(checkouts, ("var_balon_mini", 1))
    response = complete(checkouts, checkout.id, "k")
    assert response.status == "incomplete"
    assert "not_ready_for_complete" in codes(response)


def test_declined_payment_leaves_the_checkout_open(checkouts: CheckoutService, db: Database) -> None:
    before = stock(db, "var_balon_mini")
    checkout = ready(checkouts, ("var_balon_mini", 1))
    declined = complete(checkouts, checkout.id, "k1", token="tok_demo_declined")
    assert declined.status == "incomplete"
    assert codes(declined) == ["payment_failed"]
    assert stock(db, "var_balon_mini") == before
    assert complete(checkouts, checkout.id, "k2").status == "completed"


def test_real_card_data_is_refused(checkouts: CheckoutService) -> None:
    checkout = ready(checkouts, ("var_balon_mini", 1))
    request = CheckoutCompleteRequest.model_validate(
        {
            "payment": {
                "instruments": [
                    {
                        "id": "pi",
                        "handler_id": "demo_pay",
                        "type": "card",
                        "credential": {"type": "pan", "number": "4111 1111 1111 1111"},
                    }
                ]
            }
        }
    )
    response = checkouts.complete(checkout.id, request, AGENT, "k")
    assert codes(response) == ["payment_failed"]
    assert "real card" in next(m.content for m in response.messages if m.code == "payment_failed")


def test_same_idempotency_key_replays_the_first_response(checkouts: CheckoutService) -> None:
    checkout = ready(checkouts, ("var_balon_mini", 1))
    first = complete(checkouts, checkout.id, "same-key")
    again = complete(checkouts, checkout.id, "same-key")
    assert again.order.id == first.order.id
    assert again.messages is None  # not "already completed": it is the same operation


def test_reused_key_with_other_payload_is_a_protocol_error(checkouts: CheckoutService) -> None:
    checkout = ready(checkouts, ("var_balon_mini", 1))
    complete(checkouts, checkout.id, "k", token="tok_demo_declined")
    with pytest.raises(ProtocolError):
        complete(checkouts, checkout.id, "k", token="tok_demo_approved")


def test_stock_taken_by_another_order_is_detected_at_completion(checkouts: CheckoutService) -> None:
    first = ready(checkouts, ("var_canasta_portatil", 3))
    second = ready(checkouts, ("var_canasta_portatil", 3))
    assert complete(checkouts, first.id, "a").status == "completed"
    response = complete(checkouts, second.id, "b")
    assert response.status == "incomplete"
    assert "out_of_stock" in codes(response)


# ------------------------------------------------------------------ cancel


def test_cancel(checkouts: CheckoutService) -> None:
    checkout = ready(checkouts, ("var_balon_mini", 1))
    assert checkouts.cancel(checkout.id, AGENT, "c1").status == "canceled"
    assert codes(checkouts.cancel(checkout.id, AGENT, "c2")) == ["checkout_canceled"]
    assert codes(checkouts.update(checkout.id, CheckoutUpdateRequest(line_items=[]), AGENT)) == ["checkout_canceled"]
