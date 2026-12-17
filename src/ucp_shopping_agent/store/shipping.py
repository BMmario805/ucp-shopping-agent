"""Shipping rules for the demo store: mainland Spain and the Balearic Islands only."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .ucp import euros, message

FREE_SHIPPING_FROM = 5000  # cents: standard shipping is free from 50,00 €
ADDRESS_FIELDS = (
    "street_address",
    "extended_address",
    "address_locality",
    "address_region",
    "postal_code",
    "address_country",
    "first_name",
    "last_name",
)
# Canarias (35, 38), Ceuta (51) and Melilla (52) are outside the EU VAT area.
_UNSERVED_PROVINCES = {"35", "38", "51", "52"}
_POSTAL_CODE = re.compile(r"^(0[1-9]|[1-4]\d|5[0-2])\d{3}$")


def free_shipping_note(subtotal: int) -> dict[str, Any]:
    """Info message with the standard-shipping rule worked out for this subtotal.

    The store does the maths so the agent never has to compute "how much is missing".
    """
    standard = OPTIONS["standard"]
    if subtotal >= FREE_SHIPPING_FROM:
        text = f"Standard shipping is free for this order (free from {euros(FREE_SHIPPING_FROM)})."
    else:
        text = (
            f"Standard shipping costs {euros(standard.price)}; it is free from {euros(FREE_SHIPPING_FROM)}. "
            f"Add {euros(FREE_SHIPPING_FROM - subtotal)} more for free shipping. "
            f"Express shipping costs {euros(OPTIONS['express'].price)}."
        )
    return message("info", "free_shipping", text)


def demo_day() -> timedelta:
    """Length of one simulated day. Default one minute, so a demo order moves visibly."""
    return timedelta(seconds=float(os.getenv("DEMO_DAY_SECONDS", "60")))


@dataclass(frozen=True)
class ShippingOption:
    id: str
    title: str
    description: str
    price: int
    ships_after_days: float
    delivered_after_days: float
    earliest_days: float
    latest_days: float

    def cost(self, subtotal: int) -> int:
        if self.id == "standard" and subtotal >= FREE_SHIPPING_FROM:
            return 0
        return self.price

    def window(self, start: datetime) -> tuple[datetime, datetime]:
        day = demo_day()
        return start + day * self.earliest_days, start + day * self.latest_days


OPTIONS: dict[str, ShippingOption] = {
    "standard": ShippingOption("standard", "Envío estándar", "Llega en 2-4 días. Gratis desde 50 €.", 499, 1, 3, 2, 4),
    "express": ShippingOption("express", "Envío exprés", "Llega en 24 horas.", 999, 0.25, 1, 1, 1),
}
DEFAULT_OPTION = "standard"


def clean_destination(raw: dict[str, Any]) -> dict[str, Any]:
    """Keep only the address fields the store uses, trimmed."""
    destination = {k: str(raw[k]).strip() for k in ADDRESS_FIELDS if raw.get(k) not in (None, "")}
    if "address_country" in destination:
        destination["address_country"] = destination["address_country"].upper()
    return destination


def address_problems(destination: dict[str, Any], base_path: str) -> list[dict[str, Any]]:
    """Messages for an address the store cannot ship to (empty list when it can)."""
    problems: list[dict[str, Any]] = []
    for key, label in (
        ("street_address", "street address"),
        ("address_locality", "city"),
        ("postal_code", "postal code"),
    ):
        if not destination.get(key):
            problems.append(
                {
                    "type": "error",
                    "code": "address_incomplete",
                    "content": f"The shipping address needs a {label}.",
                    "severity": "requires_buyer_input",
                    "path": f"{base_path}.{key}",
                }
            )
    country = destination.get("address_country", "ES")
    if country not in ("ES", "ESP"):
        problems.append(
            {
                "type": "error",
                "code": "address_undeliverable",
                "content": "This demo store only ships within Spain (mainland and Balearic Islands).",
                "severity": "recoverable",
                "path": f"{base_path}.address_country",
            }
        )
    postal_code = destination.get("postal_code", "")
    if postal_code and not _POSTAL_CODE.match(postal_code):
        problems.append(
            {
                "type": "error",
                "code": "address_incomplete",
                "content": "A Spanish postal code has 5 digits, e.g. 28013.",
                "severity": "requires_buyer_input",
                "path": f"{base_path}.postal_code",
            }
        )
    elif postal_code[:2] in _UNSERVED_PROVINCES:
        problems.append(
            {
                "type": "error",
                "code": "address_undeliverable",
                "content": "We do not ship to the Canary Islands, Ceuta or Melilla.",
                "severity": "recoverable",
                "path": f"{base_path}.postal_code",
            }
        )
    return problems
