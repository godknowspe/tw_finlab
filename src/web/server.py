import os
import tempfile

import yfinance as yf
from fastapi import FastAPI
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger

LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.log")
logger.add(LOG_FILE, rotation="10 MB", retention="10 days", level="INFO")

# yfinance leaks file descriptors through its sqlite tz cache unless it has a stable location.
yf_cache_dir = os.path.join(tempfile.gettempdir(), "yfinance_cache")
os.makedirs(yf_cache_dir, exist_ok=True)
yf.set_tz_cache_location(yf_cache_dir)

from src.domain.risk import trailing_stop
from src.services import portfolio_exporter
from src.services.portfolio_exporter import ExportWorker
from src.services.state_store import StateStore
from src.services.state_sync import GitStateSync
from src.web import deps
from src.web.routes_market import router as market_router
from src.web.routes_portfolio import router as portfolio_router

FRONTEND_DIST = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../frontend/dist"))


def _live_quotes(config, symbols):
    """TW holdings from Shioaji when it is the configured realtime source (a dead session is
    revived, not hidden behind delayed yfinance), everything else from yfinance."""
    from src.api.shioaji_api import ShioajiClient
    from src.services.quote_service import get_quotes, shioaji_api_if_enabled, shioaji_quotes
    out = {}
    if config.get_config("ds_realtime", "yfinance") == "Shioaji":
        out = shioaji_quotes(symbols, api_factory=lambda: shioaji_api_if_enabled(config), reset=ShioajiClient().reset)
    rest = [s for s in symbols if s not in out]
    if rest:
        out.update(get_quotes(rest))
    return out


def _export_stops(state, symbols):
    """Trailing stops for the holdings export and the Telegram alerts, computed with the same
    rule as the UI and from the same prices, so the Gist and an alert never disagree."""
    from src.data.models import get_engine, get_session
    from src.services.config_service import ConfigService
    from src.services.instrument_service import is_etf
    from src.services.market_data import MarketDataService
    db = get_session(get_engine())
    try:
        market, config = MarketDataService(db), ConfigService(db)
        quotes = _live_quotes(config, symbols)
        custom = state["settings"].get("stop_pct", {})
        out = {}
        for sym in symbols:
            bars = market.get_bars(sym, "1d")
            if not bars.empty:
                out[sym] = trailing_stop(bars, is_etf(sym, config), custom.get(sym), (quotes.get(sym) or (None,))[0])
        return out
    finally:
        db.close()


def _start_stop_alerts(store: StateStore, publisher: bool, explicit_state: str):
    """Telegram alerts on the publishing host only; token and chat id come from the notifier's
    secrets.json in the private data repo (never from this repo)."""
    from src.data.models import get_engine, get_session
    from src.domain.ledger import replay
    from src.domain.symbols import currency_of, market_of
    from src.services.config_service import ConfigService
    from src.services.stop_alerts import STATE_KEY, StopAlertWorker, telegram_sender
    if not publisher:
        return None
    default = os.path.join(os.path.dirname(explicit_state), "notify", "secrets.json") if explicit_state else ""
    send = telegram_sender(os.environ.get("PORTFOLIO_NOTIFY_SECRETS") or default)
    if send is None:
        logger.warning("Stop alerts off: no telegram_bot_token/telegram_chat_id in the notifier secrets.json")
        return None

    def config_call(fn):
        db = get_session(get_engine())
        try:
            return fn(ConfigService(db))
        finally:
            db.close()

    def holdings():
        return list(replay(store.snapshot()["trades"]).open_positions())

    def check():
        from src.services.stop_alerts import breakeven_checks, combine
        state = store.snapshot()
        ledger = replay(state["trades"])
        positions = ledger.open_positions()
        syms = list(positions)
        if not syms:
            return {}, {}
        trailing = _export_stops(state, syms)
        # Break-even uses the same live prices as the trailing stop (`last` of each stop line).
        prices = {s: st["last"] for s, st in trailing.items() if st}
        breakeven = breakeven_checks({s: {"break_even": positions[s].break_even, "last": prices.get(s)} for s in syms},
                                     disabled=set(state["settings"].get("breakeven_alert_off", [])))
        return combine(trailing, breakeven), {s: currency_of(s) for s in syms}

    return StopAlertWorker(check, send,
                           load=lambda: config_call(lambda c: c.get_config(STATE_KEY, "")),
                           save=lambda v: config_call(lambda c: c.set_config(STATE_KEY, v)),
                           markets=lambda: {market_of(s) for s in holdings()})


def _notify_secrets(explicit_state: str):
    import json
    path = os.environ.get("PORTFOLIO_NOTIFY_SECRETS") or (os.path.join(os.path.dirname(explicit_state), "notify", "secrets.json") if explicit_state else "")
    try:
        return json.loads(open(path).read()) if path else {}
    except (OSError, ValueError):
        return {}


