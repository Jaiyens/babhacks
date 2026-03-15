"""Oil Sentinel — geopolitical news-driven Brent Oil trading bot."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import quote

import anthropic
import requests
from dotenv import load_dotenv
from liquidtrading import LiquidClient

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

POLL_INTERVAL = 60          # seconds between news checks
TRADE_COOLDOWN = 600        # 10 minutes after a trade before allowing another
BUY_SIZE_USD = 15.0         # USD notional per BUY_MORE order (minimum on Liquid)
LEVERAGE = 20
SEVERITY_THRESHOLD = 9      # minimum Claude severity to act
HEADLINE_MAX_AGE_MIN = 10   # only consider headlines from the last N minutes

OIL_SYMBOL = "xyz:BRENTOIL"  # hardcoded — confirmed from get_markets()

RSS_QUERIES = [
    "brent oil Iran",
    "crude oil attack",
    "OPEC emergency",
    "Strait of Hormuz",
    "oil sanctions",
    "Middle East war oil",
]

SYSTEM_PROMPT = """You are an oil market geopolitical analyst monitoring headlines for a trader who is ALREADY LONG on Brent crude oil at 20x leverage.

CRITICAL CONTEXT — the following are ALREADY PRICED IN and should NOT trigger any action:
- The ongoing Iran war and US-Iran military conflict
- Iran's closure of the Strait of Hormuz (already happened, already priced in)
- Brent crude trading above $100/barrel
- Ongoing attacks on shipping in the Strait of Hormuz region
- Current sanctions on Iran
- Any news that is a continuation of the existing conflict

These headlines are all from the LAST 10 MINUTES ONLY. Your job is to detect NEW, SUDDEN escalations or de-escalations BEYOND the current situation.

Only flag as severity 9+ if something represents a BRAND NEW development such as:
- A ceasefire or peace deal (oil would DROP — recommend SELL_ALL)
- Iran reopening the Strait of Hormuz (oil would DROP — recommend SELL_ALL)
- A NEW country entering the war (major escalation beyond current conflict)
- Nuclear weapon use or threat
- OPEC emergency meeting announcing drastic production changes
- A massive NEW attack on Saudi/Iraqi oil infrastructure (not the ongoing Iran situation)
- Full US ground invasion of Iran (beyond current airstrikes)

DO NOT flag as severe:
- Ongoing war coverage, battle updates, casualty reports from the existing conflict
- Oil price movements or analyst commentary
- Diplomatic statements, UN meetings, routine political rhetoric
- Rumors, unconfirmed reports, social media speculation
- Anything that is a continuation of the status quo

Respond ONLY in this JSON format, no other text:
{"is_major_event": true/false, "severity": 1-10, "event_summary": "brief description", "oil_direction": "UP" or "DOWN", "recommended_action": "BUY_MORE" or "SELL_ALL" or "HOLD", "reasoning": "one sentence"}

Default to HOLD. You should almost ALWAYS return HOLD with severity 1-3. Only use severity 9-10 for genuinely unprecedented new developments."""

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("oil_sentinel.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("oil_sentinel")

# ---------------------------------------------------------------------------
# News fetching
# ---------------------------------------------------------------------------

RSS_URL = "https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"


def _parse_rss_items(xml: str) -> list[tuple[str, datetime | None]]:
    """Extract (title, pubDate) pairs from RSS XML."""
    items: list[tuple[str, datetime | None]] = []
    for item_match in re.finditer(r"<item>(.*?)</item>", xml, re.DOTALL):
        block = item_match.group(1)
        title_m = re.search(r"<title>(.*?)</title>", block)
        if not title_m:
            continue
        title = title_m.group(1).strip()
        title = re.sub(r"<!\[CDATA\[(.*?)]]>", r"\1", title).strip()
        title = unescape(title)
        if not title or title == "Google News":
            continue
        pub_dt = None
        pub_m = re.search(r"<pubDate>(.*?)</pubDate>", block)
        if pub_m:
            try:
                pub_dt = parsedate_to_datetime(pub_m.group(1))
            except Exception:
                pass
        items.append((title, pub_dt))
    return items


def fetch_headlines() -> list[str]:
    """Pull headlines from Google News RSS, filtered to the last N minutes."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=HEADLINE_MAX_AGE_MIN)
    headlines: list[str] = []
    total_raw = 0

    for query in RSS_QUERIES:
        url = RSS_URL.format(query=quote(query))
        try:
            resp = requests.get(url, timeout=10)
            resp.raise_for_status()
            items = _parse_rss_items(resp.text)
            total_raw += len(items)
            for title, pub_dt in items:
                if pub_dt is None:
                    continue  # skip items with no timestamp
                if pub_dt >= cutoff:
                    headlines.append(title)
        except Exception as exc:
            log.warning("RSS fetch failed for %r: %s", query, exc)

    # deduplicate while preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for h in headlines:
        if h not in seen:
            seen.add(h)
            unique.append(h)

    log.info("RSS: %d total items, %d within last %d min", total_raw, len(unique), HEADLINE_MAX_AGE_MIN)
    return unique


