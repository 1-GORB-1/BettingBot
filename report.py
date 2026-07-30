"""
report.py — One-glance performance report for the paper portfolio.

    python report.py

Prints a console summary and writes `report.html` — a self-contained page
(no external assets, works offline) with stat tiles, the equity curve, and
open/settled position tables. Light and dark mode follow your OS setting.

Read-only: safe to run any time, including while main.py is trading.
"""

import html as html_mod
from datetime import datetime

from config import CONFIG
from db import Database

REPORT_PATH = "report.html"


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def usd(x: float) -> str:
    return f"${x:,.2f}"


def signed_usd(x: float) -> str:
    return f"{'+' if x >= 0 else '-'}${abs(x):,.2f}"


def short_ts(iso: str) -> str:
    """'2026-07-28T14:05:00+00:00' -> '07-28 14:05' (UTC)."""
    try:
        return datetime.fromisoformat(iso).strftime("%m-%d %H:%M")
    except (ValueError, TypeError):
        return str(iso)


def esc(s) -> str:
    return html_mod.escape(str(s if s is not None else ""))


# ---------------------------------------------------------------------------
# Equity curve SVG (single series -> no legend; hover tooltip via JS below)
# ---------------------------------------------------------------------------

def build_equity_svg(points: list[tuple[str, float]]) -> str:
    """
    points: [(label, equity), ...] — first point is the starting balance,
    then equity after each settled trade, in chronological order. X spacing
    is per-event (one step per settlement), not wall-clock time.
    """
    W, H = 720, 260
    PAD_L, PAD_R, PAD_T, PAD_B = 62, 18, 14, 34
    plot_w, plot_h = W - PAD_L - PAD_R, H - PAD_T - PAD_B

    if len(points) < 2:
        return (
            f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Equity curve">'
            f'<text x="{W/2}" y="{H/2}" text-anchor="middle" class="empty-note">'
            f"No settled trades yet — run main.py and check back."
            f"</text></svg>"
        )

    values = [v for _, v in points]
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    lo -= span * 0.10
    hi += span * 0.10

    def x(i: int) -> float:
        return PAD_L + plot_w * i / (len(points) - 1)

    def y(v: float) -> float:
        return PAD_T + plot_h * (1 - (v - lo) / (hi - lo))

    # Horizontal gridlines + y tick labels (4 ticks, recessive hairlines).
    grid, ticks = [], []
    for k in range(4):
        v = lo + (hi - lo) * k / 3
        yy = y(v)
        grid.append(
            f'<line x1="{PAD_L}" y1="{yy:.1f}" x2="{W - PAD_R}" y2="{yy:.1f}" class="grid"/>'
        )
        ticks.append(
            f'<text x="{PAD_L - 8}" y="{yy + 4:.1f}" text-anchor="end" class="tick">'
            f"${v:,.0f}</text>"
        )

    # Sparse x labels: first, middle, last event. Edge labels anchor inward
    # so they never clip outside the viewBox.
    xlabels = []
    last = len(points) - 1
    for i in sorted({0, last // 2, last}):
        label = "start" if i == 0 else short_ts(points[i][0])
        anchor = "start" if i == 0 else ("end" if i == last else "middle")
        xlabels.append(
            f'<text x="{x(i):.1f}" y="{H - 10}" text-anchor="{anchor}" class="tick">'
            f"{esc(label)}</text>"
        )

    # Reference line at the starting balance (what break-even looks like).
    y0 = y(values[0])
    baseline = (
        f'<line x1="{PAD_L}" y1="{y0:.1f}" x2="{W - PAD_R}" y2="{y0:.1f}" class="baseline"/>'
    )

    path = "M " + " L ".join(f"{x(i):.1f} {y(v):.1f}" for i, (_, v) in enumerate(points))

    # Invisible >=20px hit targets per point; JS shows the dot + tooltip.
    hits = []
    for i, (label, v) in enumerate(points):
        label_txt = "Start" if i == 0 else f"Settled {short_ts(label)}"
        hits.append(
            f'<circle cx="{x(i):.1f}" cy="{y(v):.1f}" r="10" class="hit" '
            f'data-label="{esc(label_txt)}" data-value="{usd(v)}"/>'
        )

    return (
        f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Equity curve">'
        + "".join(grid) + baseline + "".join(ticks) + "".join(xlabels)
        + f'<path d="{path}" class="series"/>'
        + f'<line class="crosshair" x1="0" y1="{PAD_T}" x2="0" y2="{H - PAD_B}" visibility="hidden"/>'
        + f'<circle class="dot" r="4" visibility="hidden"/>'
        + "".join(hits)
        + "</svg>"
    )


# ---------------------------------------------------------------------------
# Page assembly
# ---------------------------------------------------------------------------

def pnl_cell(pnl: float) -> str:
    """PnL with sign, arrow icon, and color — never color alone."""
    cls = "pos" if pnl >= 0 else "neg"
    arrow = "&#9650;" if pnl >= 0 else "&#9660;"  # ▲ / ▼
    return f'<span class="{cls}"><span class="ic">{arrow}</span> {signed_usd(pnl)}</span>'


def pnl_cell_pct(diff: float) -> str:
    """Percentage-point delta with sign, arrow icon, and color."""
    cls = "pos" if diff >= 0 else "neg"
    arrow = "&#9650;" if diff >= 0 else "&#9660;"
    return f'<span class="{cls}"><span class="ic">{arrow}</span> {diff * 100:+.1f}pp</span>'


def build_html(
    summary: dict,
    curve,
    open_pos: list[dict],
    settled: list[dict],
    calibration: list[dict],
    shadow: dict | None = None,
) -> str:
    s = summary

    # What mode produced these numbers. Once the exit rule is shadowed the
    # "sold early" count freezes, which reads as a fault unless it is said.
    if CONFIG.EXITS_ENABLED:
        exit_state = ("<b>Exit rule: selling.</b> It closes positions early "
                      "when it fires, so some bets never reach the finish.")
    else:
        exit_state = ("<b>Exit rule: watching only.</b> It records what it "
                      "would sell but sells nothing — every bet now runs to "
                      "the finish. Any “sold early” figures below are from "
                      "while it was still selling.")
    if shadow and shadow.get("n_decided"):
        d = shadow["delta_total"]
        verdict = ("selling would be ahead" if d > 0
                   else "holding is ahead" if d < 0 else "level")
        exit_state += (
            f" Since then it has wanted to sell {shadow['n_signalled']} times; "
            f"on the {shadow['n_decided']} already settled, selling would have "
            f"kept ${shadow['shadow_total']:+.2f} against ${shadow['hold_total']:+.2f} "
            f"actually paid by holding — {verdict} by ${abs(d):.2f}, "
            f"right {shadow['exit_better']} times out of {shadow['n_decided']}.")
    elif shadow and shadow.get("n_signalled"):
        exit_state += (f" It has wanted to sell {shadow['n_signalled']} times "
                       f"since; none of those markets have settled yet.")
    win_rate = f"{s['win_rate']:.0%}" if s["win_rate"] is not None else "—"
    record = f"{s['wins']}W · {s['losses']}L · {s['pushes']}P"
    pnl = s["realized_pnl"]

    # Calibration: win rate must beat the average price paid — buying at
    # 0.60 and winning 60% of the time is zero edge.
    cal_rows = ""
    for b in calibration:
        diff = b["win_rate"] - b["avg_price"]
        cal_rows += (
            f"<tr><td>{esc(b['band'])}</td>"
            f"<td class='num'>{b['n']}</td>"
            f"<td class='num'>{b.get('from_exits', 0) or '—'}</td>"
            f"<td class='num'>{b['avg_price']:.3f}</td>"
            f"<td class='num'>{b['win_rate']:.0%}</td>"
            f"<td class='num'>{pnl_cell_pct(diff)}</td></tr>"
        )
    if calibration:
        # The per-band rows hide the sample size, which is the thing the whole
        # experiment is waiting on. Total it, and show progress toward the
        # configured target.
        cal_n = sum(b["n"] for b in calibration)
        cal_ex = sum(b.get("from_exits", 0) for b in calibration)
        cal_paid = sum(b["avg_price"] * b["n"] for b in calibration) / cal_n
        cal_won = sum(b["win_rate"] * b["n"] for b in calibration) / cal_n
        cal_rows += (
            f"<tr class='total'><td><b>All fills</b></td>"
            f"<td class='num'><b>{cal_n}</b></td>"
            f"<td class='num'>{cal_ex or '—'}</td>"
            f"<td class='num'>{cal_paid:.3f}</td>"
            f"<td class='num'>{cal_won:.0%}</td>"
            f"<td class='num'>{pnl_cell_pct(cal_won - cal_paid)}</td></tr>"
        )
        target = CONFIG.CALIBRATION_TARGET_FILLS
        pct = min(cal_n / target * 100, 100)
        cal_progress = (
            f"<div class='note'><b>{cal_n} of ~{target} fills</b> needed before this "
            f"table means anything — {pct:.0f}% of the way there."
            f"<div class='bar'><span style='width:{pct:.1f}%'></span></div></div>"
        )
    else:
        cal_progress = ""
    cal_rows = cal_rows or "<tr><td colspan='6' class='empty'>No settled fills yet.</td></tr>"

    settled_rows = "".join(
        f"<tr><td>{esc(short_ts(p['settled_at']))}</td>"
        f"<td class='q'>{esc(p['market_question'])}</td>"
        f"<td>{esc(p['outcome'])}</td>"
        f"<td class='num'>{p['entry_price']:.3f}</td>"
        f"<td class='num'>{p['resolved_price']:.2f}</td>"
        f"<td class='num'>{pnl_cell(p['pnl_usd'])}</td></tr>"
        for p in settled
    ) or "<tr><td colspan='6' class='empty'>Nothing settled yet.</td></tr>"

    open_rows = "".join(
        f"<tr><td>{esc(short_ts(p['opened_at']))}</td>"
        f"<td class='q'>{esc(p['market_question'])}</td>"
        f"<td>{esc(p['outcome'])}</td>"
        f"<td class='num'>{p['entry_price']:.3f}</td>"
        f"<td class='num'>{usd(p['cost_usd'])}</td>"
        f"<td>{esc(short_ts(p['end_date']))}</td></tr>"
        for p in open_pos
    ) or "<tr><td colspan='6' class='empty'>No open positions.</td></tr>"

    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    mode = "paper" if CONFIG.DRY_RUN else "LIVE"

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BTC Bot — Performance</title>
<style>
  :root {{
    color-scheme: light;
    --page:      #f9f9f7;  --surface: #fcfcfb;
    --ink:       #0b0b0b;  --ink-2:   #52514e;  --muted: #898781;
    --grid:      #e1e0d9;  --axis:    #c3c2b7;
    --border:    rgba(11,11,11,0.10);
    --series-1:  #2a78d6;
    --good:      #006300;  --bad:     #d03b3b;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      color-scheme: dark;
      --page:      #0d0d0d;  --surface: #1a1a19;
      --ink:       #ffffff;  --ink-2:   #c3c2b7;  --muted: #898781;
      --grid:      #2c2c2a;  --axis:    #383835;
      --border:    rgba(255,255,255,0.10);
      --series-1:  #3987e5;
      --good:      #0ca30c;  --bad:     #d03b3b;
    }}
  }}
  * {{ box-sizing: border-box; margin: 0; }}
  body {{
    background: var(--page); color: var(--ink);
    font: 15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
    padding: 28px 20px 48px;
  }}
  .wrap {{ max-width: 860px; margin: 0 auto; }}
  h1 {{ font-size: 20px; font-weight: 650; }}
  .sub {{ color: var(--ink-2); font-size: 13px; margin: 2px 0 20px; }}
  .tiles {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 16px; }}
  .tile {{ background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }}
  .tile .k {{ color: var(--muted); font-size: 12px; letter-spacing: .02em; }}
  .tile .v {{ font-size: 26px; font-weight: 650; margin-top: 2px; }}
  .tile .d {{ color: var(--ink-2); font-size: 12px; margin-top: 2px; }}
  .pos {{ color: var(--good); }} .neg {{ color: var(--bad); }}
  .ic {{ font-size: 11px; }}
  .card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 16px; margin-bottom: 16px; }}
  .card h2 {{ font-size: 14px; font-weight: 650; margin-bottom: 10px; }}
  .card .note {{ color: var(--muted); font-size: 12px; margin-top: 8px; }}
  svg {{ width: 100%; height: auto; display: block; }}
  .grid {{ stroke: var(--grid); stroke-width: 1; }}
  .baseline {{ stroke: var(--axis); stroke-width: 1; stroke-dasharray: 4 4; }}
  .tick, .empty-note {{ fill: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; }}
  .empty-note {{ font-size: 13px; }}
  .series {{ fill: none; stroke: var(--series-1); stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }}
  .hit {{ fill: transparent; cursor: pointer; }}
  .dot {{ fill: var(--series-1); stroke: var(--surface); stroke-width: 2; }}
  .crosshair {{ stroke: var(--axis); stroke-width: 1; }}
  #tip {{
    position: fixed; pointer-events: none; visibility: hidden; z-index: 10;
    background: var(--surface); border: 1px solid var(--border); border-radius: 8px;
    padding: 6px 10px; font-size: 12px; box-shadow: 0 4px 14px rgba(0,0,0,.12);
  }}
  #tip .tv {{ font-weight: 650; font-variant-numeric: tabular-nums; }}
  #tip .tl {{ color: var(--ink-2); }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th {{ text-align: left; color: var(--muted); font-weight: 500; font-size: 12px; padding: 4px 8px; border-bottom: 1px solid var(--grid); }}
  td {{ padding: 6px 8px; border-bottom: 1px solid var(--grid); vertical-align: top; }}
  tr:last-child td {{ border-bottom: none; }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
  td.q {{ color: var(--ink-2); max-width: 340px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  td.empty {{ color: var(--muted); text-align: center; padding: 14px; }}
  /* The all-fills summary row: separated from the bands, since it is the
     number the go-live decision actually turns on. */
  tr.total td {{ border-top: 2px solid var(--grid); border-bottom: none;
                 padding-top: 9px; }}
  .bar {{ height: 6px; border-radius: 3px; background: var(--grid);
          margin-top: 6px; overflow: hidden; }}
  .bar span {{ display: block; height: 100%; background: var(--good);
               border-radius: 3px; }}
  /* States which mode produced the numbers below it. */
  .card.banner {{ font-size: 13px; color: var(--ink-2); padding: 12px 14px; }}
  .card.banner b {{ color: var(--ink); }}
</style>
</head>
<body>
<div class="wrap">
  <h1>BTC Bot — Performance</h1>
  <div class="sub">{mode} mode · generated {generated} · {s["total_trades"]} trades logged</div>

  <div class="tiles">
    <div class="tile"><div class="k">Equity (at cost)</div>
      <div class="v">{usd(s["equity_at_cost"])}</div>
      <div class="d">started {usd(s["starting_balance"])}</div></div>
    <div class="tile"><div class="k">Realized PnL</div>
      <div class="v">{pnl_cell(pnl)}</div>
      <div class="d">settled trades only</div></div>
    <div class="tile"><div class="k">Win rate</div>
      <div class="v">{win_rate}</div>
      <div class="d">{record}</div></div>
    <div class="tile"><div class="k">Open positions</div>
      <div class="v">{s["open_positions_count"]}</div>
      <div class="d">{usd(s["open_positions_cost"])} at cost</div></div>
  </div>

  <div class="card">
    <h2>Equity curve — after each settled trade</h2>
    {build_equity_svg(curve)}
    <div class="note">Dashed line = starting balance. Open positions are carried at cost, so only settlements move the curve.</div>
  </div>

  <div class="card banner">{exit_state}</div>

  <div class="card">
    <h2>Calibration by entry price — the metric that matters</h2>
    <table>
      <tr><th>Price band</th><th class="num">Fills</th><th class="num">Sold early</th><th class="num">Avg paid</th><th class="num">Win rate</th><th class="num">Edge</th></tr>
      {cal_rows}
    </table>
    {cal_progress}
    <div class="note">Win rate must beat the average price paid (positive Edge) — buying at 0.60 and winning 60% of the time is zero edge. Needs a few hundred settled fills per band before it's trustworthy.</div>
    <div class="note">Bets the exit rule sold before the market resolved are counted here, scored on what the market went on to pay. Leaving them out measured only the bets the exit rule chose not to sell, which is a sample it selected rather than a sample of what the bot bought.</div>
  </div>

  <div class="card">
    <h2>Recently settled</h2>
    <table>
      <tr><th>Settled</th><th>Market</th><th>Side</th><th class="num">Entry</th><th class="num">Resolved</th><th class="num">PnL</th></tr>
      {settled_rows}
    </table>
  </div>

  <div class="card">
    <h2>Open positions</h2>
    <table>
      <tr><th>Opened</th><th>Market</th><th>Side</th><th class="num">Entry</th><th class="num">Cost</th><th>Expires</th></tr>
      {open_rows}
    </table>
  </div>
</div>
<div id="tip"><span class="tv"></span> <span class="tl"></span></div>
<script>
  // Hover layer: crosshair + tooltip on the equity curve points.
  const tip = document.getElementById("tip");
  const svg = document.querySelector(".card svg");
  if (svg) {{
    const cross = svg.querySelector(".crosshair");
    const dot = svg.querySelector(".dot");
    svg.querySelectorAll(".hit").forEach(h => {{
      h.addEventListener("mouseenter", e => {{
        const cx = h.getAttribute("cx"), cy = h.getAttribute("cy");
        if (cross) {{ cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.setAttribute("visibility", "visible"); }}
        if (dot) {{ dot.setAttribute("cx", cx); dot.setAttribute("cy", cy); dot.setAttribute("visibility", "visible"); }}
        tip.querySelector(".tv").textContent = h.dataset.value;
        tip.querySelector(".tl").textContent = "· " + h.dataset.label;
        tip.style.visibility = "visible";
      }});
      h.addEventListener("mousemove", e => {{
        tip.style.left = (e.clientX + 14) + "px";
        tip.style.top = (e.clientY - 10) + "px";
      }});
      h.addEventListener("mouseleave", () => {{
        tip.style.visibility = "hidden";
        if (cross) cross.setAttribute("visibility", "hidden");
        if (dot) dot.setAttribute("visibility", "hidden");
      }});
    }});
  }}
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def shadow_scoreboard(db) -> dict | None:
    """
    Score the exit rule's would-be sales that never happened.

    A shadow signal is identified by the data, not by a timestamp: an
    `exit_exit` decision on a position that never reached status EXITED is one
    the rule wanted and did not get. That stays right whichever way the flag
    has been flipped, so there is no constant to keep in sync.

    Only the FIRST signal per position counts — in selling mode that sale
    would have closed the position, so a later or better signal would flatter
    the rule.
    """
    try:
        from exit_rules import shadow_exit_ledger
    except Exception:
        return None
    with db._lock:
        sig = db._conn.execute(
            """SELECT MIN(timestamp) ts,
                      json_extract(snapshot_json,'$.position_id') pid,
                      limit_price bid, reasoning reason
               FROM decisions WHERE action='exit_exit'
                 AND json_extract(snapshot_json,'$.position_id') IS NOT NULL
               GROUP BY pid"""
        ).fetchall()
        if not sig:
            return None
        ids = [int(r["pid"]) for r in sig]
        marks = {
            int(p["id"]): dict(p) for p in db._conn.execute(
                f"""SELECT id, shares, cost_usd, status, pnl_usd,
                           market_question, outcome, entry_price
                    FROM positions WHERE id IN ({','.join('?' * len(ids))})
                      AND status != 'EXITED'""", ids).fetchall()
        }
    first = [{"position_id": int(r["pid"]), "bid": r["bid"],
              "timestamp": r["ts"], "reason": r["reason"] or ""}
             for r in sig if int(r["pid"]) in marks and r["bid"] is not None]
    return shadow_exit_ledger(first, marks) if first else None


def main() -> None:
    db = Database()
    try:
        summary = db.portfolio_summary()
        curve = db.equity_curve()
        open_pos = db.get_open_positions()
        settled = db.get_settled_positions(limit=15)
        calibration = db.calibration_buckets()

        db.print_summary()

        # State of the exit rule. Printed right under the portfolio because
        # "sold early" stops growing the moment it is shadowed, and without
        # this line that looks like a fault rather than a setting.
        if CONFIG.EXITS_ENABLED:
            print("\nExit rule: SELLING — it closes positions early when it "
                  "fires.")
        else:
            print("\nExit rule: WATCHING ONLY — it records what it would sell "
                  "but sells nothing;")
            print("           every bet now runs to the finish.")
        shadow = shadow_scoreboard(db)
        if shadow and shadow["n_signalled"]:
            d = shadow["delta_total"]
            verdict = ("selling would be ahead" if d > 0
                       else "holding is ahead" if d < 0 else "level")
            print(f"           {shadow['n_signalled']} would-be sales recorded, "
                  f"{shadow['n_decided']} of them scored.")
            if shadow["n_decided"]:
                print(f"           selling would keep ${shadow['shadow_total']:+.2f} "
                      f"vs ${shadow['hold_total']:+.2f} actually paid by holding "
                      f"(${d:+.2f}, {verdict});")
                print(f"           sell right {shadow['exit_better']}, "
                      f"hold right {shadow['hold_better']}.")

        # Which window lengths it evaluates versus acts on. Derived from the
        # question text so it works on rows written before this existed.
        from market_finder import WINDOW_ORDER, window_label
        agg = {}
        with db._lock:
            dec = db._conn.execute(
                "SELECT market_question, action FROM decisions "
                "WHERE action IN ('abstain','post_limit')").fetchall()
            pos = db._conn.execute(
                "SELECT market_question, status, pnl_usd, cost_usd "
                "FROM positions").fetchall()
        for r in dec:
            a = agg.setdefault(window_label(r["market_question"]),
                               {"seen": 0, "bet": 0, "n": 0, "w": 0, "l": 0,
                                "x": 0, "pnl": 0.0})
            a["seen"] += 1
            a["bet"] += (r["action"] == "post_limit")
        for r in pos:
            a = agg.setdefault(window_label(r["market_question"]),
                               {"seen": 0, "bet": 0, "n": 0, "w": 0, "l": 0,
                                "x": 0, "pnl": 0.0})
            a["n"] += 1
            a["pnl"] += float(r["pnl_usd"] or 0)
            a["w"] += r["status"] == "WON"
            a["l"] += r["status"] == "LOST"
            a["x"] += r["status"] == "EXITED"
        if agg:
            NAME = {"5m": "5 minute", "15m": "15 minute", "1h": "1 hour",
                    "4h": "4 hour", "1d": "daily"}
            order = ([k for k in WINDOW_ORDER if k in agg]
                     + sorted(k for k in agg if k not in WINDOW_ORDER))
            print("\nWhich markets it bets on:")
            print(f"  {'window':>10} {'seen':>7} {'bet':>5} {'rate':>7} "
                  f"{'record':>10} {'early':>6} {'pnl':>8}")
            for k in order:
                a = agg[k]
                rate = (a["bet"] / a["seen"] * 100) if a["seen"] else 0.0
                # "+1x" was cryptic and "— +4x" read like a rendering failure.
                # Own column, same wording as the phone dashboard.
                rec = f"{a['w']}W-{a['l']}L" if (a["w"] or a["l"]) else "—"
                early = f"{a['x']}" if a["x"] else "—"
                print(f"  {NAME.get(k, k):>10} {a['seen']:>7,} {a['bet']:>5} "
                      f"{rate:>6.1f}% {rec:>10} {early:>6} {a['pnl']:>+8.2f}")
            print("  'early' = sold before the market resolved; those still "
                  "count in calibration below.")

        if calibration:
            print("\nCalibration (win rate vs avg price paid, 5c bands):")
            for b in calibration:
                diff = (b["win_rate"] - b["avg_price"]) * 100
                early = (f" ({b['from_exits']} sold early)"
                         if b.get("from_exits") else "")
                print(
                    f"  {b['band']:>7}: {b['n']:4d} fills | paid {b['avg_price']:.3f} "
                    f"| won {b['win_rate']:.0%} | edge {diff:+.1f}pp{early}"
                )
            # A total, because the per-band rows hide how big the sample is —
            # and the sample size is the whole point of the experiment.
            n = sum(b["n"] for b in calibration)
            ex = sum(b.get("from_exits", 0) for b in calibration)
            paid = sum(b["avg_price"] * b["n"] for b in calibration) / n
            won = sum(b["win_rate"] * b["n"] for b in calibration) / n
            print(f"  {'TOTAL':>7}: {n:4d} fills | paid {paid:.3f} "
                  f"| won {won:.0%} | edge {(won-paid)*100:+.1f}pp")
            print(f"           {ex} of those were sold early and are scored on "
                  f"what the market paid afterwards.")
            tgt = CONFIG.CALIBRATION_TARGET_FILLS
            print(f"           {n} of ~{tgt} needed before this means anything "
                  f"({n/tgt*100:.0f}%).")

            # The old view, for comparison. Excluding early exits does not
            # just shrink the sample, it biases it: the exit rule chooses
            # which positions survive to resolve.
            strict = db.calibration_buckets(include_exits=False)
            if strict and ex:
                sn = sum(b["n"] for b in strict)
                sp = sum(b["avg_price"] * b["n"] for b in strict) / sn
                sw = sum(b["win_rate"] * b["n"] for b in strict) / sn
                print(f"\n  For comparison — held-to-the-end only (the old, "
                      f"biased view):")
                print(f"  {'':>7}  {sn:4d} fills | paid {sp:.3f} "
                      f"| won {sw:.0%} | edge {(sw-sp)*100:+.1f}pp")
                print(f"           The exit rule sells a particular kind of "
                      f"position, so this sample is the one it chose.")

        doc = build_html(summary, curve, open_pos, settled, calibration,
                         shadow)
        with open(REPORT_PATH, "w", encoding="utf-8") as f:
            f.write(doc)
        print(f"\nReport written to {REPORT_PATH} — open it in your browser.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
