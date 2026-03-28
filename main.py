"""
Cynosure — main entry point (OKX crypto edition).

Usage:
    python main.py                        # full daemon (24/7 scheduling)
    python main.py --once                 # one analysis cycle then exit
    python main.py --ticker BTC-USDT-SWAP # analyze one instrument and print result
    python main.py --status               # print status and exit
    python main.py --backtest             # run backtester and exit
    python main.py --check-live           # check if ready to switch to live trading
"""

import argparse
import asyncio
import logging
import sys
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from rich.columns import Columns
from rich.console import Console
from rich.logging import RichHandler
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

import db
from agent import CynosureAgent
from config import Config, ConfigWatcher, load_config
from constellation import Constellation
from storage.memory import Memory
from analysis.outcome_tracker import sync_outcomes
from analysis.regime import detect_regime, get_fallback_regime
from risk.rules import check_live_readiness
from analysis.scanner import CryptoScanner
from monitoring.streamer import CryptoStreamer, NullStreamer
from monitoring.watchdog import write_pid, write_heartbeat, send_telegram_alert, read_heartbeat
from interfaces.telegram_bot import run_telegram_bot

# Initialised here; recreated in setup_logging after stdout is wrapped for UTF-8 on Windows
console = Console()
logger = logging.getLogger("cynosure")

# ---------------------------------------------------------------------------
# ASCII art
# ---------------------------------------------------------------------------

_ASCII_ART = """\
  ██████╗██╗   ██╗███╗   ██╗ ██████╗ ███████╗██╗   ██╗██████╗ ███████╗
 ██╔════╝╚██╗ ██╔╝████╗  ██║██╔═══██╗██╔════╝██║   ██║██╔══██╗██╔════╝
 ██║      ╚████╔╝ ██╔██╗ ██║██║   ██║███████╗██║   ██║██████╔╝█████╗
 ██║       ╚██╔╝  ██║╚██╗██║██║   ██║╚════██║██║   ██║██╔══██╗██╔══╝
 ╚██████╗   ██║   ██║ ╚████║╚██████╔╝███████║╚██████╔╝██║  ██║███████╗
  ╚═════╝   ╚═╝   ╚═╝  ╚═══╝ ╚═════╝ ╚══════╝ ╚═════╝ ╚═╝  ╚═╝╚══════╝"""

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

class _ShortNameFilter(logging.Filter):
    """Replace verbose logger names with short uppercase tags for clean output."""
    _MAP = {
        "cynosure.agent":         "AGENT",
        "cynosure.risk":          "RISK",
        "cynosure.data_gatherer": "DATA",
        "cynosure.regime":        "REGIME",
        "cynosure.scanner":       "SCAN",
        "cynosure.watchdog":      "WATCH",
        "cynosure.streamer":      "STREAM",
        "cynosure":               "CORE",
    }

    def filter(self, record: logging.LogRecord) -> bool:
        record.name = self._MAP.get(record.name, record.name.split(".")[-1].upper()[:8])
        return True


def setup_logging(level: str):
    """Configure logging and fix the console for UTF-8 on Windows.

    On Windows the default stdout uses cp1252, which cannot encode Unicode block
    characters (used in the ASCII art banner). We wrap stdout with UTF-8 first,
    then recreate the Rich Console pointing at the new file handle — this gives us
    Unicode art AND proper rich formatting on Windows terminals.
    """
    global console
    import io
    if sys.platform == "win32":
        try:
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
            sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
        except AttributeError:
            pass
    # Recreate console pointing at the (now UTF-8) stdout so Unicode block art renders
    console = Console(file=sys.stdout, force_terminal=True)

    handler = RichHandler(
        console=console,
        rich_tracebacks=True,
        show_path=False,
        show_time=True,
        log_time_format="%H:%M:%S",
        markup=True,
        omit_repeated_times=False,
    )
    handler.addFilter(_ShortNameFilter())

    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(message)s",
        handlers=[handler],
    )
    for lib in ("httpx", "httpcore", "anyio", "asyncio", "apscheduler", "hpack", "h2",
                "torch", "torch.distributed"):
        logging.getLogger(lib).setLevel(logging.WARNING)
    # Suppress the Windows-only torch redirects warning completely
    import warnings
    warnings.filterwarnings("ignore", message=".*Redirects are currently not supported.*")
    warnings.filterwarnings("ignore", message=".*unauthenticated requests to the HF Hub.*")
    logging.getLogger("huggingface_hub").setLevel(logging.ERROR)


