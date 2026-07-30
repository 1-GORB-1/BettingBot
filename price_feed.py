"""
price_feed.py — Spot price + realized volatility, from a pluggable exchange.

Replaces the Binance-only feed. Two reasons it had to change:

1. BINANCE GEOBLOCKS. From a US-hosted server Binance returns HTTP 451
   ("Service unavailable from a restricted location") on both REST and
   WebSocket. Any US cloud region — which is where most always-free tiers
   live — cannot use it at all.

2. BINANCE WAS THE WRONG PAIR ANYWAY. These Polymarket markets resolve on
   *Chainlink's* BTC/USD and ETH/USD data streams, not on Binance. Coinbase
   quotes BTC-USD directly and is one of the venues Chainlink aggregates,
   so it is a closer proxy for the number that actually settles the market
   than Binance's BTC-USDT was.

Coinbase is therefore the default. Binance remains selectable for hosts
that can reach it (it has finer-grained ticks), via CONFIG.PRICE_SOURCE.

The window's opening price — the strike the market resolves against — is
fetched from 1-minute candles, taking each candle's OPEN. Using a candle's
CLOSE as "the price at its timestamp" leaks a minute of future data.
"""

import asyncio
import json
import logging
import math
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Optional

import websockets

from config import CONFIG

log = logging.getLogger("price_feed")


# ---------------------------------------------------------------- sources

# asset -> the exchange's product/symbol for that asset
COINBASE_PRODUCTS = {
    "bitcoin": "BTC-USD",
    "ethereum": "ETH-USD",
    "solana": "SOL-USD",
    "xrp": "XRP-USD",
    "dogecoin": "DOGE-USD",
    # No BNB-USD on Coinbase; that asset needs PRICE_SOURCE="binance".
}

BINANCE_SYMBOLS = {
    "bitcoin": "BTCUSDT",
    "ethereum": "ETHUSDT",
    "solana": "SOLUSDT",
    "xrp": "XRPUSDT",
    "bnb": "BNBUSDT",
    "dogecoin": "DOGEUSDT",
}

COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
COINBASE_REST = "https://api.exchange.coinbase.com"
BINANCE_WS = "wss://stream.binance.com:9443/ws"
BINANCE_REST = "https://api.binance.com/api/v3/klines"


def symbols_for(source: Optional[str] = None) -> dict:
    src = (source or CONFIG.PRICE_SOURCE).lower()
    return COINBASE_PRODUCTS if src == "coinbase" else BINANCE_SYMBOLS


# Kept for callers that still import the old name.
ASSET_SYMBOLS = symbols_for()


def ws_url_for(symbol: str, source: Optional[str] = None) -> str:
    src = (source or CONFIG.PRICE_SOURCE).lower()
    if src == "coinbase":
        return COINBASE_WS          # product is sent in the subscribe frame
    return f"{BINANCE_WS}/{symbol.lower()}@ticker"


# ------------------------------------------------------- candle open price

async def fetch_candle_open(
    client, open_time_utc: datetime, symbol: str = "BTC-USD",
    source: Optional[str] = None,
) -> Optional[float]:
    """
    OPEN price of the 1-minute candle beginning at `open_time_utc`.

    This is the market window's strike: resolution compares the window's
    close against its open. Returns None on failure so the caller skips the
    market rather than pricing it against a wrong reference.
    """
    src = (source or CONFIG.PRICE_SOURCE).lower()
    try:
        if src == "coinbase":
            start = open_time_utc.replace(second=0, microsecond=0)
            end = start + timedelta(minutes=1)
            r = await client.get(
                f"{COINBASE_REST}/products/{symbol}/candles",
                params={
                    "granularity": 60,
                    "start": start.isoformat().replace("+00:00", "Z"),
                    "end": end.isoformat().replace("+00:00", "Z"),
                },
                timeout=15.0,
            )
            r.raise_for_status()
            rows = r.json()
            # Coinbase row: [time, low, high, OPEN, close, volume]
            if isinstance(rows, list) and rows and len(rows[0]) >= 5:
                target = int(start.timestamp())
                for row in rows:
                    if int(row[0]) == target:
                        return float(row[3])
                return float(rows[-1][3])
        else:
            r = await client.get(
                BINANCE_REST,
                params={
                    "symbol": symbol, "interval": "1m",
                    "startTime": int(open_time_utc.timestamp() * 1000),
                    "limit": 1,
                },
                timeout=15.0,
            )
            r.raise_for_status()
            rows = r.json()
            # Binance kline: [openTime, OPEN, high, low, close, ...]
            if isinstance(rows, list) and rows and len(rows[0]) > 1:
                return float(rows[0][1])
    except Exception as exc:
        log.debug("Candle open fetch failed (%s %s): %s", src, symbol, exc)
    return None


