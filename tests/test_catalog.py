from __future__ import annotations

import pytest
from ucp_sdk.models.schemas import (
    CatalogGetProductRequest,
    CatalogLookupRequest,
    CatalogSearchRequest,
    ErrorResponse,
)

from ucp_shopping_agent.store.catalog import MAX_LOOKUP_IDS, Catalog, fts_query
from ucp_shopping_agent.store.ucp import InvalidParams


def search(catalog: Catalog, **request) -> object:
    return catalog.search(CatalogSearchRequest.model_validate(request))


def ids(response) -> list[str]:
    return [p.id for p in response.products]


# ----------------------------------------------------------------- search


def test_search_ignores_accents_and_case(catalog: Catalog) -> None:
    assert ids(search(catalog, query="BALON exterior"))[0] == "prod_balon_exterior"
    assert ids(search(catalog, query="munequeras"))[0] == "prod_munequeras_rizo"


def test_search_ranks_title_matches_first(catalog: Catalog) -> None:
    assert ids(search(catalog, query="zapatillas caña alta"))[0] == "prod_zapatillas_cana_alta"


def test_stopwords_only_query_returns_nothing(catalog: Catalog) -> None:
    assert fts_query("para el de") is None
    assert ids(search(catalog, query="para el de")) == []


def test_price_filter_applies_to_variants(catalog: Catalog) -> None:
    response = search(catalog, query="balón", filters={"price": {"max": 2200}})
    assert response.products
    for product in response.products:
        assert all(v.price.amount <= 2200 for v in product.variants)
    exterior = next(p for p in response.products if p.id == "prod_balon_exterior")
    assert {v.id for v in exterior.variants} == {"var_balon_exterior_5", "var_balon_exterior_6"}


def test_price_filter_in_another_currency_is_ignored_with_a_message(catalog: Catalog) -> None:
    response = search(catalog, query="balón", filters={"price": {"max": 100}}, context={"currency": "USD"})
    assert response.products
    assert response.messages[0].code == "filter_ignored"


def test_category_filter_is_case_and_accent_insensitive(catalog: Catalog) -> None:
    response = search(catalog, filters={"categories": ["calzado"]})
    assert ids(response) == ["prod_zapatillas_cana_alta", "prod_zapatillas_cana_baja"]


def test_featured_variant_is_the_first_in_stock(catalog: Catalog) -> None:
    product = next(p for p in search(catalog, query="caña baja").products if p.id == "prod_zapatillas_cana_baja")
    assert product.variants[0].id == "var_zapatillas_cana_baja_41"  # size 40 is out of stock


def test_variants_report_availability_and_low_stock(catalog: Catalog) -> None:
    product = search(catalog, query="balón interior").products[0]
    by_id = {v.id: v for v in product.variants}
    assert by_id["var_balon_interior_6"].availability.available is True
    assert by_id["var_balon_interior_6"].metadata == {"low_stock": True}
    assert by_id["var_balon_interior_7"].metadata is None


def test_pagination_walks_every_result_once(catalog: Catalog) -> None:
    everything = ids(search(catalog, filters={"categories": ["Accesorios"]}))
    seen, cursor = [], None
    while True:
        page = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        response = search(catalog, filters={"categories": ["Accesorios"]}, pagination=page)
        seen += ids(response)
        assert response.pagination.total_count == len(everything)
        if not response.pagination.has_next_page:
            break
        cursor = response.pagination.cursor
    assert seen == everything
    assert len(everything) == 5


def test_invalid_cursor_is_rejected(catalog: Catalog) -> None:
    with pytest.raises(InvalidParams):
        search(catalog, query="balón", pagination={"cursor": "not-a-cursor"})


def test_search_without_query_or_filters_is_an_error(catalog: Catalog) -> None:
    response = catalog.search(CatalogSearchRequest())
    assert isinstance(response, ErrorResponse)
    assert response.ucp.status == "error"
    assert response.messages[0].code == "invalid_request"


# ----------------------------------------------------------------- lookup


def test_lookup_correlates_every_input(catalog: Catalog) -> None:
    response = catalog.lookup(
        CatalogLookupRequest(ids=["prod_balon_exterior", "var_balon_exterior_7", "BAL-EXT-5", "BAL-EXT-5"])
    )
    assert ids(response) == ["prod_balon_exterior"]
    inputs = {v.id: [(i.id, i.match) for i in v.inputs] for v in response.products[0].variants}
    assert inputs == {
        "var_balon_exterior_5": [("prod_balon_exterior", "featured"), ("BAL-EXT-5", "exact")],
        "var_balon_exterior_7": [("var_balon_exterior_7", "exact")],
    }


def test_lookup_reports_unknown_ids(catalog: Catalog) -> None:
    response = catalog.lookup(CatalogLookupRequest(ids=["BAL-MIN-3", "does-not-exist"]))
    assert ids(response) == ["prod_balon_mini"]
    assert [(m.code, m.content) for m in response.messages] == [("not_found", "does-not-exist")]


def test_lookup_excludes_products_outside_the_price_filter(catalog: Catalog) -> None:
    request = CatalogLookupRequest.model_validate(
        {"ids": ["prod_canasta_portatil"], "filters": {"price": {"max": 1000}}}
    )
    assert ids(catalog.lookup(request)) == []


def test_lookup_rejects_oversized_batches(catalog: Catalog) -> None:
    with pytest.raises(InvalidParams):
        catalog.lookup(CatalogLookupRequest(ids=[f"id{i}" for i in range(MAX_LOOKUP_IDS + 1)]))


# ------------------------------------------------------------ get_product


def get_product(catalog: Catalog, **request):
    return catalog.get_product(CatalogGetProductRequest.model_validate(request))


def test_get_product_by_variant_puts_it_first(catalog: Catalog) -> None:
    response = get_product(catalog, id="var_zapatillas_cana_alta_43_blanco")
    product = response.product
    assert product.variants[0].id == "var_zapatillas_cana_alta_43_blanco"
    assert [(s.name, s.label) for s in product.selected] == [("Talla", "43"), ("Color", "Blanco")]


def test_get_product_signals_availability_per_option_value(catalog: Catalog) -> None:
    response = get_product(
        catalog,
        id="prod_zapatillas_cana_alta",
        selected=[{"name": "Talla", "label": "46"}, {"name": "Color", "label": "Negro"}],
    )
    product = response.product
    assert product.variants[0].id == "var_zapatillas_cana_alta_46_negro"
    assert product.variants[0].availability.available is False
    signals = {(o.name, v.label): (v.exists, v.available) for o in product.options for v in o.values}
    assert signals[("Color", "Negro")] == (True, False)  # 46 black is sold out
    assert signals[("Color", "Blanco")] == (True, True)  # 46 white is in stock
    assert signals[("Talla", "45")] == (True, True)  # 45 black is in stock


def test_get_product_relaxes_impossible_selections(catalog: Catalog) -> None:
    response = get_product(
        catalog,
        id="prod_zapatillas_cana_alta",
        selected=[{"name": "Talla", "label": "47"}, {"name": "Color", "label": "Blanco"}],
        preferences=["Color", "Talla"],
    )
    # Size 47 does not exist: the size is dropped and the colour kept.
    assert response.product.variants[0].id == "var_zapatillas_cana_alta_41_blanco"  # 40 white is sold out
    assert "Talla" in response.messages[0].content


def test_get_product_unknown_id_is_a_business_error(catalog: Catalog) -> None:
    response = get_product(catalog, id="prod_nope")
    assert isinstance(response, ErrorResponse)
    assert response.messages[0].code == "not_found"