# ---------------------------------------------------------------------------
# Daemon mode — 24/7 crypto scheduling
# ---------------------------------------------------------------------------

async def _run_inprocess_watchdog(config: Config):
    """Lightweight in-process watchdog — Telegram alert if agent goes silent."""
    wd = config.watchdog
    if not wd.enabled:
        return

    max_silence = timedelta(minutes=wd.max_silence_minutes)

    async def _alert(msg: str):
        if wd.telegram_token and wd.telegram_chat_id:
            await send_telegram_alert(f"[Cynosure Watchdog] {msg}", wd.telegram_token, wd.telegram_chat_id)

    while True:
        await asyncio.sleep(wd.check_interval_seconds)
        last_beat = read_heartbeat()
        if last_beat is None:
            await _alert("No heartbeat written yet — agent may not have started its first cycle.")
        elif datetime.now() - last_beat > max_silence:
            age_min = int((datetime.now() - last_beat).total_seconds() // 60)
            await _alert(
                f"Agent silent for {age_min} min (limit {wd.max_silence_minutes} min). "
                f"May be frozen or crashed."
            )


async def run_daemon(config: Config, agent: CynosureAgent, constellation: Constellation):
    write_pid()

    asyncio.create_task(_run_inprocess_watchdog(config), name="watchdog")
    asyncio.create_task(
        run_telegram_bot(config.watchdog.telegram_token, config.watchdog.telegram_chat_id),
        name="telegram_bot",
    )

    tz = config.schedule.timezone
    scheduler = AsyncIOScheduler(timezone=tz)
    current_watchlist: list[str] = list(config.watchlist)
    _cycle_count = [0]

    # --- Streamer ---
    if config.streaming.enabled:
        def on_significant_move(inst_id: str, price: float):
            if inst_id not in current_watchlist:
                current_watchlist.insert(0, inst_id)
            scheduler.add_job(
                lambda: asyncio.ensure_future(agent.run_analysis_cycle([inst_id])),
                "date",
                id=f"triggered_{inst_id}_{int(price * 100)}",
                replace_existing=True,
            )
            logger.info(f"trigger | {inst_id} @ {price:.4f}")

        streamer = CryptoStreamer(
            watchlist=current_watchlist,
            on_significant_move=on_significant_move,
            move_threshold_pct=config.streaming.move_threshold_pct,
            volume_spike_multiplier=config.streaming.volume_spike_multiplier,
            cooldown_minutes=config.streaming.cooldown_minutes,
        )
        asyncio.create_task(streamer.start())
    else:
        streamer = NullStreamer()

    # --- Config hot-reload ---
    def on_config_change(new_config: Config):
        nonlocal current_watchlist
        current_watchlist = list(new_config.watchlist)
        agent.config = new_config
        agent.risk.cfg = new_config.risk
        agent.system_prompt = build_system_prompt(new_config)
        streamer.update_watchlist(current_watchlist)
        logger.info("config reloaded | watchlist + params + system_prompt updated")

    config_watcher = ConfigWatcher("config.yaml", on_config_change)
    config_watcher.start()

    # --- Opportunity scan ---
    async def opportunity_scan_job():
        write_heartbeat()
        scanner = CryptoScanner(config, constellation)
        candidates = await scanner.scan(max_results=15)
        current_watchlist[:] = candidates
        streamer.update_watchlist(current_watchlist)
        tickers_short = [t.replace("-USDT-SWAP", "") for t in candidates[:8]]
        suffix = f"  +{len(candidates) - 8} more" if len(candidates) > 8 else ""
        logger.info(f"scan | [cyan]{len(candidates)}[/cyan] candidates | {', '.join(tickers_short)}{suffix}")

    # --- Regime detection + session open ---
    async def session_open_job():
        write_heartbeat()
        try:
            regime = await detect_regime(constellation)
        except Exception as e:
            logger.warning(f"Regime detection failed: {e}")
            regime = get_fallback_regime()
        await agent.run_session_open(regime=regime)

    # --- Analysis cycle ---
    async def analysis_cycle_job():
        write_heartbeat()
        _cycle_count[0] += 1
        now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        n = len(current_watchlist)
        console.rule(
            f"[cyan]Cycle #{_cycle_count[0]}[/cyan] [dim]· {n} tickers · {now_str}[/dim]",
            style="dim cyan",
        )

        from halt import is_halted as _tg_halted
        if _tg_halted() and not agent.risk.trading_halted:
            agent.risk.halt("Halt requested via Telegram /halt command")
            logger.warning("Telegram halt flag detected — trading halted.")
        elif not _tg_halted() and agent.risk.trading_halted:
            agent.risk.resume()
            logger.info(f"Telegram /resume detected — cleared halt: {agent.risk.halt_reason or 'n/a'}")

        await sync_outcomes(constellation, notify_fn=agent._notify)
        await agent.run_analysis_cycle(current_watchlist)

    # --- Daily review ---
    async def daily_review_job():
        await sync_outcomes(constellation, notify_fn=agent._notify)
        portfolio = agent.memory.get_portfolio()
        regime = agent._current_regime
        regime_str = regime.regime.value if regime else "unknown"
        await agent.run_daily_review(
            portfolio_value=portfolio.get("value", 0.0),
            regime_str=regime_str,
        )

        try:
            from risk.signal_quality import get_monitor
            monitor = get_monitor()
            monitor.invalidate_cache()
            ic_results = monitor.check_all_for_decay()
            await monitor.notify_decay(ic_results, agent._notify)
        except Exception as e:
            logger.warning(f"Signal quality check failed (non-fatal): {e}")

        try:
            from risk.calibration import get_calibrator
            get_calibrator().invalidate()
        except Exception as e:
            logger.debug(f"Calibration invalidate failed: {e}")

        try:
            new_regime = await detect_regime(constellation)
            await agent.run_session_open(regime=new_regime)
        except Exception as e:
            logger.warning(f"Post-review regime detection failed: {e}")
            if agent.risk.trading_halted and "Extreme fear" in agent.risk.halt_reason:
                agent.risk.resume()
                logger.info("Auto-resumed trading after daily review (no regime data).")

    # --- Heartbeat (every 10 min) ---
    async def heartbeat_job():
        write_heartbeat()
        job = scheduler.get_job("analysis_cycle")
        next_str = (
            job.next_run_time.strftime("%H:%M:%S") if job and job.next_run_time else "—"
        )
        st = agent.risk.status()
        halted_tag = " | [cyan]HALTED[/cyan]" if st["trading_halted"] else ""
        logger.info(
            f"heartbeat | trades=[cyan]{st['daily_trades']}/{st['max_daily_trades']}[/cyan]"
            f" | pnl={st['daily_pnl_pct']:+.2f}%"
            f" | next=[cyan]{next_str}[/cyan]{halted_tag}"
        )

    import pytz
    tz_obj = pytz.timezone(tz)
    now = datetime.now(tz_obj)

    scheduler.add_job(session_open_job,     "date", id="startup_session_open")
    scheduler.add_job(opportunity_scan_job, "date", id="startup_opportunity_scan")
    scheduler.add_job(
        analysis_cycle_job, "date",
        run_date=now + timedelta(seconds=15),
        id="startup_analysis_cycle",
    )
    scheduler.add_job(
        opportunity_scan_job, "interval",
        minutes=config.schedule.scan_interval_mins,
        id="opportunity_scan",
    )
    scheduler.add_job(
        analysis_cycle_job, "interval",
        minutes=config.schedule.analysis_interval_mins,
        id="analysis_cycle",
        max_instances=1,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        daily_review_job, "cron",
        hour=config.schedule.daily_review_hour,
        minute=config.schedule.daily_review_minute,
        id="daily_review",
    )
    scheduler.add_job(
        lambda: asyncio.ensure_future(agent.run_weekly_reflection()),
        "cron",
        day_of_week="sun", hour=1, minute=0,
        id="weekly_reflection",
    )
    scheduler.add_job(heartbeat_job, "interval", minutes=10, id="heartbeat")

    scheduler.start()
    _print_startup_banner(config, constellation, current_watchlist)

    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print("\n[yellow]Shutting down Cynosure...[/yellow]")
        config_watcher.stop()
        await streamer.stop()
        scheduler.shutdown()


# ---------------------------------------------------------------------------
# Single-run modes
# ---------------------------------------------------------------------------

async def run_once(agent: CynosureAgent, constellation: Constellation, config: Config):
    logger.info("Running one analysis cycle...")
    try:
        regime = await detect_regime(constellation)
    except Exception:
        regime = get_fallback_regime()
    await agent.run_session_open(regime=regime)
    scanner = CryptoScanner(config, constellation)
    watchlist = await scanner.scan()
    await agent.run_analysis_cycle(watchlist)
    logger.info("done")


async def run_single_ticker(agent: CynosureAgent, ticker: str):
    ticker = ticker.upper()
    logger.info(f"Analyzing {ticker}...")
    portfolio = await agent._refresh_portfolio()
    proposal = await agent._analyze_ticker(ticker, portfolio, None)
    if proposal:
        t = Table(title=f"  {ticker}  ", box=None, show_header=False, padding=(0, 2))
        t.add_column("Field", style="dim")
        t.add_column("Value")
        color = "green" if proposal.action == "BUY" else "red" if proposal.action in ("SELL", "SELL_ALL") else "yellow"
        t.add_row("Action",     f"[bold {color}]{proposal.action}[/]")
        t.add_row("Notional",   f"${proposal.notional:.2f}" if proposal.notional else "—")
        t.add_row("Confidence", f"{proposal.confidence:.0%}")
        t.add_row("Signals",    f"{proposal.signals_aligned} aligned  ({proposal.timeframes_aligned}/3 TFs)")
        t.add_row("Stop / TP",  f"-{proposal.stop_loss_pct:.1f}%  /  +{proposal.take_profit_pct:.1f}%")
        t.add_row("Reason",     proposal.reasoning[:280])
        console.print(Panel(t, border_style="dim"))
    else:
        console.print("[red]No decision produced.[/red]")


def print_status(config: Config, memory: Memory, constellation: Constellation):
    portfolio = memory.get_portfolio()
    stats = db.get_performance_stats(days=30)
    ready, issues = check_live_readiness()

    flag = str(config.apis.get("okx", {}).get("flag", "1"))
    exchange_label = "OKX LIVE" if flag == "0" else "OKX DEMO"
    mode_color = "red" if config.goals.mode == "live" else "green"

    left = Table(box=None, show_header=False, padding=(0, 1))
    left.add_column("k", style="dim", no_wrap=True)
    left.add_column("v", no_wrap=True)
    left.add_row("Mode",       f"[bold {mode_color}]{config.goals.mode.upper()}[/]")
    left.add_row("Exchange",   exchange_label)
    left.add_row("Model",      config.llm.model)
    left.add_row("MCP",        ", ".join(constellation.list_servers()))
    left.add_row("Portfolio",  f"${portfolio.get('value', 0):,.2f}")
    left.add_row("Cash",       f"${portfolio.get('cash', 0):,.2f}")
    left.add_row("Positions",  str(len(portfolio.get("positions", {}))))

    right = Table(box=None, show_header=False, padding=(0, 1))
    right.add_column("k", style="dim", no_wrap=True)
    right.add_column("v", no_wrap=True)
    right.add_row("30d Win Rate",  f"{stats.get('win_rate', 0):.1%}")
    right.add_row("30d Sharpe",    f"{stats.get('sharpe_ratio', 0):.2f}")
    right.add_row("30d Drawdown",  f"{stats.get('max_drawdown', 0):.1f}%")
    right.add_row("30d Trades",    str(stats.get("total_trades", 0)))
    right.add_row("Trading Days",  str(stats.get("trading_days", 0)))
    ready_str = "[bold green]READY[/]" if ready else f"[bold red]NOT READY[/] ({len(issues)} issues)"
    right.add_row("Live Ready",    ready_str)

    console.print(Panel(Columns([left, right], equal=True), title="[bold]Cynosure Status[/bold]", border_style="cyan"))

    if not ready and issues:
        console.print("[yellow]Live readiness issues:[/yellow]")
        for issue in issues:
            console.print(f"  [dim]✗[/dim] {issue}")


def print_live_check():
    ready, issues = check_live_readiness()
    stats = db.get_performance_stats(days=90)

    t = Table(box=None, show_header=False, padding=(0, 2))
    t.add_column("Metric", style="dim")
    t.add_column("Have")
    t.add_column("Need")
    t.add_column("Status")

    def row(label, have, need, ok):
        status = "[green]✓[/]" if ok else "[red]✗[/]"
        return (label, str(have), str(need), status)

    days = stats.get("trading_days", 0)
    wr   = stats.get("win_rate", 0)
    sh   = stats.get("sharpe_ratio", 0)
    tr   = stats.get("total_trades", 0)
    t.add_row(*row("Trading days", days,         "20",    days >= 20))
    t.add_row(*row("Win rate",     f"{wr:.1%}",  "52%",   wr >= 0.52))
    t.add_row(*row("Sharpe ratio", f"{sh:.2f}",  "0.80",  sh >= 0.8))
    t.add_row(*row("Total trades", tr,           "30",    tr >= 30))

    verdict = "[bold green]READY[/]" if ready else "[bold red]NOT READY[/]"
    console.print(Panel(t, title=f"[bold]Live Readiness Check — {verdict}[/bold]", border_style="cyan"))

    if ready:
        console.print("[bold green]You may set mode: live in config.yaml.[/bold green]")
        console.print("[bold red]WARNING: This involves real money. Proceed with extreme caution.[/bold red]")


# ---------------------------------------------------------------------------
# Startup banner
# ---------------------------------------------------------------------------

def _print_startup_banner(config: Config, constellation: Constellation, watchlist: list[str]):
    flag     = str(config.apis.get("okx", {}).get("flag", "1"))
    is_live  = flag == "0"
    mode_str = "[bold red]LIVE[/bold red]" if is_live else "[bold yellow]DEMO[/bold yellow]"
    exchange = f"OKX  {mode_str}"

    tickers_short = [t.replace("-USDT-SWAP", "") for t in watchlist[:10]]
    tickers_str   = "  ".join(tickers_short) + (f"  +{len(watchlist) - 10} more" if len(watchlist) > 10 else "")

    left = Table(box=None, show_header=False, padding=(0, 1))
    left.add_column("k", style="dim", no_wrap=True)
    left.add_column("v", no_wrap=True)
    left.add_row("Exchange",  exchange)
    left.add_row("Model",     config.llm.model)
    left.add_row("Servers",   f"{', '.join(constellation.list_servers())}  ({constellation.tool_count()} tools)")
    left.add_row("Watchlist", tickers_str)

    right = Table(box=None, show_header=False, padding=(0, 1))
    right.add_column("k", style="dim", no_wrap=True)
    right.add_column("v", no_wrap=True)
    right.add_row("Cycle",     f"every {config.schedule.analysis_interval_mins} min  (24/7)")
    right.add_row("Positions", f"max {config.risk.max_open_positions}")
    right.add_row("Leverage",  f"{config.risk.max_leverage}×")
    right.add_row("Streaming", "ON" if config.streaming.enabled else "off")

    art = Text(_ASCII_ART, style="bold cyan", justify="center")
    tagline = Text("  AI Crypto Trading System  ·  OKX Perpetual Swaps  ·  24/7\n", style="dim", justify="center")

    console.print()
    console.print(art)
    console.print(tagline)
    console.print(Panel(Columns([left, right], equal=True), border_style="cyan"))
    console.print("[dim]Press Ctrl+C to stop.[/dim]\n")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main():
    parser = argparse.ArgumentParser(
        description="Cynosure — Local AI Crypto Trading System (OKX)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config",            default="config.yaml")
    parser.add_argument("--once",              action="store_true",    help="One analysis cycle then exit")
    parser.add_argument("--ticker",            metavar="INST_ID",      help="Analyze one instrument and exit")
    parser.add_argument("--status",            action="store_true",    help="Print status and exit")
    parser.add_argument("--backtest",          action="store_true",    help="Run walk-forward backtester")
    parser.add_argument("--check-live",        action="store_true",    help="Check live-trading readiness")
    parser.add_argument("--dashboard",         action="store_true",    help="Start web dashboard alongside daemon")
    parser.add_argument("--backtest-start",    default="2024-01-01")
    parser.add_argument("--backtest-end",      default="2024-12-31")
    parser.add_argument("--backtest-capital",  type=float, default=10_000.0)
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except FileNotFoundError as e:
        console.print(f"[red]Config not found: {e}[/red]")
        sys.exit(1)

    setup_logging(config.logging.level)

    # SECURITY: enforce mode/flag consistency before any connections are made
    okx_flag = str(config.apis.get("okx", {}).get("flag", "1"))
    if config.goals.mode == "live" and okx_flag != "0":
        console.print(
            "[bold red]STARTUP ABORTED:[/bold red] goals.mode=live but apis.okx.flag is not '0'. "
            "Set flag: '0' in config.yaml for live trading."
        )
        sys.exit(1)
    if config.goals.mode == "paper" and okx_flag == "0":
        console.print(
            "[bold red]STARTUP ABORTED:[/bold red] goals.mode=paper but apis.okx.flag='0' (live). "
            "Either set flag: '1' for demo or change mode to live."
        )
        sys.exit(1)

    db.init_db()
    memory = Memory()

    if args.backtest:
        from backtest import BacktestEngine
        engine = BacktestEngine(config)
        result = await engine.run(
            tickers=config.watchlist,
            start=args.backtest_start,
            end=args.backtest_end,
            initial_capital=args.backtest_capital,
        )
        console.print(result.summary())
        return

    if args.check_live:
        print_live_check()
        return

    if args.dashboard or config.dashboard.enabled:
        try:
            from interfaces.dashboard import run_in_background
            run_in_background(port=config.dashboard.port)
            logger.info(f"dashboard | http://localhost:{config.dashboard.port}")
        except ImportError as e:
            logger.warning(f"Dashboard unavailable: {e}")

    async with Constellation(config) as constellation:
        agent = CynosureAgent(config, constellation, memory)

        if args.status:
            print_status(config, memory, constellation)
        elif args.ticker:
            await run_single_ticker(agent, args.ticker)
        elif args.once:
            await run_once(agent, constellation, config)
        else:
            await run_daemon(config, agent, constellation)


if __name__ == "__main__":
    asyncio.run(main())