# ---------------------------------------------------------------------------
# Claude analysis
# ---------------------------------------------------------------------------


def analyze_headlines(claude: anthropic.Anthropic, headlines: list[str]) -> dict:
    """Send headlines to Claude and parse the JSON verdict."""
    if not headlines:
        return {"is_major_event": False, "severity": 0, "recommended_action": "HOLD",
                "event_summary": "No headlines found", "oil_direction": "HOLD",
                "reasoning": "No news to analyze"}

    joined = "\n".join(f"- {h}" for h in headlines[:50])  # cap to avoid huge prompts
    try:
        resp = claude.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=500,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": f"Here are the latest headlines:\n\n{joined}"}],
        )
        text = resp.content[0].text.strip()
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        return json.loads(text)
    except json.JSONDecodeError:
        log.error("Claude returned non-JSON: %s", text)
        return {"is_major_event": False, "severity": 0, "recommended_action": "HOLD",
                "event_summary": "Parse error", "oil_direction": "HOLD",
                "reasoning": "Failed to parse Claude response"}
    except Exception as exc:
        log.error("Claude API error: %s", exc)
        return {"is_major_event": False, "severity": 0, "recommended_action": "HOLD",
                "event_summary": "API error", "oil_direction": "HOLD",
                "reasoning": str(exc)}


# ---------------------------------------------------------------------------
# Trade execution
# ---------------------------------------------------------------------------


def confirm(prompt: str) -> bool:
    """Ask the user for y/n confirmation in the terminal."""
    try:
        answer = input(f"\n⚠️  {prompt} [y/N]: ").strip().lower()
        return answer in ("y", "yes")
    except EOFError:
        return False


def execute_trade(client: LiquidClient, symbol: str, action: str, analysis: dict) -> bool:
    """Execute a trade on Liquid with user confirmation. Returns True if a trade was placed."""
    try:
        if action == "BUY_MORE":
            account = client.get_account()
            available = account.available_balance
            if available < BUY_SIZE_USD:
                log.info("Insufficient balance — $%.2f available < $%.2f minimum. Skipping BUY.",
                         available, BUY_SIZE_USD)
                return False

            log.info(">>> PROPOSED TRADE: BUY $%.2f of %s at %dx leverage", BUY_SIZE_USD, symbol, LEVERAGE)
            log.info("    Reason: %s (severity %s)", analysis.get("event_summary"), analysis.get("severity"))
            log.info("    Available balance: $%.2f", available)

            if not confirm(f"Execute BUY ${BUY_SIZE_USD} {symbol} at {LEVERAGE}x leverage?"):
                log.info("Trade REJECTED by user.")
                return False

            order = client.place_order(
                symbol=symbol,
                side="buy",
                type="market",
                size=BUY_SIZE_USD,
                leverage=LEVERAGE,
            )
            log.info("BUY order placed: %s (status: %s)", order.order_id, order.status)
            return True

        elif action == "SELL_ALL":
            log.info(">>> PROPOSED TRADE: CLOSE entire %s position", symbol)
            log.info("    Reason: %s (severity %s)", analysis.get("event_summary"), analysis.get("severity"))

            if not confirm(f"Close ALL positions on {symbol}?"):
                log.info("Trade REJECTED by user.")
                return False

            result = client.close_position(symbol)
            log.info("Position closed: %s — %s", result.status, result.message)
            return True
    except Exception as exc:
        log.error("Trade execution failed (%s): %s", action, exc)
    return False


# ---------------------------------------------------------------------------
# Symbol discovery
# ---------------------------------------------------------------------------


