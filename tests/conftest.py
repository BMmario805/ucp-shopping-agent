from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ucp_shopping_agent.store.cart import CartService
from ucp_shopping_agent.store.catalog import Catalog
from ucp_shopping_agent.store.db import Database, open_database

META = {"ucp-agent": {"profile": "https://agent.example/profile.json"}}


class Clock:
    """A controllable clock for cart expiry tests."""

    def __init__(self) -> None:
        self.now = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def db() -> Database:
    return open_database()


@pytest.fixture
def catalog(db: Database) -> Catalog:
    return Catalog(db)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def carts(db: Database, catalog: Catalog, clock: Clock) -> CartService:
    return CartService(db, catalog, now=clock)


AGENT = "https://agent.example/profile.json"
BASE_URL = "https://shop.example"
ADDRESS = {
    "street_address": "Calle Mayor 1, 2º B",
    "address_locality": "Madrid",
    "postal_code": "28013",
    "address_country": "ES",
}


def demo_payment(token: str = "tok_demo_approved") -> dict:
    return {
        "payment": {
            "instruments": [
                {
                    "id": "pi_1",
                    "handler_id": "demo_pay",
                    "type": "demo",
                    "credential": {"type": "demo_token", "token": token},
                }
            ]
        }
    }


@pytest.fixture
def orders(db: Database, clock: Clock):
    from ucp_shopping_agent.store.orders import OrderService

    return OrderService(db, BASE_URL, clock)


@pytest.fixture
def checkouts(db: Database, catalog: Catalog, carts: CartService, orders, clock: Clock):
    from ucp_shopping_agent.store.checkout import CheckoutService

    return CheckoutService(db, catalog, carts, orders, BASE_URL, clock)
