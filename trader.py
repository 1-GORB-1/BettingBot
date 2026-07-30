"""
trader.py — Execution engine. The ONLY module that branches on DRY_RUN.

    DRY_RUN=True  -> simulate the fill, debit the virtual USDC balance in
                     SQLite, print [MOCK ORDER EXECUTED].
    DRY_RUN=False -> fetch the market's fee rate, build an EIP-712 order,
                     sign it locally with POLYGON_PRIVATE_KEY via
                     py-clob-client, and POST it to Polymarket's CLOB.

Both paths receive the identical Signal object from strategy.py and log to
the same trades table, so paper results are directly comparable to live.

py-clob-client is imported lazily inside the live path, so paper trading
works without it installed.
"""

import asyncio
import logging
import math
from typing import Any, Optional

from config import CONFIG
from db import Database
from strategy import Signal

log = logging.getLogger("trader")


class Trader:
    def __init__(self, db: Database):
        self.db = db
        self._clob = None  # lazily-built ClobClient, live mode only

    # ------------------------------------------------------------ entry point

    async def execute(self, signal: Signal, btc_price: Optional[float]) -> bool:
        """
        Route a strategy signal to the mock or live execution path.
        Returns True if an order was placed (or simulated) successfully.
        """
        log.info("Signal: %s", signal.reason)
        try:
            if CONFIG.DRY_RUN:
                return self._execute_mock(signal, btc_price)
            # py-clob-client is synchronous (requests-based); run it in a
            # worker thread so the event loop and price feed never block.
            return await asyncio.to_thread(self._execute_live, signal, btc_price)
        except Exception as exc:
            log.error("Order execution failed: %s", exc)
            return False

    # ------------------------------------------------------------- mock path

    def _execute_mock(self, signal: Signal, btc_price: Optional[float]) -> bool:
        balance = self.db.get_balance()
        if signal.size_usd > balance:
            log.warning(
                "Insufficient mock balance ($%.2f) for $%.2f order — skipping",
                balance, signal.size_usd,
            )
            return False

        # Assume a full fill at the best ask. A more faithful simulator would
        # walk the book levels and model partial fills/slippage.
        new_balance = self.db.adjust_balance(-signal.size_usd)
        self.db.log_trade(
            market_question=signal.market["question"],
            outcome=signal.outcome,
            token_id=signal.token_id,
            side=signal.side,
            price=signal.price,
            amount_usd=signal.size_usd,
            btc_price=btc_price,
            is_simulated=True,
        )
        shares = signal.size_usd / signal.price
        # Open a position row — the settlement loop in main.py closes it when
        # the market resolves, crediting the payout back to the balance.
        self.db.open_position(
            condition_id=signal.market["condition_id"],
            market_question=signal.market["question"],
            outcome=signal.outcome,
            outcome_index=signal.outcome_index,
            token_id=signal.token_id,
            shares=shares,
            entry_price=signal.price,
            cost_usd=signal.size_usd,
            end_date=signal.market.get("end_date"),
            is_simulated=True,
        )
        btc_str = f"${btc_price:,.2f}" if btc_price is not None else "n/a"
        print(
            f"[MOCK ORDER EXECUTED] BUY {shares:.2f} '{signal.outcome}' shares "
            f"@ ${signal.price:.3f} (${signal.size_usd:.2f}) | "
            f"{signal.market['question'][:70]} | "
            f"BTC {btc_str} | balance ${new_balance:.2f}"
        )
        return True

    # -------------------------------------------------------------- exits

    async def exit_position(
        self,
        position: dict,
        bid: float,
        reason: str,
        btc_price: Optional[float],
    ) -> bool:
        """
        Close an open position by selling into the bid.

        This is a TAKER action — we cross to the bid to get out now, so the
        0.07*p*(1-p) per-share fee applies and is charged explicitly here
        rather than being buried in the price.

        Paper: fills immediately at `bid` (see the fill-model caveat in
        main._exit_loop). Live: submits a FOK sell so we never leave a
        half-exited position resting on the book.
        """
        shares = float(position["shares"])
        fee_usd = shares * 0.07 * bid * (1.0 - bid)
        try:
            if not CONFIG.DRY_RUN:
                await asyncio.to_thread(self._sell_live, position, bid)
            closed = self.db.exit_position(
                position["id"], bid, fee_usd, reason, btc_price
            )
            if closed is None:
                return False
            tag = "MOCK EXIT" if CONFIG.DRY_RUN else "LIVE EXIT"
            print(
                f"[{tag}] SELL {shares:.0f} '{closed['outcome']}' @ ${bid:.3f} "
                f"(net ${closed['payout_usd']:.2f}, fee ${fee_usd:.2f}) | "
                f"PnL {closed['pnl_usd']:+.2f} | {reason} | "
                f"{closed['market_question'][:50]}"
            )
            return True
        except Exception as exc:
            log.error("Exit failed for position %s: %s", position["id"], exc)
            return False

    def _sell_live(self, position: dict, bid: float) -> None:
        from py_clob_client.clob_types import OrderArgs, OrderType  # lazy import
        from py_clob_client.order_builder.constants import SELL

        client = self._clob_client()
        fee_bps = self._fetch_fee_rate_bps(client, position["condition_id"])
        try:
            tick = float(client.get_tick_size(position["token_id"]))
        except Exception:
            tick = 0.01
        # Snap DOWN so the sell stays marketable against the bid.
        price = round(math.floor(bid / tick) * tick, 4)
        order_args = OrderArgs(
            token_id=position["token_id"],
            price=price,
            size=float(position["shares"]),
            side=SELL,
            fee_rate_bps=fee_bps,
        )
        signed = client.create_order(order_args)
        resp = client.post_order(signed, OrderType.FOK)
        log.info("[LIVE SELL SUBMITTED] %s", resp)

    # ------------------------------------------------- passive limit orders

    async def place_limit(self, decision, market: dict, btc_price: Optional[float]) -> Optional[int]:
        """
        Post a passive limit order from a fair-value GateDecision.

        Paper mode: records a resting order in the DB; main.py's fill loop
        simulates the fill when the market trades through our price.
        Live mode: posts a GTC limit bid via the CLOB (maker, zero fee) and
        records it. Live fill/cancel tracking beyond posting is an extension
        point (needs the CLOB user websocket).
        Returns the local order id, or None on failure.
        """
        try:
            if not CONFIG.DRY_RUN:
                await asyncio.to_thread(self._post_live_limit, decision)
            order_id = self.db.create_order(
                condition_id=market["condition_id"],
                market_question=market["question"],
                outcome=decision.side,
                outcome_index=decision.outcome_index,
                token_id=decision.token_id,
                limit_price=decision.limit_price,
                shares=float(decision.size_shares),
                size_usd=decision.size_usdc,
                end_date=market.get("end_date"),
                is_simulated=CONFIG.DRY_RUN,
                asset=market.get("asset"),
            )
            tag = "MOCK LIMIT POSTED" if CONFIG.DRY_RUN else "LIVE LIMIT POSTED"
            print(
                f"[{tag}] BUY {decision.size_shares} '{decision.side}' @ "
                f"${decision.limit_price:.2f} (${decision.size_usdc:.2f}) | "
                f"edge {decision.edge_cents:.1f}c | {market['question'][:60]}"
            )
            return order_id
        except Exception as exc:
            log.error("Failed to post limit order: %s", exc)
            return None

    def _post_live_limit(self, decision) -> None:
        from py_clob_client.clob_types import OrderArgs, OrderType  # lazy import
        from py_clob_client.order_builder.constants import BUY

        client = self._clob_client()
        try:
            tick = float(client.get_tick_size(decision.token_id))
        except Exception:
            tick = 0.01
        # Snap DOWN to the tick so we never round up into the ask (§6: a
        # post that would cross the spread must not be adjusted upward).
        price = round(math.floor(decision.limit_price / tick) * tick, 4)
        order_args = OrderArgs(
            token_id=decision.token_id,
            price=price,
            size=float(decision.size_shares),
            side=BUY,
        )
        signed = client.create_order(order_args)
        resp = client.post_order(signed, OrderType.GTC)
        log.info("[LIVE LIMIT SUBMITTED] %s", resp)

    async def cancel_market_orders(self, condition_id: str, reason: str) -> int:
        """Cancel all resting orders for one market. Returns count cancelled."""
        cancelled = 0
        for o in self.db.get_open_orders():
            if o["condition_id"] != condition_id:
                continue
            if not CONFIG.DRY_RUN:
                try:
                    # Scoped live cancel needs the CLOB order id (extension
                    # point); cancel_all is the conservative fallback.
                    await asyncio.to_thread(self._clob_client().cancel_all)
                except Exception as exc:
                    log.error("Live cancel failed: %s", exc)
            self.db.cancel_order(o["id"], reason)
            cancelled += 1
        if cancelled:
            log.info("Cancelled %d order(s): %s", cancelled, reason)
        return cancelled

    # ------------------------------------------------------------- live path

    def _clob_client(self):
        """Build (once) an authenticated ClobClient that signs with our key."""
        if self._clob is None:
            from py_clob_client.client import ClobClient  # lazy import

            if not CONFIG.POLYGON_PRIVATE_KEY:
                raise RuntimeError(
                    "DRY_RUN=False but POLYGON_PRIVATE_KEY is not set in .env"
                )
            client = ClobClient(
                host=CONFIG.CLOB_API_URL,
                key=CONFIG.POLYGON_PRIVATE_KEY,
                chain_id=CONFIG.CHAIN_ID,
            )
            # Derive (or create) L2 API credentials from the private key —
            # needed for authenticated order endpoints.
            client.set_api_creds(client.create_or_derive_api_creds())
            self._clob = client
        return self._clob

    @staticmethod
    def _fetch_fee_rate_bps(client, condition_id: str) -> int:
        """
        Fetch the market's current taker fee (basis points) so the signed
        order matches what the exchange expects. Falls back to 0 (the current
        standard on Polymarket) if the field is missing.
        """
        try:
            market: Any = client.get_market(condition_id)
        except Exception as exc:
            log.warning("Could not fetch market fee rate (%s) — using 0 bps", exc)
            return 0
        if isinstance(market, dict):
            for key in ("taker_base_fee", "takerBaseFee", "fee_rate_bps", "feeRateBps"):
                value = market.get(key)
                if value is not None:
                    try:
                        return int(float(value))
                    except (TypeError, ValueError):
                        continue
        return 0

    def _execute_live(self, signal: Signal, btc_price: Optional[float]) -> bool:
        from py_clob_client.clob_types import OrderArgs, OrderType  # lazy import
        from py_clob_client.order_builder.constants import BUY

        client = self._clob_client()

        # 1) Current fee rate for this market (signed into the order).
        fee_bps = self._fetch_fee_rate_bps(client, signal.market["condition_id"])

        # 2) Snap the limit price to the market's tick size or the CLOB
        #    rejects the order (BTC markets use 0.01 or 0.001 ticks).
        try:
            tick = float(client.get_tick_size(signal.token_id))
        except Exception:
            tick = 0.01
        price = round(round(signal.price / tick) * tick, 4)

        # 3) Size is denominated in SHARES on the CLOB, not USD.
        shares = round(signal.size_usd / price, 2)

        # 4) Build + sign the EIP-712 order locally (the private key never
        #    leaves this process), then submit to the CLOB.
        order_args = OrderArgs(
            token_id=signal.token_id,
            price=price,
            size=shares,
            side=BUY,
            fee_rate_bps=fee_bps,
        )
        signed_order = client.create_order(order_args)
        resp = client.post_order(signed_order, OrderType.GTC)
        # TWEAK: use OrderType.FOK for fill-or-kill taker behaviour instead of
        # resting a GTC limit order.

        log.info("[LIVE ORDER SUBMITTED] %s", resp)

        self.db.log_trade(
            market_question=signal.market["question"],
            outcome=signal.outcome,
            token_id=signal.token_id,
            side=signal.side,
            price=price,
            amount_usd=signal.size_usd,
            btc_price=btc_price,
            is_simulated=False,
        )
        # Track the live position too so reports cover both modes. Settlement
        # marks its PnL for reporting only — the real payout arrives on-chain
        # when the winning tokens are redeemed, not in this database.
        self.db.open_position(
            condition_id=signal.market["condition_id"],
            market_question=signal.market["question"],
            outcome=signal.outcome,
            outcome_index=signal.outcome_index,
            token_id=signal.token_id,
            shares=shares,
            entry_price=price,
            cost_usd=signal.size_usd,
            end_date=signal.market.get("end_date"),
            is_simulated=False,
        )
        return True