def verify_symbol(client: LiquidClient, symbol: str) -> bool:
    """Verify the symbol exists and print nearby oil-related markets."""
    markets = client.get_markets()
    oil_markets = [m for m in markets if "OIL" in m["symbol"].upper() or "BRENT" in m["symbol"].upper()]
    log.info("=== Oil-related Markets ===")
    for m in oil_markets:
        marker = " <-- USING" if m["symbol"] == symbol else ""
        log.info("  %s  (ticker: %s, max_leverage: %s)%s",
                 m["symbol"], m["ticker"], m.get("max_leverage"), marker)
    return any(m["symbol"] == symbol for m in markets)


# ---------------------------------------------------------------------------
# Startup info
# ---------------------------------------------------------------------------


def print_startup(client: LiquidClient, symbol: str):
    """Print account state and current oil price at launch."""
    log.info("=" * 60)
    log.info("  OIL SENTINEL — starting up")
    log.info("=" * 60)

    try:
        account = client.get_account()
        log.info("Account equity:    $%.2f", account.equity)
        log.info("Available balance: $%.2f", account.available_balance)
        log.info("Margin used:       $%.2f", account.margin_used)
    except Exception as exc:
        log.error("Failed to fetch account: %s", exc)

    try:
        positions = client.get_positions()
        if positions:
            log.info("--- Open Positions ---")
            for pos in positions:
                log.info("  %s %s  size=%.4f  entry=%.2f  pnl=%.2f  lev=%.1fx",
                         pos.symbol, pos.side, pos.size, pos.entry_price,
                         pos.unrealized_pnl, pos.leverage)
        else:
            log.info("No open positions.")
    except Exception as exc:
        log.error("Failed to fetch positions: %s", exc)

    try:
        ticker = client.get_ticker(symbol)
        log.info("Current %s price: $%.2f", symbol, ticker.mark_price)
    except Exception as exc:
        log.error("Failed to fetch ticker for %s: %s", symbol, exc)

    log.info("=" * 60)
    log.info("Monitoring every %ds | Trade cooldown %ds | Severity threshold %d+",
             POLL_INTERVAL, TRADE_COOLDOWN, SEVERITY_THRESHOLD)
    log.info("=" * 60)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def main():
    load_dotenv(".env.local")
    load_dotenv()

    api_key = os.getenv("LIQUID_API_KEY")
    api_secret = os.getenv("LIQUID_API_SECRET")
    anthropic_key = os.getenv("ANTHROPIC_API_KEY")

    if not api_key or not api_secret:
        log.error("Set LIQUID_API_KEY and LIQUID_API_SECRET in .env")
        return
    if not anthropic_key:
        log.error("Set ANTHROPIC_API_KEY in .env")
        return

    client = LiquidClient(api_key=api_key, api_secret=api_secret)
    claude = anthropic.Anthropic(api_key=anthropic_key)

    symbol = OIL_SYMBOL
    if not verify_symbol(client, symbol):
        log.error("Symbol %s not found on Liquid. Check available markets above.", symbol)
        return
    log.info("Using symbol: %s", symbol)

    print_startup(client, symbol)

    last_trade_time = 0.0

    try:
        while True:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            log.info("--- Cycle at %s ---", now)

            headlines = fetch_headlines()
            log.info("Fetched %d recent headlines", len(headlines))
            if headlines:
                for h in headlines[:5]:
                    log.info("  >> %s", h)

            analysis = analyze_headlines(claude, headlines)
            log.info("Claude analysis: severity=%s action=%s summary=%s",
                     analysis.get("severity"), analysis.get("recommended_action"),
                     analysis.get("event_summary"))

            action = analysis.get("recommended_action", "HOLD")
            severity = analysis.get("severity", 0)

            if action != "HOLD" and severity >= SEVERITY_THRESHOLD:
                elapsed = time.time() - last_trade_time
                if elapsed < TRADE_COOLDOWN:
                    remaining = int(TRADE_COOLDOWN - elapsed)
                    log.info("Trade cooldown active (%ds remaining). Skipping.", remaining)
                else:
                    if execute_trade(client, symbol, action, analysis):
                        last_trade_time = time.time()
            else:
                log.info("Holding. No action needed.")

            log.info("Sleeping %ds...\n", POLL_INTERVAL)
            time.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        log.info("\nShutting down Oil Sentinel. Goodbye.")
    finally:
        client.close()


if __name__ == "__main__":
    main()
