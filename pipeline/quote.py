"""The one normalized shape every source produces.

Each source module turns its own API JSON into a Quote oriented to OUR
question's YES side. Everything downstream (storage, reports, fair value)
only ever sees Quotes, so adding a source never touches those parts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, Optional

from pipeline.pricing import complement, displayed_price, flip_side


@dataclass
class Quote:
    """One normalized observation, oriented to OUR question's YES side."""

    raw_yes: Optional[Decimal]
    raw_no: Optional[Decimal]
    implied_prob: Optional[Decimal]
    best_bid: Optional[Decimal]
    best_ask: Optional[Decimal]
    last_trade: Optional[Decimal]
    volume: Optional[Decimal]
    liquidity: Optional[Decimal]
    extra: Dict = field(default_factory=dict)


def build_quote(
    bid: Optional[Decimal],
    ask: Optional[Decimal],
    last: Optional[Decimal],
    *,
    yes_means_yes: bool = True,
    volume: Optional[Decimal] = None,
    liquidity: Optional[Decimal] = None,
    extra: Optional[Dict] = None,
) -> Quote:
    """Book (YES side, as the SOURCE defines YES) -> Quote for OUR question.

    Same display rule as Polymarket (pipeline.pricing.displayed_price), so a
    probability means the same thing whichever source it came from. raw_yes /
    raw_no are the cost to buy each side: ask, and 1 - bid.
    """
    prob, rule = displayed_price(bid, ask, last)
    if not yes_means_yes:
        bid, ask = flip_side(bid, ask)
        last = complement(last)
        prob = complement(prob)
        rule += "+flipped"
    raw_yes = ask
    raw_no = complement(bid)
    return Quote(
        raw_yes=raw_yes, raw_no=raw_no, implied_prob=prob,
        best_bid=bid, best_ask=ask, last_trade=last,
        volume=volume, liquidity=liquidity,
        extra={"price_rule": rule, **(extra or {})},
    )
