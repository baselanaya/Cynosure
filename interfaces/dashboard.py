"""
Cynosure Dashboard — local web UI for monitoring the trading system.

Access at: http://localhost:8080  (or configured port)

Start standalone:  python dashboard.py
Start via agent:   python main.py --dashboard   (runs alongside the daemon)

The dashboard reads from the same SQLite DB as the agent (WAL mode allows
concurrent reads). Control actions (halt/resume) write to the same halt flag
read by the agent.
"""

import html
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import threading
from datetime import date

import db
from halt import is_halted as _is_halted, set_halt as _set_halt

# Set DASHBOARD_TOKEN env var to require token auth on halt/resume endpoints.
# If unset, halt/resume are localhost-only and rely on network isolation.
_API_TOKEN = os.environ.get("DASHBOARD_TOKEN", "")


def _build_app():
    try:
        from fastapi import Depends, FastAPI, HTTPException, Request
        from fastapi.responses import HTMLResponse, JSONResponse
    except ImportError:
        raise ImportError("Dashboard requires fastapi and uvicorn: pip install fastapi uvicorn")

    app = FastAPI(title="Cynosure Dashboard", docs_url=None, redoc_url=None)

    async def _require_token(request: Request):
        if _API_TOKEN and request.headers.get("X-Dashboard-Token") != _API_TOKEN:
            raise HTTPException(status_code=403, detail="Forbidden")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return _render_html()

    @app.get("/api/portfolio", response_class=JSONResponse)
    async def api_portfolio():
        return {
            "latest": db.get_latest_performance(),
            "positions": db.get_positions(),
        }

    @app.get("/api/trades", response_class=JSONResponse)
    async def api_trades(limit: int = 20):
        return db.get_trades()[:limit]

    @app.get("/api/stats", response_class=JSONResponse)
    async def api_stats(days: int = 30):
        return db.get_performance_stats(days=days)

    @app.get("/api/status", response_class=JSONResponse)
    async def api_status():
        today = db.get_today_trades()
        stats = db.get_performance_stats(days=1)
        return {
            "halted": _is_halted(),
            "trades_today": len(today),
            "daily_pnl": stats.get("avg_daily_pnl", 0),
            "date": str(date.today()),
        }

    @app.get("/api/equity", response_class=JSONResponse)
    async def api_equity():
        return db.get_equity_history(days=90)

    @app.get("/api/tickers/stats", response_class=JSONResponse)
    async def api_ticker_stats(days: int = 14):
        """6B: Per-ticker win rate, trade count, cumulative P&L."""
        return db.get_all_ticker_stats(days=days)

    @app.get("/api/signals/ic", response_class=JSONResponse)
    async def api_signals_ic(days: int = 14):
        """6B: Per-signal IC with DECAYING/OK/N/A status."""
        try:
            from risk.signal_quality import get_monitor
            monitor = get_monitor()
            results = monitor.check_all_for_decay(days=days)
            out = {}
            for sig, ic in results.items():
                if ic is None:
                    status = "N/A"
                elif ic <= monitor.decay_threshold:
                    status = "DECAYING"
                else:
                    status = "OK"
                out[sig] = {"ic": ic, "status": status, "threshold": monitor.decay_threshold}
            return out
        except Exception as e:
            return {"error": str(e)}

    @app.get("/api/calibration", response_class=JSONResponse)
    async def api_calibration():
        """6B: Confidence bucket accuracy table."""
        return db.get_calibration_curve()

    @app.post("/api/halt", response_class=JSONResponse)
    async def api_halt(_: None = Depends(_require_token)):
        _set_halt(True)
        return {"status": "halted"}

    @app.post("/api/resume", response_class=JSONResponse)
    async def api_resume(_: None = Depends(_require_token)):
        _set_halt(False)
        return {"status": "resumed"}

    return app


