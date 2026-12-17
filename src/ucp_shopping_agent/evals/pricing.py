"""Gemini API list prices, to turn measured tokens into money.

Paid tier, standard (not batch) processing, text input, in US dollars per million tokens.
Output prices include thinking tokens. Source: https://ai.google.dev/gemini-api/docs/pricing,
checked on 2026-12-16. The free tier used for development costs nothing; these numbers are what
the same traffic would cost in production.
"""

from __future__ import annotations

PRICES_CHECKED = "2026-12-16"

# model: (input, output) in USD per 1M tokens
PRICES: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    # 0.75 / 3.75 until 2026-12-31; these are the prices from 2027-01-01.
    "gemini-3.6-flash": (1.50, 7.50),
    "gemini-3.8-flash": (1.50, 7.50),
}


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float | None:
    """Cost of the given tokens, or None when the model's price is not in the table."""
    price = PRICES.get(model)
    if price is None:
        return None
    return (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000
