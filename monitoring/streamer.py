"""
Crypto Streamer — event-driven analysis triggers via OKX WebSocket.

Connects to OKX's public WebSocket and subscribes to the tickers channel
for all watchlist instruments. Fires a callback when:
  - Price moves > threshold % in a 5-minute window
  - 24h volume is unusually high relative to baseline

OKX public WebSocket endpoint: wss://ws.okx.com:8443/ws/v5/public
"""

import asyncio
import json
import logging
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Callable, Optional

logger = logging.getLogger("cynosure.streamer")

OKX_WS_PUBLIC = "wss://ws.okx.com:8443/ws/v5/public"

try:
    import websockets
    _WS_AVAILABLE = True
except ImportError:
    _WS_AVAILABLE = False
    logger.info("websockets not installed — real-time streaming disabled. Run: pip install websockets")


class PriceWindow:
    """Tracks recent prices to detect significant moves."""

    def __init__(self, window_minutes: int = 5, move_threshold_pct: float = 2.0):
        self.window = window_minutes
        self.threshold = move_threshold_pct
        self._prices: deque = deque(maxlen=600)

    def add(self, price: float, timestamp: datetime):
        self._prices.append((timestamp, price))
        self._prune(timestamp)

    def _prune(self, now: datetime):
        cutoff = now - timedelta(minutes=self.window)
        while self._prices and self._prices[0][0] < cutoff:
            self._prices.popleft()

    def is_significant_move(self) -> bool:
        if len(self._prices) < 2:
            return False
        oldest_price = self._prices[0][1]
        latest_price = self._prices[-1][1]
        if oldest_price <= 0:
            return False
        change_pct = abs((latest_price - oldest_price) / oldest_price * 100)
        return change_pct >= self.threshold


class CryptoStreamer:
    """
    Connects to OKX public WebSocket and fires callbacks on significant price events.
    """

    def __init__(
        self,
        watchlist: list[str],
        on_significant_move: Callable[[str, float], None],
        move_threshold_pct: float = 2.0,
        volume_spike_multiplier: float = 3.0,
        cooldown_minutes: int = 15,
    ):
        self.watchlist = list(watchlist)
        self._on_move = on_significant_move
        self._move_threshold = move_threshold_pct
        self._volume_multiplier = volume_spike_multiplier
        self._cooldown = timedelta(minutes=cooldown_minutes)

        self._windows: dict[str, PriceWindow] = defaultdict(
            lambda: PriceWindow(window_minutes=5, move_threshold_pct=move_threshold_pct)
        )
        self._baseline_vols: dict[str, float] = {}
        self._last_fired: dict[str, datetime] = {}
        self._stop_event: Optional[asyncio.Event] = None

    def update_watchlist(self, tickers: list[str]):
        self.watchlist = list(tickers)

    def set_avg_volumes(self, volumes: dict[str, float]):
        self._baseline_vols = volumes

    async def start(self):
        if not _WS_AVAILABLE:
            logger.warning("websockets not installed — streamer inactive.")
            return

        self._stop_event = asyncio.Event()
        logger.info(f"stream | starting | {len(self.watchlist)} instruments")

        while not self._stop_event.is_set():
            try:
                await self._connect_and_stream()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"stream | reconnecting in 5s | {e}")
                await asyncio.sleep(5)

    async def _connect_and_stream(self):
        subscribe_args = [
            {"channel": "tickers", "instId": inst_id}
            for inst_id in self.watchlist
        ]
        subscribe_msg = json.dumps({"op": "subscribe", "args": subscribe_args})

        async with websockets.connect(OKX_WS_PUBLIC, ping_interval=20, ping_timeout=10) as ws:
            await ws.send(subscribe_msg)
            logger.info("stream | connected")

            async for raw_msg in ws:
                if self._stop_event and self._stop_event.is_set():
                    break

                try:
                    msg = json.loads(raw_msg)
                except json.JSONDecodeError:
                    continue

                # Handle ping from OKX
                if msg == "pong" or msg.get("event") == "pong":
                    continue

                data_list = msg.get("data", [])
                for ticker_data in data_list:
                    self._process_ticker(ticker_data)

    def _process_ticker(self, data: dict):
        inst_id = data.get("instId", "")
        last_str = data.get("last", "0")
        vol_str = data.get("vol24h", "0")

        try:
            price = float(last_str)
            volume = float(vol_str)
        except (ValueError, TypeError):
            return

        if price <= 0:
            return

        now = datetime.now()
        window = self._windows[inst_id]
        window.add(price, now)

        # Price move trigger
        if window.is_significant_move():
            self._try_fire(inst_id, price, now)
            return

        # Volume spike trigger
        baseline = self._baseline_vols.get(inst_id, 0)
        if baseline > 0 and volume > baseline * self._volume_multiplier:
            logger.info(f"[{inst_id}] vol spike | {volume:.0f} vs baseline {baseline:.0f}")
            self._try_fire(inst_id, price, now)

    def _try_fire(self, inst_id: str, price: float, now: datetime):
        last = self._last_fired.get(inst_id)
        if last and (now - last) < self._cooldown:
            return
        self._last_fired[inst_id] = now
        logger.info(f"[{inst_id}] move trigger | @ {price:.4f}")
        self._on_move(inst_id, price)

    async def stop(self):
        if self._stop_event:
            self._stop_event.set()


class NullStreamer:
    """Drop-in replacement when streaming is disabled."""
    def update_watchlist(self, tickers): pass
    def set_avg_volumes(self, volumes): pass
    async def start(self): pass
    async def stop(self): pass
