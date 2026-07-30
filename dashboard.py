"""
dashboard.py — phone-friendly status page for the paper-trading bot.

    python dashboard.py                      # http://0.0.0.0:8080
    DASH_PASSWORD=xyz DASH_PORT=8080 python dashboard.py

Runs as its OWN process, separate from main.py, and opens the database
read-only. A bug in here can slow down or crash the dashboard; it cannot
touch the trader or corrupt its data.

Stdlib only — no new dependencies on the server.

SECURITY: HTTP Basic Auth over plain HTTP. The password is not encrypted in
transit, so treat it as keeping strangers out, not as real secrecy. That is
an acceptable trade here because the page exposes only paper-trading
results: no keys, no funds, nothing that moves money. Do not reuse a
password you care about, and do not serve a live-trading bot this way
without TLS.
"""

import base64
import hmac
import html
import json
import os
import secrets
import socket
import sqlite3
import ssl
import subprocess
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB_PATH = os.environ.get("DASH_DB", "paper_trading.db")
PORT = int(os.environ.get("DASH_PORT", "8080"))
BIND = os.environ.get("DASH_BIND", "0.0.0.0")
USER = os.environ.get("DASH_USER", "bot")
PASSWORD = os.environ.get("DASH_PASSWORD", "")
SERVICE = os.environ.get("DASH_SERVICE", "bettingbot")
# Optional TLS. Without it the Basic Auth password crosses the network in
# clear text on EVERY request — trivially readable by anyone on the path.
CERT = os.environ.get("DASH_CERT", "")
CERTKEY = os.environ.get("DASH_CERTKEY", "")

# Brute-force lockout. Basic Auth has no built-in throttle, so an exposed
# endpoint can be guessed at indefinitely without this.
MAX_FAILURES = int(os.environ.get("DASH_MAX_FAILURES", "10"))
LOCKOUT_SECONDS = float(os.environ.get("DASH_LOCKOUT", "900"))
_failures: dict[str, list[float]] = defaultdict(list)
_fail_lock = threading.Lock()


def record_failure(ip: str) -> None:
    now = time.time()
    with _fail_lock:
        hits = [t for t in _failures[ip] if now - t < LOCKOUT_SECONDS]
        hits.append(now)
        _failures[ip] = hits
        if len(hits) >= MAX_FAILURES:
            print(f"[auth] LOCKED OUT {ip} after {len(hits)} failures", flush=True)
        else:
            print(f"[auth] failed login from {ip} ({len(hits)}/{MAX_FAILURES})",
                  flush=True)


def locked_out(ip: str) -> bool:
    now = time.time()
    with _fail_lock:
        hits = [t for t in _failures[ip] if now - t < LOCKOUT_SECONDS]
        _failures[ip] = hits
        return len(hits) >= MAX_FAILURES


def clear_failures(ip: str) -> None:
    with _fail_lock:
        _failures.pop(ip, None)


# ----------------------------------------------------------------- data

def q(sql, args=()):
    """Read-only query. Never blocks or locks the writer."""
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()


def has_column(table: str, column: str) -> bool:
    """
    Databases created before a migration lack later columns — an archived
    run opened in this dashboard should degrade, not 500.
    """
    try:
        return any(r["name"] == column
                   for r in q(f"PRAGMA table_info({table})"))
    except Exception:
        return False


def asset_col() -> str:
    """`asset` if the schema has it, otherwise a literal so SELECTs still work."""
    return "asset" if has_column("positions", "asset") else "'' AS asset"


def service_state():
    out = {"active": "unknown", "since": "", "memory": ""}
    try:
        out["active"] = subprocess.run(
            ["systemctl", "is-active", SERVICE],
            capture_output=True, text=True, timeout=5).stdout.strip()
        show = subprocess.run(
            ["systemctl", "show", SERVICE,
             "-p", "ActiveEnterTimestamp", "-p", "MemoryCurrent", "--value"],
            capture_output=True, text=True, timeout=5).stdout.split("\n")
        if show:
            out["since"] = show[0].strip()
        if len(show) > 1 and show[1].strip().isdigit():
            out["memory"] = f"{int(show[1]) / 1048576:.0f} MB"
    except Exception:
        pass
    return out


def recent_log(pattern, n=25):
    """Recent notable journal lines. Empty if the journal is unreadable."""
    try:
        r = subprocess.run(
            ["journalctl", "-u", SERVICE, "-o", "cat", "--no-pager", "-n", "4000"],
            capture_output=True, text=True, timeout=10)
        keep = [ln for ln in r.stdout.splitlines()
                if any(p in ln for p in pattern)]
        return keep[-n:][::-1]
    except Exception:
        return []


