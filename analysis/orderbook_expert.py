import json

def analyze(ob_raw) -> str:
    """
    Perform a deep heuristic analysis of an L2 orderbook snapshot.
    Returns a compact summary string for the LLM router.
    """
    try:
        if isinstance(ob_raw, str):
            try:
                ob_raw = json.loads(ob_raw)
            except json.JSONDecodeError:
                return "Orderbook formatting error: could not decode JSON"
        
        if not isinstance(ob_raw, dict):
            return "Orderbook unavailable: empty or invalid dictionary"
            
        bids = ob_raw.get("bids", [])
        asks = ob_raw.get("asks", [])
        
        if not bids or not asks:
            return "Orderbook empty: missing bids or asks"

        # Parse Bids and Asks: structure is [price, size, num_orders, int_orders]
        parsed_bids = [(float(level[0]), float(level[1])) for level in bids]
        parsed_asks = [(float(level[0]), float(level[1])) for level in asks]

        best_bid = parsed_bids[0][0]
        best_ask = parsed_asks[0][0]
        
        # 1. Calculate OIB (Orderbook Imbalance) up to 10 levels
        total_bid_size = sum(size for _, size in parsed_bids)
        total_ask_size = sum(size for _, size in parsed_asks)

        oib = 0.0
        if total_bid_size + total_ask_size > 0:
            oib = (total_bid_size - total_ask_size) / (total_bid_size + total_ask_size)
            
        oib_sentiment = "Extreme Bullish" if oib > 0.5 else "Bullish" if oib > 0.1 else "Extreme Bearish" if oib < -0.5 else "Bearish" if oib < -0.1 else "Neutral"
        
        # 2. Detect "Whale Walls" (Significant single price levels with anomaly size)
        avg_bid_size = total_bid_size / len(parsed_bids) if parsed_bids else 1
        avg_ask_size = total_ask_size / len(parsed_asks) if parsed_asks else 1
        
        whale_bids = [price for price, size in parsed_bids if size > avg_bid_size * 3]
        whale_asks = [price for price, size in parsed_asks if size > avg_ask_size * 3]
        
        wall_summary = ""
        if whale_bids and whale_asks:
            wall_summary = f"| Whale bid support near {whale_bids[0]} and ask resistance near {whale_asks[0]}"
        elif whale_bids:
            wall_summary = f"| Whale bid wall detected near {whale_bids[0]} (Bullish support)"
        elif whale_asks:
            wall_summary = f"| Whale ask wall detected near {whale_asks[0]} (Bearish resistance)"
            
        # 3. Simulate slippage (market depth shock)
        # What is the price impact of a market order eating 50% of the visible depth?
        target_size = (total_bid_size + total_ask_size) / 2.0
        
        cum_bid = 0.0
        slippage_bid_price = best_bid
        for price, size in parsed_bids:
            cum_bid += size
            slippage_bid_price = price
            if cum_bid >= target_size:
                break
                
        cum_ask = 0.0
        slippage_ask_price = best_ask
        for price, size in parsed_asks:
            cum_ask += size
            slippage_ask_price = price
            if cum_ask >= target_size:
                break
                
        bid_slippage_pct = ((best_bid - slippage_bid_price) / best_bid) * 100
        ask_slippage_pct = ((slippage_ask_price - best_ask) / best_ask) * 100
        
        slippage_profile = "Liquid (tight)" if bid_slippage_pct < 0.2 and ask_slippage_pct < 0.2 else "Thin (high slippage risk)"
        
        return (
            f"OIB: {oib:+.2f} ({oib_sentiment}). "
            f"Spread: {best_bid}/{best_ask}. "
            f"Depth profile: {slippage_profile} "
            f"{wall_summary}"
        )

    except Exception as e:
        return f"Orderbook analysis failed: {str(e)}"