# ---------------------------------------------------------------- the feed

class PriceFeed:
    """
    One asset's live price, with a rolling window for realized volatility.
    Reconnects on its own; `run()` never returns normally.
    """

    def __init__(
        self,
        symbol: str,
        source: Optional[str] = None,
        window_seconds: float = CONFIG.MOMENTUM_WINDOW_SECONDS,
    ):
        self.symbol = symbol
        self.source = (source or CONFIG.PRICE_SOURCE).lower()
        self.url = ws_url_for(symbol, self.source)
        self.window = window_seconds
        self.sigma_lookback = CONFIG.SIGMA_LOOKBACK_SECONDS
        self._buffer: deque[tuple[float, float]] = deque()
        self._history: deque[tuple[float, float]] = deque()
        self.latest_price: Optional[float] = None
        self._last_msg_at: Optional[float] = None
        self.connected = False
        # Top-of-book on the SPOT exchange, and the exchange's own timestamp.
        # The ticker frame carries all of this and it was previously thrown
        # away. exch_time paired with local receipt is the only way to
        # measure true one-way feed latency — spot_feed_age_ms measures
        # staleness of our buffer, which is a different quantity.
        self.spot_bid: Optional[float] = None
        self.spot_ask: Optional[float] = None
        self.spot_bid_size: Optional[float] = None
        self.spot_ask_size: Optional[float] = None
        self.exch_time: Optional[str] = None
        self.feed_latency_ms: Optional[float] = None
        # Gaps between consecutive ticks, used to derive this asset's own
        # staleness allowance. Bounded; only the distribution matters.
        self._gaps: deque[float] = deque(maxlen=400)

    # ------------------------------------------------------------ streaming

    def _subscribe_frame(self) -> Optional[str]:
        if self.source == "coinbase":
            return json.dumps({
                "type": "subscribe",
                "product_ids": [self.symbol],
                "channels": ["ticker"],
            })
        return None  # Binance encodes the subscription in the URL

    @staticmethod
    def _f(v) -> Optional[float]:
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    def _extract_price(self, msg: dict) -> Optional[float]:
        """
        Pull the trade price, and opportunistically record spot top-of-book
        and the exchange timestamp. Both arrive in the same frame at no
        extra cost and were previously discarded.
        """
        if self.source == "coinbase":
            if msg.get("type") != "ticker":
                return None
            self.spot_bid = self._f(msg.get("best_bid"))
            self.spot_ask = self._f(msg.get("best_ask"))
            self.spot_bid_size = self._f(msg.get("best_bid_size"))
            self.spot_ask_size = self._f(msg.get("best_ask_size"))
            self.exch_time = msg.get("time")
            self._record_latency(self.exch_time)
            raw = msg.get("price")
        else:
            self.spot_bid = self._f(msg.get("b"))
            self.spot_ask = self._f(msg.get("a"))
            self.spot_bid_size = self._f(msg.get("B"))
            self.spot_ask_size = self._f(msg.get("A"))
            ev = msg.get("E")
            if ev is not None:
                self.exch_time = str(ev)
                try:
                    self.feed_latency_ms = max(
                        0.0, time.time() * 1000.0 - float(ev))
                except (TypeError, ValueError):
                    pass
            raw = msg.get("c") or msg.get("p")
        return self._f(raw)

    def _record_latency(self, iso: Optional[str]) -> None:
        """One-way feed latency: local wall clock minus the exchange stamp.

        Depends on the host clock being NTP-synced; a skewed clock shows up
        as a constant offset (and can read negative). Treat the DISTRIBUTION
        as meaningful and the absolute level as suspect until the clock is
        verified.
        """
        if not iso:
            return
        try:
            t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            self.feed_latency_ms = (
                datetime.now(timezone.utc) - t).total_seconds() * 1000.0
        except (ValueError, TypeError):
            self.feed_latency_ms = None

    async def run(self) -> None:
        backoff = 1.0
        while True:
            try:
                async with websockets.connect(
                    self.url, ping_interval=15, ping_timeout=10, open_timeout=20
                ) as ws:
                    frame = self._subscribe_frame()
                    if frame:
                        await ws.send(frame)
                    log.info("Connected to %s feed for %s", self.source, self.symbol)
                    self.connected = True
                    backoff = 1.0
                    async for raw in ws:
                        self._handle_message(raw)
            except asyncio.CancelledError:
                self.connected = False
                raise
            except Exception as exc:
                self.connected = False
                self._buffer.clear()   # stale prices must not feed the strategy
                log.warning("%s feed for %s dropped (%s) — retry in %.0fs",
                            self.source, self.symbol, exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    def _handle_message(self, raw) -> None:
        try:
            msg = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(msg, dict):
            return
        price = self._extract_price(msg)
        if price is None or price <= 0:
            return

        now = time.monotonic()
        if self._last_msg_at is not None:
            gap = (now - self._last_msg_at) * 1000.0
            if 0 < gap < 120_000:          # ignore reconnect gaps
                self._gaps.append(gap)
        self.latest_price = price
        self._last_msg_at = now
        self._buffer.append((now, price))
        self._history.append((now, price))
        cutoff = now - self.window
        while self._buffer and self._buffer[0][0] < cutoff:
            self._buffer.popleft()
        hist_cutoff = now - self.sigma_lookback
        while self._history and self._history[0][0] < hist_cutoff:
            self._history.popleft()

    # -------------------------------------------------------------- metrics

    def momentum_pct(self) -> Optional[float]:
        if len(self._buffer) < 2:
            return None
        t_old, p_old = self._buffer[0]
        t_new, p_new = self._buffer[-1]
        if (t_new - t_old) < self.window * 0.5 or p_old <= 0:
            return None
        return (p_new - p_old) / p_old

    def feed_age_ms(self) -> Optional[float]:
        if self._last_msg_at is None:
            return None
        return (time.monotonic() - self._last_msg_at) * 1000.0

    def max_age_ms(self) -> float:
        """
        How old this asset's price may be before it counts as stale.

        Derived from the feed's OWN tick rate rather than one global number.
        A quiet asset legitimately ticks slowly — that is not a broken feed,
        and judging it by Bitcoin's cadence rejects it almost always
        (measured: a 2s limit excluded Dogecoin on 95% of evaluations).

        Uses the 99th percentile gap x 3: comfortably above normal
        behaviour for that asset, still far below a genuinely dead feed.
        Clamped to [MAX_FEED_AGE_MS, MAX_FEED_AGE_CEILING_MS] so a fast
        asset never gets a loose limit and a very slow one never gets an
        absurd one. Falls back to the floor until enough samples exist.
        """
        if len(self._gaps) < 40:
            return CONFIG.MAX_FEED_AGE_MS
        g = sorted(self._gaps)
        p99 = g[min(int(0.99 * len(g)), len(g) - 1)]
        return min(max(p99 * 3.0, CONFIG.MAX_FEED_AGE_MS),
                   CONFIG.MAX_FEED_AGE_CEILING_MS)

    def sigma_per_sqrt_second(self) -> tuple[Optional[float], str]:
        """
        Realized volatility as (sigma, confidence), per sqrt(second).
        Scale to a horizon by multiplying by sqrt(seconds). The gate
        abstains on "low", so a cold feed cannot trade.
        """
        h = self._history
        if len(h) < 30:
            return None, "low"

        rets: list[float] = []
        total_dt = 0.0
        prev_t, prev_p = h[0]
        for t, p in list(h)[1:]:
            dt = t - prev_t
            if dt > 0 and prev_p > 0 and p > 0:
                rets.append(math.log(p / prev_p))
                total_dt += dt
            prev_t, prev_p = t, p
        if len(rets) < 30 or total_dt <= 0:
            return None, "low"

        mean_r = sum(rets) / len(rets)
        var = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
        mean_dt = total_dt / len(rets)
        if mean_dt <= 0 or var < 0:
            return None, "low"
        sigma = math.sqrt(var / mean_dt)

        span = h[-1][0] - h[0][0]
        if span >= 0.8 * self.sigma_lookback and len(rets) >= 300:
            confidence = "high"
        elif span >= 600.0 and len(rets) >= 120:
            confidence = "medium"
        else:
            confidence = "low"
        return sigma, confidence


# Backwards-compatible alias — main.py and backtest.py import this name.
BinanceFeed = PriceFeed