def _render_html() -> str:
    stats = db.get_performance_stats(days=30)
    positions = db.get_positions()
    today_trades = db.get_today_trades()
    latest = db.get_latest_performance()
    halted = _is_halted()
    ticker_stats = db.get_all_ticker_stats(days=14)
    calibration = db.get_calibration_curve()

    portfolio_value = float(latest.get("portfolio_value") or 0)
    cash = float(latest.get("cash") or 0)
    daily_pnl = stats.get("avg_daily_pnl", 0)
    win_rate = stats.get("win_rate", 0)
    sharpe = stats.get("sharpe_ratio", 0)
    max_dd = stats.get("max_drawdown", 0)

    status_color = "red" if halted else "green"
    status_text = "HALTED" if halted else "RUNNING"

    halt_btn = (
        '<button onclick="fetch(\'/api/resume\',{method:\'POST\'}).then(()=>location.reload())" '
        'class="btn btn-green">Resume Trading</button>'
        if halted else
        '<button onclick="if(confirm(\'Halt all trading?\'))'
        'fetch(\'/api/halt\',{method:\'POST\'}).then(()=>location.reload())" '
        'class="btn btn-red">Halt Trading</button>'
    )

    pnl_class = "green" if daily_pnl >= 0 else "red"
    sharpe_class = "green" if sharpe >= 1.0 else ("red" if sharpe < 0.5 else "")

    pos_rows = "".join(
        f"<tr>"
        f"<td>{html.escape(str(p['ticker']))}</td>"
        f"<td>{html.escape(str(p['qty']))}</td>"
        f"<td>${float(p['market_value'] or 0):,.2f}</td>"
        f"<td class=\"{'green' if float(p['unrealized_plpc'] or 0) >= 0 else 'red'}\">"
        f"{float(p['unrealized_plpc'] or 0) * 100:+.2f}%</td>"
        f"</tr>"
        for p in positions
    )

    trade_rows = "".join(
        f"<tr>"
        f"<td>{html.escape(str(t['ticker']))}</td>"
        f"<td class=\"{'green' if t['action'] == 'BUY' else 'red'}\">{html.escape(str(t['action']))}</td>"
        f"<td>${float(t['notional'] or 0):,.2f}</td>"
        f"<td>{float(t['confidence'] or 0):.0%}</td>"
        f"<td class=\"{'green' if t.get('outcome') == 'win' else 'red' if t.get('outcome') == 'loss' else 'muted'}\">"
        f"{html.escape(str(t.get('outcome', 'open')))}</td>"
        f"<td title=\"{html.escape(str(t.get('reasoning', '')))}\">"
        f"{html.escape(str(t.get('reasoning', ''))[:70])}...</td>"
        f"</tr>"
        for t in today_trades[:15]
    )

    no_pos = '<tr><td colspan="4" class="muted center">No open positions</td></tr>'
    no_trades = '<tr><td colspan="6" class="muted center">No trades today</td></tr>'

    ticker_rows = "".join(
        f"<tr>"
        f"<td>{html.escape(t)}</td>"
        f"<td>{s['closed_trades']}</td>"
        f"<td>{s['win_rate']:.0%}</td>"
        f"<td class=\"{'green' if s['cumulative_pnl_pct'] >= 0 else 'red'}\">"
        f"{s['cumulative_pnl_pct']:+.1f}%</td>"
        f"</tr>"
        for t, s in sorted(ticker_stats.items(), key=lambda x: x[1]["cumulative_pnl_pct"], reverse=True)
    ) or '<tr><td colspan="4" class="muted center">No ticker data (14d)</td></tr>'

    cal_rows = "".join(
        f"<tr>"
        f"<td>{html.escape(bucket)}</td>"
        f"<td>{data['trades']}</td>"
        f"<td class=\"{'green' if data['win_rate'] > 0.5 else 'red'}\">{data['win_rate']:.0%}</td>"
        f"</tr>"
        for bucket, data in sorted(calibration.items())
    ) or '<tr><td colspan="3" class="muted center">No calibration data yet</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cynosure Dashboard</title>
