"""
strategy.py — LEGACY SIGNAL PATH: REMOVED FROM THIS REPOSITORY.

A deliberate stub. This module is the older, simpler decision path, kept
because `trader.py` still types its taker-order route against `Signal` and
`market_finder` uses the outcome-label constants. It is selected by
`STRATEGY = "momentum"` in config.py; the default path is the gate in
fair_value.py, which is also stubbed.

`MomentumStrategy.evaluate` always returns None, so this path never trades.

--------------------------------------------------------------------------
What you need to supply
--------------------------------------------------------------------------
`MomentumStrategy.evaluate(momentum, market, books) -> Optional[Signal]`

    Return None to pass, or a `Signal` describing one order to send.

    Note what `Signal.price` means: this path CROSSES THE SPREAD — it buys
    at the current best ask and pays the taker fee. That is the significant
    difference from the gate path, which only ever posts passively below the
    market and pays no fee. On short-window markets that fee can exceed the
    entire edge being chased, so if you build here, price it in explicitly
    before concluding the strategy works.

`UP_OUTCOMES` / `DOWN_OUTCOMES`

    Lower-cased outcome labels used to map a direction onto a market's
    outcome list. Polymarket labels these markets "Yes"/"No" or "Up"/"Down"
    depending on the series, so both spellings are matched.
"""

import logging
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger(__name__)

__all__ = ["UP_OUTCOMES", "DOWN_OUTCOMES", "Signal", "MomentumStrategy"]

UP_OUTCOMES = ("yes", "up")
DOWN_OUTCOMES = ("no", "down")


@dataclass(frozen=True)
class Signal:
    """One order to send. Consumed by trader.py in both paper and live mode."""

    side: str          # "BUY" — this path only opens positions.
    token_id: str      # CLOB token to trade
    outcome: str       # human-readable outcome label ("Yes", "Up", …)
    outcome_index: int # index into the market's outcomes/outcomePrices lists
    price: float       # limit price = current best ask (crosses the spread)
    size_usd: float    # notional to spend
    market: dict       # the market dict from market_finder
    reason: str        # human-readable explanation, goes into the logs


class MomentumStrategy:
    """Stub. Never signals."""

    def __init__(self, *args, **kwargs) -> None:
        log.warning(
            "strategy.MomentumStrategy is a stub — the signal logic is not "
            "part of this repository; this path will never trade."
        )

    def evaluate(self, momentum, market: dict, books) -> Optional[Signal]:
        """Always passes. Replace with your own signal logic."""
        return None
