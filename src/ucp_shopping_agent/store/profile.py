"""The business profile served at /.well-known/ucp."""

from __future__ import annotations

from typing import Any

from ucp_sdk.models.schemas import UcpBusinessSchema

from .ucp import CAPABILITY_DOCS, SERVICE_SHOPPING, SPEC_BASE, UCP_VERSION

MCP_PATH = "/ucp/mcp"


def business_profile(base_url: str) -> dict[str, Any]:
    """Advertise the MCP transport and the capabilities this store implements.

    `payment_handlers` is empty on purpose: checkout (and payments) are not
    implemented yet, and the spec requires the registry to be present anyway.
    """
    profile = {
        "ucp": {
            "version": UCP_VERSION,
            "services": {
                SERVICE_SHOPPING: [
                    {
                        "version": UCP_VERSION,
                        "spec": f"{SPEC_BASE}/specification/overview/",
                        "transport": "mcp",
                        "endpoint": base_url.rstrip("/") + MCP_PATH,
                        "schema": f"{SPEC_BASE}/services/shopping/mcp.openrpc.json",
                    }
                ]
            },
            "capabilities": {
                name: [{"version": UCP_VERSION, "spec": spec, "schema": schema}]
                for name, (spec, schema) in CAPABILITY_DOCS.items()
            },
            "payment_handlers": {},
        }
    }
    UcpBusinessSchema.model_validate(profile["ucp"])  # fail fast if the profile drifts from the spec
    return profile