<script src="https://unpkg.com/htmx.org@1.9.12" crossorigin="anonymous"></script>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<style>
  :root {{
    --bg:#0f0f13; --surface:#1a1a24; --border:#2a2a3a;
    --text:#e0e0f0; --muted:#8888aa; --green:#00c47a; --red:#ff4757; --blue:#4dabf7;
  }}
  *{{box-sizing:border-box;margin:0;padding:0}}
  body{{background:var(--bg);color:var(--text);font-family:'Courier New',monospace;padding:20px;min-height:100vh}}
  h1{{color:var(--blue);font-size:1.3rem;margin-bottom:18px}}
  h2{{color:var(--muted);font-size:.75rem;text-transform:uppercase;letter-spacing:2px;margin-bottom:10px}}
  .row{{display:flex;gap:12px;align-items:center;margin-bottom:20px;flex-wrap:wrap}}
  .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px;margin-bottom:20px}}
  .card{{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:14px}}
  .val{{font-size:1.7rem;font-weight:bold}}
  .lbl{{color:var(--muted);font-size:.72rem;margin-top:4px}}
  .section{{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:16px;margin-bottom:16px}}
  table{{width:100%;border-collapse:collapse;font-size:.8rem}}
  th{{color:var(--muted);text-align:left;padding:7px;border-bottom:1px solid var(--border)}}
  td{{padding:7px;border-bottom:1px solid var(--border)}}
  .green{{color:var(--green)}} .red{{color:var(--red)}} .blue{{color:var(--blue)}}
  .muted{{color:var(--muted)}} .center{{text-align:center}}
  .dot{{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--{status_color});margin-right:6px}}
  .btn{{padding:7px 14px;border:none;border-radius:4px;cursor:pointer;font-family:inherit;font-weight:bold;font-size:.85rem}}
  .btn-red{{background:var(--red);color:#fff}} .btn-green{{background:var(--green);color:#000}}
  canvas{{max-height:180px}}
</style>
</head>
<body>
<h1>&#11041; Cynosure Dashboard <span style="font-size:.85rem;color:var(--muted)">— {date.today()}</span></h1>

<div class="row">
  <span><span class="dot"></span><strong class="{status_color}">{status_text}</strong></span>
  {halt_btn}
  <span class="muted" style="font-size:.75rem" hx-get="/api/status" hx-trigger="every 30s" hx-swap="none">
    (auto-refreshes every 30s)
  </span>
</div>

<div class="grid">
  <div class="card"><div class="val blue">${portfolio_value:,.2f}</div><div class="lbl">Portfolio Value</div></div>
  <div class="card"><div class="val">${cash:,.2f}</div><div class="lbl">Cash Available</div></div>
  <div class="card"><div class="val {pnl_class}">{daily_pnl:+.2f}%</div><div class="lbl">Today's P&amp;L</div></div>
  <div class="card"><div class="val">{win_rate:.0%}</div><div class="lbl">30d Win Rate</div></div>
  <div class="card"><div class="val {sharpe_class}">{sharpe:.2f}</div><div class="lbl">30d Sharpe</div></div>
  <div class="card"><div class="val red">{max_dd:.1f}%</div><div class="lbl">30d Max Drawdown</div></div>
</div>

<div class="section">
  <h2>Equity Curve (Last 90 Trading Days)</h2>
  <canvas id="chart"></canvas>
</div>

<div class="section">
  <h2>Open Positions ({len(positions)})</h2>
  <table>
    <tr><th>Ticker</th><th>Qty</th><th>Market Value</th><th>Unrealized P&amp;L</th></tr>
    {pos_rows or no_pos}
  </table>
</div>

<div class="section">
  <h2>Today's Trades ({len(today_trades)})</h2>
  <table>
    <tr><th>Ticker</th><th>Action</th><th>Notional</th><th>Confidence</th><th>Outcome</th><th>Reasoning</th></tr>
    {trade_rows or no_trades}
  </table>
</div>

<div class="section">
  <h2>Per-Ticker Stats (14d)</h2>
  <table>
    <tr><th>Ticker</th><th>Trades</th><th>Win Rate</th><th>Cumulative P&amp;L</th></tr>
    {ticker_rows}
  </table>
</div>

<div class="section" style="display:grid;grid-template-columns:1fr 1fr;gap:12px">
  <div>
    <h2>Signal IC</h2>
    <table id="ic-table">
      <tr><th>Signal</th><th>IC</th><th>Status</th></tr>
      <tr><td id="ic-msg" colspan="3" class="muted center">Loading...</td></tr>
    </table>
  </div>
  <div>
    <h2>Confidence Calibration</h2>
    <table>
      <tr><th>Bucket</th><th>Trades</th><th>Actual Win Rate</th></tr>
      {cal_rows}
    </table>
  </div>
</div>

<script>
(function(){{
  var tbl=document.getElementById('ic-table');
  var msg=document.getElementById('ic-msg');
  fetch('/api/signals/ic').then(function(r){{return r.json();}}).then(function(data){{
    if(!data||data.error){{msg.textContent='IC data unavailable';return;}}
    var keys=Object.keys(data);
    if(!keys.length){{msg.textContent='No IC data yet';return;}}
    tbl.deleteRow(tbl.rows.length-1);
    keys.forEach(function(sig){{
      var v=data[sig];
      var color=v.status==='OK'?'green':v.status==='DECAYING'?'red':'muted';
      var row=tbl.insertRow();
      var c0=row.insertCell();c0.textContent=sig;
      var c1=row.insertCell();c1.textContent=v.ic!=null?v.ic.toFixed(4):'N/A';c1.className=color;
      var c2=row.insertCell();c2.textContent=v.status;c2.className=color;
    }});
  }}).catch(function(){{msg.textContent='IC data unavailable';}});
}})();
</script>
<script>
fetch('/api/equity').then(r=>r.json()).then(data=>{{
  if(!data.length)return;
  const ctx=document.getElementById('chart').getContext('2d');
  new Chart(ctx,{{
    type:'line',
    data:{{
      labels:data.map(d=>d.date),
      datasets:[{{
        label:'Portfolio Value',
        data:data.map(d=>d.value),
        borderColor:'#4dabf7',
        backgroundColor:'rgba(77,171,247,0.08)',
        fill:true,tension:.3,pointRadius:2
      }}]
    }},
    options:{{
      responsive:true,
      plugins:{{legend:{{display:false}}}},
      scales:{{
        x:{{ticks:{{color:'#8888aa',maxTicksLimit:10}},grid:{{color:'#2a2a3a'}}}},
        y:{{ticks:{{color:'#8888aa',callback:v=>'$'+v.toLocaleString()}},grid:{{color:'#2a2a3a'}}}}
      }}
    }}
  }});
}});
</script>
</body>
</html>"""


def run(port: int = 8080):
    """Start the dashboard server (blocking)."""
    try:
        import uvicorn
    except ImportError:
        raise ImportError("Dashboard requires uvicorn: pip install uvicorn")

    db.init_db()
    app = _build_app()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


def run_in_background(port: int = 8080):
    """Start the dashboard in a daemon thread (non-blocking)."""
    t = threading.Thread(target=run, args=(port,), daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    import sys
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    print(f"Dashboard running at http://localhost:{port}")
    run(port)
