"""
fair_value.py — ENTRY DECISION: REMOVED FROM THIS REPOSITORY.

This is a deliberate stub. The published repository contains the trading
*harness* — market discovery, price feeds, order placement, settlement,
persistence, reporting, deployment — but not the logic that decides whether
a given market is worth a bet, nor the numbers that logic was tuned with.

The bot runs with this stub in place. It will discover markets, price them,
log a decision for every evaluation and settle correctly. It will simply
never place an order, because `evaluate_gate` always abstains.

--------------------------------------------------------------------------
What you need to supply
--------------------------------------------------------------------------
`evaluate_gate(snapshot) -> GateDecision`

    Called once per tracked market per gate tick. `snapshot` is assembled by
    `Bot._build_snapshot` in main.py; read that function for the exact keys.
    It contains the market's timing, the current spot price, a volatility
    estimate, the order book, and the portfolio's risk state.

    Return a GateDecision with `action` set to one of:

      "abstain"             do nothing this tick. Set `constraint_tripped`
                            to a short reason string — the harness logs
                            these and the reports aggregate them, which is
                            how you find out why a strategy never fires.
      "post_limit"          post a resting order. Also set `side`,
                            `token_id`, `outcome_index`, `limit_price`,
                            `size_shares`, `size_usdc` and `edge_cents`.
      "cancel_open_orders"  withdraw any resting order in this market.

    Two things the harness relies on, which any replacement should honour:

      * Check hard risk constraints FIRST and never weigh them against the
        size of the opportunity. The snapshot carries `daily_loss_halt_active`,
        `trades_today`, `open_position_count` and their limits for this
        reason.
      * Respect `MIN_ORDER_SIZE_USD`. Abstain rather than rounding a bet up
        to reach it — rounding up breaches the bankroll cap.

`fair_value_up(spot, candle_open, sigma_per_sqrt_second, seconds_remaining)`

    Returns your model's probability that the window closes above its
    opening price, or None if it cannot be computed. main.py records this
    alongside every decision so the entry price can later be scored against
    the outcome. Returning None is safe: the harness treats fair value as
    unavailable and logs it as such.

--------------------------------------------------------------------------
A word of warning, from experience
--------------------------------------------------------------------------
The hard part of this project was never the strategy. It was building
something that could tell the difference between a real edge and a
measurement bug. Three separate "edges" in the original work turned out to
be bugs in how the result was measured, each of which looked convincing
until it was checked.

If you write a decision function and it looks profitable immediately,
assume the measurement is wrong before you assume you are right.
"""

import json
from dataclasses import asdict, dataclass
from typing import Optional

__all__ = ["GateDecision", "evaluate_gate", "fair_value_up"]


@dataclass
class GateDecision:
    """What the gate decided, and enough context to audit it later."""

    action: str                        # post_limit | abstain | cancel_open_orders
    side: Optional[str] = None         # "UP" | "DOWN"
    token_id: Optional[str] = None
    outcome_index: Optional[int] = None
    limit_price: float = 0.0
    size_shares: int = 0
    size_usdc: float = 0.0
    edge_cents: float = 0.0
    reasoning: str = ""
    constraint_tripped: Optional[str] = None

    def to_json(self) -> str:
        return json.dumps(asdict(self))


def fair_value_up(
    spot: float,
    candle_open: float,
    sigma_per_sqrt_second: float,
    seconds_remaining: float,
) -> Optional[float]:
    """Your probability that the window closes up. Not supplied here."""
    return None


def evaluate_gate(s: dict) -> GateDecision:
    """
    Always abstains. Replace with your own decision logic.

    Abstaining is the correct default for a stub: the harness stays fully
    exercised — feeds, discovery, logging, settlement and the dashboard all
    run — while no money is ever committed on a decision nobody wrote.
    """
    return GateDecision(
        action="abstain",
        constraint_tripped="0: no strategy configured",
        reasoning=(
            "fair_value.evaluate_gate is a stub — the entry logic is not part "
            "of this repository. See the module docstring."
        ),
    )
