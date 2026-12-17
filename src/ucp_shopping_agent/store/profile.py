"""The business profile served at /.well-known/ucp."""

from __future__ import annotations

from typing import Any

from ucp_sdk.models.schemas import UcpBusinessSchema

from .payments import payment_handlers
from .ucp import CAPABILITY_DOCS, EXTENDS, SERVICE_SHOPPING, SPEC_BASE, UCP_VERSION

MCP_PATH = "/ucp/mcp"


def _capability(name: str, spec: str, schema: str) -> dict[str, Any]:
    entry = {"version": UCP_VERSION, "spec": spec, "schema": schema}
    if name in EXTENDS:
        entry["extends"] = EXTENDS[name]
    return entry


def business_profile(base_url: str) -> dict[str, Any]:
    """Advertise the MCP transport, the capabilities and the demo payment handler."""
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
                name: [_capability(name, spec, schema)] for name, (spec, schema) in CAPABILITY_DOCS.items()
            },
            "payment_handlers": payment_handlers(),
        }
    }
    UcpBusinessSchema.model_validate(profile["ucp"])  # fail fast if the profile drifts from the spec
    return profile
