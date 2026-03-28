"""
Process Watchdog

Monitors the Cynosure main process and sends Telegram alerts
via status_mcp.py if the agent crashes or goes silent.

Usage: python watchdog.py --pid-file memory/cynosure.pid
Can be run as a separate process or as a Windows/Linux service.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger("cynosure.watchdog")

PID_FILE = "memory/cynosure.pid"
HEARTBEAT_FILE = "memory/heartbeat.json"
MAX_SILENCE_MINUTES = 30  # alert if no heartbeat for this long during market hours


def write_pid(pid_file: str = PID_FILE):
    """Write current process PID to file. Call from main.py at startup."""
    os.makedirs(os.path.dirname(pid_file), exist_ok=True)
    with open(pid_file, "w") as f:
        f.write(str(os.getpid()))


def write_heartbeat(heartbeat_file: str = HEARTBEAT_FILE):
    """Write a heartbeat timestamp. Call from the agent's analysis loop."""
    os.makedirs(os.path.dirname(heartbeat_file), exist_ok=True)
    with open(heartbeat_file, "w") as f:
        json.dump({"timestamp": str(datetime.now()), "pid": os.getpid()}, f)


def is_process_alive(pid: int) -> bool:
    """Check if a process with the given PID is running."""
    try:
        if sys.platform == "win32":
            import ctypes
            SYNCHRONIZE = 0x100000
            handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        else:
            os.kill(pid, 0)
            return True
    except (OSError, ProcessLookupError):
        return False


def read_pid(pid_file: str = PID_FILE) -> int | None:
    if not os.path.exists(pid_file):
        return None
    try:
        return int(Path(pid_file).read_text().strip())
    except (ValueError, OSError):
        return None


def read_heartbeat(heartbeat_file: str = HEARTBEAT_FILE) -> datetime | None:
    if not os.path.exists(heartbeat_file):
        return None
    try:
        data = json.loads(Path(heartbeat_file).read_text())
        return datetime.fromisoformat(data["timestamp"])
    except Exception:
        return None



async def send_telegram_alert(message: str, bot_token: str, chat_id: str):
    """Send a Telegram message directly via the Bot API (HTML parse mode)."""
    try:
        import aiohttp
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        async with aiohttp.ClientSession() as session:
            await session.post(url, json={
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
            })
        logger.info(f"telegram | sent | {message[:60]}")
    except Exception as e:
        logger.error(f"Failed to send Telegram alert: {e}")


class Watchdog:
    """
    Monitors the main Cynosure process.
    Alerts via Telegram if the process crashes or goes silent.
    """

    def __init__(
        self,
        pid_file: str = PID_FILE,
        heartbeat_file: str = HEARTBEAT_FILE,
        check_interval_seconds: int = 60,
        max_silence_minutes: int = MAX_SILENCE_MINUTES,
        telegram_token: str = "",
        telegram_chat_id: str = "",
        auto_restart: bool = False,
        main_command: list[str] | None = None,
    ):
        self.pid_file = pid_file
        self.heartbeat_file = heartbeat_file
        self.check_interval = check_interval_seconds
        self.max_silence = timedelta(minutes=max_silence_minutes)
        self.tg_token = telegram_token
        self.tg_chat_id = telegram_chat_id
        self.auto_restart = auto_restart
        self.main_command = main_command or [sys.executable, "main.py"]
        self._restart_times: list[datetime] = []
        self._max_restarts = 5
        self._restart_window = timedelta(minutes=30)

    async def _alert(self, message: str):
        logger.warning(f"watchdog | {message}")
        if self.tg_token and self.tg_chat_id:
            await send_telegram_alert(f"🚨 Cynosure Watchdog: {message}", self.tg_token, self.tg_chat_id)

    async def _restart_process(self):
        now = datetime.now()
        # Evict restarts outside the rolling window
        self._restart_times = [t for t in self._restart_times if now - t < self._restart_window]

        if len(self._restart_times) >= self._max_restarts:
            await self._alert(
                f"Max restarts ({self._max_restarts} in {self._restart_window.seconds // 60} min) "
                f"reached. Manual intervention required."
            )
            return

        import subprocess
        attempt = len(self._restart_times) + 1
        self._restart_times.append(now)
        logger.info(f"restarting | attempt {attempt}/{self._max_restarts}")
        await self._alert(f"Restarting Cynosure (attempt {attempt})...")

        # Exponential backoff
        await asyncio.sleep(min(30 * (2 ** (attempt - 1)), 300))
        subprocess.Popen(self.main_command)

    async def run(self):
        logger.info(f"watchdog | started | interval={self.check_interval}s")
        await self._alert("Watchdog started — monitoring Cynosure.")

        while True:
            await asyncio.sleep(self.check_interval)

            pid = read_pid(self.pid_file)

            # Check process alive
            if pid is None:
                if self.auto_restart:
                    await self._alert("PID file missing — process may have crashed.")
                    await self._restart_process()
                else:
                    await self._alert("PID file missing — Cynosure may not be running.")
                continue

            if not is_process_alive(pid):
                await self._alert(f"Process {pid} is dead.")
                if self.auto_restart:
                    await self._restart_process()
                continue

            # Check heartbeat — OKX trades 24/7, always monitor
            last_beat = read_heartbeat(self.heartbeat_file)
            if last_beat is None:
                await self._alert("No heartbeat file found during market hours.")
            elif datetime.now() - last_beat > self.max_silence:
                age = datetime.now() - last_beat
                await self._alert(
                    f"No heartbeat for {age.seconds // 60} min (max {self.max_silence.seconds // 60} min). "
                    f"Agent may be frozen."
                )


async def _main():
    parser = argparse.ArgumentParser(description="Cynosure Watchdog")
    parser.add_argument("--pid-file", default=PID_FILE)
    parser.add_argument("--heartbeat-file", default=HEARTBEAT_FILE)
    parser.add_argument("--interval", type=int, default=60, help="Check interval (seconds)")
    parser.add_argument("--silence-limit", type=int, default=MAX_SILENCE_MINUTES, help="Max silence (minutes)")
    parser.add_argument("--telegram-token", default=os.getenv("TELEGRAM_BOT_TOKEN", ""))
    parser.add_argument("--telegram-chat-id", default=os.getenv("TELEGRAM_CHAT_ID", ""))
    parser.add_argument("--auto-restart", action="store_true", help="Auto-restart on crash")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

    dog = Watchdog(
        pid_file=args.pid_file,
        heartbeat_file=args.heartbeat_file,
        check_interval_seconds=args.interval,
        max_silence_minutes=args.silence_limit,
        telegram_token=args.telegram_token,
        telegram_chat_id=args.telegram_chat_id,
        auto_restart=args.auto_restart,
    )
    await dog.run()


if __name__ == "__main__":
    asyncio.run(_main())