def timeframe_breakdown():
    """
    Which window lengths the bot evaluates, which it acts on, and how each
    performs. Derived from the question text, so it works on rows written
    before this existed — no migration.
    """
    try:
        from market_finder import WINDOW_ORDER, window_label
    except Exception:
        return None

    agg = {}

    def slot(k):
        return agg.setdefault(k, {"tf": k, "seen": 0, "ordered": 0, "n": 0,
                                  "won": 0, "lost": 0, "exited": 0, "open": 0,
                                  "staked": 0.0, "pnl": 0.0})

    for r in q("SELECT market_question, action FROM decisions "
               "WHERE action IN ('abstain','post_limit')"):
        s = slot(window_label(r["market_question"]))
        s["seen"] += 1
        if r["action"] == "post_limit":
            s["ordered"] += 1

    for r in q("SELECT market_question, status, pnl_usd, cost_usd FROM positions"):
        s = slot(window_label(r["market_question"]))
        s["n"] += 1
        s["staked"] += float(r["cost_usd"] or 0)
        s["pnl"] += float(r["pnl_usd"] or 0)
        st = r["status"]
        s["won" if st == "WON" else "lost" if st == "LOST"
          else "exited" if st == "EXITED" else "open"] += 1

    if not agg:
        return None
    known = [agg[k] for k in WINDOW_ORDER if k in agg]
    return known + [v for k, v in sorted(agg.items()) if k not in WINDOW_ORDER]


def exit_ledger():
    """
    Real exits scored against the counterfactual: what the position WOULD
    have earned had it been held. `hold_pnl_if_held` is back-filled by the
    settlement loop once the market resolves, so selling early does not
    destroy the comparison.

    Kept here rather than importing the bot's Database class, which opens
    read-write and runs migrations — this process stays read-only.
    """
    if not has_column("positions", "hold_pnl_if_held"):
        return None
    ac = asset_col()
    rows = q(f"""SELECT id, settled_at, market_question, outcome, entry_price,
                        resolved_price, shares, cost_usd, pnl_usd,
                        hold_pnl_if_held, {ac}
                 FROM positions WHERE status='EXITED'
                 ORDER BY settled_at DESC""")
    if not rows:
        return None
    scored = [r for r in rows if r["hold_pnl_if_held"] is not None]
    et = sum(float(r["pnl_usd"] or 0) for r in scored)
    ht = sum(float(r["hold_pnl_if_held"]) for r in scored)
    return {
        "rows": rows,
        "n_exits": len(rows),
        "n_scored": len(scored),
        "pending": len(rows) - len(scored),
        "exit_total": et,
        "hold_total": ht,
        "delta_total": et - ht,
        "exit_better": sum(1 for r in scored
                           if float(r["pnl_usd"] or 0) > float(r["hold_pnl_if_held"])),
        "hold_better": sum(1 for r in scored
                           if float(r["pnl_usd"] or 0) < float(r["hold_pnl_if_held"])),
    }


def exits_enabled():
    """Whether the rule is selling for real. Read from the bot's own config so
    the panel cannot claim one thing while the trader does another."""
    try:
        from config import CONFIG
        return bool(CONFIG.EXITS_ENABLED)
    except Exception:
        return None


def shadow_ledger():
    """
    Signals the exit rule raised where NO sale happened — i.e. shadow mode.

    Identified by the data rather than by a timestamp: an `exit_exit` decision
    whose position never reached status EXITED is by definition one the rule
    wanted and did not get. That stays correct across the flag being flipped
    either way, and needs no constant kept in sync.

    Only the FIRST signal per position counts. In selling mode that sale would
    have closed the position, so scoring against a later or better signal
    would flatter the rule.
    """
    try:
        from exit_rules import shadow_exit_ledger
    except Exception:
        return None
    rows = q("""SELECT MIN(d.timestamp) ts,
                       json_extract(d.snapshot_json,'$.position_id') pid,
                       d.limit_price bid, d.reasoning reason
                FROM decisions d WHERE d.action='exit_exit'
                  AND json_extract(d.snapshot_json,'$.position_id') IS NOT NULL
                GROUP BY pid""")
    if not rows:
        return None
    ids = [int(r["pid"]) for r in rows]
    ac = asset_col()
    marks = {int(p["id"]): dict(p) for p in q(
        f"""SELECT id, shares, cost_usd, status, pnl_usd, market_question,
                   outcome, entry_price, {ac}
            FROM positions WHERE id IN ({','.join('?' * len(ids))})
              AND status != 'EXITED'""", ids)}
    first = [{"position_id": int(r["pid"]), "bid": r["bid"],
              "timestamp": r["ts"], "reason": r["reason"] or ""}
             for r in rows if int(r["pid"]) in marks and r["bid"] is not None]
    if not first:
        return None
    led = shadow_exit_ledger(first, marks)
    led["rows"].sort(key=lambda r: r["timestamp"] or "", reverse=True)
    return led


