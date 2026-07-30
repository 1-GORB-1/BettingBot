"""
main.py — Orchestrator for the Polymarket BTC bot.

Wires everything together on one asyncio event loop:

    PriceFeed    (websocket, auto-reconnect)   -> spot + realized vol
    market refresh loop  (Gamma API, every 15m) -> tradeable BTC markets
    strategy loop  (every STRATEGY_TICK_SECONDS) -> Signals -> Trader

The same loop runs in paper and live mode; only trader.py branches on
CONFIG.DRY_RUN.

Run with:
    python main.py
Stop with Ctrl+C — the bot cancels its tasks, prints a final portfolio
summary, and closes the database cleanly.
"""

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from price_feed import PriceFeed, fetch_candle_open, symbols_for, ws_url_for
from config import CONFIG
from db import Database
from fair_value import evaluate_gate, fair_value_up
from exit_rules import Action, ExitConfig, decide_exit
from market_finder import (
    best_bid_with_size,
    best_levels,
    top_of_book,
    fetch_order_book,
    fetch_resolution,
    find_btc_markets,
    parse_end_date,
    window_bounds,
)
from strategy import DOWN_OUTCOMES, UP_OUTCOMES, MomentumStrategy
from trader import Trader

log = logging.getLogger("main")

HEARTBEAT_SECONDS = 30.0  # cadence of the "still alive" status log


class _ExitDecisionRow:
    """
    Maps an exit_rules.Decision onto the `decisions` table's column shape so
    entry and exit decisions share one audit log. Purely a field rename —
    no logic.
    """

    def __init__(self, decision, position: dict, bid, bid_size):
        self.action = f"exit_{decision.action.value.lower()}"  # exit_hold / exit_exit
        self.side = position["outcome"]
        self.limit_price = bid
        self.size_shares = int(position["shares"])
        self.edge_cents = round(decision.edge * 100.0, 2) if decision.edge is not None else None
        self.reasoning = decision.reason
        self.constraint_tripped = None


