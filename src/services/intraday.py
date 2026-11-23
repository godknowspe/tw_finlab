"""Same-day 1-minute bars for TW stocks from Shioaji, within its rate limits.

Shioaji caps market-data calls (snapshots/ticks/kbars) at 50 per 10 s, intraday kbars at 270
calls and 500 MB of traffic per day; polling during trading hours risks a suspension. So each
symbol is backfilled with ONE kbars call per day and then kept current from the pushed tick
stream, which does not count against the call limits. HTTP readers only see local memory.
"""
import datetime
import threading
import time
from collections import OrderedDict, deque

import pandas as pd
from loguru import logger

CALL_WINDOW_S = 10
CALL_BUDGET = 20             # of Shioaji's 50 per 10 s: leave room for the quote service
KBARS_PER_DAY = 100          # of Shioaji's 270
MAX_SUBSCRIPTIONS = 10       # of Shioaji's 200: each chart view holds one

OPEN, CLOSE = datetime.time(9, 0), datetime.time(13, 30)
# A push stream can go silent without any error (an index quote stopped at 11:05 while the
# stocks kept ticking). If the newest bar is older than this during the session, refetch the
# day once; at most one repair per symbol per REPAIR_EVERY_S, and always through the call gate.
STALE_AFTER_S = {"index": 90, "stock": 300}      # an index is quoted every ~5 s; a thin stock may not trade for minutes
REPAIR_EVERY_S = 60


class RateLimited(RuntimeError):
    pass


class CallGate:
    """Counts our own market-data calls and refuses before Shioaji would suspend the account."""

    def __init__(self, budget=CALL_BUDGET, window=CALL_WINDOW_S, daily=KBARS_PER_DAY, clock=time.monotonic, today=datetime.date.today):
        self.budget, self.window, self.daily, self.clock, self.today = budget, window, daily, clock, today
        self._calls = deque()
        self._day, self._kbars = today(), 0
        self._lock = threading.Lock()

    def acquire(self, kind: str):
        with self._lock:
            now = self.clock()
            while self._calls and now - self._calls[0] > self.window:
                self._calls.popleft()
            if self.today() != self._day:
                self._day, self._kbars = self.today(), 0
            if len(self._calls) >= self.budget:
                raise RateLimited(f"{len(self._calls)} market-data calls in the last {self.window}s")
            if kind == "kbars" and self._kbars >= self.daily:
                raise RateLimited(f"{self._kbars} kbars calls today")
            self._calls.append(now)
            if kind == "kbars":
                self._kbars += 1


_SHARED_GATE = None


def shared_gate() -> CallGate:
    """One gate for the whole process. The service is rebuilt whenever the Shioaji session is
    replaced; a gate owned by the service would forget its count each time, so repeated
    disconnects could spend the daily kbars allowance again and again."""
    global _SHARED_GATE
    if _SHARED_GATE is None:
        _SHARED_GATE = CallGate()
    return _SHARED_GATE


def _minute(ts) -> pd.Timestamp:
    return pd.Timestamp(ts).floor("min")


# Index symbols the dashboard uses -> Shioaji index contract code (TSE group).
INDEX_CODES = {"^TWII": "IX0001"}


def bars_from_kbars(kbars: dict, index: bool = False) -> "OrderedDict[pd.Timestamp, dict]":
    """Shioaji stamps a kbar with the END of its minute and reports stock volume in lots; the
    chart wants the START of the minute and shares. Idle minutes have zero volume and are dropped.
    An index has no share volume, so its bars carry the traded amount (TWD) instead."""
    out = OrderedDict()
    amounts = kbars.get("Amount") if index else None
    for n, (ts, o, h, l, c, v) in enumerate(zip(kbars["ts"], kbars["Open"], kbars["High"], kbars["Low"], kbars["Close"], kbars["Volume"])):
        vol = float(amounts[n]) if index and amounts is not None else float(v) * 1000
        if not (float(amounts[n]) if index and amounts is not None else v):
            continue
        start = _minute(pd.Timestamp(ts) - pd.Timedelta(minutes=1))
        if start.time() > CLOSE:               # the broker keeps stamping flat copies of the close after 13:30
            continue
        out[start] = {"open": float(o), "high": float(h), "low": float(l), "close": float(c), "volume": vol}
    return out


