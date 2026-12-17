"""Replay protection for complete_checkout and cancel_checkout.

UCP requires `meta["idempotency-key"]` on both. The first response for a key is
stored; the same key with the same request gets that response again, and the
same key with a different request is a protocol error (-32000). Only a hash of
the request is kept, never the payment credential inside it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from .db import Database
from .ucp import ProtocolError


def _fingerprint(operation: str, target: str, request: dict[str, Any]) -> str:
    canonical = json.dumps([operation, target, request], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class IdempotencyStore:
    def __init__(self, db: Database, now: Callable[[], datetime]) -> None:
        self.db = db
        self.now = now

    def replay(self, key: str, operation: str, target: str, request: dict[str, Any]) -> dict[str, Any] | None:
        rows = self.db.query("SELECT request, response FROM idempotency WHERE key = ?", (key,))
        if not rows:
            return None
        if rows[0]["request"] != _fingerprint(operation, target, request):
            raise ProtocolError("Idempotency key reused with a different payload.")
        return json.loads(rows[0]["response"])

    def save(self, key: str, operation: str, target: str, request: dict[str, Any], response: dict[str, Any]) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO idempotency VALUES (?, ?, ?, ?, ?, ?)",
                (
                    key,
                    operation,
                    target,
                    _fingerprint(operation, target, request),
                    json.dumps(response, ensure_ascii=False),
                    self.now().isoformat(),
                ),
            )
