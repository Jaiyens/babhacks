"""Simple Bot — moving-average crossover trading bot."""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone

from dotenv import load_dotenv
from liquidtrading import LiquidClient

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SYMBOL = "xyz:BRENTOIL"
CANDLE_INTERVAL = "1m"
MA_PERIOD = 20              # number of candles for the simple moving average
POLL_INTERVAL = 15          # seconds between price checks
TRADE_SIZE_USD = None        # None = use entire available balance
LEVERAGE = 20
DEAD_SPACE = 0.05           # $0.05 threshold to avoid whipsaw trades
TAKE_PROFIT_PCT = 10.0      # auto-close position at +10% gain
PROMPT_COOLDOWN = 120       # seconds before re-prompting the same action after decline
API_RETRIES = 3             # retries per API call on transient auth errors
API_RETRY_DELAY = 1.5       # seconds between retries

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("simple_bot.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("simple_bot")

# Suppress noisy HTTP request logs from httpx/httpcore
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Moving average helpers
# ---------------------------------------------------------------------------


def _retry(fn, description: str):
    """Call *fn* up to API_RETRIES times, pausing between attempts so the
    SDK generates a fresh timestamp on each try."""
    for attempt in range(1, API_RETRIES + 1):
        try:
            return fn()
        except Exception as exc:
            is_last = attempt == API_RETRIES
            if is_last:
                log.error("%s failed after %d attempts: %s", description, API_RETRIES, exc)
                return None
            log.debug("%s attempt %d failed (%s), retrying…", description, attempt, exc)
            time.sleep(API_RETRY_DELAY)
    return None


def fetch_ma(client: LiquidClient, symbol: str) -> float | None:
    """Fetch recent candles and return the simple moving average of close prices."""
    def _call():
        candles = client.get_candles(
            symbol=symbol,
            interval=CANDLE_INTERVAL,
            limit=MA_PERIOD,
        )
        if len(candles) < MA_PERIOD:
            log.warning("Only got %d candles, need %d for MA", len(candles), MA_PERIOD)
            return None
        closes = [c.close for c in candles]
        return sum(closes) / len(closes)
    return _retry(_call, "fetch_ma")


def get_price(client: LiquidClient, symbol: str) -> float | None:
    """Return the current mark price for the symbol."""
    def _call():
        return client.get_ticker(symbol).mark_price
    return _retry(_call, "get_price")


# ---------------------------------------------------------------------------
# Position helpers
# ---------------------------------------------------------------------------


def current_position(client: LiquidClient, symbol: str):
    """Return the open position for *symbol*, or None."""
    def _call():
        for pos in client.get_positions():
            if pos.symbol == symbol:
                return pos
        return None
    return _retry(_call, "get_positions")


def get_account_info(client: LiquidClient):
    """Return the account object, or None on failure."""
    def _call():
        return client.get_account()
    return _retry(_call, "get_account")


# ---------------------------------------------------------------------------
# Trade execution
# ---------------------------------------------------------------------------


def confirm(prompt: str) -> bool:
    try:
        answer = input(f"\n⚠️  {prompt} [y/N]: ").strip().lower()
        return answer in ("y", "yes")
    except EOFError:
        return False


def execute_buy(client: LiquidClient, symbol: str, price: float, ma: float,
                reason: str = "MA crossover") -> str:
    """Open a long position. Returns 'ok', 'declined', or 'error'."""
    try:
        account = client.get_account()
        real_available = account.equity - account.margin_used
        size = TRADE_SIZE_USD if TRADE_SIZE_USD else real_available
        if size < 15.0:
            log.info("Insufficient real balance ($%.2f equity - $%.2f margin = $%.2f < $15 minimum). Skipping BUY.",
                     account.equity, account.margin_used, real_available)
            return "error"

        log.info(">>> AUTO BUY (%s): $%.2f of %s at %dx | price $%.2f > MA $%.2f",
                 reason, size, symbol, LEVERAGE, price, ma)

        for attempt in range(1, API_RETRIES + 1):
            try:
                order = client.place_order(
                    symbol=symbol,
                    side="buy",
                    type="market",
                    size=size,
                    leverage=LEVERAGE,
                )
                log.info("BUY order placed: %s (status: %s)", order.order_id, order.status)
                return "ok"
            except Exception as exc:
                if attempt < API_RETRIES:
                    log.warning("BUY attempt %d failed (%s), retrying in %.1fs…",
                                attempt, exc, API_RETRY_DELAY)
                    time.sleep(API_RETRY_DELAY)
                else:
                    log.error("BUY failed after %d attempts: %s", API_RETRIES, exc)
        return "error"
    except Exception as exc:
        log.error("BUY execution failed: %s", exc)
        return "error"


def execute_sell(client: LiquidClient, symbol: str, price: float, ma: float,
                 reason: str = "MA crossover") -> str:
    """Close the entire position. Returns 'ok', 'declined', or 'error'."""
    try:
        log.info(">>> AUTO SELL (%s): closing %s | price $%.2f < MA $%.2f",
                 reason, symbol, price, ma)

        for attempt in range(1, API_RETRIES + 1):
            try:
                result = client.close_position(symbol)
                log.info("Position closed: %s — %s", result.status, result.message)
                return "ok"
            except Exception as exc:
                if attempt < API_RETRIES:
                    log.warning("SELL attempt %d failed (%s), retrying in %.1fs…",
                                attempt, exc, API_RETRY_DELAY)
                    time.sleep(API_RETRY_DELAY)
                else:
                    log.error("SELL failed after %d attempts: %s", API_RETRIES, exc)
        return "error"
    except Exception as exc:
        log.error("SELL execution failed: %s", exc)
        return "error"


# ---------------------------------------------------------------------------
# Startup banner
# ---------------------------------------------------------------------------


def print_startup(client: LiquidClient, symbol: str):
    log.info("=" * 60)
    log.info("  SIMPLE BOT — MA crossover")
    log.info("=" * 60)

    try:
        account = client.get_account()
        log.info("Equity:    $%.2f", account.equity)
        log.info("Available: $%.2f", account.available_balance)
    except Exception as exc:
        log.error("Account fetch failed: %s", exc)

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
        log.error("Positions fetch failed: %s", exc)

    price = get_price(client, symbol)
    if price is not None:
        log.info("Current %s price: $%.2f", symbol, price)

    ma = fetch_ma(client, symbol)
    if ma is not None:
        log.info("Current %d-period %s MA: $%.2f", MA_PERIOD, CANDLE_INTERVAL, ma)

    log.info("Dead-space threshold: $%.2f", DEAD_SPACE)
    log.info("Poll interval: %ds", POLL_INTERVAL)
    log.info("=" * 60)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def main():
    load_dotenv(".env.local")
    load_dotenv()

    api_key = os.getenv("LIQUID_API_KEY")
    api_secret = os.getenv("LIQUID_API_SECRET")
    if not api_key or not api_secret:
        log.error("Set LIQUID_API_KEY and LIQUID_API_SECRET in .env.local")
        return

    client = LiquidClient(api_key=api_key, api_secret=api_secret)
    symbol = SYMBOL

    print_startup(client, symbol)

    # Tracks the last time we prompted for each action so we don't nag
    # the user every 15 s if they decline.
    last_prompt: dict[str, float] = {"BUY": 0.0, "SELL": 0.0}

    try:
        while True:
            time.sleep(POLL_INTERVAL)
            now = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")

            price = get_price(client, symbol)
            ma = fetch_ma(client, symbol)
            account = get_account_info(client)
            pos = current_position(client, symbol)

            if price is None or ma is None:
                log.warning("[%s] Skipping cycle — missing data", now)
                continue

            is_long = pos is not None and pos.side == "long"
            diff = price - ma

            # Determine signal label
            if diff > DEAD_SPACE:
                signal = "BUY"
            elif diff < -DEAD_SPACE:
                signal = "SELL"
            else:
                signal = "HOLD (dead space)"

            # --- Print status block ---
            log.info("─" * 55)
            log.info("  %s  |  Signal: %s", now, signal)
            log.info("─" * 55)
            log.info("  Price:  $%.2f   MA(20): $%.2f   Diff: %+.4f", price, ma, diff)
            if account:
                real_avail = account.equity - account.margin_used
                log.info("  Equity: $%.2f   Margin used: $%.2f   Free: $%.2f",
                         account.equity, account.margin_used, real_avail)
            if is_long:
                log.info("  Position: LONG  size=%.4f  entry=$%.2f  pnl=%+.2f  lev=%.0fx",
                         pos.size, pos.entry_price, pos.unrealized_pnl, pos.leverage)
                if pos.mark_price:
                    log.info("  Mark: $%.2f  Liq: %s",
                             pos.mark_price,
                             f"${pos.liquidation_price:.2f}" if pos.liquidation_price else "N/A")
            else:
                log.info("  Position: FLAT (no open position)")
            log.info("─" * 55)

            # --- Take profit: close if position is up 10%+ ---
            if is_long and pos.entry_price > 0:
                gain_pct = ((price - pos.entry_price) / pos.entry_price) * 100 * pos.leverage
                if gain_pct >= TAKE_PROFIT_PCT:
                    log.info(">>> TAKE PROFIT: %.1f%% gain (entry $%.2f → $%.2f at %.0fx). Closing.",
                             gain_pct, pos.entry_price, price, pos.leverage)
                    result = execute_sell(client, symbol, price, ma, f"take profit {gain_pct:.1f}%")
                    if result == "ok":
                        last_prompt["BUY"] = 0.0
                    continue

            # --- Signal: price clearly ABOVE MA → should be long ---
            if diff > DEAD_SPACE:
                should_buy = False
                reason = ""
                if not is_long:
                    should_buy = True
                    reason = "price above MA, no position"
                elif account and (account.equity - account.margin_used) >= 15.0:
                    real_avail = account.equity - account.margin_used
                    should_buy = True
                    reason = f"price above MA, adding to position (${real_avail:.2f} real balance free)"

                if should_buy:
                    elapsed = time.time() - last_prompt["BUY"]
                    if elapsed >= PROMPT_COOLDOWN:
                        result = execute_buy(client, symbol, price, ma, reason)
                        if result == "ok":
                            last_prompt["SELL"] = 0.0
                        elif result == "declined":
                            last_prompt["BUY"] = time.time()
                    else:
                        remaining = int(PROMPT_COOLDOWN - elapsed)
                        log.info("Signal=BUY but cooldown active (%ds). Waiting.", remaining)
                else:
                    log.info("Position matches signal. Fully invested. Holding long.")

            # --- Signal: price clearly BELOW MA → should be flat ---
            elif diff < -DEAD_SPACE:
                if is_long:
                    elapsed = time.time() - last_prompt["SELL"]
                    if elapsed >= PROMPT_COOLDOWN:
                        reason = "price below MA, still holding"
                        result = execute_sell(client, symbol, price, ma, reason)
                        if result == "ok":
                            last_prompt["BUY"] = 0.0
                        elif result == "declined":
                            last_prompt["SELL"] = time.time()
                        # "error" → no cooldown, will retry next cycle
                    else:
                        remaining = int(PROMPT_COOLDOWN - elapsed)
                        log.info("Signal=SELL but cooldown active (%ds). Waiting.", remaining)
                else:
                    log.info("No position, below MA. Standing by.")

    except KeyboardInterrupt:
        log.info("\nShutting down Simple Bot. Goodbye.")
    finally:
        client.close()


if __name__ == "__main__":
    main()
