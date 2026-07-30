"""
market_finder.py — Discover tradeable Bitcoin markets on Polymarket.

Talks only to PUBLIC endpoints (Gamma API for discovery, CLOB /book for
order books), so the exact same discovery code runs in DRY_RUN and live
mode with no credentials required.
"""

import json
import logging
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx

from config import CONFIG

log = logging.getLogger("market_finder")

# Question-text aliases -> canonical asset name (the key used by
# price_feed.symbols_for() and CONFIG.TRADED_ASSETS). Order matters only in
# that longer aliases are checked first, so "bitcoin cash" style names can
# be excluded later without breaking "bitcoin".
ASSET_ALIASES = {
    "bitcoin": "bitcoin",
    "btc": "bitcoin",
    "ethereum": "ethereum",
    "eth": "ethereum",
    "solana": "solana",
    "sol": "solana",
    "xrp": "xrp",
    "ripple": "xrp",
    "bnb": "bnb",
    "dogecoin": "dogecoin",
    "doge": "dogecoin",
}


def is_up_down_market(question: str) -> bool:
    """
    True only for the "<Asset> Up or Down - <date>, <window>" family, the
    one case where the window's opening price IS the strike.

    Excludes threshold markets ("above X", "hit X", "between X and Y"),
    whose strike is a fixed price the model knows nothing about.
    """
    q = (question or "").lower()
    if "up or down" not in q:
        return False
    # Belt and braces: a title combining both phrasings is not something the
    # model can price, so refuse it rather than guess.
    return not any(w in q for w in
                   ("above", "below", "between", "reach", "hit", "dip to"))


def detect_asset(question: str) -> Optional[str]:
    """
    Canonical asset a market refers to, or None if it isn't one we price.

    Matching is on whole words so "Bitcoin Up or Down" resolves to bitcoin
    while an unrelated question containing e.g. "ethical" never resolves to
    ethereum. Returning None means the market is SKIPPED — never priced
    with another asset's spot feed.
    """
    words = set(re.findall(r"[a-z]+", question.lower()))
    for alias, canonical in ASSET_ALIASES.items():
        if alias in words:
            return canonical
    return None


# ---------------------------------------------------------------------------
# Parsing helpers — Gamma returns numbers as strings and lists as
# JSON-encoded strings (e.g. outcomes = '["Yes", "No"]'), so parse defensively.
# ---------------------------------------------------------------------------

