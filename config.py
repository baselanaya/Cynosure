"""Configuration loader with hot-reload support."""

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from typing import Callable, Optional
import yaml
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger("cynosure.config")


@dataclass
class LLMConfig:
    model: str = "qwen3.5:4b"    # 4B sufficient for signal synthesis; 2x faster than 9B
    base_url: str = "http://localhost:11434"
    temperature: float = 0.1
    num_ctx: int = 3072           # MarketBrief ~600 tok + system prompt + output; 3072 with new signals
    num_predict: int = 400        # JSON output ~250 tok; 400 gives headroom
    think: bool = False           # Disable Qwen3 chain-of-thought thinking tokens
    ensemble_model: str = ""      # Optional second model for sanity check (e.g. qwen3.5:1.5b)
    da_confidence_min: float = 0.65   # 4A: Devil's Advocate fires when confidence ≥ this
    da_confidence_max: float = 0.80   # 4A: Devil's Advocate fires when confidence ≤ this


@dataclass
class GoalsConfig:
    target_annual_return_pct: float = 40.0
    max_drawdown_pct: float = 15.0
    focus: str = "momentum crypto perpetual swaps on OKX"
    mode: str = "paper"  # "paper" | "live"


@dataclass
class RiskConfig:
    min_ev_threshold: float = 0.005
    ev_lookback_days: int = 60
    max_position_size_pct: float = 5.0
    daily_loss_limit_pct: float = 5.0
    min_confidence: float = 0.75
    max_open_positions: int = 8
    max_daily_trades: int = 30
    min_signals_aligned: int = 3
    sector_limit_pct: float = 0.0        # Not applicable to crypto — disabled
    correlation_threshold: float = 0.85
    max_leverage: int = 3                # Maximum leverage for perpetual swaps
    max_consecutive_losses: int = 3      # Halt after N sequential losses
    max_ticker_loss_pct: float = 10.0   # Max cumulative loss per ticker over 14 days (%)


@dataclass
class TradingConfig:
    use_notional: bool = True
    default_order_notional: float = 50.0
    min_order_notional: float = 1.0
    use_trailing_stop: bool = True
    trail_percent: float = 2.5
    default_leverage: int = 1            # 1 = no leverage amplification
    min_hold_minutes: int = 60           # LLM exits blocked for this long after entry; OCO handles early exits


@dataclass
class ScheduleConfig:
    timezone: str = "UTC"
    analysis_interval_mins: int = 15    # How often to run the analysis cycle (24/7)
    scan_interval_mins: int = 60        # How often to run the opportunity scanner
    daily_review_hour: int = 0          # Hour (UTC) for daily performance review
    daily_review_minute: int = 0


@dataclass
class LoggingConfig:
    level: str = "INFO"
    trade_log: str = "logs/trades.jsonl"
    reasoning_log: str = "logs/reasoning.jsonl"
    console: bool = True


@dataclass
class StreamingConfig:
    enabled: bool = False
    move_threshold_pct: float = 2.0
    volume_spike_multiplier: float = 3.0
    cooldown_minutes: int = 15


@dataclass
class WatchdogConfig:
    enabled: bool = False
    auto_restart: bool = False
    check_interval_seconds: int = 60
    max_silence_minutes: int = 30
    telegram_token: str = ""
    telegram_chat_id: str = ""


@dataclass
class CacheConfig:
    ttl_seconds: int = 120  # MCP result cache TTL (0 = disabled)


@dataclass
class DashboardConfig:
    enabled: bool = False
    port: int = 8080


@dataclass
class MCPServerConfig:
    command: str
    args: list[str]
    env: dict[str, str]


@dataclass
class Config:
    llm: LLMConfig
    goals: GoalsConfig
    risk: RiskConfig
    trading: TradingConfig
    schedule: ScheduleConfig
    logging: LoggingConfig
    streaming: StreamingConfig
    watchdog: WatchdogConfig
    cache: CacheConfig
    dashboard: DashboardConfig
    watchlist: list[str]
    mcp_servers: dict[str, MCPServerConfig]
    apis: dict


_CREDENTIAL_KEYS = {"apis.okx.api_key", "apis.okx.secret_key", "apis.okx.passphrase"}


def _resolve_env_refs(value: str, apis: dict) -> str:
    """Replace {apis.x.y} placeholders and pull from environment."""
    env_map = {
        "apis.okx.api_key": os.getenv("OKX_API_KEY", ""),
        "apis.okx.secret_key": os.getenv("OKX_SECRET_KEY", ""),
        "apis.okx.passphrase": os.getenv("OKX_PASSPHRASE", ""),
        # No default — fall through to the yaml value so flag: "0" in config.yaml
        # is respected when OKX_FLAG is not set as a system environment variable.
        "apis.okx.flag": os.getenv("OKX_FLAG", ""),
    }

    def replacer(match):
        key = match.group(1)
        if key in env_map and env_map[key]:
            return env_map[key]
        # Fall back to navigating the apis dict — warn when this is a credential key
        if key in _CREDENTIAL_KEYS:
            logger.debug(
                f"Credential '{key}' not found in environment variables — "
                "falling back to plaintext value in config.yaml. "
                "Move credentials to .env for security."
            )
        path = key.split(".")
        obj: dict | str = {"apis": apis}
        for part in path:
            if isinstance(obj, dict):
                obj = obj.get(part, match.group(0))
            else:
                break
        return str(obj) if not isinstance(obj, dict) else match.group(0)

    return re.sub(r"\{([^}]+)\}", replacer, value)


