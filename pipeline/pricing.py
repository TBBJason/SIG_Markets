"""Pure pricing functions: numbers in, numbers out. No network, no database.

Keeping the math pure (no I/O) means every rule here can be checked by hand
with a pencil — and later unit-tested — without touching the internet.

All prices are Decimal, never float. 0.1 + 0.2 != 0.3 in binary floating
point; Decimal keeps "0.0085" exactly "0.0085", matching Postgres NUMERIC.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Optional, Tuple

# Polymarket's own display rule: show the midpoint, unless the spread is wider
# than $0.10 — then the midpoint is considered unreliable and the last traded
# price is shown instead. We mirror it so our number matches what humans see.
WIDE_SPREAD = Decimal("0.10")

ONE = Decimal("1")


def to_decimal(value) -> Optional[Decimal]:
    """Convert API values (str, float, int, None) to Decimal safely.

    Floats go through str() first: Decimal(0.1) is 0.1000000000000000055...,
    while Decimal(str(0.1)) is exactly 0.1.
    """
    if value is None or value == "":
        return None
    return Decimal(str(value))


def midpoint(bid: Decimal, ask: Decimal) -> Decimal:
    """Average of best bid and best ask: the book's 'center of gravity'."""
    return (bid + ask) / 2


def spread(bid: Decimal, ask: Decimal) -> Decimal:
    """Best ask minus best bid. Narrow = market agrees; wide = uncertain/thin."""
    return ask - bid


def displayed_price(
    bid: Optional[Decimal],
    ask: Optional[Decimal],
    last_trade: Optional[Decimal],
    fallback: Optional[Decimal] = None,
) -> Tuple[Optional[Decimal], str]:
    """Pick the single best probability estimate for a YES token.

    Returns (price, rule_used) so every stored number records HOW it was made.

    Order of preference:
      1. midpoint                      — if both sides of the book exist and
                                         the spread is <= $0.10
      2. last trade                    — if the spread is too wide (Polymarket's rule)
      3. midpoint anyway               — wide spread but never traded
      4. fallback (source's own price) — no usable book at all
    """
    if bid is not None and ask is not None:
        if spread(bid, ask) <= WIDE_SPREAD:
            return midpoint(bid, ask), "midpoint"
        if last_trade is not None:
            return last_trade, "last_trade_wide_spread"
        return midpoint(bid, ask), "midpoint_wide_spread_no_trades"

    if last_trade is not None:
        return last_trade, "last_trade_no_book"
    return fallback, "source_price_fallback"


def flip_side(
    bid: Optional[Decimal], ask: Optional[Decimal]
) -> Tuple[Optional[Decimal], Optional[Decimal]]:
    """Convert a YES book into the equivalent NO book (or vice versa).

    Buying NO at price p is the same bet as selling YES at 1 - p, so:
        new_bid = 1 - old_ask
        new_ask = 1 - old_bid
    Note the SWAP: the best bid comes from the old ask, not the old bid.
    """
    new_bid = ONE - ask if ask is not None else None
    new_ask = ONE - bid if bid is not None else None
    return new_bid, new_ask


def complement(p: Optional[Decimal]) -> Optional[Decimal]:
    """P(not A) = 1 - P(A)."""
    return ONE - p if p is not None else None