def snapshot():
    try:
        port = q("SELECT balance, starting_balance FROM portfolio WHERE id=1")[0]
    except Exception as exc:
        return {"error": str(exc)}

    pos = q("""SELECT
        COALESCE(SUM(CASE WHEN status='OPEN' THEN cost_usd END),0) open_cost,
        COALESCE(SUM(CASE WHEN status='OPEN' THEN 1 END),0)        open_n,
        COALESCE(SUM(CASE WHEN status!='OPEN' THEN pnl_usd END),0) realized,
        COALESCE(SUM(CASE WHEN status='WON'  THEN 1 END),0)        wins,
        COALESCE(SUM(CASE WHEN status='LOST' THEN 1 END),0)        losses,
        COALESCE(SUM(CASE WHEN status='EXITED' THEN 1 END),0)      exits
        FROM positions WHERE is_simulated=1""")[0]

    decisions = {r["action"]: r["n"] for r in q(
        "SELECT action, COUNT(*) n FROM decisions GROUP BY action")}
    abstains = q("""SELECT constraint_tripped c, COUNT(*) n FROM decisions
                    WHERE action='abstain' GROUP BY 1 ORDER BY 2 DESC LIMIT 6""")

    ac = asset_col()
    settled = q(f"""SELECT settled_at, market_question, outcome, entry_price,
                           resolved_price, pnl_usd, status, {ac}
                    FROM positions WHERE status!='OPEN'
                    ORDER BY settled_at DESC LIMIT 12""")
    openpos = q(f"""SELECT opened_at, market_question, outcome, entry_price,
                           cost_usd, end_date, {ac}
                    FROM positions WHERE status='OPEN' ORDER BY opened_at""")

    curve = [float(port["starting_balance"])]
    for r in q("""SELECT pnl_usd FROM positions WHERE status!='OPEN'
                  AND is_simulated=1 ORDER BY settled_at"""):
        curve.append(curve[-1] + float(r["pnl_usd"]))

    # Early exits count too: `hold_pnl_if_held` records what the position
    # would have paid, and the market resolved regardless of whether we were
    # still in it. Sign = outcome; exactly zero is indeterminate, so dropped.
    # Held-to-the-end alone is a sample the exit rule selected, not a sample
    # of what the gate bought — see db.calibration_buckets.
    #
    # An archived DB from before that migration has no such column. This
    # dashboard opens read-only and cannot migrate, so fall back to the
    # held-to-the-end view rather than 500.
    if has_column("positions", "hold_pnl_if_held"):
        outcome = """CASE WHEN status='WON'  THEN 1
                          WHEN status='LOST' THEN 0
                          WHEN status='EXITED' AND hold_pnl_if_held > 0 THEN 1
                          WHEN status='EXITED' AND hold_pnl_if_held < 0 THEN 0
                     END"""
        statuses = "('WON','LOST','EXITED')"
    else:
        outcome = "CASE WHEN status='WON' THEN 1 WHEN status='LOST' THEN 0 END"
        statuses = "('WON','LOST')"
    cal = q(f"""SELECT CAST(MIN(entry_price*20,19) AS INTEGER) b, COUNT(*) n,
                       AVG(entry_price) px, SUM(won) w,
                       SUM(CASE WHEN status='EXITED' THEN 1 ELSE 0 END) ex
                FROM (SELECT entry_price, status, {outcome} won
                      FROM positions
                      WHERE status IN {statuses} AND is_simulated=1)
                WHERE won IS NOT NULL
                GROUP BY b ORDER BY b""")

    decided = int(pos["wins"]) + int(pos["losses"])
    return {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "service": service_state(),
        "balance": float(port["balance"]),
        "start": float(port["starting_balance"]),
        "open_cost": float(pos["open_cost"]),
        "open_n": int(pos["open_n"]),
        "realized": float(pos["realized"]),
        "wins": int(pos["wins"]), "losses": int(pos["losses"]),
        # NB: `exit_n`, not `exits` — `exits` below holds the exit LEDGER
        # (a dict). Both used the same key once, and the later one silently
        # won, so the Record card printed the whole dict.
        "exit_n": int(pos["exits"]),
        "win_rate": (int(pos["wins"]) / decided) if decided else None,
        "decisions": decisions,
        "abstains": abstains,
        "settled": settled, "open": openpos, "curve": curve,
        "calibration": [
            {"band": f"{r['b']*5}-{r['b']*5+5}c", "n": r["n"],
             "px": r["px"], "wr": r["w"] / r["n"] if r["n"] else 0,
             "ex": r["ex"]}
            for r in cal],
        "exits": exit_ledger(),
        "shadow": shadow_ledger(),
        "exits_live": exits_enabled(),
        "timeframes": timeframe_breakdown(),
        "events": recent_log(("LIMIT POSTED", "PAPER FILL", "SETTLED",
                              "SHADOW EXIT")),
        "errors": recent_log(("Traceback", "ERROR", "CRITICAL",
                              "Task exception"), n=10),
        "heartbeat": recent_log(("resting orders",), n=1),
    }


# ----------------------------------------------------------------- render

def esc(x):
    return html.escape(str(x if x is not None else ""))


def short(ts):
    try:
        return datetime.fromisoformat(str(ts)).strftime("%m-%d %H:%M")
    except Exception:
        return str(ts)[:16]


