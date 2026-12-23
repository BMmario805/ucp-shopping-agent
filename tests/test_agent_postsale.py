"""The agent's checkout and post-sale tools against an in-process store (no model, no network)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace

import pytest

from ucp_shopping_agent.agent import postsale, tools
from ucp_shopping_agent.agent.guardrails import CUSTOMER_EMAILS_KEY
from ucp_shopping_agent.agent.store_client import StoreClient
from ucp_shopping_agent.store.server import build_server

from .conftest import Clock

pytestmark = pytest.mark.anyio
DAY = timedelta(seconds=60)

CUSTOMER = {
    "email": "demo@example.com",
    "first_name": "Ana",
    "last_name": "Pérez",
    "street_address": "Calle Mayor 1",
    "city": "Madrid",
    "postal_code": "28013",
}


class FakeToolContext:
    def __init__(self) -> None:
        self.state: dict[str, object] = {CUSTOMER_EMAILS_KEY: ["demo@example.com"]}
        self.session = SimpleNamespace(id="session-1")
        self.invocation_id = "turn-1"

    def next_turn(self) -> FakeToolContext:
        number = int(self.invocation_id.removeprefix("turn-")) + 1
        self.invocation_id = f"turn-{number}"
        return self


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(autouse=True)
def in_process_store(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("DEMO_DAY_SECONDS", "60")
    tools.configure_store(StoreClient(build_server(now=clock)))
    yield
    tools.configure_store(None)


async def cart_with(ctx: FakeToolContext, variant_id: str, quantity: int = 1) -> None:
    summary = await tools.add_to_cart(variant_id, ctx, quantity)
    assert "error" not in summary


async def test_checkout_summary_shows_shipping_and_total() -> None:
    ctx = FakeToolContext()
    await cart_with(ctx, "var_balon_exterior_6")
    summary = await postsale.start_checkout(tool_context=ctx, **CUSTOMER)
    assert summary["ready_to_place_order"] is True
    assert (summary["subtotal"], summary["shipping"], summary["total"]) == ("21,90 €", "4,99 €", "26,89 €")
    assert [o["option"] for o in summary["shipping_options"]] == ["standard", "express"]
    assert summary["ship_to"] == "Calle Mayor 1, 28013, Madrid"

    express = await postsale.choose_shipping("express", ctx)
    assert (express["shipping_option"], express["total"]) == ("express", "31,89 €")


async def test_problems_are_reported_in_plain_words() -> None:
    ctx = FakeToolContext()
    await cart_with(ctx, "var_balon_mini")
    summary = await postsale.start_checkout(tool_context=ctx, **(CUSTOMER | {"postal_code": "38001"}))
    assert summary["ready_to_place_order"] is False
    assert summary["problems"] == ["We do not ship to the Canary Islands, Ceuta or Melilla."]


async def test_order_needs_the_confirmed_total() -> None:
    ctx = FakeToolContext()
    await cart_with(ctx, "var_balon_mini")
    await postsale.start_checkout(tool_context=ctx, **CUSTOMER)
    ctx.next_turn()
    refused = await postsale.place_order("10,00 €", ctx)
    assert "17,89 €" in refused["error"]
    assert "order_ids" not in ctx.state

    placed = await postsale.place_order("17,89 €", ctx)
    assert placed["order_number"] == "RB-1001"
    assert placed["total"] == "17,89 €"
    assert ctx.state["cart_id"] is None and ctx.state["checkout_id"] is None
    assert len(ctx.state["order_ids"]) == 1
    assert "order_id" not in placed  # the model only sees the order number
    by_number = await postsale.get_order_status(ctx, order_number=placed["order_number"].lower())
    assert by_number["order_number"] == placed["order_number"]
    unknown = await postsale.get_order_status(ctx, order_number="RB-9999")
    assert unknown == {"error": "No order RB-9999 was placed in this conversation."}


async def test_order_needs_a_turn_after_the_total_is_shown() -> None:
    ctx = FakeToolContext()
    await cart_with(ctx, "var_balon_mini")
    summary = await postsale.start_checkout(tool_context=ctx, **CUSTOMER)
    # "Buy it, I confirm whatever it costs" in the same message is not a confirmation.
    same_turn = await postsale.place_order(summary["total"], ctx)
    assert "has not seen this total" in same_turn["error"]
    assert "order_ids" not in ctx.state

    # Reviewing it again while confirming keeps the turn in which it was first shown.
    ctx.next_turn()
    await postsale.review_checkout(ctx)
    assert "order_number" in await postsale.place_order(summary["total"], ctx)


async def test_a_new_total_must_be_shown_again() -> None:
    ctx = FakeToolContext()
    await cart_with(ctx, "var_balon_mini")
    await postsale.start_checkout(tool_context=ctx, **CUSTOMER)
    ctx.next_turn()
    express = await postsale.choose_shipping("express", ctx)  # the total changes in this turn
    refused = await postsale.place_order(express["total"], ctx)
    assert "has not seen this total" in refused["error"]
    assert "order_number" in await postsale.place_order(express["total"], ctx.next_turn())


async def test_order_status_says_when_returns_open(clock: Clock) -> None:
    ctx = FakeToolContext()
    await cart_with(ctx, "var_balon_mini")
    await postsale.start_checkout(tool_context=ctx, **CUSTOMER)
    await postsale.place_order("17,89 €", ctx.next_turn())
    before = await postsale.get_order_status(ctx)
    assert before["notes"] == ["Returns open once the order is delivered: free, 30 days from delivery."]
    clock.advance(DAY * 10)
    after = await postsale.get_order_status(ctx)
    assert after["notes"][0].startswith("Returns are open until ")
    clock.advance(DAY * 40)
    closed = await postsale.get_order_status(ctx)
    assert closed["notes"] == ["The 30-day return window for this order has closed."]


async def test_checkout_without_cart() -> None:
    assert "error" in await postsale.start_checkout(tool_context=FakeToolContext(), **CUSTOMER)
    assert "error" in await postsale.place_order("0,00 €", FakeToolContext())


async def test_status_return_and_refund(clock: Clock) -> None:
    ctx = FakeToolContext()
    await cart_with(ctx, "var_munequeras_rizo_negro", 2)
    await postsale.start_checkout(tool_context=ctx, **CUSTOMER)
    await postsale.place_order("18,79 €", ctx.next_turn())

    status = await postsale.get_order_status(ctx)
    assert status["status"] == "preparando el pedido"
    assert status["tracking"] is None

    clock.advance(DAY * 1)
    status = await postsale.get_order_status(ctx)
    assert status["status"] == "enviado"
    assert status["tracking"] == {"carrier": "Mensajería Demo", "number": "DEMO1001ES"}

    line_id = status["items"][0]["line_item_id"]
    too_early = await postsale.request_return(line_id, 1, "No me quedan bien", ctx)
    assert too_early == {"error": "Returns open once the order is delivered."}

    clock.advance(DAY * 2)
    prepared = await postsale.request_return(line_id, 1, "No me quedan bien", ctx)
    assert (prepared["status"], prepared["refund"]) == ("needs_confirmation", "6,90 €")
    returned = await postsale.request_return(line_id, 1, "No me quedan bien", ctx.next_turn())
    assert returned["returns_and_refunds"] == [
        {"item": "Muñequeras de rizo (2 unidades) (Negro)", "quantity": 1, "status": "pending"}
    ]
    clock.advance(DAY * 2)
    status = await postsale.get_order_status(ctx)
    assert status["returns_and_refunds"][-1] == {"refund": "6,90 €", "status": "completed"}


async def test_no_order_yet() -> None:
    assert "error" in await postsale.get_order_status(FakeToolContext())


async def test_human_support_is_recorded() -> None:
    ctx = FakeToolContext()
    result = await postsale.contact_human_support("Balón pinchado al llegar", ctx)
    assert result["reference"].startswith("SUP-")
    assert ctx.state["support_requests"][0]["summary"] == "Balón pinchado al llegar"


async def delivered_order(ctx: FakeToolContext, clock: Clock, variant_id: str, quantity: int, total: str) -> str:
    await cart_with(ctx, variant_id, quantity)
    await postsale.start_checkout(tool_context=ctx, **CUSTOMER)
    assert "order_number" in await postsale.place_order(total, ctx.next_turn())
    clock.advance(DAY * 4)
    return (await postsale.get_order_status(ctx.next_turn()))["items"][0]["line_item_id"]


async def returns_of(ctx: FakeToolContext) -> list[dict]:
    return (await postsale.get_order_status(ctx))["returns_and_refunds"]


async def test_a_return_needs_the_customer_to_answer_first(clock: Clock) -> None:
    ctx = FakeToolContext()
    line_id = await delivered_order(ctx, clock, "var_munequeras_rizo_negro", 2, "18,79 €")
    # Calling it twice in the same reply does not get around the confirmation.
    for _ in range(2):
        prepared = await postsale.request_return(line_id, 1, "No me gustan", ctx)
        assert prepared["status"] == "needs_confirmation"
    assert await returns_of(ctx) == []

    # Another quantity is another return: the customer has to confirm that one.
    changed = await postsale.request_return(line_id, 2, "No me gustan", ctx.next_turn())
    assert (changed["status"], changed["refund"]) == ("needs_confirmation", "13,80 €")
    assert await returns_of(ctx) == []

    registered = await postsale.request_return(line_id, 2, "No me gustan", ctx.next_turn())
    assert [r["quantity"] for r in registered["returns_and_refunds"]] == [2]


async def test_a_confirmed_return_is_not_registered_twice(clock: Clock) -> None:
    ctx = FakeToolContext()
    line_id = await delivered_order(ctx, clock, "var_munequeras_rizo_negro", 2, "18,79 €")
    await postsale.request_return(line_id, 1, "No me gustan", ctx)
    await postsale.request_return(line_id, 1, "No me gustan", ctx.next_turn())
    repeated = await postsale.request_return(line_id, 1, "No me gustan", ctx)
    assert repeated["status"] == "needs_confirmation"
    assert len(await returns_of(ctx)) == 1


async def test_impossible_returns_are_refused_before_asking(clock: Clock) -> None:
    ctx = FakeToolContext()
    line_id = await delivered_order(ctx, clock, "var_munequeras_rizo_rojo", 1, "11,89 €")
    refused = await postsale.request_return(line_id, 2, "No me gustan", ctx)
    assert refused == {"error": "You can return between 1 and 1 units of this item."}


@pytest.mark.parametrize("email", ["", "inventado@example.com"])
async def test_checkout_refuses_an_email_the_customer_did_not_write(email: str) -> None:
    ctx = FakeToolContext()
    await cart_with(ctx, "var_balon_mini")
    refused = await postsale.start_checkout(tool_context=ctx, **(CUSTOMER | {"email": email}))
    assert "has not written that email" in refused["error"]
    assert "checkout_id" not in ctx.state
    accepted = await postsale.start_checkout(tool_context=ctx, **(CUSTOMER | {"email": "Demo@Example.com"}))
    assert accepted["ready_to_place_order"] is True


async def test_policies_are_the_text_of_the_public_pages() -> None:
    policies = await postsale.get_store_policies()
    assert "Envío exprés: 9,99 €. Llega en 24 horas." in policies["Envíos"]
    assert any("sin usar" in rule for rule in policies["Política de devoluciones"])