class Bot:
    def __init__(self):
        self.db = Database()
        # One price feed per traded asset. Fair value for an ETH market must
        # come from ETH spot and ETH volatility — pricing it off BTC would
        # manufacture large phantom edges, so a market whose asset has no
        # feed is skipped entirely rather than priced with the wrong one.
        self.feeds: dict[str, PriceFeed] = {}
        symbols = symbols_for()
        for asset in CONFIG.TRADED_ASSETS:
            symbol = symbols.get(asset)
            if symbol is None:
                log.warning("No %s product for '%s' — markets skipped",
                            CONFIG.PRICE_SOURCE, asset)
                continue
            self.feeds[asset] = PriceFeed(symbol=symbol)
        if not self.feeds:
            raise SystemExit("No usable assets in CONFIG.TRADED_ASSETS")
        # The momentum strategy is single-asset; keep it pointed at the first.
        self.feed = next(iter(self.feeds.values()))
        self.strategy = MomentumStrategy()
        self.trader = Trader(self.db)
        self.markets: list[dict] = []
        # condition_id -> monotonic time of last trade (per-market cooldown)
        self._last_trade_at: dict[str, float] = {}
        # condition_id -> Binance candle open of the market's window
        self._candle_open_cache: dict[str, float] = {}
        self._http: Optional[httpx.AsyncClient] = None
        # Decision rows queued for the background writer. Keeps the SQLite
        # insert and its lock OUT of the path between a signal and an order.
        # Bounded so a stalled writer sheds load instead of eating memory.
        self._log_q: asyncio.Queue = asyncio.Queue(maxsize=5000)
        self._log_dropped = 0
        # position id -> fair value at entry. Fixed per position; the exit
        # loop would otherwise re-query the decisions table every 5s.
        self._entry_fv_cache: dict = {}

    # ---------------------------------------------------------------- runner

    async def run(self) -> None:
        mode = "PAPER (DRY_RUN)" if CONFIG.DRY_RUN else "*** LIVE ***"
        log.info(
            "Starting Polymarket bot in %s mode | assets: %s",
            mode,
            ", ".join(f"{a} ({f.symbol})" for a, f in self.feeds.items()),
        )
        if not CONFIG.DRY_RUN and not CONFIG.POLYGON_PRIVATE_KEY:
            raise SystemExit(
                "DRY_RUN=False but POLYGON_PRIVATE_KEY is missing — refusing to start."
            )
        self.db.print_summary()

        async with httpx.AsyncClient() as http:
            self._http = http
            tasks = [
                asyncio.create_task(feed.run(), name=f"feed-{asset}")
                for asset, feed in self.feeds.items()
            ]
            tasks += [
                asyncio.create_task(self._market_refresh_loop(), name="market-refresh"),
                asyncio.create_task(self._settlement_loop(), name="settlement"),
                asyncio.create_task(self._log_writer_loop(), name="log-writer"),
            ]
            if CONFIG.STRATEGY == "momentum":
                tasks.append(
                    asyncio.create_task(self._strategy_loop(), name="strategy")
                )
            else:  # fair_value (default): passive gate + resting-order manager
                tasks.append(
                    asyncio.create_task(self._gate_loop(), name="gate")
                )
                tasks.append(
                    asyncio.create_task(self._order_fill_loop(), name="order-fills")
                )
                # Always runs: in shadow mode it logs without selling.
                tasks.append(asyncio.create_task(self._exit_loop(), name="exits"))
            try:
                # gather() propagates the first fatal exception (or
                # CancelledError on Ctrl+C); the finally block then tears
                # down whatever is still running.
                await asyncio.gather(*tasks)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------ market discovery

    async def _market_refresh_loop(self) -> None:
        """Re-scan the Gamma API every MARKET_REFRESH_SECONDS (15 min)."""
        while True:
            try:
                found = await find_btc_markets(self._http)
                # Drop anything we have no price feed for rather than let it
                # reach the gate — a market priced off the wrong asset would
                # show a huge phantom edge.
                self.markets = [m for m in found if m.get("asset") in self.feeds]
                log.info("Tracking %d markets (top %d traded):",
                         len(self.markets), CONFIG.MAX_MARKETS_TO_TRADE)
                for m in self.markets[: CONFIG.MAX_MARKETS_TO_TRADE]:
                    log.info("  · [%s] %s  (vol $%.0f, ends %s)",
                             m["asset"], m["question"][:60], m["volume"],
                             m["end_date"])
            except Exception as exc:
                # Discovery failure is not fatal — keep the previous list and
                # retry on the next cycle.
                log.warning("Market refresh failed: %s", exc)
            await asyncio.sleep(CONFIG.MARKET_REFRESH_SECONDS)

    # -------------------------------------------------------- strategy loop

    async def _strategy_loop(self) -> None:
        last_heartbeat = 0.0
        while True:
            await asyncio.sleep(CONFIG.STRATEGY_TICK_SECONDS)

            momentum = self.feed.momentum_pct()

            # Periodic status line so you can see the bot is alive and warm.
            now = time.monotonic()
            if now - last_heartbeat >= HEARTBEAT_SECONDS:
                last_heartbeat = now
                if self.feed.latest_price is not None:
                    log.info(
                        "BTC $%s | %.0fs momentum %s | %d markets tracked",
                        f"{self.feed.latest_price:,.2f}",
                        CONFIG.MOMENTUM_WINDOW_SECONDS,
                        f"{momentum:+.4%}" if momentum is not None else "warming up",
                        len(self.markets),
                    )

            if momentum is None or not self.markets:
                continue
            # Cheap pre-filter: don't hit the order-book API at all unless the
            # momentum threshold is met. The strategy re-checks everything.
            if abs(momentum) < CONFIG.MIN_MOMENTUM_PCT:
                continue

            for market in self.markets[: CONFIG.MAX_MARKETS_TO_TRADE]:
                cid = market["condition_id"]

                # Per-market cooldown so one sustained move doesn't fire a
                # trade on every tick.
                last = self._last_trade_at.get(cid)
                if last is not None and (now - last) < CONFIG.TRADE_COOLDOWN_SECONDS:
                    continue

                try:
                    # Fetch order books for this market's outcome tokens —
                    # public endpoint, identical in paper and live mode.
                    books: dict[str, dict] = {}
                    for token_id in market["token_ids"]:
                        book = await fetch_order_book(self._http, token_id)
                        if book:
                            books[token_id] = book

                    signal = self.strategy.evaluate(momentum, market, books)
                    if signal is None:
                        continue

                    placed = await self.trader.execute(signal, self.feed.latest_price)
                    if placed:
                        self._last_trade_at[cid] = time.monotonic()
                        self.db.print_summary()
                except Exception as exc:
                    log.warning(
                        "Strategy tick failed for '%s…': %s",
                        market["question"][:50], exc,
                    )


    # ------------------------------------------------- fair-value gate loop

    async def _gate_loop(self) -> None:
        """
        Passive-limit decision gate (STRATEGY="fair_value"): every cycle,
        build the input snapshot for each tracked market, run the
        deterministic gate, log the decision (abstains included), and post
        the resting order when — and only when — the gate says so.
        """
        last_heartbeat = 0.0
        while True:
            await asyncio.sleep(CONFIG.GATE_CHECK_SECONDS)

            now_mono = time.monotonic()
            if now_mono - last_heartbeat >= HEARTBEAT_SECONDS:
                last_heartbeat = now_mono
                parts = []
                for asset, feed in self.feeds.items():
                    sigma, conf = feed.sigma_per_sqrt_second()
                    price = (
                        f"${feed.latest_price:,.2f}"
                        if feed.latest_price is not None else "--"
                    )
                    parts.append(
                        f"{asset[:3].upper()} {price} "
                        f"({f'{sigma:.1e}' if sigma else 'warming'}/{conf})"
                    )
                log.info(
                    "%s | %d markets | %d resting orders",
                    " | ".join(parts),
                    len(self.markets),
                    len(self.db.get_open_orders()),
                )

            # Portfolio state is identical for every market in one tick, so
            # read it ONCE. Previously each market re-read it, which measured
            # as 49% of the tick's DB time — and portfolio_summary() scans the
            # positions table, so that waste grows with the run.
            ctx = self._tick_context()
            for market in self.markets[: CONFIG.MAX_MARKETS_TO_TRADE]:
                try:
                    await self._run_gate_for_market(market, ctx)
                except Exception as exc:
                    log.warning(
                        "Gate failed for '%s…': %s", market["question"][:50], exc
                    )

    def _tick_context(self) -> dict:
        """Portfolio state shared by every market evaluated in one gate tick."""
        summary = self.db.portfolio_summary()
        pnl_today = self.db.pnl_today()
        # EXPOSURE-AWARE DAILY HALT.
        #
        # Halting on realized PnL alone lets the account drift past the limit,
        # because money in open positions is not realized yet: with 3 open
        # positions at ~$2 the true loss could reach the limit + $6 before the
        # halt notices. Counting open cost as already-lost makes the limit a
        # hard ceiling instead of a soft one — which is what makes raising
        # MAX_TRADES_PER_DAY safe rather than merely cheap.
        #
        # Cost: it halts earlier while positions are open. That is the
        # intended direction.
        # A resting order is committed money too. It is not in `positions`
        # until it fills, so counting only filled positions leaves a hole for
        # anything posted but not yet filled.
        resting = self.db.get_open_orders()
        resting_cost = sum(float(o["size_usd"] or 0.0) for o in resting)
        open_at_risk = float(summary["open_positions_cost"]) + resting_cost
        ctx = {
            "bankroll_usdc": summary["balance"],
            "open_position_count":
                int(summary["open_positions_count"]) + len(resting),
            "trades_today": self.db.orders_created_today(),
            "pnl_today_usdc": pnl_today,
            "open_at_risk_usdc": open_at_risk,
        }
        self._recompute_halt(ctx)
        return ctx

    @staticmethod
    def _recompute_halt(ctx: dict) -> None:
        worst = ctx["pnl_today_usdc"] - ctx["open_at_risk_usdc"]
        ctx["worst_case_today_usdc"] = worst
        ctx["daily_loss_halt_active"] = worst <= -CONFIG.DAILY_LOSS_LIMIT_USD

    def _commit_to_context(self, ctx: Optional[dict], size_usdc: float) -> None:
        """
        Fold an order we just posted into this tick's shared context.

        The context is read once per tick for speed, and the markets in a tick
        are evaluated one after another against it. Without this, every market
        in the tick sees the portfolio as it was BEFORE any of them traded.

        This bug is worth describing because it is easy to write and hard to
        notice. Reading the portfolio once per tick is a sensible optimisation
        — the state really is identical for every market in the tick. But if
        an order is then placed partway through, the markets evaluated after
        it are judged against a portfolio that no longer exists.

        The symptom is that several orders leave in the same instant, each
        individually within the limits, and collectively past them. Both the
        daily loss halt and the concurrent-position cap can be breached this
        way, and neither logs anything unusual while it happens.

        Counting the order as both an open position and money at risk is the
        conservative reading: a resting order either fills (becoming exactly
        that) or is cancelled, which the next tick's fresh read picks up.
        """
        if ctx is None:
            return
        ctx["trades_today"] = int(ctx.get("trades_today", 0)) + 1
        ctx["open_position_count"] = int(ctx.get("open_position_count", 0)) + 1
        ctx["open_at_risk_usdc"] = (
            float(ctx.get("open_at_risk_usdc", 0.0)) + float(size_usdc or 0.0)
        )
        self._recompute_halt(ctx)

    async def _run_gate_for_market(self, market: dict, ctx: Optional[dict] = None) -> None:
        cid = market["condition_id"]
        # One resting order per market at a time.
        if self.db.has_open_order(cid):
            return
        # One position per market, entered once. Without this, an exit frees
        # both the order slot and a MAX_CONCURRENT_POSITIONS slot, and the
        # gate re-buys the market it just sold on the next 15s tick.
        if self.db.has_traded_market(cid):
            return

        snapshot = await self._build_snapshot(market, ctx)
        if snapshot is None:
            return
        decision = evaluate_gate(snapshot)
        # Spec §9: every decision is logged with its full input, abstains
        # included. Queued rather than written here — the disk write and its
        # lock must not sit between the signal and the order submission below.
        self._queue_decision(market["question"], decision, snapshot)

        if decision.action == "post_limit":
            log.info("Gate: %s", decision.reasoning)
            feed = self._feed_for(market)
            order_id = await self.trader.place_limit(
                decision, market, feed.latest_price if feed else None
            )
            # Only on success: a failed post commits nothing, and charging the
            # tick for it would halt trading on an error that cost nothing.
            if order_id is not None:
                self._commit_to_context(ctx, decision.size_usdc)
        elif decision.action == "cancel_open_orders":
            await self.trader.cancel_market_orders(cid, decision.constraint_tripped)

    def _queue_decision(self, market_question: str, decision, snapshot: dict) -> None:
        """
        Hand a decision to the writer. Non-blocking: a full queue drops the
        row and counts it rather than stalling a trading tick. Serialising
        JSON here (not in the writer) keeps the snapshot from mutating
        underneath us.
        """
        try:
            self._log_q.put_nowait((
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                market_question, decision.action, decision.side,
                decision.limit_price, decision.size_shares, decision.edge_cents,
                decision.reasoning, decision.constraint_tripped,
                json.dumps(snapshot, default=str),
            ))
        except asyncio.QueueFull:
            self._log_dropped += 1
            if self._log_dropped % 100 == 1:
                log.warning("decision log queue full — %d rows dropped",
                            self._log_dropped)

    async def _log_writer_loop(self) -> None:
        """
        Drain the queue into SQLite in batches.

        Trade-off, stated explicitly: decisions become durable up to ~2s
        late, and at most one unflushed batch is lost on a hard kill. That
        is acceptable for a paper run and should be revisited before any
        live deployment.
        """
        BATCH, FLUSH_S = 200, 2.0
        while True:
            batch = [await self._log_q.get()]
            deadline = time.monotonic() + FLUSH_S
            while len(batch) < BATCH:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    batch.append(await asyncio.wait_for(
                        self._log_q.get(), timeout=remaining))
                except asyncio.TimeoutError:
                    break
            try:
                await asyncio.to_thread(self.db.log_decisions_batch, batch)
            except Exception as exc:
                log.warning("decision log write failed (%d rows): %s",
                            len(batch), exc)

    def _feed_for(self, market: dict) -> Optional[PriceFeed]:
        """
        The price feed for this market's asset, or None if we have none.
        None means SKIP — never fall back to another asset's feed.
        """
        return self.feeds.get(market.get("asset"))

    async def _build_snapshot(self, market: dict,
                              ctx: Optional[dict] = None) -> Optional[dict]:
        """
        Assemble the gate's input JSON. Every field is authoritative.

        `ctx` carries the portfolio state shared across one tick (see
        _tick_context). It is optional so direct callers and tests can omit
        it and get a freshly-read context.
        """
        if ctx is None:
            ctx = self._tick_context()
        feed = self._feed_for(market)
        if feed is None:
            return None
        bounds = window_bounds(market)
        if bounds is None:
            return None
        win_start, win_end, win_minutes = bounds
        now = datetime.now(timezone.utc)
        total = (win_end - win_start).total_seconds()
        elapsed = (now - win_start).total_seconds()
        if total <= 0 or elapsed < 0 or now >= win_end:
            return None

        # Map outcome labels to tokens (Up/Down markets are labelled exactly
        # that; Yes/No phrasings map the same way).
        up_idx = down_idx = None
        for i, outcome in enumerate(market["outcomes"]):
            label = outcome.strip().lower()
            if label in UP_OUTCOMES:
                up_idx = i
            elif label in DOWN_OUTCOMES:
                down_idx = i
        if up_idx is None or down_idx is None:
            return None

        # Reference open of the window's Binance candle (cached per market).
        candle_open = self._candle_open_cache.get(cid := market["condition_id"])
        if candle_open is None:
            candle_open = await fetch_candle_open(self._http, win_start, feed.symbol)
            if candle_open is None:
                return None
            self._candle_open_cache[cid] = candle_open
            if len(self._candle_open_cache) > 200:  # bounded cache
                self._candle_open_cache.pop(next(iter(self._candle_open_cache)))

        spot = feed.latest_price
        feed_age = feed.feed_age_ms()
        if spot is None or feed_age is None:
            return None
        sigma, sigma_conf = feed.sigma_per_sqrt_second()

        # Concurrent: sequential fetches made the first book stale by the
        # round-trip of the second before the gate ever compared them.
        up_book, down_book = await asyncio.gather(
            fetch_order_book(self._http, market["token_ids"][up_idx]),
            fetch_order_book(self._http, market["token_ids"][down_idx]),
        )
        tob_up = top_of_book(up_book) if up_book else {}
        tob_down = top_of_book(down_book) if down_book else {}
        bid_up, ask_up = tob_up.get("bid"), tob_up.get("ask")
        bid_down, ask_down = tob_down.get("bid"), tob_down.get("ask")
        spread_cents = (
            round((ask_up - bid_up) * 100.0, 2)
            if bid_up is not None and ask_up is not None
            else None
        )

        seconds_remaining = (win_end - now).total_seconds()
        fv = (
            fair_value_up(spot, candle_open, sigma, seconds_remaining)
            if sigma is not None
            else None
        )

        # Backward-looking vol is wrong through scheduled macro releases.
        event_in_window = any(
            now <= ev <= win_end
            for ev in (
                parse_end_date(t + ":00Z") for t in CONFIG.MACRO_EVENT_TIMES_UTC
            )
            if ev is not None
        )

        return {
            "market_id": cid,
            "asset": market["asset"],
            "symbol": feed.symbol,
            "timeframe_minutes": win_minutes,
            "seconds_elapsed": round(elapsed, 1),
            "seconds_remaining": round(seconds_remaining, 1),
            "window_fraction_elapsed": round(elapsed / total, 4),
            "candle_open": candle_open,
            "spot_now": spot,
            "spot_feed_age_ms": round(feed_age, 1),
            "spot_feed_max_age_ms": round(feed.max_age_ms(), 1),
            "sigma_estimate": sigma,
            "sigma_source_bucket": f"realized_{int(CONFIG.SIGMA_LOOKBACK_SECONDS)}s",
            "sigma_confidence": sigma_conf,
            "fair_value_up": fv,
            # Spot top-of-book and the exchange's own timestamp. Recorded so
            # feed latency and spot-vs-book divergence can be MEASURED later;
            # nothing in the gate reads these fields.
            "spot_bid": feed.spot_bid,
            "spot_ask": feed.spot_ask,
            "spot_bid_size": feed.spot_bid_size,
            "spot_ask_size": feed.spot_ask_size,
            "spot_exch_time": feed.exch_time,
            "spot_feed_latency_ms": (round(feed.feed_latency_ms, 1)
                                     if feed.feed_latency_ms is not None else None),
            "book": {
                "best_bid_up": bid_up,
                "best_ask_up": ask_up,
                "best_bid_down": bid_down,
                "best_ask_down": ask_down,
                # Depth at the touch — without this, no log can say whether a
                # price was tradeable at this bot's size.
                "pm_bid_sz": tob_up.get("bid_size"),
                "pm_ask_sz": tob_up.get("ask_size"),
                "pm_bid_sz_down": tob_down.get("bid_size"),
                "pm_ask_sz_down": tob_down.get("ask_size"),
                "spread_cents": spread_cents,
                "mid_up": (bid_up + ask_up) / 2.0
                if bid_up is not None and ask_up is not None
                else None,
            },
            "up_token_id": market["token_ids"][up_idx],
            "down_token_id": market["token_ids"][down_idx],
            "up_index": up_idx,
            "down_index": down_idx,
            "bankroll_usdc": ctx["bankroll_usdc"],
            "open_position_count": ctx["open_position_count"],
            "trades_today": ctx["trades_today"],
            "pnl_today_usdc": ctx["pnl_today_usdc"],
            "open_at_risk_usdc": ctx["open_at_risk_usdc"],
            "worst_case_today_usdc": ctx["worst_case_today_usdc"],
            "scheduled_event_in_window": event_in_window,
            "daily_loss_halt_active": ctx["daily_loss_halt_active"],
            "max_trades_per_day": CONFIG.MAX_TRADES_PER_DAY,
            "max_concurrent_positions": CONFIG.MAX_CONCURRENT_POSITIONS,
            "min_edge_cents": CONFIG.MIN_EDGE_CENTS,
        }

    # -------------------------------------------- resting-order fill loop

    async def _order_fill_loop(self) -> None:
        """
        Manage resting paper orders: simulate fills when the market trades
        through our price, and cancel orders whose window is nearly over
        (spec §3.9) or already expired.

        Fill model: our bid at P is deemed filled when the best ask drops
        to <= P — i.e. sellers came down through our level. This is a proxy
        (a faithful simulator would watch the trade tape) and is, if
        anything, optimistic about queue position; treat paper fills as an
        upper bound on real fill quality.
        """
        while True:
            await asyncio.sleep(CONFIG.FILL_CHECK_SECONDS)
            now = datetime.now(timezone.utc)
            for o in self.db.get_open_orders():
                if not o["is_simulated"]:
                    continue  # live orders are managed on the exchange
                try:
                    end = parse_end_date(o["end_date"])
                    if end is not None:
                        if now >= end:
                            self.db.cancel_order(o["id"], "window expired unfilled")
                            continue
                        bounds = window_bounds(
                            {"end_date": o["end_date"],
                             "question": o["market_question"]}
                        )
                        if bounds is not None:
                            w_start, w_end, _ = bounds
                            total = (w_end - w_start).total_seconds()
                            frac = (now - w_start).total_seconds() / total if total > 0 else 1.0
                            if frac > CONFIG.MAX_WINDOW_FRACTION:
                                self.db.cancel_order(
                                    o["id"], "9: final moments of the window"
                                )
                                continue

                    book = await fetch_order_book(self._http, o["token_id"])
                    if not book:
                        continue
                    _, best_ask = best_levels(book)
                    if best_ask is not None and best_ask <= o["limit_price"]:
                        order_feed = self.feeds.get(o.get("asset"))
                        filled = self.db.fill_order(
                            o["id"],
                            order_feed.latest_price if order_feed else None,
                        )
                        if filled:
                            print(
                                f"[PAPER FILL] BUY {filled['shares']:.0f} "
                                f"'{filled['outcome']}' @ ${filled['limit_price']:.2f} "
                                f"(${filled['size_usd']:.2f}) | "
                                f"{filled['market_question'][:60]}"
                            )
                            self.db.print_summary()
                except Exception as exc:
                    log.warning("Fill check failed for order %s: %s", o["id"], exc)

    # -------------------------------------------------------------- exit loop

    async def _exit_loop(self) -> None:
        """
        Evaluate every open position against exit_rules.decide_exit() each
        tick and sell when it says EXIT.

        Runs at CONFIG.FILL_CHECK_SECONDS (5s) — deliberately reusing the
        existing cadence rather than adding a knob. Every decision, HOLD
        included, is logged to the `decisions` table so the rule can be
        evaluated offline later.

        Fill model caveat (paper): an exit is assumed to fill in full at the
        current best bid. Real taker sells walk the book, so paper exit
        proceeds are an upper bound — treat exit-rule PnL measured here as
        optimistic, and check it against logged top-of-book size.
        """
        cfg = ExitConfig()
        while True:
            await asyncio.sleep(CONFIG.FILL_CHECK_SECONDS)
            try:
                for position in self.db.get_open_positions():
                    await self._evaluate_exit(position, cfg)
            except Exception as exc:
                log.warning("Exit loop tick failed: %s", exc)

    async def _evaluate_exit(self, position: dict, cfg: ExitConfig) -> None:
        # Route to the position's OWN asset feed. A position whose asset we
        # no longer track is left to settle rather than marked with the
        # wrong asset's spot.
        feed = self.feeds.get(position.get("asset"))
        if feed is None:
            return
        bounds = window_bounds(
            {"end_date": position["end_date"],
             "question": position["market_question"]}
        )
        if bounds is None:
            return
        win_start, win_end, _ = bounds
        seconds_left = (win_end - datetime.now(timezone.utc)).total_seconds()

        # The window's opening price IS the strike: resolution is UP if the
        # window closes >= its open.
        strike = self._candle_open_cache.get(position["condition_id"])
        if strike is None:
            strike = await fetch_candle_open(self._http, win_start, feed.symbol)
            if strike is None:
                return
            self._candle_open_cache[position["condition_id"]] = strike

        book = await fetch_order_book(self._http, position["token_id"])
        bid, bid_size = best_bid_with_size(book) if book else (None, 0.0)
        sigma, _conf = feed.sigma_per_sqrt_second()

        decision = decide_exit(
            side=position["outcome"],
            entry_price=float(position["entry_price"]),
            spot=feed.latest_price,
            strike=strike,
            sigma_per_sqrt_second=sigma,
            seconds_left=seconds_left,
            best_bid=bid,
            best_bid_size=bid_size,
            entry_fair_value=self._entry_fair_value(position),
            shares=float(position["shares"]),
            cfg=cfg,
        )

        # Log every evaluation, HOLD included — this is the record that makes
        # the rule testable offline against hold-to-resolution. Queued for
        # the same reason as the gate: this is the HIGHEST-volume writer
        # (~9,400 rows/day vs ~1,040 abstains), so it dominates lock
        # contention on the shared connection.
        self._queue_decision(
            position["market_question"],
            _ExitDecisionRow(decision, position, bid, bid_size),
            {
                "position_id": position["id"],
                "asset": position.get("asset"),
                "side": position["outcome"],
                "entry_price": position["entry_price"],
                "spot": feed.latest_price,
                "spot_bid": feed.spot_bid,
                "spot_ask": feed.spot_ask,
                "spot_feed_latency_ms": (round(feed.feed_latency_ms, 1)
                                         if feed.feed_latency_ms is not None else None),
                "strike": strike,
                "sigma_per_sqrt_second": sigma,
                "seconds_left": round(seconds_left, 1),
                "best_bid": bid,
                "best_bid_size": bid_size,
                "fair_value": decision.fair_value,
                "net_bid": decision.net_bid,
                "edge": decision.edge,
            },
        )

        if decision.action is Action.EXIT and bid is not None:
            if not CONFIG.EXITS_ENABLED:
                # Shadow mode: record what we would have done, sell nothing.
                log.info(
                    "[SHADOW EXIT] would sell %.0f '%s' @ $%.3f — %s",
                    position["shares"], position["outcome"], bid, decision.reason,
                )
                return
            if await self.trader.exit_position(
                position, bid, decision.reason, feed.latest_price
            ):
                self.db.print_summary()

    def _entry_fair_value(self, position: dict) -> Optional[float]:
        """
        Fair value recorded by the entry gate for this market, used as the
        broken-thesis reference point (see exit_rules behaviour change 4).
        Returns None if the entry decision can't be found, in which case
        decide_exit falls back to entry_price.

        Cached: this is fixed for the life of a position, but the exit loop
        asks for it every 5 seconds per open position — a table scan of
        `decisions` (the largest table) for a value that cannot change.
        """
        pid = position.get("id")
        if pid in self._entry_fv_cache:
            return self._entry_fv_cache[pid]
        value = self._lookup_entry_fair_value(position)
        if pid is not None:
            self._entry_fv_cache[pid] = value
            if len(self._entry_fv_cache) > 500:      # bounded
                self._entry_fv_cache.pop(next(iter(self._entry_fv_cache)))
        return value

    def _lookup_entry_fair_value(self, position: dict) -> Optional[float]:
        try:
            with self.db._lock:
                row = self.db._conn.execute(
                    """
                    SELECT snapshot_json FROM decisions
                    WHERE market_question = ? AND action = 'post_limit'
                    ORDER BY id DESC LIMIT 1
                    """,
                    (position["market_question"],),
                ).fetchone()
            if row is None:
                return None
            snap = json.loads(row["snapshot_json"])
            fv_up = snap.get("fair_value_up")
            if fv_up is None:
                return None
            side = str(position["outcome"]).strip().upper()
            return fv_up if side in ("UP", "YES") else 1.0 - fv_up
        except Exception:
            return None

    # ------------------------------------------------------- settlement loop

    async def _settlement_loop(self) -> None:
        """
        Close the trade lifecycle: periodically check open positions whose
        market has expired, look up the resolution on the Gamma API, and
        settle them — crediting winning payouts back to the paper balance.
        """
        while True:
            await asyncio.sleep(CONFIG.SETTLEMENT_CHECK_SECONDS)
            try:
                if await self._settle_due_positions():
                    self.db.print_summary()
            except Exception as exc:
                log.warning("Settlement check failed: %s", exc)

    async def _score_exited_positions(self) -> bool:
        """
        Back-fill what an early-exited position WOULD have earned if held.

        Selling ends our exposure but not the market — it still resolves, so
        the counterfactual stays observable. Without this, turning real exits
        on would silently destroy the only measurement that says whether the
        exit rule is any good.
        """
        now = datetime.now(timezone.utc)
        scored = False
        for p in self.db.get_exited_awaiting_resolution():
            end = parse_end_date(p.get("end_date"))
            if end is not None and now < end:
                continue                       # window still running
            res = await fetch_resolution(self._http, p["condition_id"])
            if res is None or not res["closed"]:
                continue
            prices = res["outcome_prices"]
            idx = int(p["outcome_index"])
            if not prices or idx >= len(prices) or max(prices) < 0.99:
                continue
            r = self.db.record_hold_counterfactual(p["id"], prices[idx])
            if r:
                verdict = "SELLING was right" if r["delta"] > 0 else "holding was right"
                log.info(
                    "[EXIT SCORED] %s '%s' | sold %+.2f vs hold %+.2f -> %s",
                    r["market_question"][:45], r["outcome"],
                    r["exit_pnl"], r["hold_pnl"], verdict,
                )
                scored = True
        return scored

    async def _settle_due_positions(self) -> bool:
        now = datetime.now(timezone.utc)
        await self._score_exited_positions()
        due: list[dict] = []
        for p in self.db.get_open_positions():
            end = parse_end_date(p.get("end_date"))
            # No parseable end date -> check anyway; the market may be closed.
            if end is None or end <= now:
                due.append(p)
        if not due:
            return False

        # One resolution lookup per distinct market, not per position.
        by_condition: dict[str, list[dict]] = {}
        for p in due:
            by_condition.setdefault(p["condition_id"], []).append(p)

        settled_any = False
        grace = timedelta(hours=CONFIG.SETTLEMENT_GRACE_HOURS)
        for cid, positions in by_condition.items():
            res = await fetch_resolution(self._http, cid)
            if res is None or not res["closed"]:
                continue  # not resolved yet — retry next cycle
            prices = res["outcome_prices"]

            # Settle when the oracle printed a clear 0/1 winner. If prices
            # linger in between (rare 50/50 pushes), wait out the grace
            # period, then settle at whatever the resolved prices are.
            clear_winner = bool(prices) and max(prices) >= 0.99
            end = parse_end_date(positions[0].get("end_date"))
            grace_passed = end is not None and now >= end + grace
            if not clear_winner and not grace_passed:
                continue

            for p in positions:
                idx = int(p["outcome_index"])
                if idx >= len(prices):
                    log.warning(
                        "Cannot settle position %s: outcome index %d out of "
                        "range for resolved prices %s", p["id"], idx, prices,
                    )
                    continue
                result = self.db.settle_position(p["id"], prices[idx])
                tag = "SETTLED" if result["is_simulated"] else "SETTLED (live, on-chain payout)"
                log.info(
                    "[%s] %s '%s' -> %s | payout $%.2f | PnL %+.2f",
                    tag,
                    result["market_question"][:55],
                    result["outcome"],
                    result["status"],
                    result["payout_usd"],
                    result["pnl_usd"],
                )
                settled_any = True
        return settled_any


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)-14s | %(message)s",
        datefmt="%H:%M:%S",
    )
    # Quiet the chatty websocket keepalive logs.
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    bot = Bot()
    try:
        # Ctrl+C raises KeyboardInterrupt out of asyncio.run() on all
        # platforms (loop.add_signal_handler is not available on Windows);
        # asyncio.run() cancels the running tasks, which triggers the
        # cleanup `finally` block inside Bot.run().
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        print("\nCtrl+C received — shutting down gracefully…")
    finally:
        bot.db.print_summary()
        bot.db.close()
        print("Goodbye.")


if __name__ == "__main__":
    main()