def sparkline(curve):
    if len(curve) < 2:
        return '<div class="muted small">No settled trades yet.</div>'
    w, h, pad = 320, 90, 6
    lo, hi = min(curve), max(curve)
    span = (hi - lo) or 1
    lo -= span * 0.12
    hi += span * 0.12
    pts = " ".join(
        f"{pad + (w - 2*pad) * i / (len(curve)-1):.1f},"
        f"{pad + (h - 2*pad) * (1 - (v - lo)/(hi - lo)):.1f}"
        for i, v in enumerate(curve))
    y0 = pad + (h - 2*pad) * (1 - (curve[0] - lo)/(hi - lo))
    return (f'<svg viewBox="0 0 {w} {h}" class="spark" preserveAspectRatio="none">'
            f'<line x1="{pad}" y1="{y0:.1f}" x2="{w-pad}" y2="{y0:.1f}" class="base"/>'
            f'<polyline points="{pts}"/></svg>')


def page(s):
    if "error" in s:
        return f"<h2>Database unavailable</h2><pre>{esc(s['error'])}</pre>"

    equity = s["balance"] + s["open_cost"]
    pnl = s["realized"]
    pnl_cls = "pos" if pnl >= 0 else "neg"
    arrow = "&#9650;" if pnl >= 0 else "&#9660;"
    wr = f"{s['win_rate']:.0%}" if s["win_rate"] is not None else "—"
    live = s["service"]["active"] == "active"

    try:
        from market_finder import window_label
    except Exception:
        window_label = lambda _q: "?"

    rows = "".join(
        f"<tr><td>{esc(short(r['settled_at']))}</td>"
        f"<td class='tf'>{esc(window_label(r['market_question']))}</td>"
        f"<td class='q'>{esc((r['asset'] or '')[:3].upper())} {esc(r['market_question'][:30])}</td>"
        f"<td>{esc(r['outcome'])}</td>"
        f"<td class='num'>{r['entry_price']:.2f}</td>"
        f"<td class='num {'pos' if (r['pnl_usd'] or 0) >= 0 else 'neg'}'>"
        f"{(r['pnl_usd'] or 0):+.2f}</td></tr>"
        for r in s["settled"]) or "<tr><td colspan=6 class='muted'>Nothing settled yet.</td></tr>"

    openrows = "".join(
        f"<tr><td>{esc(short(r['opened_at']))}</td>"
        f"<td class='tf'>{esc(window_label(r['market_question']))}</td>"
        f"<td class='q'>{esc((r['asset'] or '')[:3].upper())} {esc(r['market_question'][:30])}</td>"
        f"<td>{esc(r['outcome'])}</td>"
        f"<td class='num'>{r['entry_price']:.2f}</td>"
        f"<td class='num'>${r['cost_usd']:.2f}</td></tr>"
        for r in s["open"]) or "<tr><td colspan=6 class='muted'>No open positions.</td></tr>"

    calrows = "".join(
        f"<tr><td>{esc(c['band'])}</td>"
        f"<td class='num'><div>{c['n']}</div>"
        + (f"<div class='sub'>{c['ex']} sold early</div>" if c["ex"] else "")
        + f"</td>"
        f"<td class='num'>{c['px']:.3f}</td><td class='num'>{c['wr']:.0%}</td>"
        f"<td class='num {'pos' if c['wr'] - c['px'] >= 0 else 'neg'}'>"
        f"{(c['wr']-c['px'])*100:+.1f}pp</td></tr>"
        for c in s["calibration"]) or "<tr><td colspan=5 class='muted'>Needs settled fills.</td></tr>"

    dec = s["decisions"]
    decrows = "".join(f"<span class='chip'>{esc(k)} <b>{v}</b></span>"
                      for k, v in sorted(dec.items(), key=lambda kv: -kv[1]))
    abstain = "".join(
        f"<tr><td class='q'>{esc(a['c'])}</td><td class='num'>{a['n']}</td></tr>"
        for a in s["abstains"])

    # --- which window lengths it trades ----------------------------------
    tfs = s.get("timeframes")
    if tfs:
        NAME = {"5m": "5 min", "15m": "15 min", "1h": "1 hour",
                "4h": "4 hour", "1d": "daily"}
        trows = ""
        for t in tfs:
            rate = (t["ordered"] / t["seen"] * 100) if t["seen"] else 0.0
            # Two lines, not "0W-1L +1x": the settled score reads as a score,
            # and early exits get their own word. "— +4x" in one line looked
            # like a rendering failure.
            if t["won"] or t["lost"]:
                rec = f"<div>{t['won']}W-{t['lost']}L</div>"
            elif t["exited"]:
                rec = "<div class='muted'>none settled</div>"
            else:
                rec = "<div class='muted'>—</div>"
            if t["exited"]:
                rec += f"<div class='sub'>{t['exited']} early</div>"
            # NB: must not be called `pnl` — that name holds the portfolio's
            # realized PnL (a float) used further down in the template.
            tf_pnl_html = (f"<span class='{'pos' if t['pnl'] >= 0 else 'neg'}'>"
                           f"{t['pnl']:+.2f}</span>" if t["n"] else
                           "<span class='muted'>—</span>")
            trows += (
                "<tr>"
                f"<td><b>{esc(NAME.get(t['tf'], t['tf']))}</b></td>"
                f"<td class='num'>{t['seen']:,}</td>"
                f"<td class='num'>{t['ordered']}</td>"
                f"<td class='num muted'>{rate:.1f}%</td>"
                f"<td class='num'>{rec}</td>"
                f"<td class='num'>{tf_pnl_html}</td></tr>")
        traded = [t for t in tfs if t["n"]]
        if traded:
            top = max(traded, key=lambda x: x["n"])
            note = (f"Most bets are on {NAME.get(top['tf'], top['tf'])} markets "
                    f"({top['n']} of {sum(x['n'] for x in traded)}).")
        else:
            note = "No bets placed yet."
        tf_html = f"""
<section><h2>Which markets it bets on</h2>
<div class=scroll><table>
<tr><th>Window</th><th class=num>Seen</th><th class=num>Bet</th>
<th class=num>Rate</th><th class=num>Record</th><th class=num>PnL</th></tr>
{trows}</table></div>
<div class="muted small" style="margin-top:6px">{esc(note)}
“Seen” counts every time the gate looked at a market of that length;
“Bet” is how often it acted. “Record” is wins–losses among bets held to
the end; “early” counts the ones the exit rule sold before then.</div></section>"""
    else:
        tf_html = ""

    # --- exits taken, scored against the counterfactual ------------------
    el = s.get("exits")
    if el and el["n_exits"]:
        erows = ""
        for r in el["rows"][:8]:
            hp = r["hold_pnl_if_held"]
            sold = float(r["pnl_usd"] or 0)
            if hp is None:
                right = '<span class="muted">pending</span>'
                held = '<span class="muted">—</span>'
            else:
                better = sold > float(hp)
                right = (f'<span class="{"pos" if better else "neg"}">'
                         f'{"sell" if better else "hold"}</span>')
                held = (f'<span class="{"pos" if float(hp) >= 0 else "neg"}">'
                        f'{float(hp):+.2f}</span>')
            erows += (
                "<tr>"
                f"<td class='q'>{esc((r['asset'] or '')[:3].upper())} "
                f"{esc(r['market_question'][:26])}</td>"
                f"<td class='num'>{float(r['entry_price']):.2f}→"
                f"{float(r['resolved_price'] or 0):.2f}</td>"
                f"<td class='num {'pos' if sold >= 0 else 'neg'}'>{sold:+.2f}</td>"
                f"<td class='num'>{held}</td>"
                f"<td class='num'>{right}</td></tr>")
        d = el["delta_total"]
        verdict = ("selling is ahead" if d > 0 else
                   "holding is ahead" if d < 0 else "level")
        pend = (f" · {el['pending']} awaiting resolution" if el["pending"] else "")
        # State banner. Without this the panel silently stops growing once
        # the rule is shadowed and looks broken rather than switched off.
        live = s.get("exits_live")
        if live is False:
            banner = ("<div class='banner'><b>Watching only.</b> The exit rule "
                      "no longer sells — it records what it would have done "
                      "and every bet now runs to the finish. The figures below "
                      "are the sales it made while it was still selling.</div>")
        elif live is True:
            banner = ("<div class='banner'><b>Selling for real.</b> The rule "
                      "closes positions early when it fires.</div>")
        else:
            banner = ""
        exits_html = f"""
<section><h2>Exits taken</h2>
{banner}
<div class=duo>
  <div class=mini><div class=k>Kept by selling</div>
    <div class="mv {'pos' if el['exit_total'] >= 0 else 'neg'}">
      {el['exit_total']:+.2f}</div></div>
  <div class=mini><div class=k>Would have had</div>
    <div class="mv {'pos' if el['hold_total'] >= 0 else 'neg'}">
      {el['hold_total']:+.2f}</div></div>
  <div class=mini><div class=k>Difference</div>
    <div class="mv {'pos' if d >= 0 else 'neg'}">{d:+.2f}</div></div>
</div>
<div class="muted small" style="margin:2px 0 9px">
  {esc(verdict)} on {el['n_scored']} scored
  · sell right {el['exit_better']}, hold right {el['hold_better']}{esc(pend)}</div>
<div class=scroll><table>
<tr><th>Market</th><th class=num>In→out</th><th class=num>Kept</th>
<th class=num>If held</th><th class=num>Right?</th></tr>
{erows}</table></div>
<div class="muted small" style="margin-top:6px">Positions sold early. “If held”
is what the market actually paid afterwards — the comparison survives the
sale because the market still resolves.</div></section>"""
    else:
        exits_html = """
<section><h2>Exits taken</h2>
<div class="muted small">No early exits yet. When the rule closes a position,
this shows what it kept versus what holding would have paid.</div></section>"""

    # --- the rule while it is only watching -------------------------------
    sl = s.get("shadow")
    if sl and sl["n_signalled"]:
        srows = ""
        for r in sl["rows"][:8]:
            hp = r["hold_pnl"]
            if not r["settled"] or hp is None:
                right = '<span class="muted">not settled</span>'
                held = '<span class="muted">—</span>'
            else:
                better = r["shadow_pnl"] > hp
                right = (f'<span class="{"pos" if better else "neg"}">'
                         f'{"sell" if better else "hold"}</span>')
                held = (f'<span class="{"pos" if hp >= 0 else "neg"}">'
                        f'{hp:+.2f}</span>')
            srows += (
                "<tr>"
                f"<td class='q'>{esc((r.get('asset') or '')[:3].upper())} "
                f"{esc((r.get('market_question') or '')[:26])}</td>"
                f"<td class='num'>{r['entry_price']:.2f}→{r['exit_bid']:.2f}</td>"
                f"<td class='num {'pos' if r['shadow_pnl'] >= 0 else 'neg'}'>"
                f"{r['shadow_pnl']:+.2f}</td>"
                f"<td class='num'>{held}</td>"
                f"<td class='num'>{right}</td></tr>")
        sd = sl["delta_total"]
        sverdict = ("selling would be ahead" if sd > 0 else
                    "holding is ahead" if sd < 0 else "level")
        spend = sl["n_signalled"] - sl["n_decided"]
        spend_txt = f" · {spend} awaiting resolution" if spend else ""
        shadow_html = f"""
<section><h2>If it had sold — the rule, watching</h2>
<div class=duo>
  <div class=mini><div class=k>Selling would keep</div>
    <div class="mv {'pos' if sl['shadow_total'] >= 0 else 'neg'}">
      {sl['shadow_total']:+.2f}</div></div>
  <div class=mini><div class=k>Holding actually paid</div>
    <div class="mv {'pos' if sl['hold_total'] >= 0 else 'neg'}">
      {sl['hold_total']:+.2f}</div></div>
  <div class=mini><div class=k>Difference</div>
    <div class="mv {'pos' if sd >= 0 else 'neg'}">{sd:+.2f}</div></div>
</div>
<div class="muted small" style="margin:2px 0 9px">
  {esc(sverdict)} on {sl['n_decided']} scored
  · sell right {sl['exit_better']}, hold right {sl['hold_better']}{esc(spend_txt)}</div>
<div class=scroll><table>
<tr><th>Market</th><th class=num>In→bid</th><th class=num>Would keep</th>
<th class=num>Held paid</th><th class=num>Right?</th></tr>
{srows}</table></div>
<div class="muted small" style="margin-top:6px">Bets the rule wanted to sell
but didn't. These held to the finish, so “Held paid” is the real outcome
rather than an estimate — a cleaner comparison than when it was selling.
Sale prices are net of the fee for crossing the spread.</div></section>"""
    elif s.get("exits_live") is False:
        shadow_html = """
<section><h2>If it had sold — the rule, watching</h2>
<div class="muted small">The rule hasn't wanted to sell anything yet since it
stopped selling. When it does, this shows what that sale would have made
against what the bet actually paid.</div></section>"""
    else:
        shadow_html = ""

    events = "".join(f"<li>{esc(e[:120])}</li>" for e in s["events"][:12]) \
        or "<li class='muted'>No trades yet.</li>"
    errors = "".join(f"<li class='neg'>{esc(e[:160])}</li>" for e in s["errors"]) \
        or "<li class='muted'>No errors logged.</li>"
    beat = s["heartbeat"][0] if s["heartbeat"] else "no heartbeat seen"

    return f"""<!doctype html><html lang=en><head>
<meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=theme-color content="#0d0d0d">
<meta name=apple-mobile-web-app-capable content=yes>
<meta name=apple-mobile-web-app-status-bar-style content=black-translucent>
<meta name=apple-mobile-web-app-title content="PolyBot">
<link rel=manifest href="/manifest.webmanifest">
<link rel=apple-touch-icon href="/icon.png">
<title>PolyBot</title>
<style>
:root{{color-scheme:dark;--bg:#0d0d0d;--card:#1a1a19;--ink:#fff;--ink2:#c3c2b7;
--muted:#898781;--line:#2c2c2a;--blue:#3987e5;--good:#0ca30c;--bad:#e66767;}}
*{{box-sizing:border-box;margin:0;-webkit-tap-highlight-color:transparent}}
body{{background:var(--bg);color:var(--ink);
font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;
padding:14px 12px calc(28px + env(safe-area-inset-bottom));max-width:640px;margin:0 auto}}
h1{{font-size:19px;font-weight:650;display:flex;align-items:center;gap:8px}}
.dot{{width:9px;height:9px;border-radius:50%;background:{'var(--good)' if live else 'var(--bad)'};
box-shadow:0 0 8px {'var(--good)' if live else 'var(--bad)'}}}
.sub{{color:var(--muted);font-size:12px;margin:3px 0 14px}}
.grid{{display:grid;grid-template-columns:1fr 1fr;gap:9px;margin-bottom:12px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:11px;padding:12px}}
.k{{color:var(--muted);font-size:11px;letter-spacing:.03em;text-transform:uppercase}}
.v{{font-size:23px;font-weight:650;margin-top:2px}}
.d{{color:var(--ink2);font-size:11px;margin-top:1px}}
.pos{{color:var(--good)}}.neg{{color:var(--bad)}}.muted{{color:var(--muted)}}
.small{{font-size:12px}}
section{{background:var(--card);border:1px solid var(--line);border-radius:11px;
padding:12px;margin-bottom:11px}}
h2{{font-size:12px;font-weight:650;color:var(--ink2);text-transform:uppercase;
letter-spacing:.04em;margin-bottom:9px}}
table{{width:100%;border-collapse:collapse;font-size:12.5px}}
th{{text-align:left;color:var(--muted);font-weight:500;font-size:10.5px;
padding:3px 5px;border-bottom:1px solid var(--line);text-transform:uppercase;
white-space:nowrap}}
td{{padding:7px 5px;border-bottom:1px solid var(--line)}}
tr:last-child td{{border-bottom:none}}
.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
/* Wide tables scroll inside their own card rather than pushing the page
   sideways — the usual way a dashboard breaks on a narrow phone. */
.scroll{{overflow-x:auto;-webkit-overflow-scrolling:touch}}
/* max-content, not a fixed 340px: a flat 340 forced a 15px sideways nudge
   on tables whose content only needs 284. This fills the card when the
   content is narrow and scrolls only when it genuinely does not fit. */
.scroll table{{min-width:max-content}}
.q{{color:var(--ink2);max-width:34vw;overflow:hidden;text-overflow:ellipsis;
white-space:nowrap}}
/* Window-length pill: 5m / 15m / 1h / 4h / 1d */
.tf{{color:var(--ink);font-size:11px;font-weight:650;white-space:nowrap}}
/* Second line inside a cell — a qualifier, not a number of equal weight. */
.sub{{color:var(--muted);font-size:10px;margin-top:1px;white-space:nowrap}}
/* States what mode a panel's figures were produced in. */
.banner{{background:#232322;border:1px solid var(--line);border-radius:8px;
padding:8px 10px;font-size:11.5px;color:var(--ink2);margin-bottom:9px}}
.banner b{{color:var(--ink)}}
/* Three compact figures in a row — smaller than the hero tiles so a
   secondary comparison does not shout louder than the headline. */
.duo{{display:grid;grid-template-columns:repeat(3,1fr);gap:7px;margin-bottom:4px}}
.mini{{background:#232322;border:1px solid var(--line);border-radius:9px;
padding:9px 10px}}
.mini .k{{font-size:10px}}
.mv{{font-size:17px;font-weight:650;font-variant-numeric:tabular-nums;
margin-top:2px}}
.spark{{width:100%;height:90px}}
.spark polyline{{fill:none;stroke:var(--blue);stroke-width:2;
stroke-linejoin:round;vector-effect:non-scaling-stroke}}
.spark .base{{stroke:#383835;stroke-width:1;stroke-dasharray:3 3;vector-effect:non-scaling-stroke}}
ul{{list-style:none;font-size:11.5px;font-family:ui-monospace,monospace}}
li{{padding:4px 0;border-bottom:1px solid var(--line);color:var(--ink2);
word-break:break-word}}
li:last-child{{border-bottom:none}}
.chip{{display:inline-block;background:#232322;border:1px solid var(--line);
border-radius:20px;padding:3px 9px;font-size:11px;margin:0 5px 5px 0;color:var(--ink2)}}
.beat{{font-family:ui-monospace,monospace;font-size:11px;color:var(--muted);
word-break:break-word}}
</style></head><body>

<h1><span class=dot></span>PolyBot</h1>
<div class=sub>{'running' if live else 'STOPPED'} · {esc(s['generated'])} · refreshes every 60s</div>

<div class=grid>
  <div class=card><div class=k>Equity</div><div class=v>${equity:,.2f}</div>
    <div class=d>started ${s['start']:,.0f}</div></div>
  <div class=card><div class=k>Realized PnL</div>
    <div class="v {pnl_cls}">{arrow} {'+' if pnl>=0 else '-'}${abs(pnl):,.2f}</div>
    <div class=d>settled only</div></div>
  <div class=card><div class=k>Record</div><div class=v>{wr}</div>
    <div class=d>{s['wins']}W · {s['losses']}L{f" · {s['exit_n']} sold early" if s['exit_n'] else ""}</div></div>
  <div class=card><div class=k>Open</div><div class=v>{s['open_n']}</div>
    <div class=d>${s['open_cost']:,.2f} at cost</div></div>
</div>

<section><h2>Equity curve</h2>{sparkline(s['curve'])}
<div class="muted small">Dashed line = starting balance. Only settlements move it.</div></section>

<section><h2>Heartbeat</h2><div class=beat>{esc(beat)}</div>
<div class="muted small" style="margin-top:6px">memory {esc(s['service']['memory'] or 'n/a')}
· up since {esc(s['service']['since'][:20] or 'n/a')}</div></section>

{tf_html}

{exits_html}

{shadow_html}

<section><h2>Recent activity</h2><ul>{events}</ul></section>

<section><h2>Errors</h2><ul>{errors}</ul></section>

<section><h2>Settled</h2><div class=scroll><table>
<tr><th>When</th><th>Win</th><th>Market</th><th>Side</th><th class=num>Entry</th><th class=num>PnL</th></tr>
{rows}</table></div></section>

<section><h2>Open positions</h2><div class=scroll><table>
<tr><th>When</th><th>Win</th><th>Market</th><th>Side</th><th class=num>Entry</th><th class=num>Cost</th></tr>
{openrows}</table></div></section>

<section><h2>Calibration</h2><div class=scroll><table>
<tr><th>Band</th><th class=num>N</th><th class=num>Paid</th><th class=num>Won</th><th class=num>Edge</th></tr>
{calrows}</table></div>
<div class="muted small" style="margin-top:6px">Win rate must beat price paid.
Needs hundreds of fills to trust. Bets sold early are counted here using what
the market paid afterwards — leaving them out measured only what the exit
rule chose not to sell.</div></section>

<section><h2>Decisions</h2><div>{decrows}</div>
<table style="margin-top:8px">
<tr><th>Top abstain reasons</th><th class=num>N</th></tr>{abstain}</table></section>

<script>setTimeout(function(){{location.reload()}},60000);</script>
</body></html>"""


