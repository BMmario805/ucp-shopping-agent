"""SQLite storage for the demo store: catalog, stock, carts, checkouts and orders.

The catalog is loaded from `data/catalog.json` on start-up. Search uses an
FTS5 index with diacritics removed, so "balon munequeras" finds "Balón" and "Muñequeras".
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id          TEXT PRIMARY KEY,
    position    INTEGER NOT NULL,
    handle      TEXT NOT NULL UNIQUE,
    title       TEXT NOT NULL,
    description TEXT NOT NULL,
    categories  TEXT NOT NULL,  -- JSON array of strings
    tags        TEXT NOT NULL,  -- JSON array of strings
    options     TEXT NOT NULL,  -- JSON array of {name, values}
    rating      TEXT            -- JSON {value, count} or NULL
);

CREATE TABLE IF NOT EXISTS variants (
    id          TEXT PRIMARY KEY,
    product_id  TEXT NOT NULL REFERENCES products(id),
    position    INTEGER NOT NULL,
    sku         TEXT NOT NULL UNIQUE,
    options     TEXT NOT NULL,  -- JSON object {option name: value label}
    price       INTEGER NOT NULL CHECK (price >= 0),  -- minor units (cents)
    list_price  INTEGER,
    stock       INTEGER NOT NULL CHECK (stock >= 0)
);

CREATE INDEX IF NOT EXISTS variants_by_product ON variants(product_id, position);

CREATE VIRTUAL TABLE IF NOT EXISTS products_fts USING fts5(
    product_id UNINDEXED, title, tags, categories, description,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS carts (
    id          TEXT PRIMARY KEY,
    lines       TEXT NOT NULL,  -- JSON array of {id, variant_id, quantity}
    context     TEXT,           -- JSON object or NULL
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkouts (
    id          TEXT PRIMARY KEY,
    agent       TEXT NOT NULL,  -- meta.ucp-agent.profile that created it
    state       TEXT NOT NULL,  -- JSON: lines, buyer, destination, option_id, context
    status      TEXT NOT NULL CHECK (status IN ('open', 'completed', 'canceled')),
    order_id    TEXT,
    payment     TEXT,           -- JSON display-safe instrument, never a credential
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id          TEXT PRIMARY KEY,
    number      INTEGER NOT NULL UNIQUE,
    agent       TEXT NOT NULL,
    checkout_id TEXT NOT NULL REFERENCES checkouts(id),
    data        TEXT NOT NULL,  -- JSON snapshot: lines with prices, destination, option, totals
    returns     TEXT NOT NULL DEFAULT '[]',  -- JSON array of return requests
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency (
    key         TEXT PRIMARY KEY,
    operation   TEXT NOT NULL,
    target      TEXT NOT NULL,
    request     TEXT NOT NULL,  -- SHA-256 of the canonical request
    response    TEXT NOT NULL,  -- JSON of the response returned the first time
    created_at  TEXT NOT NULL
);
"""

DEFAULT_CATALOG = resources.files("ucp_shopping_agent.store") / "data" / "catalog.json"


class Database:
    """A small thread-safe wrapper around one SQLite connection."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.RLock()
        with self.transaction() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._conn:
            yield self._conn

    def query(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def is_empty(self) -> bool:
        return not self.query("SELECT 1 FROM products LIMIT 1")

    def load_catalog(self, catalog: dict[str, Any]) -> None:
        """Replace the catalog with the given data (carts are kept)."""
        with self.transaction() as conn:
            conn.execute("DELETE FROM products_fts")
            conn.execute("DELETE FROM variants")
            conn.execute("DELETE FROM products")
            for p_pos, p in enumerate(catalog["products"]):
                conn.execute(
                    "INSERT INTO products VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        p["id"],
                        p_pos,
                        p["handle"],
                        p["title"],
                        p["description"],
                        json.dumps(p["categories"], ensure_ascii=False),
                        json.dumps(p["tags"], ensure_ascii=False),
                        json.dumps(p["options"], ensure_ascii=False),
                        json.dumps(p["rating"]) if p.get("rating") else None,
                    ),
                )
                conn.execute(
                    "INSERT INTO products_fts VALUES (?, ?, ?, ?, ?)",
                    (
                        p["id"],
                        p["title"],
                        " ".join(p["tags"]),
                        " ".join(p["categories"]),
                        p["description"],
                    ),
                )
                for v_pos, v in enumerate(p["variants"]):
                    conn.execute(
                        "INSERT INTO variants VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            v["id"],
                            p["id"],
                            v_pos,
                            v["sku"],
                            json.dumps(v["options"], ensure_ascii=False),
                            v["price"],
                            v.get("list_price"),
                            v["stock"],
                        ),
                    )


def load_default_catalog() -> dict[str, Any]:
    return json.loads(DEFAULT_CATALOG.read_text(encoding="utf-8"))


def open_database(path: str | Path = ":memory:", catalog: dict[str, Any] | None = None) -> Database:
    """Open the store database, loading the demo catalog if it is empty."""
    db = Database(path)
    if catalog is not None:
        db.load_catalog(catalog)
    elif db.is_empty():
        db.load_catalog(load_default_catalog())
    return db
