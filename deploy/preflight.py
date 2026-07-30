"""
preflight.py — verify this host can reach everything the bot needs.

Run from the project directory with the venv's python. Exits non-zero if
anything the CONFIGURED setup depends on is unreachable, so setup.sh can
refuse to install a service that would sit there failing.

Tests the configured PRICE_SOURCE specifically. An earlier version hardcoded
Binance, which returns HTTP 451 from US IP ranges — that made the check fail
on exactly the free-tier hosts this is meant to run on, even when the bot
was configured to use Coinbase and would have worked fine.
"""

import asyncio
import json
import os
import socket
import sys
from datetime import datetime, timedelta, timezone

# Python puts THIS script's directory (deploy/) on sys.path, not the project
# root, so `import config` fails when invoked as `python deploy/preflight.py`.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
import websockets

from config import CONFIG
from price_feed import fetch_candle_open, symbols_for, ws_url_for

failures: list[str] = []


def ok(label: str, detail: str = "") -> None:
    print(f"  [ ok ] {label:26} {detail}")


def bad(label: str, detail: str = "") -> None:
    failures.append(label)
    print(f"  [FAIL] {label:26} {detail}")


async def main() -> None:
    syms = symbols_for()
    assets = [a for a in CONFIG.TRADED_ASSETS if a in syms]

    print(f"price source: {CONFIG.PRICE_SOURCE} | assets: {assets}\n")

    print("DNS")
    for host in ("gamma-api.polymarket.com", "clob.polymarket.com"):
        try:
            ok(host, socket.gethostbyname(host))
        except Exception as e:
            bad(host, str(e))

    print("\nPolymarket")
    async with httpx.AsyncClient(follow_redirects=True) as c:
        for label, url in (
            ("Gamma markets", f"{CONFIG.GAMMA_API_URL}/markets?limit=1"),
            ("CLOB book", f"{CONFIG.CLOB_API_URL}/prices-history?market=1&startTs=1&endTs=2"),
        ):
            try:
                r = await c.get(url, timeout=20)
                (ok if r.status_code == 200 else bad)(label, f"HTTP {r.status_code}")
            except Exception as e:
                bad(label, f"{type(e).__name__}: {e}")

        print(f"\nPrice source ({CONFIG.PRICE_SOURCE})")
        minute = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(
            second=0, microsecond=0)
        for asset in assets:
            sym = syms[asset]
            try:
                price = await fetch_candle_open(c, minute, sym)
                if price and price > 0:
                    ok(f"{asset} candle open", f"{sym} = {price:,.2f}")
                else:
                    bad(f"{asset} candle open", f"{sym} returned {price}")
            except Exception as e:
                bad(f"{asset} candle open", f"{type(e).__name__}: {e}")

    print("\nWebSocket")
    for asset in assets:
        sym = syms[asset]
        url = ws_url_for(sym)
        try:
            async with websockets.connect(url, ping_interval=15, open_timeout=20) as ws:
                if CONFIG.PRICE_SOURCE == "coinbase":
                    await ws.send(json.dumps({
                        "type": "subscribe", "product_ids": [sym],
                        "channels": ["ticker"]}))
                price = None
                for _ in range(40):
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                    raw = (msg.get("price") if msg.get("type") == "ticker"
                           else msg.get("c") or msg.get("p"))
                    if raw:
                        price = float(raw)
                        break
                if price:
                    ok(f"{asset} live tick", f"{sym} = {price:,.2f}")
                else:
                    bad(f"{asset} live tick", "connected but no tick received")
        except Exception as e:
            bad(f"{asset} live tick", f"{type(e).__name__}: {str(e)[:60]}")

    print()
    if failures:
        print(f"PREFLIGHT FAILED: {len(failures)} check(s) — {', '.join(failures)}")
        sys.exit(1)
    print("PREFLIGHT PASSED — this host can run the bot.")


asyncio.run(main())
