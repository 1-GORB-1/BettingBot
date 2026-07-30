"""
db.py — SQLite persistence for the paper-trading portfolio and trade log.

Uses only the stdlib sqlite3 module. A single Database instance is shared
across the app; access is serialised with a lock so it is safe to call from
asyncio callbacks and from worker threads (the live trader runs blocking
calls via asyncio.to_thread).

Tables
------
portfolio : single row holding the virtual USDC balance (authoritative only
            when DRY_RUN=True — in live mode your real balance lives on-chain).
trades    : append-only log of every fill, simulated or live.
positions : one row per position opened, settled in place when its market
            resolves (status OPEN -> WON / LOST / PUSH). Simulated positions
            credit their payout back to the virtual balance on settlement.
orders    : resting passive limit orders (fair-value gate). OPEN until
            filled (-> trade + position) or cancelled.
decisions : every gate decision including abstains, with the full input
            snapshot — the audit log the gate spec requires; calibration
            is computed from the fills this produces.
"""

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

from config import CONFIG


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(
        self,
        path: str = CONFIG.DB_PATH,
        starting_balance: float = CONFIG.STARTING_MOCK_BALANCE,
    ):
        self._lock = threading.Lock()
        # check_same_thread=False because the live trader thread also logs here;
        # the lock provides the actual serialisation.
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._starting_balance = starting_balance
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS portfolio (
                    id               INTEGER PRIMARY KEY CHECK (id = 1),
                    balance          REAL NOT NULL,
                    starting_balance REAL NOT NULL,
                    updated_at       TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trades (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp       TEXT NOT NULL,
                    market_question TEXT NOT NULL,
                    outcome         TEXT,
                    token_id        TEXT,
                    side            TEXT NOT NULL,     -- BUY / SELL
                    price           REAL NOT NULL,     -- share price in [0, 1]
                    amount_usd      REAL NOT NULL,
                    btc_price       REAL,              -- BTC spot at execution
                    is_simulated    INTEGER NOT NULL   -- 1 = paper, 0 = live
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS positions (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    opened_at       TEXT NOT NULL,
                    condition_id    TEXT NOT NULL,
                    market_question TEXT NOT NULL,
                    outcome         TEXT,
                    outcome_index   INTEGER NOT NULL,  -- index into outcomePrices
                    token_id        TEXT NOT NULL,
                    asset           TEXT,              -- bitcoin / ethereum / ...
                    shares          REAL NOT NULL,
                    entry_price     REAL NOT NULL,
                    cost_usd        REAL NOT NULL,
                    end_date        TEXT,              -- market expiry (ISO-8601)
                    status          TEXT NOT NULL DEFAULT 'OPEN',
                                                       -- OPEN / WON / LOST / PUSH
                    settled_at      TEXT,
                    resolved_price  REAL,              -- payout per share (0..1)
                    payout_usd      REAL,
                    pnl_usd         REAL,
                    is_simulated    INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at      TEXT NOT NULL,
                    condition_id    TEXT NOT NULL,
                    market_question TEXT NOT NULL,
                    outcome         TEXT,
                    outcome_index   INTEGER NOT NULL,
                    token_id        TEXT NOT NULL,
                    limit_price     REAL NOT NULL,
                    shares          REAL NOT NULL,
                    size_usd        REAL NOT NULL,
                    end_date        TEXT,
                    status          TEXT NOT NULL DEFAULT 'OPEN',
                                                -- OPEN / FILLED / CANCELLED
                    filled_at       TEXT,
                    cancel_reason   TEXT,
                    is_simulated    INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS decisions (
                    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp          TEXT NOT NULL,
                    market_question    TEXT NOT NULL,
                    action             TEXT NOT NULL,
                    side               TEXT,
                    limit_price        REAL,
                    size_shares        INTEGER,
                    edge_cents         REAL,
                    reasoning          TEXT,
                    constraint_tripped TEXT,
                    snapshot_json      TEXT
                )
                """
            )
            # Indexes. Without these the bot degrades badly on a long
            # unattended run: `decisions` grows ~9 rows/minute (~185k rows
            # over two weeks) and _entry_fair_value() scans it every 5s for
            # every open position.
            for stmt in (
                "CREATE INDEX IF NOT EXISTS ix_dec_q_action "
                "  ON decisions(market_question, action)",
                "CREATE INDEX IF NOT EXISTS ix_dec_ts ON decisions(timestamp)",
                "CREATE INDEX IF NOT EXISTS ix_pos_status ON positions(status)",
                "CREATE INDEX IF NOT EXISTS ix_pos_cond ON positions(condition_id)",
                "CREATE INDEX IF NOT EXISTS ix_pos_settled ON positions(settled_at)",
                "CREATE INDEX IF NOT EXISTS ix_ord_status_cond "
                "  ON orders(status, condition_id)",
                "CREATE INDEX IF NOT EXISTS ix_trades_ts ON trades(timestamp)",
            ):
                self._conn.execute(stmt)

            # Lightweight migration: `asset` was added when multi-asset
            # support landed. Databases created before that lack the column.
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(positions)")}
            if "asset" not in cols:
                self._conn.execute("ALTER TABLE positions ADD COLUMN asset TEXT")
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(orders)")}
            if "asset" not in cols:
                self._conn.execute("ALTER TABLE orders ADD COLUMN asset TEXT")

            # Counterfactual for positions closed early: what holding to
            # resolution WOULD have paid. Back-filled by the settlement loop
            # once the market resolves, so enabling real exits does not
            # destroy the hold-vs-sell comparison.
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(positions)")}
            if "hold_pnl_if_held" not in cols:
                self._conn.execute(
                    "ALTER TABLE positions ADD COLUMN hold_pnl_if_held REAL")

            # Seed the single portfolio row on first run only; subsequent runs
            # keep the existing balance so paper PnL persists across restarts.
            self._conn.execute(
                """
                INSERT OR IGNORE INTO portfolio (id, balance, starting_balance, updated_at)
                VALUES (1, ?, ?, ?)
                """,
                (self._starting_balance, self._starting_balance, _utcnow()),
            )

    # ------------------------------------------------------------------ trades

    def log_trade(
        self,
        *,
        market_question: str,
        side: str,
        price: float,
        amount_usd: float,
        btc_price: Optional[float],
        is_simulated: bool,
        outcome: Optional[str] = None,
        token_id: Optional[str] = None,
    ) -> int:
        """Append one trade to the log. Returns the row id."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO trades
                    (timestamp, market_question, outcome, token_id,
                     side, price, amount_usd, btc_price, is_simulated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _utcnow(),
                    market_question,
                    outcome,
                    token_id,
                    side,
                    price,
                    amount_usd,
                    btc_price,
                    1 if is_simulated else 0,
                ),
            )
            return int(cur.lastrowid)

    # ------------------------------------------------------------------ orders

    def create_order(
        self,
        *,
        condition_id: str,
        market_question: str,
        outcome: Optional[str],
        outcome_index: int,
        token_id: str,
        limit_price: float,
        shares: float,
        size_usd: float,
        end_date: Optional[str],
        is_simulated: bool,
        asset: Optional[str] = None,
    ) -> int:
        """Record a resting passive limit order. Returns the row id."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO orders
                    (created_at, condition_id, market_question, outcome,
                     outcome_index, token_id, asset, limit_price, shares,
                     size_usd, end_date, status, is_simulated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    _utcnow(), condition_id, market_question, outcome,
                    outcome_index, token_id, asset, limit_price, shares,
                    size_usd, end_date, 1 if is_simulated else 0,
                ),
            )
            return int(cur.lastrowid)

    def get_open_orders(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE status = 'OPEN' ORDER BY created_at"
            ).fetchall()
        return [dict(r) for r in rows]

    def has_open_order(self, condition_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM orders WHERE status = 'OPEN' AND condition_id = ? LIMIT 1",
                (condition_id,),
            ).fetchone()
        return row is not None

    def cancel_order(self, order_id: int, reason: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE orders SET status = 'CANCELLED', cancel_reason = ? "
                "WHERE id = ? AND status = 'OPEN'",
                (reason, order_id),
            )

    def fill_order(self, order_id: int, btc_price: Optional[float]) -> Optional[dict]:
        """
        Mark a resting simulated order as filled at its limit price:
        debit the balance, log the trade, and open the position — all in one
        transaction. Returns the order dict, or None if the balance can't
        cover it (the order is cancelled instead).
        """
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM orders WHERE id = ? AND status = 'OPEN'",
                (order_id,),
            ).fetchone()
            if row is None:
                return None
            o = dict(row)

            bal = self._conn.execute(
                "SELECT balance FROM portfolio WHERE id = 1"
            ).fetchone()
            if o["is_simulated"] and float(bal["balance"]) < o["size_usd"]:
                self._conn.execute(
                    "UPDATE orders SET status = 'CANCELLED', cancel_reason = ? WHERE id = ?",
                    ("insufficient balance at fill time", order_id),
                )
                return None

            now = _utcnow()
            self._conn.execute(
                "UPDATE orders SET status = 'FILLED', filled_at = ? WHERE id = ?",
                (now, order_id),
            )
            if o["is_simulated"]:
                self._conn.execute(
                    "UPDATE portfolio SET balance = ?, updated_at = ? WHERE id = 1",
                    (float(bal["balance"]) - o["size_usd"], now),
                )
            self._conn.execute(
                """
                INSERT INTO trades
                    (timestamp, market_question, outcome, token_id,
                     side, price, amount_usd, btc_price, is_simulated)
                VALUES (?, ?, ?, ?, 'BUY', ?, ?, ?, ?)
                """,
                (
                    now, o["market_question"], o["outcome"], o["token_id"],
                    o["limit_price"], o["size_usd"], btc_price, o["is_simulated"],
                ),
            )
            self._conn.execute(
                """
                INSERT INTO positions
                    (opened_at, condition_id, market_question, outcome,
                     outcome_index, token_id, asset, shares, entry_price,
                     cost_usd, end_date, status, is_simulated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    now, o["condition_id"], o["market_question"], o["outcome"],
                    o["outcome_index"], o["token_id"], o["asset"], o["shares"],
                    o["limit_price"], o["size_usd"], o["end_date"],
                    o["is_simulated"],
                ),
            )
            return o

    # --------------------------------------------------------------- decisions

    def log_decision(self, market_question: str, decision, snapshot_json: str) -> None:
        """Log one gate decision (including abstains) with its full input."""
        self.log_decisions_batch([
            (_utcnow(), market_question, decision.action, decision.side,
             decision.limit_price, decision.size_shares, decision.edge_cents,
             decision.reasoning, decision.constraint_tripped, snapshot_json)
        ])

    def log_decisions_batch(self, rows: list[tuple]) -> None:
        """
        Insert many decision rows in one transaction.

        Called by the background writer in main.py so the disk write and the
        lock never sit between a signal and an order submission.
        """
        if not rows:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT INTO decisions
                    (timestamp, market_question, action, side, limit_price,
                     size_shares, edge_cents, reasoning, constraint_tripped,
                     snapshot_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def prune_decisions(self, keep_days: int = 30) -> int:
        """
        Drop routine abstain rows older than `keep_days`. Abstains are ~87%
        of volume and carry no calibration value once their market has
        settled; post_limit and exit rows are never touched. Returns rows
        deleted. Not called automatically — run it if disk becomes a concern.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM decisions WHERE action IN ('abstain','exit_hold') "
                "AND timestamp < ?", (cutoff,))
            return cur.rowcount

    # ---------------------------------------------------------- gate inputs

    def orders_created_today(self) -> int:
        """Orders posted today (UTC) — the gate's trades_today input."""
        today = _utcnow()[:10]
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM orders WHERE substr(created_at, 1, 10) = ?",
                (today,),
            ).fetchone()
        return int(row["n"])

    def pnl_today(self) -> float:
        """Realized PnL from positions settled today (UTC), simulated only."""
        today = _utcnow()[:10]
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COALESCE(SUM(pnl_usd), 0) AS pnl FROM positions
                WHERE status != 'OPEN' AND is_simulated = 1
                  AND substr(settled_at, 1, 10) = ?
                """,
                (today,),
            ).fetchone()
        return float(row["pnl"])

    # An early exit still has a real market outcome: `hold_pnl_if_held` is
    # what the position WOULD have paid at resolution, and the market resolves
    # whether or not we were still holding. A win pays out more than it cost,
    # a loss pays nothing, so the sign of that number is the outcome. Exactly
    # zero is indeterminate (a PUSH refund, or a win bought at 1.00) and is
    # excluded rather than guessed at.
    #
    # Excluding these was not merely slow, it was biased: the exit rule sells
    # a particular kind of position, so "held to the end" is a sample the rule
    # selected, not a sample of what the gate decided to buy.
    _OUTCOME_SQL = """
        CASE WHEN status = 'WON'  THEN 1
             WHEN status = 'LOST' THEN 0
             WHEN status = 'EXITED' AND hold_pnl_if_held > 0 THEN 1
             WHEN status = 'EXITED' AND hold_pnl_if_held < 0 THEN 0
        END
    """

    def calibration_buckets(self, include_exits: bool = True) -> list[dict]:
        """
        Calibration by entry-price bucket (5-cent bands) over simulated
        positions whose market has resolved — the spec's primary evaluation
        metric. Buying at 0.60 and winning 60% of the time is zero edge; the
        win rate must beat the average price paid.

        `include_exits` scores early exits on their recorded counterfactual.
        Pass False for the old held-to-the-end-only view, which is the same
        measurement on a sample the exit rule chose.
        """
        where = ("status IN ('WON', 'LOST', 'EXITED')" if include_exits
                 else "status IN ('WON', 'LOST')")
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT CAST(MIN(entry_price * 20, 19) AS INTEGER) AS bucket,
                       COUNT(*)                                    AS n,
                       AVG(entry_price)                            AS avg_price,
                       SUM(outcome_won)                            AS wins,
                       SUM(CASE WHEN status = 'EXITED' THEN 1 ELSE 0 END) AS from_exits
                FROM (SELECT entry_price, status, {self._OUTCOME_SQL} AS outcome_won
                      FROM positions
                      WHERE {where} AND is_simulated = 1)
                WHERE outcome_won IS NOT NULL
                GROUP BY bucket
                ORDER BY bucket
                """
            ).fetchall()
        out = []
        for r in rows:
            n = int(r["n"])
            out.append(
                {
                    "band": f"{r['bucket'] * 5}-{r['bucket'] * 5 + 5}c",
                    "n": n,
                    "avg_price": float(r["avg_price"]),
                    "win_rate": int(r["wins"]) / n if n else 0.0,
                    "from_exits": int(r["from_exits"]),
                }
            )
        return out

    # --------------------------------------------------------------- positions

    def open_position(
        self,
        *,
        condition_id: str,
        market_question: str,
        outcome: Optional[str],
        outcome_index: int,
        token_id: str,
        shares: float,
        entry_price: float,
        cost_usd: float,
        end_date: Optional[str],
        is_simulated: bool,
        asset: Optional[str] = None,
    ) -> int:
        """Record a newly opened position. Returns the row id."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO positions
                    (opened_at, condition_id, market_question, outcome,
                     outcome_index, token_id, asset, shares, entry_price,
                     cost_usd, end_date, status, is_simulated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    _utcnow(),
                    condition_id,
                    market_question,
                    outcome,
                    outcome_index,
                    token_id,
                    asset,
                    shares,
                    entry_price,
                    cost_usd,
                    end_date,
                    1 if is_simulated else 0,
                ),
            )
            return int(cur.lastrowid)

    def get_open_positions(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_settled_positions(self, limit: int = 0) -> list[dict]:
        """Settled positions, most recent first (limit=0 -> all)."""
        query = (
            "SELECT * FROM positions WHERE status != 'OPEN' "
            "ORDER BY settled_at DESC"
        )
        if limit > 0:
            query += f" LIMIT {int(limit)}"
        with self._lock:
            rows = self._conn.execute(query).fetchall()
        return [dict(r) for r in rows]

    def exit_position(
        self,
        position_id: int,
        sale_price: float,
        fee_usd: float,
        reason: str,
        btc_price: Optional[float] = None,
    ) -> Optional[dict]:
        """
        Close an OPEN position early by selling into the book.

        Proceeds = shares * sale_price - fee_usd; PnL = proceeds - cost.
        Status becomes 'EXITED' with settled_at set, which is deliberate:
        pnl_today() keys on (status != 'OPEN' AND settled_at = today), so
        exit losses count against the daily loss halt exactly like
        resolution losses. Simulated exits credit proceeds to the balance;
        live exits are recorded for reporting (real USDC arrives from the
        exchange). Returns the closed position, or None if not OPEN.
        """
        sale_price = max(0.0, min(1.0, float(sale_price)))
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM positions WHERE id = ? AND status = 'OPEN'",
                (position_id,),
            ).fetchone()
            if row is None:
                return None
            p = dict(row)

            proceeds = max(0.0, p["shares"] * sale_price - fee_usd)
            pnl = proceeds - float(p["cost_usd"])
            now = _utcnow()

            self._conn.execute(
                """
                UPDATE positions
                SET status = 'EXITED', settled_at = ?, resolved_price = ?,
                    payout_usd = ?, pnl_usd = ?
                WHERE id = ?
                """,
                (now, sale_price, proceeds, pnl, position_id),
            )
            self._conn.execute(
                """
                INSERT INTO trades
                    (timestamp, market_question, outcome, token_id,
                     side, price, amount_usd, btc_price, is_simulated)
                VALUES (?, ?, ?, ?, 'SELL', ?, ?, ?, ?)
                """,
                (
                    now, p["market_question"], p["outcome"], p["token_id"],
                    sale_price, proceeds, btc_price, p["is_simulated"],
                ),
            )
            if p["is_simulated"]:
                bal = self._conn.execute(
                    "SELECT balance FROM portfolio WHERE id = 1"
                ).fetchone()
                self._conn.execute(
                    "UPDATE portfolio SET balance = ?, updated_at = ? WHERE id = 1",
                    (float(bal["balance"]) + proceeds, now),
                )
            p.update(
                status="EXITED", payout_usd=proceeds, pnl_usd=pnl,
                sale_price=sale_price, fee_usd=fee_usd, exit_reason=reason,
            )
            return p

    def get_exited_awaiting_resolution(self) -> list[dict]:
        """
        Positions closed early whose market has not yet been scored for the
        counterfactual. Keeps hold-vs-sell answerable after real exits begin.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM positions WHERE status = 'EXITED' "
                "AND hold_pnl_if_held IS NULL ORDER BY settled_at"
            ).fetchall()
        return [dict(r) for r in rows]

    def record_hold_counterfactual(self, position_id: int, resolved_price: float) -> Optional[dict]:
        """
        Record what an early-exited position WOULD have earned if held to
        resolution. Does not touch the balance — the sale already happened;
        this is bookkeeping so the exit rule can be scored honestly.
        """
        resolved_price = max(0.0, min(1.0, float(resolved_price)))
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM positions WHERE id = ? AND status = 'EXITED'",
                (position_id,),
            ).fetchone()
            if row is None:
                return None
            would_pay = float(row["shares"]) * resolved_price
            would_pnl = would_pay - float(row["cost_usd"])
            self._conn.execute(
                "UPDATE positions SET hold_pnl_if_held = ? WHERE id = ?",
                (would_pnl, position_id),
            )
            return {
                "id": position_id,
                "market_question": row["market_question"],
                "outcome": row["outcome"],
                "exit_pnl": float(row["pnl_usd"]),
                "hold_pnl": would_pnl,
                "delta": float(row["pnl_usd"]) - would_pnl,
            }

    def exit_scoreboard(self) -> dict:
        """
        Real exits scored against the counterfactual, once known.
        `pending` are exits whose market has not resolved yet.
        """
        with self._lock:
            rows = [dict(r) for r in self._conn.execute(
                "SELECT * FROM positions WHERE status = 'EXITED' "
                "ORDER BY settled_at DESC")]
        scored = [r for r in rows if r.get("hold_pnl_if_held") is not None]
        exit_total = sum(float(r["pnl_usd"]) for r in scored)
        hold_total = sum(float(r["hold_pnl_if_held"]) for r in scored)
        return {
            "rows": rows,
            "n_exits": len(rows),
            "n_scored": len(scored),
            "pending": len(rows) - len(scored),
            "exit_total": exit_total,
            "hold_total": hold_total,
            "delta_total": exit_total - hold_total,
            "exit_better": sum(1 for r in scored
                               if float(r["pnl_usd"]) > float(r["hold_pnl_if_held"])),
            "hold_better": sum(1 for r in scored
                               if float(r["pnl_usd"]) < float(r["hold_pnl_if_held"])),
        }

    def has_traded_market(self, condition_id: str) -> bool:
        """
        True if this market already holds, or has already closed, a position.

        Re-entry guard: _run_gate_for_market() previously checked only
        has_open_order(), so an exited position freed both the order slot
        and a MAX_CONCURRENT_POSITIONS slot and the gate could immediately
        re-buy the market it had just sold. One position per market per
        window, entered once.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM positions WHERE condition_id = ? LIMIT 1",
                (condition_id,),
            ).fetchone()
        return row is not None

    def settle_position(self, position_id: int, resolved_price: float) -> dict:
        """
        Settle one position at its resolved per-share payout (0..1).

        Payout = shares * resolved_price; PnL = payout - cost. Simulated
        positions credit the payout back to the virtual balance. Live
        positions are marked for reporting only — the real payout arrives
        on-chain when Polymarket redeems the winning tokens.
        """
        resolved_price = max(0.0, min(1.0, float(resolved_price)))
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM positions WHERE id = ? AND status = 'OPEN'",
                (position_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Position {position_id} not found or not OPEN")

            payout = float(row["shares"]) * resolved_price
            pnl = payout - float(row["cost_usd"])
            if resolved_price >= 0.99:
                status = "WON"
            elif resolved_price <= 0.01:
                status = "LOST"
            else:
                status = "PUSH"  # e.g. a 50/50 resolution

            self._conn.execute(
                """
                UPDATE positions
                SET status = ?, settled_at = ?, resolved_price = ?,
                    payout_usd = ?, pnl_usd = ?
                WHERE id = ?
                """,
                (status, _utcnow(), resolved_price, payout, pnl, position_id),
            )
            if row["is_simulated"] and payout > 0:
                bal = self._conn.execute(
                    "SELECT balance FROM portfolio WHERE id = 1"
                ).fetchone()
                self._conn.execute(
                    "UPDATE portfolio SET balance = ?, updated_at = ? WHERE id = 1",
                    (float(bal["balance"]) + payout, _utcnow()),
                )
            return {
                "id": position_id,
                "status": status,
                "outcome": row["outcome"],
                "market_question": row["market_question"],
                "payout_usd": payout,
                "pnl_usd": pnl,
                "is_simulated": bool(row["is_simulated"]),
            }

    # --------------------------------------------------------------- portfolio

    def get_balance(self) -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT balance FROM portfolio WHERE id = 1"
            ).fetchone()
            return float(row["balance"])

    def adjust_balance(self, delta: float) -> float:
        """
        Apply a signed delta to the virtual balance (negative = spend).
        Raises ValueError if the balance would go negative.
        """
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT balance FROM portfolio WHERE id = 1"
            ).fetchone()
            new_balance = float(row["balance"]) + delta
            if new_balance < -1e-9:
                raise ValueError(
                    f"Insufficient virtual balance: have ${row['balance']:.2f}, "
                    f"tried to spend ${-delta:.2f}"
                )
            self._conn.execute(
                "UPDATE portfolio SET balance = ?, updated_at = ? WHERE id = 1",
                (new_balance, _utcnow()),
            )
            return new_balance

    def portfolio_summary(self) -> dict:
        """
        Snapshot of the paper portfolio.

        Open positions are valued at cost; settled positions contribute
        realized PnL (their payout has already been credited to the balance).
        """
        with self._lock:
            port = self._conn.execute(
                "SELECT balance, starting_balance FROM portfolio WHERE id = 1"
            ).fetchone()
            pos = self._conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status = 'OPEN' THEN cost_usd END), 0) AS open_cost,
                    COALESCE(SUM(CASE WHEN status = 'OPEN' THEN 1 END), 0)        AS open_n,
                    COALESCE(SUM(CASE WHEN status != 'OPEN' THEN pnl_usd END), 0) AS realized_pnl,
                    COALESCE(SUM(CASE WHEN status = 'WON'  THEN 1 END), 0)        AS wins,
                    COALESCE(SUM(CASE WHEN status = 'LOST' THEN 1 END), 0)        AS losses,
                    COALESCE(SUM(CASE WHEN status = 'PUSH' THEN 1 END), 0)        AS pushes,
                    COALESCE(SUM(CASE WHEN status = 'EXITED' THEN 1 END), 0)      AS exits,
                    COALESCE(SUM(CASE WHEN status = 'EXITED' THEN pnl_usd END), 0) AS exit_pnl
                FROM positions
                WHERE is_simulated = 1
                """
            ).fetchone()
            n_trades = self._conn.execute(
                "SELECT COUNT(*) AS n FROM trades WHERE is_simulated = 1"
            ).fetchone()["n"]

        balance = float(port["balance"])
        starting = float(port["starting_balance"])
        open_cost = float(pos["open_cost"])
        wins, losses, pushes = int(pos["wins"]), int(pos["losses"]), int(pos["pushes"])
        decided = wins + losses
        return {
            "balance": balance,
            "starting_balance": starting,
            "open_positions_cost": open_cost,
            "open_positions_count": int(pos["open_n"]),
            "equity_at_cost": balance + open_cost,
            "realized_pnl": float(pos["realized_pnl"]),
            "wins": wins,
            "losses": losses,
            "pushes": pushes,
            "exits": int(pos["exits"]),
            "exit_pnl": float(pos["exit_pnl"]),
            "win_rate": (wins / decided) if decided else None,
            "total_trades": int(n_trades),
        }

    def print_summary(self) -> None:
        s = self.portfolio_summary()
        mode = "PAPER" if CONFIG.DRY_RUN else "LIVE (paper table shown for reference)"
        win_rate = f"{s['win_rate']:.0%}" if s["win_rate"] is not None else "n/a"
        print("=" * 46)
        print(f" PORTFOLIO [{mode}]")
        print(f"   Cash balance:    ${s['balance']:>10.2f}")
        print(f"   Open positions:  ${s['open_positions_cost']:>10.2f}  ({s['open_positions_count']} open, at cost)")
        print(f"   Equity at cost:  ${s['equity_at_cost']:>10.2f}")
        print(f"   Realized PnL:    ${s['realized_pnl']:>+10.2f}  (start ${s['starting_balance']:.2f})")
        # These three numbers used to be printed as "Record", "Early exits"
        # and "Trades logged" with nothing saying how they relate — three
        # different totals for what reads like the same thing. Lay out the
        # arithmetic instead: bets placed = held + sold early, and the trades
        # table has a row per buy AND per sell, so it is a different total.
        held = s["wins"] + s["losses"] + s["pushes"]
        # Open positions are bets placed too — leave them out and the
        # "buys + sells" line stops reconciling the moment one is open.
        placed = held + s["exits"] + s["open_positions_count"]
        print(f"   Bets placed:     {placed:>11d}  (each one is a 'fill')")
        print(f"     held to close: {held:>11d}  ({s['wins']}W - {s['losses']}L - "
              f"{s['pushes']}P, win rate {win_rate})")
        if s["exits"]:
            print(f"     sold early:    {s['exits']:>11d}  (PnL ${s['exit_pnl']:+.2f}; "
                  f"scored in calibration on what the market paid after)")
        if s["open_positions_count"]:
            print(f"     still open:    {s['open_positions_count']:>11d}")
        print(f"   Buy/sell rows:   {s['total_trades']:>11d}  "
              f"({placed} buys + {s['exits']} sells)")
        print("=" * 46)

    def equity_curve(self) -> list[tuple[str, float]]:
        """
        (timestamp, equity) points for the report chart: the starting balance,
        then equity after each settlement (start + cumulative realized PnL).
        Open positions are carried at cost, so buys don't move the curve —
        only settlements do.
        """
        with self._lock:
            port = self._conn.execute(
                "SELECT starting_balance FROM portfolio WHERE id = 1"
            ).fetchone()
            rows = self._conn.execute(
                """
                SELECT settled_at, pnl_usd FROM positions
                WHERE status != 'OPEN' AND is_simulated = 1
                ORDER BY settled_at
                """
            ).fetchall()

        equity = float(port["starting_balance"])
        points = [("start", equity)]
        for r in rows:
            equity += float(r["pnl_usd"])
            points.append((str(r["settled_at"]), equity))
        return points

    def close(self) -> None:
        with self._lock:
            self._conn.close()