def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_end_date(value: Any) -> Optional[datetime]:
    """Parse Gamma's ISO-8601 endDate (e.g. '2026-07-28T20:00:00Z')."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# "4:15PM-4:20PM" style range in Up/Down market questions.
_TIME_RANGE_RE = re.compile(
    r"(\d{1,2})(?::(\d{2}))?\s*(AM|PM)\s*-\s*(\d{1,2})(?::(\d{2}))?\s*(AM|PM)",
    re.IGNORECASE,
)


def parse_window_minutes(question: str, default: int = 60) -> int:
    """
    Length of an Up/Down market's window, parsed from its question.

    'Bitcoin Up or Down - July 27, 4:15PM-4:20PM ET' -> 5
    'Bitcoin Up or Down - July 27, 3PM ET'           -> 60 (hourly, default)
    """
    m = _TIME_RANGE_RE.search(question)
    if not m:
        return default
    h1, m1, ap1, h2, m2, ap2 = m.groups()

    def to_minutes(h: str, mm: Optional[str], ap: str) -> int:
        hour = int(h) % 12 + (12 if ap.upper() == "PM" else 0)
        return hour * 60 + int(mm or 0)

    delta = to_minutes(h2, m2, ap2) - to_minutes(h1, m1, ap1)
    if delta <= 0:
        delta += 24 * 60  # window wraps past midnight
    return delta


def window_label(question: str) -> str:
    """
    Short human label for a market's window: "5m", "15m", "1h", "4h", "1d".

    Derived from the question text rather than stored, so it works on rows
    written before this existed. Titles with no explicit time range are
    hourly by convention ("Bitcoin Up or Down - July 28, 3PM ET").
    """
    m = parse_window_minutes(question)
    if m <= 5:
        return "5m"
    if m <= 15:
        return "15m"
    if m <= 60:
        return "1h"
    if m <= 240:
        return "4h"
    if m <= 1440:
        return "1d"
    return f"{m // 1440}d"


# Order used when displaying a per-timeframe breakdown.
WINDOW_ORDER = ["5m", "15m", "1h", "4h", "1d"]


def window_bounds(market: dict) -> Optional[tuple[datetime, datetime, int]]:
    """(window_start, window_end, minutes) for a market, from its end date."""
    end = parse_end_date(market.get("end_date"))
    if end is None:
        return None
    minutes = parse_window_minutes(market.get("question", ""))
    return end - timedelta(minutes=minutes), end, minutes


def _parse_json_field(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


# ---------------------------------------------------------------------------
# Market discovery
# ---------------------------------------------------------------------------

async def find_btc_markets(
    client: httpx.AsyncClient, assets: Optional[tuple] = None
) -> list[dict]:
    """
    Query the Gamma API for active, non-closed markets on the requested
    assets (default CONFIG.TRADED_ASSETS) with volume >
    CONFIG.MIN_MARKET_VOLUME_USD that expire within
    CONFIG.MAX_HOURS_TO_EXPIRY hours.

    Each result carries an "asset" field; main.py uses it to route the
    market to that asset's own price feed. Name kept for compatibility with
    existing callers.

    Returns a list of normalised dicts sorted by volume (descending):
        {
          "condition_id": str,
          "question":     str,
          "token_ids":    [str, ...],   # parallel to "outcomes"
          "outcomes":     [str, ...],   # e.g. ["Yes", "No"] or ["Up", "Down"]
          "end_date":     str,
          "volume":       float,
        }
    """
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(hours=CONFIG.MAX_HOURS_TO_EXPIRY)
    params = {
        "active": "true",
        "closed": "false",
        "limit": "200",
        # Server-side expiry window filter (ISO-8601, UTC).
        "end_date_min": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_date_max": horizon.strftime("%Y-%m-%dT%H:%M:%SZ"),
        # IMPORTANT: sort soonest-expiring first. Without an explicit order
        # the API returns an arbitrary page of the thousands of active
        # markets and the near-expiry BTC ones are usually missed.
        "order": "endDate",
        "ascending": "true",
    }

    resp = await client.get(
        f"{CONFIG.GAMMA_API_URL}/markets", params=params, timeout=15.0
    )
    resp.raise_for_status()
    raw_markets = resp.json()
    if not isinstance(raw_markets, list):
        log.warning("Unexpected Gamma API payload type: %s", type(raw_markets))
        return []

    results: list[dict] = []
    wanted = tuple(assets) if assets is not None else CONFIG.TRADED_ASSETS
    for m in raw_markets:
        question: str = m.get("question") or ""
        asset = detect_asset(question)
        if asset is None or asset not in wanted:
            continue
        # MUST be an "Up or Down" market. The fair-value model takes the
        # WINDOW'S OPENING PRICE as the strike, which is only correct for
        # this family. A threshold market ("Bitcoin above 64,200 on ...")
        # has a fixed strike and its Yes/No outcomes map cleanly onto the
        # Up/Down vocabulary, so nothing downstream rejects it — measured,
        # pricing one with the window open gives a 91-point error and looks
        # like an enormous edge. Any market whose strike is not the window
        # open must be excluded here or not at all.
        if not is_up_down_market(question):
            continue

        # Volume appears under different keys depending on endpoint version.
        volume = max(
            _as_float(m.get("volume")),
            _as_float(m.get("volumeNum")),
            _as_float(m.get("volume24hr")),
        )
        if volume < CONFIG.MIN_MARKET_VOLUME_USD:
            continue

        condition_id = m.get("conditionId")
        token_ids = _parse_json_field(m.get("clobTokenIds"))
        outcomes = _parse_json_field(m.get("outcomes"))
        # token_ids[i] is the ERC-1155 token for outcomes[i]; both are needed.
        if not condition_id or not token_ids or len(token_ids) != len(outcomes):
            continue

        # Belt-and-braces: re-check the expiry window locally in case the
        # server-side end_date filter is ever ignored.
        end_date = parse_end_date(m.get("endDate"))
        if end_date is None or not (now <= end_date <= horizon):
            continue

        results.append(
            {
                "condition_id": condition_id,
                "question": question,
                "asset": asset,
                "token_ids": [str(t) for t in token_ids],
                "outcomes": [str(o) for o in outcomes],
                "end_date": m.get("endDate", ""),
                "volume": volume,
            }
        )

    results.sort(key=lambda r: r["volume"], reverse=True)
    by_asset = Counter(r["asset"] for r in results)
    log.info(
        "Gamma scan: %d markets passed filters (%s)",
        len(results),
        ", ".join(f"{a}: {n}" for a, n in by_asset.most_common()) or "none",
    )
    return results


# ---------------------------------------------------------------------------
# Resolution lookups — used by the settlement loop
# ---------------------------------------------------------------------------

async def fetch_resolution(
    client: httpx.AsyncClient, condition_id: str
) -> Optional[dict]:
    """
    Look up a market's resolution state on the Gamma API.

    Returns
        {
          "closed":         bool,          # True once the oracle finalized
          "outcomes":       [str, ...],
          "outcome_prices": [float, ...],  # parallel to outcomes; after
        }                                  # resolution these go to 1.0 / 0.0
    or None if the market can't be fetched (caller retries next cycle).

    NOTE: the query MUST include closed=true — Gamma's condition_ids lookup
    implicitly filters to open markets otherwise, and a resolved market
    would come back as an empty list forever. An empty result under
    closed=true therefore means "not finalized yet", not "not found".
    """
    try:
        resp = await client.get(
            f"{CONFIG.GAMMA_API_URL}/markets",
            params={"condition_ids": condition_id, "closed": "true"},
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        log.debug("Resolution fetch failed for %s: %s", condition_id[:16], exc)
        return None

    if not isinstance(data, list):
        return None
    if not data:
        # Market exists but hasn't finalized yet — report as not closed.
        return {"closed": False, "outcomes": [], "outcome_prices": []}
    m = data[0]
    return {
        "closed": bool(m.get("closed")),
        "outcomes": _parse_json_field(m.get("outcomes")),
        "outcome_prices": [
            _as_float(p) for p in _parse_json_field(m.get("outcomePrices"))
        ],
    }


# ---------------------------------------------------------------------------
# Order books — public CLOB endpoint, shared by paper and live mode
# ---------------------------------------------------------------------------

async def fetch_order_book(
    client: httpx.AsyncClient, token_id: str
) -> Optional[dict]:
    """
    Fetch the order book for one outcome token from the public CLOB API.
    Returns the raw payload: {"bids": [{"price","size"},...], "asks": [...]}
    or None on failure (caller should just skip this tick).
    """
    try:
        resp = await client.get(
            f"{CONFIG.CLOB_API_URL}/book",
            params={"token_id": token_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        book = resp.json()
        return book if isinstance(book, dict) else None
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        log.debug("Order book fetch failed for %s…: %s", token_id[:16], exc)
        return None


def _levels(levels: Any) -> list[tuple[float, float]]:
    """[(price, size), ...] from a CLOB book side; malformed levels dropped."""
    out = []
    for level in levels or []:
        try:
            out.append((float(level["price"]), float(level.get("size", 0.0))))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _level_prices(levels: Any) -> list[float]:
    return [p for p, _ in _levels(levels)]


def best_levels(book: dict) -> tuple[Optional[float], Optional[float]]:
    """(best_bid, best_ask) from a CLOB book payload; levels may be unsorted."""
    bids = _level_prices(book.get("bids"))
    asks = _level_prices(book.get("asks"))
    return (max(bids) if bids else None, min(asks) if asks else None)


def top_of_book(book: dict) -> dict:
    """
    {bid, bid_size, ask, ask_size} at the top of one outcome's book.

    best_levels() returns prices only, which is why no log to date contains
    depth — and depth is what decides whether a price is actually tradeable
    at this bot's size. Sizes are summed across duplicate levels quoted at
    the same best price.
    """
    bids = _levels(book.get("bids"))
    asks = _levels(book.get("asks"))
    bid = max((p for p, _ in bids), default=None)
    ask = min((p for p, _ in asks), default=None)
    return {
        "bid": bid,
        "bid_size": sum(sz for p, sz in bids if p == bid) if bid is not None else 0.0,
        "ask": ask,
        "ask_size": sum(sz for p, sz in asks if p == ask) if ask is not None else 0.0,
    }


def best_bid_with_size(book: dict) -> tuple[Optional[float], float]:
    """
    (best_bid, size_at_best_bid) — the depth you could actually sell into.

    The raw CLOB payload carries size on every level; before this the bot
    parsed only prices, so exit rules had no way to see whether the top of
    book was 5 shares or 5,000. Returns (None, 0.0) on an empty book.
    """
    bids = _levels(book.get("bids"))
    if not bids:
        return None, 0.0
    best = max(p for p, _ in bids)
    # Sum size across any duplicate levels quoted at the best price.
    return best, sum(sz for p, sz in bids if p == best)
