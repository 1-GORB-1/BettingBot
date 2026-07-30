"""
config.py — Central configuration for the Polymarket BTC bot.

Loads secrets from `.env` and exposes a single immutable CONFIG object that
every other module imports. Flipping CONFIG.DRY_RUN is the ONLY thing that
separates paper trading from live trading — market discovery, price streams,
and strategy logic are identical in both modes.
"""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()  # reads .env from the project root, if present


# ---------------------------------------------------------------------------
# Environment parsing helpers
# ---------------------------------------------------------------------------

def _env_bool(name: str, default: bool) -> bool:
    """Parse True/false/1/0/yes/no style booleans from the environment."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    try:
        return float(raw) if raw is not None else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Configuration schema — defaults here, secrets/overrides from .env
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    # --- Mode toggle: the single switch between paper and live trading ----
    DRY_RUN: bool = True

    # --- Secrets / chain ---------------------------------------------------
    POLYGON_PRIVATE_KEY: str = ""
    CHAIN_ID: int = 137
    POLYGON_RPC_URL: str = "https://polygon-rpc.com"

    # --- Risk & sizing -----------------------------------------------------
    # Matches the intended live bankroll so paper results mirror live behaviour.
    STARTING_MOCK_BALANCE: float = 200.0   # virtual USDC seeded on first run
    MAX_POSITION_SIZE_USD: float = 5.0     # hard cap per order, both modes

    # --- Strategy selection ------------------------------------------------
    # "fair_value": passive-limit decision gate (fair value vs order book,
    #               maker-only, abstain by default) — the recommended default.
    # "momentum":   the original momentum-chasing taker strategy.
    STRATEGY: str = "fair_value"

    # --- Strategy knobs: PLACEHOLDERS ---------------------------------------
    # The tuned values are not part of this repository, for the same reason
    # the decision logic is not. Every number in this block is a placeholder,
    # chosen to be inert or conservative rather than good. The names are kept
    # because the harness reads them; set them for whatever strategy you
    # write, and derive them from your own measurements, not from these.
    MIN_MOMENTUM_PCT: float = 0.0          # placeholder
    MOMENTUM_WINDOW_SECONDS: float = 5.0   # rolling momentum lookback
    MAX_SPREAD: float = 0.05               # max ask-bid gap (probability pts)
    MIN_ENTRY_PRICE: float = 0.05          # skip near-resolved longshots
    MAX_ENTRY_PRICE: float = 0.95          # skip near-certain outcomes
    TRADE_COOLDOWN_SECONDS: float = 300.0  # min seconds between trades/market

    # --- Fair-value gate knobs (STRATEGY="fair_value") ---------------------
    GATE_CHECK_SECONDS: float = 15.0       # gate evaluation cadence/market
    FILL_CHECK_SECONDS: float = 5.0        # resting-order fill/cancel cadence
    # PLACEHOLDER. Deliberately high: with no strategy supplied nothing should
    # look tradeable by accident. Set this from your own edge measurements.
    MIN_EDGE_CENTS: float = 99.0
    # A DATA-RATE control, not a risk control: the real ceiling is
    # DAILY_LOSS_LIMIT_USD, which counts open positions as already lost and
    # therefore cannot be overshot. More trades per day means the halt binds
    # sooner on a bad day, not that a bad day costs more.
    #
    # Its second job is to be a circuit breaker against a runaway loop — a bug
    # posting on every tick would otherwise reach thousands of orders a day.
    #
    # NB: this counts orders POSTED, not filled. An order that is cancelled
    # unfilled still consumes budget, which is easy to overlook.
    MAX_TRADES_PER_DAY: int = 150
    MAX_CONCURRENT_POSITIONS: int = 3
    # 5% of the $200 bankroll = five full position losses at the 1% cap.
    # Stops a bad day without tripping on ordinary variance.
    DAILY_LOSS_LIMIT_USD: float = 10.0     # realized loss today that halts trading
    # Staleness allowance FLOOR. The effective limit is per-asset and derived
    # from each feed's own observed tick rate (see PriceFeed.max_age_ms).
    #
    # Worth understanding before changing: a single global allowance is a trap
    # when you trade several assets. Tune it on your most liquid asset and it
    # will silently reject your quietest one on almost every evaluation —
    # which looks like "that asset never has an opportunity" rather than
    # "that asset is being filtered out". Measure each feed's own tick gaps.
    MAX_FEED_AGE_MS: float = 2000.0
    # Hard ceiling regardless of how slowly an asset ticks. Beyond this a
    # price is too old to price a 5-minute market with, however normal the
    # gap is for that asset.
    MAX_FEED_AGE_CEILING_MS: float = 15000.0
    MAX_SPREAD_CENTS: float = 5.0          # abstain if book spread is wider
    MIN_WINDOW_FRACTION: float = 0.20      # never trade the opening period
    MAX_WINDOW_FRACTION: float = 0.97      # cancel orders in the final moments
    KELLY_DIVISOR: float = 4.0             # fractional-Kelly denominator
    # Hard cap: fraction of bankroll per market, applied on top of whatever
    # your sizing rule produces.
    #
    # Keep it small, and be aware of the interaction with MIN_ORDER_SIZE_USD
    # below: once the bankroll shrinks far enough that this fraction of it
    # falls under the exchange minimum, every order is refused and the bot
    # silently stops trading without ever reaching zero. That floor, not
    # zero, is the real end of a run — work out where yours is.
    MAX_BANKROLL_FRACTION: float = 0.01
    LONGSHOT_PRICE: float = 0.85           # above this, size is halved again
    # Polymarket rejects orders below $1 notional. This is an exchange fact,
    # not a tunable. The gate abstains rather than breaching the bankroll cap
    # to reach it — see the bankroll note on MAX_BANKROLL_FRACTION above.
    MIN_ORDER_SIZE_USD: float = 1.0
    SIGMA_LOOKBACK_SECONDS: float = 1800.0 # realized-vol estimation window

    # --- Early exits (exit_rules.py) ---------------------------------------
    # True  = the exit rule SELLS for real.
    # False = SHADOW MODE: it evaluates and logs what it would have sold at,
    #         and sells nothing. Positions run to settlement.
    #
    # Default False, and worth keeping there while you are still measuring.
    #
    # Shadow mode costs nothing in data. main.py logs the exit decision and
    # its would-be price BEFORE it checks this flag, so the rule is fully
    # recorded either way — and the comparison is actually *better* in shadow,
    # because the position really resolves instead of relying on an estimate
    # of what holding would have paid.
    #
    # The reason this matters: an exit rule is a second strategy stacked on
    # the first. Run both live at once and you cannot attribute your results
    # to either one. Shadow lets you measure the second while only the first
    # is committing money.
    #
    # If you do enable it, record the timestamp — every before/after
    # comparison has to be split on it.
    EXITS_ENABLED: bool = False
    # Macro releases etc. (UTC, "YYYY-MM-DDTHH:MM"); the gate abstains on any
    # market whose window contains one. Fill in by hand, e.g. FOMC/CPI times.
    MACRO_EVENT_TIMES_UTC: tuple = ()

    # --- Settlement --------------------------------------------------------
    SETTLEMENT_CHECK_SECONDS: float = 60.0  # how often to check expired markets
    # If a market is closed but the oracle hasn't printed a clear 0/1 winner
    # yet, wait this long past expiry before settling at whatever the
    # resolved prices are (handles rare 50/50 "push" resolutions).
    SETTLEMENT_GRACE_HOURS: float = 24.0

    # --- Market discovery --------------------------------------------------
    MIN_MARKET_VOLUME_USD: float = 1_000.0  # ignore illiquid markets
    MAX_HOURS_TO_EXPIRY: float = 24.0       # only markets resolving soon
    MARKET_REFRESH_SECONDS: float = 900.0   # re-scan Gamma every 15 minutes
    # Top-N by volume actively evaluated each tick. Raised 3 -> 6 on
    # 2026-07-28: with only 3, the busiest short windows crowded out every
    # hourly market, so a whole timeframe went unevaluated. Widening the
    # funnel changes no decision rule — the same gate runs on more markets.
    # Cost is API calls: 2 book fetches per market per tick, so 6 markets on
    # a 15s cadence is ~48 requests/min to the CLOB.
    MAX_MARKETS_TO_TRADE: int = 6
    STRATEGY_TICK_SECONDS: float = 2.0      # strategy evaluation cadence

    # --- Price source -------------------------------------------------------
    # "coinbase" (default) or "binance".
    #
    # Coinbase for two reasons. Binance returns HTTP 451 from US IP ranges,
    # which is where most always-free cloud tiers live — the bot simply
    # cannot get a price there. And these markets resolve on CHAINLINK's
    # BTC/USD and ETH/USD streams: Coinbase quotes BTC-USD and is one of the
    # venues Chainlink aggregates, so it tracks the settling number more
    # closely than Binance's BTC-USDT did.
    #
    # Note: Coinbase has no BNB-USD product. Trading "bnb" requires
    # PRICE_SOURCE="binance" and a host Binance will serve.
    PRICE_SOURCE: str = "coinbase"

    # --- Traded assets ------------------------------------------------------
    # Each entry needs (a) an "<Asset> Up or Down" market family on Polymarket
    # and (b) a Binance spot pair, because fair value is priced off that
    # asset's own spot and its own realized volatility. Adding a name here
    # with no matching pair in ASSET_SYMBOLS is a no-op — the market is
    # skipped rather than mispriced with another asset's data.
    #
    # Verified available: bitcoin, ethereum, solana, xrp, bnb, dogecoin.
    #
    # Adding assets does NOT change any decision rule — each gets its own
    # price feed and its own valuation, so it only adds independent chances
    # to apply the same test. That makes it one of the few safe ways to
    # collect data faster: widening the funnel does not alter what is being
    # measured, whereas loosening a threshold does.
    #
    # Expect diminishing returns: the quieter assets frequently have no
    # markets clearing MIN_MARKET_VOLUME_USD at all. Whatever you add must
    # also have a product on your configured PRICE_SOURCE to price it with.
    TRADED_ASSETS: tuple = ("bitcoin", "ethereum", "solana", "xrp", "dogecoin")

    # --- Endpoints ----------------------------------------------------------
    GAMMA_API_URL: str = "https://gamma-api.polymarket.com"
    CLOB_API_URL: str = "https://clob.polymarket.com"
    BINANCE_WS_URL: str = "wss://stream.binance.com:9443/ws/btcusdt@ticker"

    # --- Storage ------------------------------------------------------------
    DB_PATH: str = "paper_trading.db"

    # --- Reporting ----------------------------------------------------------
    # How many settled fills you intend to collect before the calibration
    # table is worth believing. The reports show progress against this.
    #
    # Do not pick it by feel. Work out the smallest edge you would act on,
    # then compute the sample size needed to distinguish it from zero at the
    # power you want. A few hundred fills sounds like a lot and is not: it is
    # enough to see a large edge and nowhere near enough to see a small one.
    CALIBRATION_TARGET_FILLS: int = 500


# NB: a default set here OVERRIDES the dataclass default above. Keeping both
# in sync is a real trap — an earlier version of this file had a value edited
# in the dataclass and silently ignored because the constructor still passed
# the old one. If you change a default, change it in both places or in
# neither.
CONFIG = Config(
    DRY_RUN=_env_bool("DRY_RUN", True),
    STRATEGY=os.getenv("STRATEGY", "fair_value").strip().lower(),
    PRICE_SOURCE=os.getenv("PRICE_SOURCE", "coinbase").strip().lower(),
    POLYGON_PRIVATE_KEY=os.getenv("POLYGON_PRIVATE_KEY", "").strip(),
    CHAIN_ID=_env_int("CHAIN_ID", 137),
    POLYGON_RPC_URL=os.getenv("POLYGON_RPC_URL", "https://polygon-rpc.com").strip(),
    STARTING_MOCK_BALANCE=_env_float("STARTING_MOCK_BALANCE", 200.0),
    MAX_POSITION_SIZE_USD=_env_float("MAX_POSITION_SIZE_USD", 5.0),
    MIN_MOMENTUM_PCT=_env_float("MIN_MOMENTUM_PCT", 0.0),
    CALIBRATION_TARGET_FILLS=_env_int("CALIBRATION_TARGET_FILLS", 500),
)

# Loud warning so live mode is never entered by accident.
if not CONFIG.DRY_RUN:
    print("=" * 70)
    print("  WARNING: DRY_RUN=False — REAL orders will be sent to Polymarket.")
    print("=" * 70)
