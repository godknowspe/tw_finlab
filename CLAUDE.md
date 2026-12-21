# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Personal Taiwan + US stock dashboard: a FastAPI server that tracks a manually-entered (or Shioaji-synced) trade ledger, draws K-line charts with indicators and per-bar PnL, runs simple backtests, and pushes current holdings to an external notifier. README and many comments are in Chinese.

## Commands

All Python runs from the repo root as `src.*` packages (no `setup.py`), so tests need `PYTHONPATH=.`.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./server_start.sh            # sources .env, runs uvicorn on 127.0.0.1:8000 under nohup -> nohup_uvicorn.log
./server_start.sh --reload   # extra args go to uvicorn; every reload re-runs the startup export

PYTHONPATH=. .venv/bin/pytest tests/
PYTHONPATH=. .venv/bin/pytest tests/test_ledger.py::test_moving_average_with_fees

cd frontend && npm install && npm run build   # Vue 3 + Vite + Pinia + Tailwind + lightweight-charts 3.8
npm run dev                                    # Vite dev server, proxies /api -> localhost:8000
```

The server serves `frontend/dist` (git-ignored) and checks for it once at import, so restart after the first build. There is no linter config.

`tests/conftest.py` strips `PORTFOLIO_EXPORT_*` and blocks `requests.patch/put` for every test. Keep it: env vars override test settings, and without it an exporter test once pushed fake holdings to the live Gist.

## Configuration (`.env`, git-ignored)

| Variable | Purpose |
|---|---|
| `TW_FINLAB_STATE_FILE` | path to `app_state.json`; on this host it lives in the private data repo clone `~/code/tw_finlab-data` |
| `PORTFOLIO_EXPORT_METHODS` / `_GIST_ID` / `_GITHUB_TOKEN` | holdings export targets (`gist`, `local`, `github_repo`); env overrides `settings.portfolio_export` |
| `TW_FINLAB_EXPORT` | `1` on exactly one host: the only one that exports holdings when git sync is on |
| `TW_FINLAB_SYNC_SECONDS` | background git sync interval (default 60) |
| `TW_FINLAB_HOST` / `TW_FINLAB_PORT` | bind address; default loopback because the API has no authentication |
| `TW_FINLAB_DB_URL` | SQLite URL for the price cache (tests use it to isolate) |

## Architecture

### Source of truth: `app_state.json`, owned by `StateStore`
Trades, watchlist, cash and settings live in one JSON file, validated by `src/schemas/state.py` (Pydantic, unknown keys preserved). It is JSON rather than SQLite on purpose: it is synced between hosts through the private git repo `godknowspe/tw_finlab-data`, and JSON diffs and merges in git.

`src/services/state_store.py` is the only writer of the file: the API through `mutate()`, the git sync through `exclusive()` + `adopt()`. Editing it by hand while the server runs is not supported.
- An `flock` on `app_state.json.lock` is taken before anything else (including the startup fast-forward, passed as `before_load`), so a second server on the *same clone* cannot start. Offline tools use the same `acquire_lock` + `atomic_write`.
- A missing file gives a fresh default state that is never exported. An existing file must have `trades`/`cash`/`watchlist`, pass the schema and replay through the ledger (`parse_state`, used on load, save, merge and migration); otherwise `StateLoadError` and the server refuses to start.
- `mutate(fn)` runs `fn` on a copy and validates, checks the file still has the exact bytes this process loaded or last wrote (else `StateConflictError` -> HTTP 409, nothing written), then `atomic_write`, whose rename is the commit point. After it memory, `revision` and the post-save hook (called inside the lock, so in commit order) are updated and nothing raises.
- Old ledgers (string `sj_` ids, `.TW` symbols) go through `python -m src.tools.migrate_state <file>` (dry run by default; `--write` needs the server stopped and never invents missing core data).

### Multi-host sync (several servers running at once)
`src/services/state_sync.py` (opt-in: `TW_FINLAB_STATE_FILE` set and not inside this code repo). One worker runs a cycle after each save and every `TW_FINLAB_SYNC_SECONDS` (60): `fetch` outside the store lock; then under `store.exclusive()` commit only the state file (`commit --only`), fast-forward if only the remote moved, or three-way merge if both did; then `push`, refetching and retrying if rejected. The merge (`src/domain/merge.py`) is semantic, against `git merge-base`, on validated documents only: trades are matched by `uid` (UUID minted at creation; legacy trades get a deterministic uuid5 from their fields), never by content or `id`. `id` is a display number and same-minute tiebreak, may repeat across hosts and is never renumbered; ordering is `(timestamp, id, uid)` so every host replays identically. The API deletes by uid. A broker execution synced on both hosts is kept once by `(source, source_trade_id)`; watchlist merges by symbol; other keys per field. Conflict reasons name fields, never values. The merge refuses if files other than the state file changed (`-s ours` would drop them). Edits to the same element on both sides, or a merged ledger that does not replay (e.g. both hosts sold the same shares), are a conflict: syncing stops, local saves still commit locally, status shows the reasons, and it is resolved by hand in the data repo then restart. Git records the merge with `-s ours --no-commit` and the semantic result written on top, so git's text merge never touches the JSON.

Only one host publishes holdings (`TW_FINLAB_EXPORT=1`): two hosts PATCHing one Gist cannot be ordered, so a slow old export could land after a newer one. The publisher exports only while `sync.in_sync` (HEAD == remote, store == HEAD, cleared by every local save); the newest snapshot waits for the next successful sync. It also drops older revisions, dedups on (holdings, target identity), and retries with backoff. The frontend polls `/api/revision` (`<boot epoch>:<revision>`, taken with the snapshot in one lock) every 30 s and refetches when another host's changes arrive.

Both report through `sync` in `/api/portfolio`. The export JSON `{"portfolio": [{symbol, market, quantity, cost_basis}]}` is read by `notify/portfolio_notify.py` (in `tw_finlab-data`), so its shape is a contract.

### One ledger for every number
`src/domain/ledger.py` `replay()` is the only trade accounting: moving-average cost, fees capitalised into buy cost, sell fee/tax reducing realised PnL, oversell raises. `validate_trades()` runs it on every add/delete/sync, so the stored ledger is always replayable. `src/domain/valuation.py` builds on it: current account equity (`value_positions`), invested-capital ROI history (`historical_roi`, the Equity chart), and per-bar chart PnL (`bar_pnl`). Bar periods come from `src/domain/bars.py` (`[start, bar_end(start, interval))`, never "until the next bar"); `/api/kbars` returns that `end` and the chart's `barFor` uses it, so trades after the last bar or inside a session gap get no marker. A missing or non-positive/non-finite price is valued at cost and listed in `estimated_prices`/`estimated`, never at 0. `/api/analysis` (`src/web/analysis.py`) is deliberately different: FIFO per-lot review with MAE/MFE.

### Symbols and time
`src/domain/symbols.py`: TW listed codes are stored bare (`2330`, `00631L`), OTC keeps `.TWO`, `.TW` is added only for yfinance. Market and currency derive from the symbol; the schema rejects a trade whose currency disagrees. Trade timestamps are naive exchange-local time normalised to `YYYY-MM-DDTHH:MM[:SS]`, sorted by `(timestamp, id)`. Cached intraday bars are also exchange wall-clock time; the API sends them to the chart as if UTC, and the frontend parses trade timestamps the same way, so both line up without timezone maths.

### Market data
`MarketDataService` (`src/services/market_data.py`) reads the SQLite cache through `DataService`, refetches when empty/short/stale or on an old price basis, and falls back to yfinance when the configured provider errors *or* returns nothing. Providers come from `ProviderFactory` with lazy imports, so shioaji/FinMind are only needed when selected. Prices are stored with `auto_adjust=False` (`price_basis='raw'`): not dividend-adjusted, matching trade prices, but Yahoo still split-adjusts them and the ledger has no split events, so a future split of a held stock needs a manual ledger adjustment. Saves are upserts. Freshness is one rule: refetch when the cache is short, otherwise at most once per throttle window (5-10 min intraday, 15 min daily+), since only the provider knows whether the last bar changed or a newer one exists. `drop_bad_bars` only drops ^TWII holiday ghost bars (zero volume, flat OHLC); no price-threshold filtering, because it cascades and cannot tell glitches from real moves. USD/TWD: `src/services/fx_service.py` gives the live rate (yfinance `TWD=X`, 10 min cache, `settings.usd_twd_rate` as offline fallback, reported as `usd_twd_live`) for current valuation; the Equity chart's combined line converts each day at that day's `TWD=X` close from the price cache and USD deposits at the rate of their buy day (`Ledger.funded_twd`), so it includes currency gains. Quotes for the portfolio and WebSocket go through `src/services/quote_service.py` (Shioaji snapshots for TW when `ds_realtime == "Shioaji"`, else yfinance, 20 s cache).

Shioaji (`src/api/shioaji_api.py`) targets SDK 1.7.x: fills are `trade.status.deals`, deal quantity is lots for Common orders and shares for odd lots, positions are fetched with `unit=Share`. Synced trades carry `source_trade_id` for dedup.

### Same-day TW charts (`src/services/intraday.py`, `GET /api/intraday/{symbol}`)
1 and 5 minute bars for listed TW stocks, from Shioaji. Its limits decide the design: market-data calls (`snapshots`/`ticks`/`kbars`) are 50 per 10 s in total, intraday `kbars` 270 calls and 500 MB per day, and exceeding them suspends the account (repeat offenders, including polling during trading hours, lose the IP/ID). So a symbol is backfilled with ONE `kbars` call per day and then kept current from the pushed tick stream (`set_on_tick_stk_v1_callback`), which is not counted. The endpoint reads memory only, so the frontend's 5 s poll costs no quota. `CallGate` refuses before Shioaji would (20 calls/10 s, 100 kbars/day) and the route answers 429; at most 10 symbols stay subscribed, the oldest is dropped. Shioaji stamps a kbar with the END of its minute and reports volume in lots: `bars_from_kbars` relabels to the start and multiplies by 1000. Pre-open simulated ticks (`simtrade`) and ticks outside 09:00-13:30 are ignored. The interval names are `1min`/`5min` because `1m` already means one month in `bars.py`. `^TWII` maps to the Shioaji index `IX0001` (`INDEX_CODES`): it has no per-trade ticks, only a quote about every 5 s via `on_quote_idx_v1` (QuoteType.Quote), so its minute bar is open/high/low/close of the quotes in that minute and its "volume" is the traded AMOUNT in TWD, taken as differences of the cumulative `amount` (and `Amount` from the kbars backfill). The Shioaji session expires overnight; `ShioajiClient.reset()` drops a session a call showed dead, `get_api` logs in again at most every `RELOGIN_COOLDOWN_S` (30 s, the broker allows 1000 logins a day), and `_live_bars` retries once on a fresh session, mapping failures to 503 with the reason (429 for our own call budget) instead of an opaque 500. The frontend draws a same-day chart across the whole session 09:00-13:30: bars not yet happened are time-only points appended by `withSessionPadding`, so the line fills in from the left; the 5 s poll re-runs `fetchData(true)`, which refreshes every series but keeps the user's zoom. Needs the Shioaji key/secret in the settings page (stored in the SQLite `app_config`, never in a repo) and Realtime set to Shioaji; the market-data login needs no `.pfx` (that is for orders). Up to 5 logins per person_id may coexist, so two hosts can both run it.

### Market state (`src/domain/regime.py`, `GET /api/regime/{symbol}`, `/api/regime-trips`, `RegimeBar.vue`)
Describes, never predicts. Trend = up/down/mixed from close vs the 50/200-day averages and a 200-day line that has actually moved (`MIN_SLOPE` 0.5% over 20 sessions; without it a flat line flips the label on noise); ADX only says how strong. Volatility = ATR% ranked against the instrument's own last 2 years (calm <= 25th, wild >= 75th percentile). A new label replaces the current one only after `CONFIRM_DAYS` identical readings, and `history()` replays that rule day by day so every statistic uses labels that were knowable then. `forward_stats` shows what followed each state (20-session median/mean/win rate, days and separate episodes) next to the all-days baseline: on this data the labels have little or reversed forecasting value (after a confirmed downtrend the S&P's median was higher than the baseline), which the UI states beside the table, so the bar gives no buy/sell advice. `/api/regime-trips` tags each finished round trip with the state on its first-sale day; groups with < 5 trips are flagged as too small to conclude from. The bar compares a TW symbol with `^TWII` and anything else with `^GSPC`.

### Risk tools (`src/domain/risk.py`, `src/domain/dip_buying.py`)
- Trailing stop per position: highest close of the last 20 sessions × (1 − 2.5 × ATR(14)%), or a user percentage in `settings.stop_pct[symbol]` (`PUT /api/stops/{symbol}`). Checked against the live quote. ETFs (yfinance `quoteType`, cached in `app_config` as `qtype_<symbol>` by `instrument_service.is_etf`) get a `warning`, stocks a `stop_loss`. The Gist export carries `stop_price`/`stop_kind`/`stop_alert` as extra keys; the export worker re-evaluates every 15 min so a breach is published without a save. `notify/portfolio_notify.py` in the private `tw_finlab-data` repo prints the line per holding and lists breaches at the top, checking against the price it fetches itself.
- Telegram stop alerts (`src/services/stop_alerts.py`, started in `server.py` `_start_stop_alerts`): on the publishing host only (`TW_FINLAB_EXPORT=1`), a thread re-checks holdings every 2 min while a market with holdings is open (30 min otherwise) and sends one message when a holding goes from above its stop to at/below it. The breached set is persisted in `app_config` (`stop_alerts_triggered`), so restarts do not resend; recovering above the line re-arms it; a failed send is retried next check. Prices come from `_live_quotes`: Shioaji snapshots for TW when Realtime is Shioaji (a dead session is reset and retried via `quote_service.shioaji_quotes`, never silently replaced by delayed yfinance), yfinance otherwise; the Gist export uses the same function, so both agree. It also sends one message when a holding's live price first drops below its break-even (`Position.break_even`), on by default and switched off per symbol with `PUT /api/stops/{symbol}` `{"breakeven_alert": false}`, stored as the list `settings.breakeven_alert_off`; a break-even <= 0 never alerts. The two lines are tracked under separate keys (`SYM` and `SYM:breakeven`), so the persisted set from before break-even alerts keeps its meaning. The Positions card's stop row opens an in-place editor (`MarketSidebar.vue`): a % input with a live preview of the line from the same 20-day high, the volatility suggestion as placeholder and "use suggested" button, a warning when tighter than the suggestion, and the break-even toggle. Token and chat id are read from the notifier's `notify/secrets.json` next to the state file (or `$PORTFOLIO_NOTIFY_SECRETS`); without them the worker does not start. `tests/conftest.py` blocks `requests.post` and unsets `PORTFOLIO_NOTIFY_SECRETS` so no test can message the real chat.
- `/api/round-trips`: a trip starts at any sell, accumulates later sells until the same number of shares is bought back (extra shares are a new buy); not bought back within 60 sessions = `reduction`; unfinished = `open`, marked at the last close. Result vs holding includes recorded fees, or TW estimates (0.1425% each side, 0.3%/0.1% tax) when none were entered.
- `/api/dip-backtest/{symbol}`: same monthly money for all strategies on dividend-adjusted closes fetched directly (not the raw-price cache); compares invest-now, dip buying from a reserve, and idle reserve.

### Telegram ledger bot (`src/services/telegram_bot.py`, started by `server.py` `_start_telegram_bot`)
`/buy`, `/sell`, `/sync`, `/trades`, `/stops` from Telegram, so the ledger can be changed away from this host. It long-polls `getUpdates`, so the server stays bound to localhost. Safety rules, all tested in `tests/test_telegram_bot.py`:
- Only the owner chat (`telegram_chat_id` in the notifier secrets) is served; others get no reply. The bot refuses to start if that id is a group or channel (negative).
- It runs only on the publishing host.
- Nothing is written until the owner presses Confirm. A confirmation is a random token valid for 15 min and single use; a command older than 10 min is shown with a warning.
- Writes go through `src/services/trades.py`, the same add/delete code as the web API (`_trade_call` maps its errors to 422/404/409), so the ledger checks apply. An oversell is refused before any button is shown, and again on confirm in case the ledger changed meanwhile.
- Without a date, a trade is stamped "now" in the exchange's own time (New York for US symbols), because the ledger stores exchange-local time.
- TW fee/tax are estimated (`estimate_costs`: 0.1425% floored, NT$20 minimum, 0.3%/0.1% tax on sells); US (Firstrade) is commission-free.
- `/sync` compares Shioaji positions with the ledger (TW only; the old "today's orders" sync never imported a trade) and proposes each difference as its own confirmable trade, priced at the broker's average cost. A sale's price is unknown, so the bot asks for a `/sell` instead of guessing.
- The token is in every request URL, so URLs and request errors are never logged.

### Backtest
`src/engine/backtest.py`: single-symbol, long-only; a signal on bar i fills at bar i+1 open; TW costs (0.1425% min NT$20, 0.3% tax / 0.1% for `00*` ETFs, 1000-share lots, NT$1M) vs US (no costs, 1-share lots, US$30k); returns are measured from initial cash. Strategies register by name in `STRATEGIES` in `src/engine/strategies.py`.

### Frontend
`frontend/src`: the backtest result carries `symbol`/`interval` and is cleared when either or the strategy changes; chart fetches and backtests use a generation counter to drop stale responses. Markers go on the bar that contains the trade (`barFor`), never the nearest. lightweight-charts 3.8 has no `autoSize`, hence the `ResizeObserver`. RSI and MACD are separate stacked charts under the price chart (`TradingViewChart.vue`), not overlays: a shared axis flattened RSI (0-100) against PnL. Their logical ranges and crosshairs are synced and the price-axis widths equalised so bars line up. `setData` rewrites each point's `time` string into a `{year, month, day}` object in place, so read anything you need from the input (e.g. the legend's last date) before calling it.

## Deployment notes
`MIGRATION_GUIDE.md` is the original macOS->Linux guide. For a new host: clone this repo and `tw_finlab-data`, create `.env` as above, build the frontend, run `./server_start.sh`. Hosts may run at the same time; see Multi-host sync for what needs manual resolution.
