"""Catalog capability: search_catalog, lookup_catalog and get_product.

Builds UCP payloads from the SQLite catalog and validates them against the
official UCP models (`ucp-sdk`), so a response that breaks the schema fails
loudly in tests instead of reaching an agent.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from ucp_sdk.models.schemas import (
    CatalogGetProductRequest,
    CatalogGetProductResponse,
    CatalogLookupRequest,
    CatalogLookupResponse,
    CatalogSearchRequest,
    CatalogSearchResponse,
    Context,
    ErrorResponse,
    FulfillmentSearchFilters,
)

from .db import Database
from .ucp import CAP_CATALOG_LOOKUP, CAP_CATALOG_SEARCH, InvalidParams, envelope, error_response

CURRENCY = "EUR"
DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 50
MAX_LOOKUP_IDS = 50
LOW_STOCK_THRESHOLD = 5

# Words that carry no meaning in a product search ("balón *para* exterior").
STOPWORDS = {
    "a", "al", "algo", "con", "de", "del", "el", "en", "la", "las", "lo", "los", "me",
    "mi", "o", "para", "por", "que", "quiero", "se", "sin", "su", "un", "una", "unos",
    "unas", "y", "busco", "the", "for", "and", "of",
}  # fmt: skip


@dataclass(frozen=True)
class VariantRecord:
    id: str
    product_id: str
    sku: str
    options: dict[str, str]
    price: int
    list_price: int | None
    stock: int

    @property
    def in_stock(self) -> bool:
        return self.stock > 0

    @property
    def title(self) -> str:
        return " / ".join(self.options.values())


@dataclass(frozen=True)
class ProductRecord:
    id: str
    handle: str
    title: str
    description: str
    categories: list[str]
    tags: list[str]
    options: list[dict[str, Any]]
    rating: dict[str, Any] | None
    variants: list[VariantRecord] = field(default_factory=list)

    def featured(self, among: list[VariantRecord] | None = None) -> VariantRecord:
        """First variant in stock, or the first one if none is."""
        pool = among if among is not None else self.variants
        return next((v for v in pool if v.in_stock), pool[0])


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def fts_query(text: str) -> str | None:
    """Turn free text into an FTS5 prefix query: 'balon exterior' -> '"balon"* OR "exterior"*'."""
    tokens = [t for t in re.findall(r"\w+", normalize(text)) if len(t) > 1 and t not in STOPWORDS]
    if not tokens:
        return None
    return " OR ".join(f'"{t}"*' for t in dict.fromkeys(tokens))


def encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(f"offset:{offset}".encode()).decode()


def decode_cursor(cursor: str) -> int:
    try:
        kind, _, value = base64.urlsafe_b64decode(cursor.encode()).decode().partition(":")
        offset = int(value)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise InvalidParams("Invalid pagination cursor") from exc
    if kind != "offset" or offset < 0:
        raise InvalidParams("Invalid pagination cursor")
    return offset


def price(amount: int) -> dict[str, Any]:
    return {"amount": amount, "currency": CURRENCY}


class Catalog:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ----------------------------------------------------------------- reads

    def products(self, ids: list[str] | None = None) -> list[ProductRecord]:
        """Products in catalog order, with their variants."""
        where, params = "", ()
        if ids is not None:
            if not ids:
                return []
            where = f"WHERE id IN ({','.join('?' * len(ids))})"
            params = tuple(ids)
        rows = self.db.query(f"SELECT * FROM products {where} ORDER BY position", params)
        products = {
            r["id"]: ProductRecord(
                id=r["id"],
                handle=r["handle"],
                title=r["title"],
                description=r["description"],
                categories=json.loads(r["categories"]),
                tags=json.loads(r["tags"]),
                options=json.loads(r["options"]),
                rating=json.loads(r["rating"]) if r["rating"] else None,
            )
            for r in rows
        }
        if not products:
            return []
        variant_rows = self.db.query(
            f"SELECT * FROM variants WHERE product_id IN ({','.join('?' * len(products))}) "
            "ORDER BY product_id, position",
            tuple(products),
        )
        for v in variant_rows:
            products[v["product_id"]].variants.append(
                VariantRecord(
                    id=v["id"],
                    product_id=v["product_id"],
                    sku=v["sku"],
                    options=json.loads(v["options"]),
                    price=v["price"],
                    list_price=v["list_price"],
                    stock=v["stock"],
                )
            )
        return list(products.values())

    def resolve(self, identifier: str) -> tuple[ProductRecord, VariantRecord | None] | None:
        """Resolve a product ID, handle, variant ID or SKU.

        Returns (product, variant) where variant is set only when the identifier
        names one specific variant.
        """
        rows = self.db.query(
            "SELECT id, NULL AS variant_id FROM products WHERE id = ?1 OR handle = ?1 "
            "UNION ALL SELECT product_id, id FROM variants WHERE id = ?1 OR sku = ?1 LIMIT 1",
            (identifier,),
        )
        if not rows:
            return None
        product = self.products([rows[0][0]])[0]
        variant_id = rows[0][1]
        variant = next((v for v in product.variants if v.id == variant_id), None)
        return product, variant

    def variant(self, identifier: str) -> tuple[ProductRecord, VariantRecord] | None:
        """Resolve a purchasable item: variant ID or SKU only."""
        resolved = self.resolve(identifier)
        if resolved is None or resolved[1] is None:
            return None
        return resolved[0], resolved[1]

    # ---------------------------------------------------------------- search

    def search(self, request: CatalogSearchRequest) -> CatalogSearchResponse | ErrorResponse:
        filters = request.filters
        has_filters = bool(filters and (filters.categories or filters.price))
        if not (request.query and request.query.strip()) and not has_filters:
            return error_response(
                CAP_CATALOG_SEARCH,
                "invalid_request",
                "A search needs a query or at least one filter.",
                severity="requires_buyer_input",
            )

        messages: list[dict[str, Any]] = []
        price_min, price_max = self._price_bounds(filters, request.context, messages)

        if request.query and (match := fts_query(request.query)):
            ranked = self.db.query(
                "SELECT product_id FROM products_fts WHERE products_fts MATCH ? "
                "ORDER BY bm25(products_fts, 0.0, 10.0, 4.0, 3.0, 1.0)",
                (match,),
            )
            order = [r[0] for r in ranked]
            by_id = {p.id: p for p in self.products(order)}
            candidates = [by_id[pid] for pid in order if pid in by_id]
        elif request.query:
            candidates = []
        else:
            candidates = self.products()

        wanted_categories = {normalize(c) for c in (filters.categories or [])} if filters else set()
        matches: list[tuple[ProductRecord, list[VariantRecord]]] = []
        for product in candidates:
            if wanted_categories and not wanted_categories & {normalize(c) for c in product.categories}:
                continue
            variants = [v for v in product.variants if _in_range(v.price, price_min, price_max)]
            if variants:
                matches.append((product, variants))

        page = request.pagination
        limit = min(page.limit or DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE) if page else DEFAULT_PAGE_SIZE
        offset = decode_cursor(page.cursor) if page and page.cursor else 0
        window = matches[offset : offset + limit]
        has_next = offset + limit < len(matches)

        payload: dict[str, Any] = {
            "ucp": envelope(CAP_CATALOG_SEARCH),
            "products": [self._product(p, _featured_first(p, vs)) for p, vs in window],
            "pagination": {
                "has_next_page": has_next,
                "total_count": len(matches),
                **({"cursor": encode_cursor(offset + limit)} if has_next else {}),
            },
        }
        if messages:
            payload["messages"] = messages
        return CatalogSearchResponse.model_validate(payload)

    # ---------------------------------------------------------------- lookup

    def lookup(self, request: CatalogLookupRequest) -> CatalogLookupResponse:
        identifiers = list(dict.fromkeys(request.ids))
        if len(identifiers) > MAX_LOOKUP_IDS:
            raise InvalidParams(f"At most {MAX_LOOKUP_IDS} identifiers per lookup")

        messages: list[dict[str, Any]] = []
        price_min, price_max = self._price_bounds(request.filters, request.context, messages)

        found: dict[str, ProductRecord] = {}
        inputs: dict[str, dict[str, list[dict[str, str]]]] = {}  # product -> variant -> inputs
        for identifier in identifiers:
            resolved = self.resolve(identifier)
            if resolved is None:
                messages.append({"type": "info", "code": "not_found", "content": identifier})
                continue
            product, variant = resolved
            allowed = [v for v in product.variants if _in_range(v.price, price_min, price_max)]
            if variant is not None:
                hit, match = (variant if variant in allowed else None), "exact"
            else:
                hit, match = (product.featured(allowed) if allowed else None), "featured"
            if hit is None:
                continue  # excluded by the filters
            found.setdefault(product.id, product)
            per_product = inputs.setdefault(product.id, {})
            per_product.setdefault(hit.id, []).append({"id": identifier, "match": match})

        products = []
        for product_id, by_variant in inputs.items():
            product = found[product_id]
            variants = [v for v in product.variants if v.id in by_variant]
            products.append(
                self._product(product, variants, extra={v.id: {"inputs": by_variant[v.id]} for v in variants})
            )

        payload: dict[str, Any] = {"ucp": envelope(CAP_CATALOG_LOOKUP), "products": products}
        if messages:
            payload["messages"] = messages
        return CatalogLookupResponse.model_validate(payload)

    # ----------------------------------------------------------- get_product

    def get_product(self, request: CatalogGetProductRequest) -> CatalogGetProductResponse | ErrorResponse:
        resolved = self.resolve(request.id)
        if resolved is None:
            return error_response(CAP_CATALOG_LOOKUP, "not_found", f"Product not found: {request.id}")
        product, requested = resolved

        messages: list[dict[str, Any]] = []
        price_min, price_max = self._price_bounds(request.filters, request.context, messages)
        pool = [v for v in product.variants if _in_range(v.price, price_min, price_max)]
        if not pool:
            return error_response(CAP_CATALOG_LOOKUP, "not_found", f"No variant of {request.id} matches the filters")

        wanted = {s.name: s.label for s in request.selected or []}
        if requested is not None and requested in pool:
            anchor, narrowed = requested, wanted
        else:
            anchor, narrowed, dropped = _select(product, pool, wanted, request.preferences or [])
            if dropped:
                messages.append(
                    {
                        "type": "info",
                        "code": "selection_relaxed",
                        "content": "No variant matches every selection; relaxed: " + ", ".join(dropped),
                    }
                )

        effective = anchor.options
        others = [v for v in pool if v is not anchor and _matches(v, narrowed)]
        detail = self._product(product, [anchor, *others])
        detail["options"] = [
            {
                "name": option["name"],
                "values": [_value_signals(product, option["name"], label, effective) for label in option["values"]],
            }
            for option in product.options
        ]
        if product.options:
            detail["selected"] = [{"name": k, "label": v} for k, v in effective.items()]

        payload: dict[str, Any] = {"ucp": envelope(CAP_CATALOG_LOOKUP), "product": detail}
        if messages:
            payload["messages"] = messages
        return CatalogGetProductResponse.model_validate(payload)

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _price_bounds(
        filters: FulfillmentSearchFilters | None,
        context: Context | None,
        messages: list[dict[str, Any]],
    ) -> tuple[int | None, int | None]:
        """Price filter bounds in minor units, ignoring a filter in another currency."""
        if not filters or not filters.price:
            return None, None
        currency = (context.currency if context else None) or CURRENCY
        if currency.upper() != CURRENCY:
            messages.append(
                {
                    "type": "info",
                    "code": "filter_ignored",
                    "content": f"Price filter ignored: prices are in {CURRENCY}, not {currency}.",
                }
            )
            return None, None
        return filters.price.min, filters.price.max

    @staticmethod
    def _product(
        product: ProductRecord,
        variants: list[VariantRecord],
        extra: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        prices = [v.price for v in product.variants]
        payload: dict[str, Any] = {
            "id": product.id,
            "handle": product.handle,
            "title": product.title,
            "description": {"plain": product.description},
            "categories": [{"value": c, "taxonomy": "merchant"} for c in product.categories],
            "price_range": {"min": price(min(prices)), "max": price(max(prices))},
            "options": [
                {"name": o["name"], "values": [{"label": label} for label in o["values"]]} for o in product.options
            ],
            "variants": [_variant(product, v, (extra or {}).get(v.id)) for v in variants],
            "tags": product.tags,
        }
        if any(v.list_price for v in product.variants):
            list_prices = [v.list_price or v.price for v in product.variants]
            payload["list_price_range"] = {"min": price(min(list_prices)), "max": price(max(list_prices))}
        if product.rating:
            payload["rating"] = {
                "value": product.rating["value"],
                "scale_min": 1,
                "scale_max": 5,
                "count": product.rating["count"],
            }
        return payload


def _variant(product: ProductRecord, v: VariantRecord, extra: dict[str, Any] | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": v.id,
        "sku": v.sku,
        "title": v.title or product.title,
        "description": {"plain": f"{product.title} ({v.title})" if v.title else product.title},
        "price": price(v.price),
        "availability": {
            "available": v.in_stock,
            "status": "in_stock" if v.in_stock else "out_of_stock",
        },
        "options": [{"name": name, "label": label} for name, label in v.options.items()],
    }
    if v.list_price:
        payload["list_price"] = price(v.list_price)
    if 0 < v.stock <= LOW_STOCK_THRESHOLD:
        payload["metadata"] = {"low_stock": True}
    if extra:
        payload.update(extra)
    return payload


def _in_range(amount: int, low: int | None, high: int | None) -> bool:
    return (low is None or amount >= low) and (high is None or amount <= high)


def _matches(variant: VariantRecord, wanted: dict[str, str]) -> bool:
    return all(normalize(variant.options.get(k, "")) == normalize(v) for k, v in wanted.items())


def _featured_first(product: ProductRecord, variants: list[VariantRecord]) -> list[VariantRecord]:
    featured = product.featured(variants)
    return [featured, *(v for v in variants if v is not featured)]


def _select(
    product: ProductRecord, pool: list[VariantRecord], wanted: dict[str, str], preferences: list[str]
) -> tuple[VariantRecord, dict[str, str], list[str]]:
    """Pick the anchor variant for the selections, relaxing them if nothing matches.

    Options not named in `preferences` are dropped first; then the server drops
    options from the end of `preferences` (the spec's relaxation order).
    """
    selection = dict(wanted)
    drop_order = [n for n in selection if n not in preferences] + [n for n in reversed(preferences) if n in selection]
    dropped: list[str] = []
    candidates = [v for v in pool if _matches(v, selection)]
    while not candidates and drop_order:
        name = drop_order.pop(0)
        selection.pop(name)
        dropped.append(name)
        candidates = [v for v in pool if _matches(v, selection)]
    anchor = product.featured(candidates) if candidates else product.featured(pool)
    return anchor, selection, dropped


def _value_signals(product: ProductRecord, option: str, label: str, effective: dict[str, str]) -> dict[str, Any]:
    """`exists` / `available` for one option value, holding the other selections fixed."""
    others = {k: v for k, v in effective.items() if k != option}
    hits = [v for v in product.variants if v.options.get(option) == label and _matches(v, others)]
    return {"label": label, "exists": bool(hits), "available": any(v.in_stock for v in hits)}
