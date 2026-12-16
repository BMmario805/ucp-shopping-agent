from __future__ import annotations

import json

import pytest
from mcp import Client, MCPError
from starlette.testclient import TestClient
from ucp_sdk.models.schemas import CatalogSearchResponse, UcpBusinessSchema

from ucp_shopping_agent.store.server import build_server, create_app

from .conftest import META

pytestmark = pytest.mark.anyio

EXPECTED_TOOLS = {
    "search_catalog",
    "lookup_catalog",
    "get_product",
    "create_cart",
    "get_cart",
    "update_cart",
    "cancel_cart",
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
    }
    assert health.json()["status"] == "ok"
