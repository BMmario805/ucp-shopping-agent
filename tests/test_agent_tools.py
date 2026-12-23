"""The agent's tools against an in-process store: no model and no network involved."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from google.adk.sessions.state import State

from ucp_shopping_agent.agent import tools
from ucp_shopping_agent.agent.store_client import StoreClient
from ucp_shopping_agent.store.server import build_server

pytestmark = pytest.mark.anyio


class FakeToolContext:
    """The only part of ADK's ToolContext the tools use."""

    def __init__(self) -> None:
        self.state: dict[str, object] = {}
        self.session = SimpleNamespace(id="session-1")


@pytest.fixture(autouse=True)
def in_process_store() -> Iterator[None]:
    tools.configure_store(StoreClient(build_server()))
    yield
    tools.configure_store(None)


@pytest.mark.parametrize(
    ("cents", "text"),
    [(1290, "12,90 €"), (0, "0,00 €"), (123456, "1.234,56 €"), (-500, "-5,00 €")],
)
def test_euros(cents: int, text: str) -> None:
    assert tools.euros(cents) == text


async def test_search_shows_prices_of_matching_variants_only() -> None:
    result = await tools.search_products("balón exterior", max_price_euros=22)
    first = result["results"][0]
    assert first["product_id"] == "prod_balon_exterior"
    assert first["price"] == "19,90 € – 21,90 €"  # the 24,90 € size is above the limit


async def test_search_by_category() -> None:
    result = await tools.search_products("zapatillas", category="Calzado")
    assert {r["product_id"] for r in result["results"]} == {"prod_zapatillas_cana_alta", "prod_zapatillas_cana_baja"}


async def test_product_details_list_every_variant_with_stock() -> None:
    details = await tools.get_product_details("prod_zapatillas_cana_alta")
    assert details["options"] == {"Talla": ["40", "41", "42", "43", "44", "45", "46"], "Color": ["Negro", "Blanco"]}
    assert len(details["variants"]) == 14
    by_id = {v["variant_id"]: v for v in details["variants"]}
    assert by_id["var_zapatillas_cana_alta_46_negro"]["in_stock"] is False
    assert by_id["var_zapatillas_cana_alta_41_negro"]["low_stock"] is True
    assert by_id["var_zapatillas_cana_alta_42_negro"]["price"] == "119,90 €"


async def test_cart_flow_keeps_the_cart_id_in_state() -> None:
    ctx = FakeToolContext()
    await tools.add_to_cart("var_balon_interior_7", ctx)
    summary = await tools.add_to_cart("var_balon_interior_7", ctx, quantity=2)
    assert ctx.state["cart_id"].startswith("cart_")
    assert [(i["variant_id"], i["quantity"], i["line_total"]) for i in summary["items"]] == [
        ("var_balon_interior_7", 3, "179,70 €")
    ]
    await tools.add_to_cart("var_red_repuesto", ctx)
    summary = await tools.remove_from_cart("var_balon_interior_7", ctx)
    assert [i["variant_id"] for i in summary["items"]] == ["var_red_repuesto"]
    assert (await tools.view_cart(ctx))["total"] == "9,90 €"


async def test_stock_problems_reach_the_model() -> None:
    ctx = FakeToolContext()
    summary = await tools.add_to_cart("var_zapatillas_cana_alta_46_negro", ctx)
    assert summary["problems"] == ["Zapatillas de baloncesto de caña alta (46 / Negro): This item is out of stock."]


async def test_bad_inputs_return_errors_instead_of_raising() -> None:
    ctx = FakeToolContext()
    assert "error" in await tools.add_to_cart("prod_zapatillas_cana_alta", ctx)
    assert "error" in await tools.add_to_cart("var_red_repuesto", ctx, quantity=0)
    assert "error" in await tools.remove_from_cart("var_red_repuesto", ctx)
    assert "cart_id" not in ctx.state


async def test_empty_cart() -> None:
    assert await tools.view_cart(FakeToolContext()) == {"items": [], "total": "0,00 €", "problems": []}


def test_agent_is_wired() -> None:
    from ucp_shopping_agent.agent.agent import root_agent
    from ucp_shopping_agent.agent.postsale import POSTSALE_TOOLS

    assert root_agent.name == "rebote_shopping_assistant"
    assert len(root_agent.tools) == len(tools.ALL_TOOLS) + len(POSTSALE_TOOLS)


async def test_discounted_products_show_the_price_before_discount() -> None:
    found = await tools.search_products("caña alta")
    shoe = next(r for r in found["results"] if r["product_id"] == "prod_zapatillas_cana_alta")
    assert (shoe["price"], shoe["price_before_discount"], shoe["discount"]) == ("119,90 €", "139,90 €", "20,00 €")
    details = await tools.get_product_details("prod_zapatillas_cana_alta")
    assert {(v["price_before_discount"], v["discount"]) for v in details["variants"]} == {("139,90 €", "20,00 €")}
    plain = await tools.get_product_details("prod_balon_mini")
    assert "price_before_discount" not in plain["variants"][0]


async def test_cart_summary_keeps_store_notes_apart_from_problems() -> None:
    result = await tools.add_to_cart("var_red_repuesto", FakeToolContext())
    assert result["problems"] == []
    assert result["notes"] == [
        "Standard shipping costs 4,99 €; it is free from 50,00 €. Add 40,10 € more for free shipping. "
        "Express shipping costs 9,99 €."
    ]


def parallel_contexts(count: int) -> list[SimpleNamespace]:
    """What ADK gives the tool calls of one reply: a context each, over the same session state."""
    session = SimpleNamespace(id="session-parallel", state={})
    return [SimpleNamespace(session=session, state=State(session.state, {})) for _ in range(count)]


async def test_items_added_at_the_same_time_all_stay_in_the_cart(monkeypatch: pytest.MonkeyPatch) -> None:
    store = tools.store()
    call = store.call

    async def slow_call(*args, **kwargs):
        await asyncio.sleep(0.01)  # a network round trip: lets the other tool call run
        return await call(*args, **kwargs)

    monkeypatch.setattr(store, "call", slow_call)
    backpack, bottle, again = parallel_contexts(3)
    await asyncio.gather(
        tools.add_to_cart("var_mochila_balon_negro", backpack),
        tools.add_to_cart("var_botella_deportiva", bottle),
        tools.add_to_cart("var_botella_deportiva", again),
    )
    cart = await tools.view_cart(backpack)
    assert {i["variant_id"]: i["quantity"] for i in cart["items"]} == {
        "var_mochila_balon_negro": 1,
        "var_botella_deportiva": 2,
    }


async def test_cart_locks_are_per_conversation_and_not_kept() -> None:
    first, other = FakeToolContext(), FakeToolContext()
    other.session = SimpleNamespace(id="session-2")
    lock = tools.cart_lock(first)
    assert tools.cart_lock(first) is lock
    assert tools.cart_lock(other) is not lock
    del lock
    assert "session-1" not in tools._cart_locks
