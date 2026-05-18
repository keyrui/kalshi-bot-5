"""
Kalshi Trading Bot (API Key version)
=====================================
- Authenticates via Kalshi API key (no email/password, no 2FA issues)
- Scans markets every 5 minutes
- Buys YES or NO on markets with >= 65% implied probability
- Risks 5% of available balance per trade
- Runs on Windows, requires Python 3.8+

Setup:
  pip install requests python-dotenv

Usage:
  1. Create a .env file next to this script with:
       KALSHI_API_KEY=your_api_key_here
  2. Run:  python kalshi_bot.py
"""

import os
import sys
import time
import logging
import requests
from dotenv import load_dotenv

load_dotenv()

# ── Config ────────────────────────────────────────────────────────────────────

API_KEY       = os.getenv("KALSHI_API_KEY", "")
RISK_PCT      = 0.05        # 5% of balance per trade
MIN_PROB      = 0.65        # only trade markets at >= 65% probability
SCAN_INTERVAL = 300         # 5 minutes in seconds
MAX_OPEN      = 10          # max concurrent open positions
BASE_URL      = "https://trading-api.kalshi.com/trade-api/v2"

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("kalshi_bot.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("kalshi_bot")

# ── Session setup ─────────────────────────────────────────────────────────────

session = requests.Session()
session.headers.update({
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
})

# ── State ─────────────────────────────────────────────────────────────────────

open_pos  = {}
scan_num  = 0

# ── API helpers ───────────────────────────────────────────────────────────────

def get_balance_cents() -> int:
    resp = session.get(f"{BASE_URL}/portfolio/balance", timeout=15)
    resp.raise_for_status()
    return resp.json().get("balance", 0)


def get_open_markets(limit: int = 200) -> list:
    params = {"limit": limit, "status": "open"}
    resp = session.get(f"{BASE_URL}/markets", params=params, timeout=15)
    resp.raise_for_status()
    return resp.json().get("markets", [])


def get_open_positions() -> list:
    resp = session.get(f"{BASE_URL}/portfolio/positions", timeout=15)
    resp.raise_for_status()
    return resp.json().get("market_positions", [])


def place_order(ticker: str, side: str, count: int) -> dict:
    payload = {
        "ticker":          ticker,
        "client_order_id": f"bot_{ticker}_{int(time.time())}",
        "type":            "market",
        "action":          "buy",
        "side":            side,
        "count":           count,
    }
    resp = session.post(f"{BASE_URL}/portfolio/orders", json=payload, timeout=15)
    if not resp.ok:
        log.error("Order failed (%s): %s", resp.status_code, resp.text)
        return {}
    return resp.json()

# ── Core logic ────────────────────────────────────────────────────────────────

def implied_prob(market: dict) -> tuple:
    yes_bid = market.get("yes_bid", 0)
    yes_ask = market.get("yes_ask", 0)
    no_bid  = market.get("no_bid",  0)
    no_ask  = market.get("no_ask",  0)

    yes_mid = (yes_bid + yes_ask) / 2 / 100
    no_mid  = (no_bid  + no_ask)  / 2 / 100

    if yes_mid >= MIN_PROB:
        return "yes", yes_mid
    if no_mid >= MIN_PROB:
        return "no", no_mid
    return None, 0.0


def contracts_to_buy(stake_cents: int, side: str, market: dict) -> int:
    ask_cents = market.get(f"{side}_ask", 0)
    if ask_cents <= 0:
        return 0
    price = ask_cents / 100
    dollars = stake_cents / 100
    return max(1, int(dollars / price))


def sync_open_positions():
    global open_pos
    try:
        positions = get_open_positions()
        live_tickers = {p.get("ticker") for p in positions if p.get("position", 0) != 0}
        closed = [t for t in list(open_pos) if t not in live_tickers]
        for t in closed:
            log.info("Position closed/resolved: %s", t)
            del open_pos[t]
    except Exception as exc:
        log.warning("Could not sync positions: %s", exc)


def scan_and_trade():
    global scan_num
    scan_num += 1
    log.info("── Scan #%d ──────────────────────────────────", scan_num)

    sync_open_positions()

    if len(open_pos) >= MAX_OPEN:
        log.info("At max open positions (%d/%d). Skipping.", len(open_pos), MAX_OPEN)
        return

    balance_cents = get_balance_cents()
    stake_cents   = int(balance_cents * RISK_PCT)
    log.info("Balance: $%.2f | Stake: $%.2f | Open: %d/%d",
             balance_cents / 100, stake_cents / 100, len(open_pos), MAX_OPEN)

    if stake_cents < 100:
        log.warning("Stake too small ($%.2f). Skipping.", stake_cents / 100)
        return

    markets = get_open_markets()
    log.info("Fetched %d open markets.", len(markets))

    placed = 0
    for mkt in markets:
        if len(open_pos) >= MAX_OPEN:
            break

        ticker = mkt.get("ticker", "")
        title  = mkt.get("title", ticker)

        if ticker in open_pos:
            continue

        side, prob = implied_prob(mkt)
        if side is None:
            continue

        count = contracts_to_buy(stake_cents, side, mkt)
        if count < 1:
            continue

        log.info("Opportunity: %-50s  side=%-3s  prob=%.1f%%  contracts=%d",
                 title[:50], side.upper(), prob * 100, count)

        result = place_order(ticker, side, count)
        if result:
            order_id = result.get("order", {}).get("order_id", "?")
            log.info("✓ Order placed  ticker=%-20s  order_id=%s", ticker, order_id)
            open_pos[ticker] = {"side": side, "count": count, "prob": prob, "stake_cents": stake_cents}
            placed += 1
            time.sleep(0.5)
        else:
            log.warning("✗ Order failed for %s", ticker)

    if placed == 0:
        log.info("No new trades placed this scan.")
    else:
        log.info("Placed %d new trade(s) this scan.", placed)

# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    if not API_KEY:
        print("\nERROR: Missing API key.")
        print("Create a .env file with:  KALSHI_API_KEY=your_api_key_here\n")
        sys.exit(1)

    log.info("Kalshi Trading Bot starting up.")
    log.info("Settings: risk=%.0f%%  min_prob=%.0f%%  scan_interval=%ds  max_open=%d",
             RISK_PCT * 100, MIN_PROB * 100, SCAN_INTERVAL, MAX_OPEN)

    try:
        balance = get_balance_cents()
        log.info("API key valid. Balance: $%.2f", balance / 100)
    except requests.HTTPError as exc:
        log.error("API key rejected (%s). Check KALSHI_API_KEY in Railway Variables.", exc)
        sys.exit(1)

    try:
        while True:
            try:
                scan_and_trade()
            except requests.HTTPError as exc:
                log.error("HTTP error: %s", exc)
            except requests.ConnectionError as exc:
                log.error("Connection error: %s", exc)
            except Exception as exc:
                log.exception("Unexpected error: %s", exc)

            log.info("Sleeping %ds until next scan...\n", SCAN_INTERVAL)
            time.sleep(SCAN_INTERVAL)

    except KeyboardInterrupt:
        log.info("Bot stopped by user (Ctrl+C).")


if __name__ == "__main__":
    main()