def _start_telegram_bot(store: StateStore, publisher: bool, explicit_state: str, alerts):
    """The ledger bot (/buy, /sell, /sync, /trades, /stops), on the publishing host only, so
    two hosts never act on the same command. It polls Telegram; nothing listens on the network."""
    import threading
    from src.api.shioaji_api import ShioajiClient
    from src.data.models import get_engine, get_session
    from src.services.config_service import ConfigService
    from src.services.quote_service import session_dead, shioaji_api_if_enabled
    from src.services.telegram_bot import LedgerBot, TelegramClient
    if not publisher:
        return None
    s = _notify_secrets(explicit_state)
    if not (s.get("telegram_bot_token") and s.get("telegram_chat_id")):
        logger.warning("Telegram bot off: no telegram_bot_token/telegram_chat_id in the notifier secrets.json")
        return None
    if str(s["telegram_chat_id"]).startswith("-"):
        # Group and channel ids are negative: every member could then change the ledger.
        logger.warning("Telegram bot off: telegram_chat_id is a group or channel; it must be a private chat")
        return None

    def broker_positions():
        import shioaji as sj
        from src.api.shioaji_api import fetch_shioaji_positions
        for attempt in (1, 2):
            db = get_session(get_engine())
            try:
                api = shioaji_api_if_enabled(ConfigService(db))
            finally:
                db.close()
            if api is None:
                raise RuntimeError("Realtime 來源不是 Shioaji，或 Shioaji 登入失敗")
            try:
                return {p["symbol"]: (p["shares"], p["avg_cost"]) for p in fetch_shioaji_positions(api)}
            except Exception as e:
                if attempt == 2 or not session_dead(e):
                    raise
                ShioajiClient().reset(api)

    def stops_text():
        from src.domain.ledger import replay
        from src.services.stop_alerts import breakeven_checks
        state = store.snapshot()
        positions = replay(state["trades"]).open_positions()
        if not positions:
            return "目前沒有持股"
        trailing = _export_stops(state, list(positions))
        prices = {k: v["last"] for k, v in trailing.items() if v}
        be = breakeven_checks({k: {"break_even": p.break_even, "last": prices.get(k)} for k, p in positions.items()})
        lines = []
        for sym in positions:
            st = trailing.get(sym)
            if not st:
                lines.append(f"{sym}：沒有停損資料")
                continue
            label = "警示" if st["kind"] == "warning" else "停損"
            line = f"{'⛔' if st['triggered'] else '•'} {sym} 現價 {st['last']:,.2f}｜{label} {st['stop_price']:,.2f}（{st['distance_pct']:+.1f}%）"
            if sym in be:
                line += f"｜兩平 {be[sym]['stop_price']:,.2f}（{be[sym]['distance_pct']:+.1f}%）"
            lines.append(line)
        return "各持股離停損線與兩平價：\n" + "\n".join(lines)

    bot = LedgerBot(TelegramClient(s["telegram_bot_token"]), owner_chat=s["telegram_chat_id"], store=store,
                    broker_positions=broker_positions, stops_text=stops_text)
    threading.Thread(target=bot.run_forever, name="telegram-bot", daemon=True).start()
    return bot


def _build_state() -> StateStore:
    """Load and validate state (after a fast-forward pull of the data repo, if configured),
    then start the git sync loop and the export worker.
    A corrupt state file raises StateLoadError here and the server refuses to start."""
    explicit = os.environ.get("TW_FINLAB_STATE_FILE") or None
    sync = GitStateSync(explicit or StateStore.default_path(), explicit=bool(explicit))
    # Several hosts may write the ledger, but only one publishes holdings: two hosts PATCHing
    # the same Gist cannot be ordered, so a slow old export could land after a newer one.
    # Without git sync the single host is the publisher. With it, set TW_FINLAB_EXPORT=1 on
    # exactly one host; it exports only when it holds the same ledger as the remote.
    # The role is configuration, never inferred from git health: a configured multi-host
    # setup whose git lookup fails must not promote itself to publisher.
    role = os.environ.get("TW_FINLAB_EXPORT")
    publisher = role == "1" if (explicit or role is not None) else True
    exporter = ExportWorker(ready=lambda: publisher and sync.in_sync, refresh_seconds=900)
    if not publisher:
        exporter.status.update(state="off", error="this host does not publish (TW_FINLAB_EXPORT is not 1)")

    def on_saved(revision, state):
        sync.schedule()
        exporter.submit(revision, state)

    # The store takes the owner lock first, then runs the pull, then loads.
    store = StateStore(explicit, on_saved=on_saved, before_load=sync.startup_pull)
    portfolio_exporter.stop_lookup = _export_stops
    sync.on_synced = exporter.poke
    sync.start(store)
    deps._status.update(git=lambda: sync.status, export=lambda: exporter.status)
    alerts = _start_stop_alerts(store, publisher, explicit)
    if alerts:
        deps._status.update(alerts=lambda: alerts.status)
    bot = _start_telegram_bot(store, publisher, explicit, alerts)
    if bot:
        deps._status.update(bot=lambda: bot.status)
    if store.is_fresh:
        # A default state must never replace the remote holdings backup.
        logger.warning("Skipping startup export: no saved state yet.")
    else:
        exporter.submit(0, store.snapshot())
    return store


app = FastAPI(title="TW FinLab Quant Dashboard")
deps._state = _build_state()
app.include_router(portfolio_router)
app.include_router(market_router)

if os.path.exists(FRONTEND_DIST):
    logger.info(f"Serving modern frontend from {FRONTEND_DIST}")
    app.mount("/assets", StaticFiles(directory=os.path.join(FRONTEND_DIST, "assets")), name="assets")
else:
    logger.warning(f"Frontend not built at {FRONTEND_DIST}; run `npm run build` in frontend/ and restart.")


@app.get("/")
async def root():
    index = os.path.join(FRONTEND_DIST, "index.html")
    if os.path.exists(index):
        return FileResponse(index)
    return PlainTextResponse("Frontend not built: cd frontend && npm install && npm run build, then restart.", status_code=503)
