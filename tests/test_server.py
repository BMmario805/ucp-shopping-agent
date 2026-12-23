from __future__ import annotations

import json

import pytest
from mcp import Client, MCPError
from starlette.testclient import TestClient
from ucp_sdk.models.schemas import CatalogSearchResponse, UcpBusinessSchema

from ucp_shopping_agent.store.server import build_server, create_app

from .conftest import ADDRESS, META, demo_payment

pytestmark = pytest.mark.anyio

EXPECTED_TOOLS = {
    "search_catalog",
    "lookup_catalog",
    "get_product",
    "create_cart",
    "get_cart",
    "update_cart",
    "cancel_cart",
    "create_checkout",
    "get_checkout",
    "update_checkout",
    "complete_checkout",
    "cancel_checkout",
    "get_order",
    "rebote_request_return",
    "rebote_get_policies",
}


async def test_tools_cover_the_advertised_capabilities() -> None:
    async with Client(build_server()) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == EXPECTED_TOOLS
    assert tools["search_catalog"].annotations.read_only_hint is True
    assert tools["cancel_cart"].annotations.destructive_hint is True
    assert "meta" in tools["search_catalog"].input_schema["required"]


async def test_results_use_the_ucp_dual_output() -> None:
    async with Client(build_server()) as client:
        result = await client.call_tool("search_catalog", {"meta": META, "catalog": {"query": "rodillera"}})
    assert not result.is_error
    CatalogSearchResponse.model_validate(result.structured_content)
    assert json.loads(result.content[0].text) == result.structured_content
    assert result.structured_content["products"][0]["id"] == "prod_rodillera_acolchada"


async def test_business_errors_are_successful_results() -> None:
    async with Client(build_server()) as client:
        result = await client.call_tool("get_cart", {"meta": META, "id": "cart_unknown"})
    assert not result.is_error
    assert result.structured_content["ucp"]["status"] == "error"
    assert result.structured_content["messages"][0]["code"] == "not_found"


async def test_missing_agent_profile_is_a_jsonrpc_error() -> None:
    async with Client(build_server()) as client:
        with pytest.raises(MCPError) as excinfo:
            await client.call_tool("search_catalog", {"meta": {}, "catalog": {"query": "balón"}})
    assert excinfo.value.error.code == -32602


async def test_oversized_lookup_is_a_jsonrpc_error() -> None:
    async with Client(build_server()) as client:
        with pytest.raises(MCPError) as excinfo:
            await client.call_tool("lookup_catalog", {"meta": META, "catalog": {"ids": [f"x{i}" for i in range(51)]}})
    assert excinfo.value.error.code == -32602


async def test_cart_round_trip_over_mcp() -> None:
    async with Client(build_server()) as client:
        created = await client.call_tool(
            "create_cart",
            {"meta": META, "cart": {"line_items": [{"item": {"id": "BAL-MIN-3"}, "quantity": 2}]}},
        )
        cart_id = created.structured_content["id"]
        updated = await client.call_tool(
            "update_cart",
            {"meta": META, "id": cart_id, "cart": {"line_items": [{"item": {"id": "BAL-MIN-3"}, "quantity": 1}]}},
        )
        cancelled = await client.call_tool("cancel_cart", {"meta": META, "id": cart_id})
    assert created.structured_content["totals"][-1]["amount"] == 2580
    assert updated.structured_content["totals"][-1]["amount"] == 1290
    assert cancelled.structured_content["id"] == cart_id


def test_business_profile_is_served_at_well_known() -> None:
    app = create_app(base_url="https://shop.example")
    with TestClient(app, base_url="http://localhost") as http:
        profile = http.get("/.well-known/ucp")
        health = http.get("/healthz")
    assert profile.status_code == 200
    ucp = UcpBusinessSchema.model_validate(profile.json()["ucp"])
    service = ucp.services["dev.ucp.shopping"][0]
    assert service.transport == "mcp"
    assert str(service.endpoint) == "https://shop.example/ucp/mcp"
    assert set(ucp.capabilities) == {
        "dev.ucp.shopping.catalog.search",
        "dev.ucp.shopping.catalog.lookup",
        "dev.ucp.shopping.cart",
        "dev.ucp.shopping.checkout",
        "dev.ucp.shopping.fulfillment",
        "dev.ucp.shopping.order",
    }
    assert ucp.capabilities["dev.ucp.shopping.fulfillment"][0].extends == "dev.ucp.shopping.checkout"
    handler = ucp.payment_handlers["io.github.bmmario805.demo_payment"][0]
    assert handler.id == "demo_pay"
    assert health.json()["status"] == "ok"


def test_policy_and_order_pages() -> None:
    app = create_app(base_url="https://shop.example")
    with TestClient(app, base_url="http://localhost") as http:
        returns = http.get("/policies/returns")
        missing = http.get("/policies/nope")
        order = http.get("/orders/order_unknown")
    assert returns.status_code == 200
    assert "30 días" in returns.text
    assert missing.status_code == 404
    assert order.status_code == 404


async def test_full_purchase_over_mcp() -> None:
    async with Client(build_server()) as client:
        created = await client.call_tool(
            "create_checkout",
            {
                "meta": META,
                "checkout": {
                    "line_items": [{"item": {"id": "BAL-EXT-6"}, "quantity": 1}],
                    "buyer": {"email": "demo@example.com"},
                    "fulfillment": {"methods": [{"type": "shipping", "destinations": [ADDRESS]}]},
                },
            },
        )
        checkout = created.structured_content
        assert checkout["status"] == "ready_for_complete"
        assert "io.github.bmmario805.demo_payment" in checkout["ucp"]["payment_handlers"]

        args = {"meta": META | {"idempotency-key": "idem-1"}, "id": checkout["id"], "checkout": demo_payment()}
        done = (await client.call_tool("complete_checkout", args)).structured_content
        assert done["status"] == "completed"
        order = (await client.call_tool("get_order", {"meta": META, "id": done["order"]["id"]})).structured_content
        assert order["label"] == done["order"]["label"]
        assert order["fulfillment"]["events"][0]["type"] == "processing"

        other = {"ucp-agent": {"profile": "https://intruder.example/p.json"}}
        hidden = (await client.call_tool("get_order", {"meta": other, "id": order["id"]})).structured_content
        assert hidden["messages"][0]["code"] == "not_found"


async def test_complete_requires_an_idempotency_key() -> None:
    async with Client(build_server()) as client:
        with pytest.raises(MCPError) as excinfo:
            await client.call_tool("complete_checkout", {"meta": META, "id": "chk_x", "checkout": demo_payment()})
    assert excinfo.value.error.code == -32602


async def test_reused_idempotency_key_is_error_32000() -> None:
    async with Client(build_server()) as client:
        created = await client.call_tool(
            "create_checkout",
            {"meta": META, "checkout": {"line_items": [{"item": {"id": "BAL-MIN-3"}, "quantity": 1}]}},
        )
        checkout_id = created.structured_content["id"]
        meta = META | {"idempotency-key": "idem-2"}
        await client.call_tool("cancel_checkout", {"meta": meta, "id": checkout_id})
        with pytest.raises(MCPError) as excinfo:
            await client.call_tool("cancel_checkout", {"meta": meta, "id": "chk_another"})
    assert excinfo.value.error.code == -32000
