from __future__ import annotations

from datetime import timedelta

from ucp_sdk.models.schemas import Cart, CartCreateRequest, CartUpdateRequest, ErrorResponse

from ucp_shopping_agent.store.cart import CART_TTL, MAX_QUANTITY, CartService
from ucp_shopping_agent.store.db import Database


def create(carts: CartService, *lines: tuple[str, int]) -> Cart | ErrorResponse:
    return carts.create(
        CartCreateRequest.model_validate(
            {"line_items": [{"item": {"id": item}, "quantity": qty} for item, qty in lines]}
        )
    )


def totals(cart: Cart) -> dict[str, int]:
    return {t.type: t.amount for t in cart.totals}


def test_create_cart_prices_lines_and_totals(carts: CartService, clock) -> None:
    cart = create(carts, ("var_balon_exterior_7", 1), ("var_red_repuesto", 2))
    assert isinstance(cart, Cart)
    assert cart.currency == "EUR"
    assert [(li.item.id, li.quantity, li.item.price) for li in cart.line_items] == [
        ("var_balon_exterior_7", 1, 2490),
        ("var_red_repuesto", 2, 990),
    ]
    assert totals(cart) == {"subtotal": 4470, "total": 4470}
    assert cart.expires_at == clock() + CART_TTL


def test_sku_resolves_to_the_variant(carts: CartService) -> None:
    cart = create(carts, ("ZAP-ALT-42-NEGRO", 1))
    assert cart.line_items[0].item.id == "var_zapatillas_cana_alta_42_negro"
    assert cart.line_items[0].item.title == "Zapatillas de baloncesto de caña alta (42 / Negro)"


def test_product_ids_are_not_purchasable(carts: CartService) -> None:
    response = create(carts, ("prod_zapatillas_cana_alta", 1))
    assert isinstance(response, ErrorResponse)
    assert response.messages[0].code == "not_found"
    assert response.messages[0].path == "$.line_items[0]"


def test_quantity_limit(carts: CartService) -> None:
    response = create(carts, ("var_red_repuesto", MAX_QUANTITY + 1))
    assert response.messages[0].code == "invalid_quantity"


def test_stock_problems_are_reported_not_hidden(carts: CartService) -> None:
    cart = create(carts, ("var_aro_tablero_pared", 1), ("var_canasta_portatil", 5))
    assert len(cart.line_items) == 2  # nothing silently removed or clamped
    codes = {m.path: m.code for m in cart.messages}
    assert codes == {"$.line_items[0]": "out_of_stock", "$.line_items[1].quantity": "insufficient_stock"}


def test_update_replaces_lines_and_keeps_known_line_ids(carts: CartService) -> None:
    cart = create(carts, ("var_balon_mini", 1), ("var_red_repuesto", 1))
    kept = cart.line_items[0].id
    updated = carts.update(
        cart.id,
        CartUpdateRequest.model_validate(
            {"line_items": [{"id": kept, "item": {"id": "var_balon_mini"}, "quantity": 3}]}
        ),
    )
    assert [(li.id, li.item.id, li.quantity) for li in updated.line_items] == [(kept, "var_balon_mini", 3)]
    assert totals(updated)["total"] == 3 * 1290


def test_cancel_returns_final_state_then_not_found(carts: CartService) -> None:
    cart = create(carts, ("var_balon_mini", 1))
    final = carts.cancel(cart.id)
    assert final.id == cart.id
    assert carts.get(cart.id).messages[0].code == "not_found"


def test_carts_expire(carts: CartService, clock) -> None:
    cart = create(carts, ("var_balon_mini", 1))
    clock.advance(CART_TTL + timedelta(seconds=1))
    response = carts.get(cart.id)
    assert isinstance(response, ErrorResponse)


def test_prices_are_read_live_from_the_catalog(carts: CartService, db: Database) -> None:
    cart = create(carts, ("var_balon_mini", 2))
    with db.transaction() as conn:
        conn.execute("UPDATE variants SET price = 1000 WHERE id = 'var_balon_mini'")
    assert totals(carts.get(cart.id))["total"] == 2000
