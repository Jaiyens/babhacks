import os
from dotenv import load_dotenv
from liquidtrading import LiquidClient

load_dotenv()

client = LiquidClient(
    api_key=os.getenv("LIQUID_API_KEY"),
    api_secret=os.getenv("LIQUID_API_SECRET"),
)

# --- Connectivity check ---
ticker = client.get_ticker("BTC-PERP")
print(f"BTC mark price: ${ticker.mark_price:,.2f}")

# --- Account info ---
account = client.get_account()
print(f"Equity: ${account.equity:,.2f}")
print(f"Available: ${account.available_balance:,.2f}")

# --- Open positions ---
positions = client.get_positions()
if positions:
    for pos in positions:
        print(f"  {pos.symbol} {pos.side} {pos.size} @ {pos.entry_price}")
else:
    print("No open positions.")
