"""
close_and_reset.py — One-shot script to:
  1. Cancel all pending algo orders (OCO stop/TP) on OKX
  2. Close all open perpetual swap positions at market
  3. Wipe the Cynosure SQLite database for a fresh start

Run from the Cynosure directory:
    python close_and_reset.py

Uses the API keys from config.yaml directly (no MCP server needed).
"""

import os
import sys
import time
import yaml
from dotenv import load_dotenv
from okx import Trade, Account


def load_config(path="config.yaml"):
    load_dotenv()
    with open(path) as f:
        raw = yaml.safe_load(f)
    okx = raw.get("apis", {}).get("okx", {})
    # Resolve env vars the same way config.py does — .env takes priority over yaml values
    raw.setdefault("apis", {}).setdefault("okx", {})
    raw["apis"]["okx"]["api_key"]    = os.getenv("OKX_API_KEY")    or okx.get("api_key", "")
    raw["apis"]["okx"]["secret_key"] = os.getenv("OKX_SECRET_KEY") or okx.get("secret_key", "")
    raw["apis"]["okx"]["passphrase"] = os.getenv("OKX_PASSPHRASE") or okx.get("passphrase", "")
    raw["apis"]["okx"]["flag"]       = os.getenv("OKX_FLAG")       or str(okx.get("flag", "0"))
    return raw


def main():
    cfg = load_config()
    okx_cfg = cfg["apis"]["okx"]

    api_key    = okx_cfg["api_key"]
    secret_key = okx_cfg["secret_key"]
    passphrase = okx_cfg["passphrase"]
    flag       = str(okx_cfg["flag"])  # "0"=live, "1"=demo

    print(f"Mode: {'LIVE' if flag == '0' else 'DEMO'}")
    print(f"API key: {api_key[:8]}...")

    trade_api   = Trade.TradeAPI(api_key, secret_key, passphrase, False, flag)
    account_api = Account.AccountAPI(api_key, secret_key, passphrase, False, flag)

    # ------------------------------------------------------------------
    # Step 1: Cancel all pending algo orders (OCO stop/TP)
    # ------------------------------------------------------------------
    print("\n[1/3] Fetching pending algo orders...")
    try:
        algo_resp = trade_api.order_algos_list(ordType="oco")
        algos = algo_resp.get("data", [])
        print(f"      Found {len(algos)} pending OCO algo orders.")
        if algos:
            cancel_list = [{"algoId": a["algoId"], "instId": a["instId"]} for a in algos]
            result = trade_api.cancel_algo_order(cancel_list)
            cancelled = result.get("data", [])
            errors = [r for r in cancelled if r.get("sCode") != "0"]
            print(f"      Cancelled {len(cancelled) - len(errors)} | Errors: {len(errors)}")
            for e in errors:
                print(f"      ! {e.get('instId')} — {e.get('sMsg')}")
        time.sleep(1)
    except Exception as e:
        print(f"      ! Algo cancel failed: {e}")

    # ------------------------------------------------------------------
    # Step 2: Close all open positions at market
    # ------------------------------------------------------------------
    print("\n[2/3] Fetching open positions...")
    try:
        pos_resp = account_api.get_positions(instType="SWAP")
        positions = [p for p in pos_resp.get("data", []) if float(p.get("pos", 0) or 0) != 0]
        print(f"      Found {len(positions)} open positions.")

        for p in positions:
            inst_id = p["instId"]
            pos_sz  = float(p.get("pos", 0) or 0)
            side    = "sell" if pos_sz > 0 else "buy"
            sz      = abs(pos_sz)
            td_mode = "isolated" if "SWAP" in inst_id else "cash"

            print(f"      Closing {inst_id}: {pos_sz} contracts -> market {side} {sz}")
            try:
                result = trade_api.place_order(
                    instId=inst_id,
                    tdMode=td_mode,
                    side=side,
                    ordType="market",
                    sz=str(sz),
                    reduceOnly=True,
                )
                orders = result.get("data", [])
                if orders and orders[0].get("sCode") == "0":
                    print(f"      OK {inst_id} closed (ordId: {orders[0].get('ordId')})")
                else:
                    msg = orders[0].get("sMsg") if orders else result
                    print(f"      ! {inst_id} close failed: {msg}")
            except Exception as e:
                print(f"      ! {inst_id} exception: {e}")
            time.sleep(0.3)

    except Exception as e:
        print(f"      ! Position fetch failed: {e}")

    # ------------------------------------------------------------------
    # Step 3: Wipe SQLite database
    # ------------------------------------------------------------------
    print("\n[3/3] Clearing Cynosure database...")
    try:
        import db
        db.init_db()   # ensure position_meta table exists before clearing
        db.clear_all()
        print("      Database wiped — fresh start ready.")
    except Exception as e:
        print(f"      ! DB clear failed: {e}")

    print("\nDone. Bot is ready with the new watchlist.")
    print("Start with: python main.py")


if __name__ == "__main__":
    confirm = input(
        "\nThis will CLOSE ALL OPEN POSITIONS and WIPE the database.\n"
        "Type 'yes' to confirm: "
    )
    if confirm.strip().lower() != "yes":
        print("Aborted.")
        sys.exit(0)
    main()