MANIFEST = json.dumps({
    "name": "PolyBot Monitor", "short_name": "PolyBot",
    "start_url": "/", "display": "standalone",
    "background_color": "#0d0d0d", "theme_color": "#0d0d0d",
    "icons": [{"src": "/icon.png", "sizes": "192x192", "type": "image/png"}],
})

# 192x192 dark-blue rounded square, generated inline so there is no asset file.
ICON_PNG = base64.b64decode(
    b"iVBORw0KGgoAAAANSUhEUgAAAMAAAADACAYAAABS3GwHAAAAAXNSR0IArs4c6QAAAT5JREFU"
    b"eF7t0DENAAAMw7DxL3ow4kkVskvHzgYCBB4CJ0MAgb+AQFwCgYBAXAKBgEBcAoGAQFwCgYBA"
    b"XAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGA"
    b"QFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKB"
    b"gEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwC"
    b"gYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBc"
    b"AoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBA"
    b"XAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGA"
    b"QFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKB"
    b"gEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwC"
    b"gYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBc"
    b"AoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBA"
    b"XAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGA"
    b"QFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKB"
    b"gEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwC"
    b"gYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBc"
    b"AoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBA"
    b"XAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoGA"
    b"QFwCgYBAXAKBgEBcAoGAQFwCgYBAXAKBgEBcAoHzAlbQAAGQ2WJZAAAAAElFTkSuQmCC")