def validate_config(config: "Config") -> list[str]:
    """
    Sanity-check config parameters. Returns a list of error strings.
    Empty list = valid. Raises nothing — caller decides whether to abort.
    """
    errors: list[str] = []
    r = config.risk
    t = config.trading

    if not (0 < r.max_position_size_pct <= 50):
        errors.append(f"max_position_size_pct={r.max_position_size_pct} must be 0–50%")
    if not (0 < r.daily_loss_limit_pct <= 50):
        errors.append(f"daily_loss_limit_pct={r.daily_loss_limit_pct} must be 0–50%")
    if r.max_leverage > 10:
        errors.append(f"max_leverage={r.max_leverage} is dangerously high (>10x)")
    if not (0.3 <= r.min_confidence <= 1.0):
        errors.append(f"min_confidence={r.min_confidence} must be 0.3–1.0")
    if not (1 <= r.max_daily_trades <= 200):
        errors.append(f"max_daily_trades={r.max_daily_trades} must be 1–200")
    if not (1 <= r.max_open_positions <= 30):
        errors.append(f"max_open_positions={r.max_open_positions} must be 1–30")
    if t.default_order_notional < t.min_order_notional:
        errors.append(
            f"default_order_notional={t.default_order_notional} < "
            f"min_order_notional={t.min_order_notional}"
        )
    if t.trail_percent <= 0 or t.trail_percent > 20:
        errors.append(f"trail_percent={t.trail_percent} must be 0–20%")

    return errors


def load_config(path: str = "config.yaml") -> Config:
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"Config file not found: {path}\n"
            "Run:  cp config.example.yaml config.yaml  then fill in your API keys."
        )

    with open(path) as f:
        raw = yaml.safe_load(f)

    apis = raw.get("apis", {})

    # Parse MCP server configs
    mcp_servers = {}
    for name, srv in raw.get("mcp_servers", {}).items():
        resolved_env = {
            k: _resolve_env_refs(v, apis)
            for k, v in (srv.get("env") or {}).items()
        }
        mcp_servers[name] = MCPServerConfig(
            command=srv["command"],
            args=srv.get("args", []),
            env=resolved_env,
        )

    llm_raw = raw.get("llm", {})
    if os.getenv("OLLAMA_BASE_URL"):
        llm_raw["base_url"] = os.getenv("OLLAMA_BASE_URL")

    config = Config(
        llm=LLMConfig(**llm_raw),
        goals=GoalsConfig(**raw.get("goals", {})),
        risk=RiskConfig(**raw.get("risk", {})),
        trading=TradingConfig(**raw.get("trading", {})) if "trading" in raw else TradingConfig(),
        schedule=ScheduleConfig(**raw.get("schedule", {})),
        logging=LoggingConfig(**raw.get("logging", {})),
        streaming=StreamingConfig(**raw.get("streaming", {})) if "streaming" in raw else StreamingConfig(),
        watchdog=WatchdogConfig(**raw.get("watchdog", {})) if "watchdog" in raw else WatchdogConfig(),
        cache=CacheConfig(**raw.get("cache", {})) if "cache" in raw else CacheConfig(),
        dashboard=DashboardConfig(**raw.get("dashboard", {})) if "dashboard" in raw else DashboardConfig(),
        watchlist=raw.get("watchlist", []),
        mcp_servers=mcp_servers,
        apis=apis,
    )

    errors = validate_config(config)
    if errors:
        raise ValueError(
            f"config.yaml failed validation:\n"
            + "\n".join(f"  • {e}" for e in errors)
        )

    return config


class ConfigWatcher:
    """
    Hot-reload: watches config.yaml for changes and calls a callback
    with the new Config object when it detects a modification.
    """

    def __init__(self, path: str, callback: Callable[[Config], None]):
        self.path = path
        self.callback = callback
        self._mtime: float = 0.0
        self._task: Optional[asyncio.Task] = None

    def start(self):
        self._task = asyncio.create_task(self._watch_loop())
        logger.info(f"Config hot-reload watching: {self.path}")

    def stop(self):
        if self._task:
            self._task.cancel()

    async def _watch_loop(self):
        try:
            self._mtime = os.path.getmtime(self.path)
        except OSError:
            pass

        while True:
            await asyncio.sleep(30)
            try:
                mtime = os.path.getmtime(self.path)
                if mtime != self._mtime:
                    self._mtime = mtime
                    try:
                        new_config = load_config(self.path)
                        errors = validate_config(new_config)
                        if errors:
                            logger.error(
                                "config.yaml changed but FAILED validation — NOT reloading:\n"
                                + "\n".join(f"  • {e}" for e in errors)
                            )
                        else:
                            logger.info("config.yaml changed — hot-reloading.")
                            self.callback(new_config)
                    except Exception as e:
                        logger.error(f"Failed to reload config: {e}")
            except OSError:
                pass
