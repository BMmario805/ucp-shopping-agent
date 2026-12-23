"""Store policies: the links and policy objects in checkouts and orders, and their pages."""

from __future__ import annotations

import html
from typing import Any

from pydantic import BaseModel

from .ucp import envelope

RETURN_WINDOW_DAYS = 30
RETURN_PROCESSING_DAYS = 2

RETURN_SUMMARY = (
    f"Devoluciones gratuitas durante {RETURN_WINDOW_DAYS} días desde la entrega. "
    "El reembolso se hace al medio de pago original en cuanto recibimos el artículo."
)

PAGES: dict[str, tuple[str, list[str]]] = {
    "returns": (
        "Política de devoluciones",
        [
            RETURN_SUMMARY,
            "Los artículos deben estar sin usar y con su etiqueta. Las zapatillas, en su caja original.",
            "Para un cambio de talla, devuelve el artículo y haz un pedido nuevo.",
        ],
    ),
    "shipping": (
        "Envíos",
        [
            "Enviamos a la Península y Baleares. No enviamos a Canarias, Ceuta ni Melilla.",
            "Envío estándar: 4,99 €, gratis desde 50 €. Llega en 2-4 días.",
            "Envío exprés: 9,99 €. Llega en 24 horas.",
        ],
    ),
    "terms": (
        "Condiciones de uso",
        [
            "Rebote es una tienda ficticia de demostración. Los pedidos no se envían y no se cobra nada.",
            "No introduzcas datos personales reales.",
        ],
    ),
    "privacy": (
        "Privacidad",
        [
            "La demo guarda los datos del pedido solo en memoria y se borran al reiniciar el servidor.",
            "No se comparten con terceros. No introduzcas datos personales reales.",
        ],
    ),
}

_LINK_TYPES = {
    "terms_of_service": "terms",
    "privacy_policy": "privacy",
    "refund_policy": "returns",
    "shipping_policy": "shipping",
}


class PolicyPages(BaseModel):
    ucp: dict[str, Any]
    policies: list[dict[str, Any]]


def policy_pages() -> PolicyPages:
    """The same text as the public pages, for agents to quote instead of guessing."""
    pages = [{"id": name, "title": title, "rules": rules} for name, (title, rules) in PAGES.items()]
    return PolicyPages(ucp=envelope(), policies=pages)


def page_url(base_url: str, name: str) -> str:
    return f"{base_url.rstrip('/')}/policies/{name}"


def links(base_url: str) -> list[dict[str, Any]]:
    return [{"type": kind, "url": page_url(base_url, name)} for kind, name in _LINK_TYPES.items()]


def policies(base_url: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "dev.ucp.shopping.policy.return",
            "description": {"plain": RETURN_SUMMARY},
            "url": page_url(base_url, "returns"),
        }
    ]


def render_page(name: str) -> str | None:
    if name not in PAGES:
        return None
    title, paragraphs = PAGES[name]
    body = "".join(f"<p>{html.escape(p)}</p>" for p in paragraphs)
    return (
        '<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">'
        f"<title>{html.escape(title)} · Rebote (demo)</title></head>"
        f"<body><h1>{html.escape(title)}</h1>{body}"
        "<p><small>Rebote es una tienda ficticia de demostración.</small></p></body></html>"
    )