class Handler(BaseHTTPRequestHandler):
    # Don't advertise Python/version — free reconnaissance for a scanner.
    server_version = "s"
    sys_version = ""

    def log_message(self, *a):
        pass  # auth events are logged explicitly; keep the rest out of journal

    def client_ip(self) -> str:
        return self.client_address[0] if self.client_address else "?"

    def _authed(self) -> bool:
        if not PASSWORD:
            return True
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Basic "):
            return False
        try:
            user, _, pw = base64.b64decode(hdr[6:]).decode().partition(":")
        except Exception:
            return False
        # compare_digest: a plain == leaks the password one byte at a time
        # through response timing.
        ok_user = hmac.compare_digest(user, USER)
        ok_pw = hmac.compare_digest(pw, PASSWORD)
        return ok_user and ok_pw

    def _send(self, body, ctype="text/html; charset=utf-8", code=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # The page is entirely self-contained: no external scripts, styles,
        # fonts or images, so it can be locked down hard.
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; img-src 'self' data:; "
                         "manifest-src 'self'; base-uri 'none'; form-action 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if CERT:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        ip = self.client_ip()
        if locked_out(ip):
            self._send("too many attempts", "text/plain", 429)
            return

        if not self._authed():
            record_failure(ip)
            # Constant delay on failure: slows guessing and flattens any
            # residual timing signal.
            time.sleep(1.0)
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="PolyBot"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        clear_failures(ip)

        path = self.path.split("?")[0]
        try:
            if path == "/manifest.webmanifest":
                self._send(MANIFEST, "application/manifest+json")
            elif path == "/icon.png":
                self._send(ICON_PNG, "image/png")
            elif path == "/api/status":
                self._send(json.dumps(snapshot(), default=str),
                           "application/json")
            elif path in ("/", "/index.html"):
                self._send(page(snapshot()))
            else:
                self._send("not found", "text/plain", 404)
        except Exception as exc:
            self._send(f"<h2>Dashboard error</h2><pre>{html.escape(str(exc))}</pre>",
                       code=500)


def main():
    if not PASSWORD:
        print("WARNING: DASH_PASSWORD is empty — the page is unauthenticated.")
    elif len(PASSWORD) < 12:
        print("WARNING: DASH_PASSWORD is short; use 16+ random characters.")

    httpd = ThreadingHTTPServer((BIND, PORT), Handler)

    scheme = "http"
    if CERT and CERTKEY:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(CERT, CERTKEY)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        scheme = "https"
    else:
        print("WARNING: no TLS — the password crosses the network in clear text.")

    print(f"dashboard on {scheme}://{BIND}:{PORT}  db={DB_PATH}  "
          f"auth={'on' if PASSWORD else 'OFF'}  "
          f"lockout={MAX_FAILURES} tries / {LOCKOUT_SECONDS:.0f}s", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