class IntradayBars:
    """One symbol's minute bars for one trading day, built from a backfill plus ticks."""

    def __init__(self):
        self.day = None
        self.bars = OrderedDict()
        self._amount_seen = 0.0           # cumulative traded amount already folded into the bars (index only)
        self._lock = threading.Lock()

    def reset(self, day, backfill):
        """Install the backfill. Minutes after its last bar were built from ticks that arrived
        while the request was in flight; keep those so the stream has no gap."""
        with self._lock:
            newer = [(k, v) for k, v in self.bars.items() if backfill and k > next(reversed(backfill))] if self.day is None else []
            self.day = day
            self.bars = OrderedDict(sorted([*backfill.items(), *newer]))
            self._amount_seen = sum(b["volume"] for b in self.bars.values())

    def add_tick(self, ts, price: float, lots: float, simtrade: bool = False):
        """Fold one tick into its minute. Pre-open simulated matches and ticks outside the
        session never become bars."""
        ts = pd.Timestamp(ts)
        if simtrade or not (OPEN <= ts.time() <= CLOSE):
            return
        start = _minute(ts)
        with self._lock:
            if self.day is not None and ts.date() != self.day:
                return
            b = self.bars.get(start)
            if b is None:
                self.bars[start] = {"open": price, "high": price, "low": price, "close": price, "volume": lots * 1000}
            else:
                b["high"], b["low"], b["close"] = max(b["high"], price), min(b["low"], price), price
                b["volume"] += lots * 1000

    def newest(self):
        with self._lock:
            return next(reversed(self.bars)) if self.bars else None

    def merge_backfill(self, fresh, current_minute=None) -> int:
        """Repair from a refetched day. The broker's minute is complete, while one we built from a
        stream that went quiet may hold only its tail, so the refetched minute wins; only the
        minute still forming keeps the live value. Returns how many minutes were added or replaced."""
        with self._lock:
            added = 0
            for k, v in fresh.items():
                if current_minute is not None and k == current_minute and k in self.bars:
                    continue
                if self.bars.get(k) != v:
                    added += 1
                self.bars[k] = v
            self.bars = OrderedDict(sorted(self.bars.items()))
            self._amount_seen = max(self._amount_seen, sum(b["volume"] for b in self.bars.values()))
            return added

    def add_quote(self, ts, price: float, amount: float):
        """Index quote: the price is the close at `ts`; `amount` is the cumulative traded amount
        of the day, so the minute's volume is the growth since the last quote. A cumulative that
        goes backwards (a late or duplicated push) adds nothing instead of a negative volume."""
        ts = pd.Timestamp(ts)
        if not (OPEN <= ts.time() <= CLOSE):
            return
        start = _minute(ts)
        with self._lock:
            if self.day is not None and ts.date() != self.day:
                return
            grew = max(0.0, amount - self._amount_seen) if amount is not None else 0.0
            self._amount_seen = max(self._amount_seen, amount or 0.0)
            b = self.bars.get(start)
            if b is None:
                self.bars[start] = {"open": price, "high": price, "low": price, "close": price, "volume": grew}
            else:
                b["high"], b["low"], b["close"] = max(b["high"], price), min(b["low"], price), price
                b["volume"] += grew

    def frame(self) -> pd.DataFrame:
        with self._lock:
            if not self.bars:
                return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
            df = pd.DataFrame.from_dict(self.bars, orient="index").sort_index()
        df.index.name = "ts"
        return df


