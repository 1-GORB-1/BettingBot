"""
exit_rules.py — EARLY-EXIT DECISION: REMOVED FROM THIS REPOSITORY.

A deliberate stub, for the same reason as fair_value.py: this repository
publishes the harness, not the strategy. `decide_exit` always holds, so
positions run to settlement and the harness behaves correctly end to end.

--------------------------------------------------------------------------
What you need to supply
--------------------------------------------------------------------------
`decide_exit(...) -> Decision`

    Called every few seconds for each open position (see
    `Bot._evaluate_exit` in main.py). Return `Action.HOLD` to keep the
    position, or `Action.EXIT` to sell into the current best bid.

    Selling early always crosses the spread, so a replacement has to clear
    the round-trip cost before it is worth doing. Polymarket's taker fee is
    published; price it in rather than assuming it is negligible.

`shadow_exit_ledger(first_exits, positions) -> dict`

    Scores exit *signals* against what holding actually paid. This is the
    piece worth keeping even if you never enable real selling: run the rule
    in shadow, record what it would have sold at, and let the position
    settle anyway. You then get a paired comparison — same position, sold
    versus held — which is far more informative than comparing two
    different groups of trades.

    Score only the FIRST signal per position. In live selling that first
    sale closes the position, so scoring against a later or better signal
    flatters the rule.

--------------------------------------------------------------------------
The design decision that mattered here
--------------------------------------------------------------------------
`EXITS_ENABLED` in config.py switches between selling for real and shadow
mode. main.py logs the exit decision and its would-be price BEFORE checking
that flag, which means shadow mode costs nothing in data: the rule stays
fully measured while committing no money.

That is worth copying. An exit rule is a second strategy bolted onto the
first, and if both are live at once you cannot tell which one is
responsible for your results.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Optional

__all__ = ["Action", "Decision", "ExitConfig", "decide_exit",
           "shadow_exit_ledger"]


class Action(str, Enum):
    HOLD = "hold"
    EXIT = "exit"


@dataclass
class Decision:
    action: Action
    reason: str
    fair_value: Optional[float]
    net_bid: Optional[float]
    edge: Optional[float]   # net_bid - fair_value; positive means selling is rich


@dataclass
class ExitConfig:
    """
    Thresholds for your exit rule. Empty here — the real ones are part of
    the strategy. main.py constructs this and passes it straight through to
    `decide_exit` without reading any field, so you are free to define
    whatever your rule needs.
    """


def decide_exit(
    *,
    side: str,
    entry_price: float,
    spot: Optional[float],
    strike: Optional[float],
    sigma_per_sqrt_second: Optional[float],
    seconds_left: Optional[float],
    best_bid: Optional[float],
    best_bid_size: float = float("inf"),
    entry_fair_value: Optional[float] = None,
    shares: Optional[float] = None,
    cfg: Optional[ExitConfig] = None,
) -> Decision:
    """Always holds. Replace with your own exit logic."""
    return Decision(
        action=Action.HOLD,
        reason=("exit_rules.decide_exit is a stub — the exit logic is not part "
                "of this repository"),
        fair_value=None,
        net_bid=None,
        edge=None,
    )


def shadow_exit_ledger(first_exits: list, positions: dict) -> dict:
    """
    Empty scoreboard, in the shape the dashboard and report expect.

    With `decide_exit` always holding, no signals are ever produced, so
    there is nothing to score. Returning the full key set rather than None
    keeps report.py and dashboard.py rendering without special-casing.
    """
    return {
        "rows": [],
        "n_signalled": 0,
        "n_decided": 0,
        "shadow_total": 0.0,
        "hold_total": 0.0,
        "delta_total": 0.0,
        "exit_better": 0,
        "hold_better": 0,
    }
