"""The agent's side of UCP: a small platform client for a store's MCP endpoint.

It adds the required `meta['ucp-agent']` to every call and unwraps
`structuredContent`, so the tools never hand raw protocol to the model.
"""

from __future__ import annotations

import os
from typing import Any

from mcp import Client, MCPError
from mcp.server.mcpserver import MCPServer

DEFAULT_STORE_URL = "http://localhost:8080/ucp/mcp"
# Placeholder until the platform profile is published (deployment, week 7).
DEFAULT_AGENT_PROFILE = "https://agent.invalid/ucp-shopping-agent/profile.json"


class StoreError(RuntimeError):
    """The store rejected the call at transport level (bad arguments, unavailable)."""


class StoreClient:
    def __init__(self, server: str | MCPServer, agent_profile: str = DEFAULT_AGENT_PROFILE) -> None:
        self.server = server
        self.agent_profile = agent_profile

    @classmethod
    def from_env(cls) -> StoreClient:
        return cls(
            os.getenv("STORE_MCP_URL", DEFAULT_STORE_URL),
            os.getenv("AGENT_PROFILE_URL", DEFAULT_AGENT_PROFILE),
        )

    async def call(self, tool: str, *, idempotency_key: str | None = None, **arguments: Any) -> dict[str, Any]:
        """Call a UCP tool and return its structured payload (business errors included).

        Raises StoreError for protocol errors (JSON-RPC errors or tool failures).
        """
        meta: dict[str, Any] = {"ucp-agent": {"profile": self.agent_profile}}
        if idempotency_key:
            meta["idempotency-key"] = idempotency_key
        try:
            async with Client(self.server) as client:
                result = await client.call_tool(tool, {"meta": meta, **arguments})
        except MCPError as exc:
            raise StoreError(str(exc)) from exc
        if result.is_error or result.structured_content is None:
            text = " ".join(getattr(block, "text", "") for block in result.content)
            raise StoreError(text or f"{tool} failed")
        return result.structured_content