def resample(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    if df.empty or minutes == 1:
        return df
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    # 09:00-anchored buckets, so 5m bars start at 09:00, 09:05, ...
    out = df.resample(f"{minutes}min", origin=df.index[0].normalize() + pd.Timedelta(hours=9)).agg(agg)
    return out.dropna(subset=["close"])


class IntradayService:
    """Owns the Shioaji tick subscriptions. `api` is a logged-in shioaji.Shioaji."""

    def __init__(self, api, gate: CallGate = None, today=datetime.date.today, now=datetime.datetime.now):
        self.api, self.gate, self.today, self.now = api, gate or shared_gate(), today, now
        self._repaired = {}                    # code -> when the last repair refetch was made
        self._symbols = OrderedDict()          # code -> IntradayBars, oldest first
        self._lock = threading.Lock()
        api.set_on_tick_stk_v1_callback(self._on_tick)
        api.set_on_quote_idx_v1_callback(self._on_index_quote)
        self._index_by_code = {code: sym for sym, code in INDEX_CODES.items()}

    def _on_tick(self, exchange, tick):
        bars = self._symbols.get(tick.code)
        if bars is not None:
            # Tick datetimes arrive as Taipei wall-clock, matching how the rest of the app stores bars.
            bars.add_tick(tick.datetime.replace(tzinfo=None), float(tick.close), float(tick.volume), bool(tick.simtrade))

    def _on_index_quote(self, exchange, quote):
        sym = self._index_by_code.get(quote.code)
        bars = self._symbols.get(sym) if sym else None
        if bars is not None:
            bars.add_quote(quote.datetime.replace(tzinfo=None), float(quote.close), float(quote.amount) if quote.amount is not None else None)

    def _contract(self, code: str):
        if code in INDEX_CODES:
            try:
                return self.api.Contracts.Indexs.TSE[INDEX_CODES[code]]
            except (KeyError, AttributeError):
                return None
        return self.api.Contracts.Stocks[code]

    def get(self, code: str) -> IntradayBars:
        with self._lock:
            bars = self._symbols.get(code)
            if bars is not None and bars.day == self.today():
                self._symbols.move_to_end(code)
                self._repair_if_stale(code, bars)
                return bars
            contract = self._contract(code)
            if not contract:
                raise KeyError(code)
            bars = bars or IntradayBars()
            self._symbols[code] = bars
            # Subscribe first: ticks arriving during the backfill are merged by add_tick, so no gap.
            self._subscribe(contract, code)
            self.gate.acquire("kbars")
            today = self.today().isoformat()
            k = self.api.kbars(contract, start=today, end=today)
            bars.reset(self.today(), bars_from_kbars({**k}, index=code in INDEX_CODES))
            while len(self._symbols) > MAX_SUBSCRIPTIONS:
                old, _ = self._symbols.popitem(last=False)
                self._unsubscribe(old)
            return bars

    def _repair_if_stale(self, code: str, bars: "IntradayBars"):
        now = self.now()
        if not (OPEN <= now.time() <= CLOSE):
            return
        newest = bars.newest()
        quiet = (now - newest.to_pydatetime()).total_seconds() if newest is not None else None
        limit = STALE_AFTER_S["index" if code in INDEX_CODES else "stock"]
        if quiet is not None and quiet <= limit:
            return
        last = self._repaired.get(code)
        if last is not None and (now - last).total_seconds() < REPAIR_EVERY_S:
            return
        self._repaired[code] = now
        contract = self._contract(code)
        if not contract:
            return
        try:
            self.gate.acquire("kbars")
        except RateLimited:
            return
        today = self.today().isoformat()
        k = self.api.kbars(contract, start=today, end=today)
        fresh = bars_from_kbars({**k}, index=code in INDEX_CODES)
        added = bars.merge_backfill(fresh, current_minute=pd.Timestamp(now).floor("min"))
        logger.warning(f"{code}: push stream quiet for {'?' if quiet is None else f'{quiet:.0f}s'}; refetched the day, {added} bars repaired")

    def _subscribe(self, contract, code: str):
        import shioaji as sj
        kind = sj.QuoteType.Quote if code in INDEX_CODES else sj.QuoteType.Tick
        self.api.subscribe(contract, quote_type=kind, version=sj.QuoteVersion.v1)

    def _unsubscribe(self, code):
        import shioaji as sj
        try:
            contract = self._contract(code)
            kind = sj.QuoteType.Quote if code in INDEX_CODES else sj.QuoteType.Tick
            self.api.unsubscribe(contract, quote_type=kind, version=sj.QuoteVersion.v1)
        except Exception as e:
            logger.warning(f"Shioaji unsubscribe {code} failed: {e}")
