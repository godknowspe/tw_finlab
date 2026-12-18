import datetime

import pandas as pd
import pytest

from src.services.intraday import CallGate, IntradayBars, RateLimited, bars_from_kbars, resample


def kb(rows):
    cols = list(zip(*rows))
    return {"ts": [pd.Timestamp(t) for t in cols[0]], "Open": cols[1], "High": cols[2], "Low": cols[3], "Close": cols[4], "Volume": cols[5]}


def test_kbars_are_relabelled_to_minute_start_in_shares_and_idle_minutes_dropped():
    bars = bars_from_kbars(kb([("2026-11-13 09:01:00", 102.85, 103.2, 102.85, 103.1, 5579),
                               ("2026-11-13 09:02:00", 103.1, 103.1, 103.1, 103.1, 0),
                               ("2026-11-13 09:03:00", 103.05, 103.3, 103.0, 103.3, 1704)]))
    assert list(bars) == [pd.Timestamp("2026-11-13 09:00"), pd.Timestamp("2026-11-13 09:02")]
    first = bars[pd.Timestamp("2026-11-13 09:00")]
    assert first["volume"] == 5_579_000 and first["open"] == 102.85 and first["close"] == 103.1


def test_ticks_build_a_minute_bar_and_ignore_simulated_and_off_session_ticks():
    b = IntradayBars()
    b.add_tick("2026-11-13 09:00:05", 100.0, 3)
    b.add_tick("2026-11-13 09:00:40", 101.0, 2)
    b.add_tick("2026-11-13 09:00:50", 99.5, 1)
    b.add_tick("2026-11-13 08:59:59", 50.0, 9, simtrade=True)     # pre-open simulated match
    b.add_tick("2026-11-13 08:59:59", 50.0, 9)                    # before the session
    b.add_tick("2026-11-13 13:31:00", 50.0, 9)                    # after the closing auction
    df = b.frame()
    assert len(df) == 1
    assert df.iloc[0].to_dict() == {"open": 100.0, "high": 101.0, "low": 99.5, "close": 99.5, "volume": 6000.0}


def test_ticks_seen_while_the_backfill_was_in_flight_survive_it():
    b = IntradayBars()
    b.add_tick("2026-11-13 09:05:10", 101.0, 1)                   # arrives before the response lands
    backfill = bars_from_kbars(kb([("2026-11-13 09:01:00", 100, 100, 100, 100, 5),
                                   ("2026-11-13 09:02:00", 100, 100, 100, 100, 5)]))
    b.reset(datetime.date(2026, 11, 13), backfill)
    assert [t.strftime("%H:%M") for t in b.frame().index] == ["09:00", "09:01", "09:05"]
    b.add_tick("2026-11-14 09:00:00", 1.0, 1)                     # another day is not mixed in
    assert len(b.frame()) == 3


def test_resample_anchors_at_the_open():
    b = IntradayBars()
    for m, p in [("09:00", 100), ("09:04", 102), ("09:05", 101), ("09:09", 99)]:
        b.add_tick(f"2026-11-13 {m}:10", p, 1)
    out = resample(b.frame(), 5)
    assert [t.strftime("%H:%M") for t in out.index] == ["09:00", "09:05"]
    assert out.iloc[0]["high"] == 102 and out.iloc[1]["close"] == 99


def test_gate_refuses_a_burst_then_recovers_and_caps_kbars_per_day():
    now = [0.0]
    day = [datetime.date(2026, 11, 13)]
    g = CallGate(budget=3, window=10, daily=2, clock=lambda: now[0], today=lambda: day[0])
    g.acquire("kbars"); g.acquire("kbars"); g.acquire("snap")
    with pytest.raises(RateLimited):
        g.acquire("snap")                                          # 4th call inside the window
    now[0] = 11
    with pytest.raises(RateLimited):
        g.acquire("kbars")                                         # window is free but 2 kbars used today
    g.acquire("snap")
    day[0] = datetime.date(2026, 11, 14)
    g.acquire("kbars")                                             # new day, new allowance


# Services built in tests never read the wall clock (see the stale-stream repair).
FIXED_NOW = lambda: datetime.datetime(2026, 11, 13, 9, 1, 30)


class FakeApi:
    def __init__(self):
        self.kbars_calls, self.subscribed, self.unsubscribed, self.callback = 0, [], [], None
        self.idx_callback = None
        self.Contracts = type("C", (), {"Stocks": {c: c for c in ("0050", "2330", *[f"{n:04d}" for n in range(1101, 1115)])},
                                        "Indexs": type("I", (), {"TSE": {"IX0001": "IX0001"}})()})()

    def set_on_tick_stk_v1_callback(self, cb):
        self.callback = cb

    def set_on_quote_idx_v1_callback(self, cb):
        self.idx_callback = cb

    def subscribe(self, contract, **_):
        self.subscribed.append(contract)

    def unsubscribe(self, contract, **_):
        self.unsubscribed.append(contract)

    def kbars(self, contract, start, end):
        self.kbars_calls += 1
        return kb([(f"{start} 09:01:00", 100, 101, 99, 100.5, 10)])


def test_service_backfills_once_per_symbol_per_day_and_streams_ticks_into_the_bars():
    from src.services.intraday import IntradayService
    day = [datetime.date(2026, 11, 13)]
    api = FakeApi()
    # A fixed clock right after the backfilled bar: with the real clock, running this during
    # market hours makes the bar look stale and triggers the repair refetch.
    svc = IntradayService(api, today=lambda: day[0], now=lambda: datetime.datetime.combine(day[0], datetime.time(9, 1, 30)))
    for _ in range(50):
        bars = svc.get("0050")                                    # 50 chart refreshes
    assert api.kbars_calls == 1 and api.subscribed == ["0050"]

    tick = type("T", (), {"code": "0050", "datetime": datetime.datetime(2026, 11, 13, 9, 1, 30), "close": 102.0, "volume": 4, "simtrade": 0})()
    api.callback("TWSE", tick)
    assert bars.frame().iloc[-1].to_dict() == {"open": 102.0, "high": 102.0, "low": 102.0, "close": 102.0, "volume": 4000.0}

    day[0] = datetime.date(2026, 11, 14)
    svc.get("0050")                                               # next trading day: one more backfill
    assert api.kbars_calls == 2


def test_service_caps_subscriptions_and_drops_the_oldest():
    from src.services.intraday import MAX_SUBSCRIPTIONS, IntradayService
    api = FakeApi()
    svc = IntradayService(api, gate=CallGate(budget=1000, daily=1000), today=lambda: datetime.date(2026, 11, 13), now=FIXED_NOW)
    codes = [f"{n:04d}" for n in range(1101, 1101 + MAX_SUBSCRIPTIONS + 2)]
    for c in codes:
        svc.get(c)
    assert api.unsubscribed == codes[:2] and len(svc._symbols) == MAX_SUBSCRIPTIONS


def test_client_logs_in_again_after_reset_but_not_more_often_than_the_cooldown(monkeypatch):
    from src.api import shioaji_api as m
    logins = []

    class Fake:
        def login(self, api_key, secret_key):
            logins.append((api_key, secret_key))

        def logout(self):
            pass

    monkeypatch.setattr(m.sj, "Shioaji", Fake)
    now = [1000.0]
    m.ShioajiClient._instance = None
    c = m.ShioajiClient()
    c._clock = lambda: now[0]
    a = c.get_api("k", "s")
    assert c.get_api("k", "s") is a and len(logins) == 1               # cached while healthy
    c.reset(a)
    now[0] += 5
    with pytest.raises(m.ShioajiCoolingDown):
        c.get_api("k", "s")                                            # 5 s after the last login: refuse, do not hammer
    now[0] += m.RELOGIN_COOLDOWN_S
    b = c.get_api("k", "s")
    assert b is not a and len(logins) == 2
    c.reset(a)                                                         # a stale caller resetting the old session must not kill the new one
    assert c.get_api("k", "s") is b and len(logins) == 2
    m.ShioajiClient._instance = None


def test_index_quotes_build_minute_bars_with_volume_from_the_cumulative_amount_difference():
    b = IntradayBars()
    b.add_quote("2026-11-13 09:00:05", 100.0, amount=1_000.0)     # first quote of the day: its whole amount belongs to this minute
    b.add_quote("2026-11-13 09:00:35", 101.0, amount=1_800.0)
    b.add_quote("2026-11-13 09:01:05", 99.0, amount=2_500.0)
    df = b.frame()
    assert df.iloc[0].to_dict() == {"open": 100.0, "high": 101.0, "low": 100.0, "close": 101.0, "volume": 1_800.0}
    assert df.iloc[1].to_dict() == {"open": 99.0, "high": 99.0, "low": 99.0, "close": 99.0, "volume": 700.0}
    b.add_quote("2026-11-13 09:01:30", 98.0, amount=2_400.0)       # an amount that goes backwards is ignored, never negative volume
    assert b.frame().iloc[1]["volume"] == 700.0 and b.frame().iloc[1]["low"] == 98.0


def test_index_backfill_uses_the_amount_column_and_keeps_minute_start_labels():
    k = kb([("2026-11-13 09:01:00", 100, 101, 99, 100.5, 7)])
    k["Amount"] = [12345.0]
    bars = bars_from_kbars(k, index=True)
    assert list(bars) == [pd.Timestamp("2026-11-13 09:00")] and bars[pd.Timestamp("2026-11-13 09:00")]["volume"] == 12345.0


def test_index_service_subscribes_quotes_and_routes_them_by_code():
    from src.services.intraday import IntradayService
    api = FakeApi()
    svc = IntradayService(api, today=lambda: datetime.date(2026, 11, 13), now=FIXED_NOW)
    api.kbars = lambda contract, start, end: {**kb([("2026-11-13 09:01:00", 100, 100, 100, 100, 3)]), "Amount": [500.0]}
    bars = svc.get("^TWII")
    q = type("Q", (), {"code": "IX0001", "datetime": datetime.datetime(2026, 11, 13, 9, 1, 20), "close": 101.5, "amount": 900.0})()
    api.idx_callback("TSE", q)
    last = bars.frame().iloc[-1]
    assert last["close"] == 101.5 and last["volume"] == 400.0           # 900 cumulative - 500 already counted


def test_call_budget_survives_rebuilding_the_service_after_a_reconnect():
    from src.services.intraday import IntradayService, RateLimited, shared_gate
    day = datetime.date(2026, 11, 13)
    gate = CallGate(budget=1000, daily=3, today=lambda: day)
    a = FakeApi()
    IntradayService(a, gate=gate, today=lambda: day, now=FIXED_NOW)
    for code in ("0050", "2330", "1101"):
        IntradayService(FakeApi(), gate=gate, today=lambda: day, now=FIXED_NOW).get(code)          # three fresh services, as after three dead sessions
    with pytest.raises(RateLimited):
        IntradayService(FakeApi(), gate=gate, today=lambda: day, now=FIXED_NOW).get("1102")        # the 4th kbars call today is refused
    assert shared_gate() is shared_gate()                                           # the default is one gate per process


class StaleApi(FakeApi):
    """kbars returns whatever the test sets, so a stalled push stream can be repaired by a refetch."""
    def __init__(self):
        super().__init__()
        self.rows = [("2026-11-13 09:01:00", 100, 100, 100, 100, 5)]

    def kbars(self, contract, start, end):
        self.kbars_calls += 1
        return kb(self.rows)


def test_a_silent_push_stream_is_repaired_by_a_rate_limited_refetch():
    from src.services.intraday import IntradayService
    clock = [datetime.datetime(2026, 11, 13, 9, 5, 0)]
    api = StaleApi()
    svc = IntradayService(api, gate=CallGate(budget=1000, daily=1000), today=lambda: clock[0].date(), now=lambda: clock[0])
    bars = svc.get("0050")
    assert api.kbars_calls == 1 and bars.frame().index[-1] == pd.Timestamp("2026-11-13 09:00")
    # the stream goes quiet: 12 minutes later the last bar is still 09:00, and the broker has newer minutes
    clock[0] = datetime.datetime(2026, 11, 13, 9, 17, 0)
    api.rows += [("2026-11-13 09:02:00", 100, 102, 100, 102, 5), ("2026-11-13 09:16:00", 102, 105, 102, 105, 7)]
    svc.get("0050")
    assert api.kbars_calls == 2 and bars.frame().index[-1] == pd.Timestamp("2026-11-13 09:15")        # gap filled
    svc.get("0050"); svc.get("0050")
    assert api.kbars_calls == 2                                                                         # healthy again: no more calls
    clock[0] = datetime.datetime(2026, 11, 13, 9, 40, 0)
    svc.get("0050")                                                                                     # quiet 24 min but refetched < 60 s ago? no: 23 min ago, so allowed once
    assert api.kbars_calls == 3
    svc.get("0050"); svc.get("0050")
    assert api.kbars_calls == 3                                                                         # never more than one repair per minute


def test_no_repair_outside_the_session_or_when_the_stream_is_current():
    from src.services.intraday import IntradayService
    clock = [datetime.datetime(2026, 11, 13, 14, 30, 0)]                                                # after the close
    api = StaleApi()
    svc = IntradayService(api, gate=CallGate(budget=1000, daily=1000), today=lambda: clock[0].date(), now=lambda: clock[0])
    svc.get("0050"); svc.get("0050")
    assert api.kbars_calls == 1


def test_repair_replaces_minutes_built_from_a_partial_stream_but_keeps_the_current_minute():
    b = IntradayBars()
    b.add_tick("2026-11-13 09:03:50", 105.0, 1)                    # the stream came back mid-minute: only the tail of 09:03 is known
    b.add_tick("2026-11-13 09:10:05", 110.0, 2)                    # the current minute, still forming
    fresh = bars_from_kbars(kb([("2026-11-13 09:04:00", 100, 108, 99, 105, 40),      # the full 09:03 minute from the broker
                                ("2026-11-13 09:11:00", 109, 109, 109, 109, 9)]))      # broker's copy of 09:10, built before our last tick
    b.merge_backfill(fresh, current_minute=pd.Timestamp("2026-11-13 09:10"))
    df = b.frame()
    assert df.loc[pd.Timestamp("2026-11-13 09:03")].to_dict() == {"open": 100.0, "high": 108.0, "low": 99.0, "close": 105.0, "volume": 40_000.0}
    assert df.loc[pd.Timestamp("2026-11-13 09:10")]["close"] == 110.0       # the forming minute keeps the live value


def test_backfill_drops_minutes_after_the_close_but_keeps_the_closing_auction():
    k = kb([("2026-11-13 13:30:00", 100, 100, 100, 100, 5),        # the 13:29 minute, ends at the 13:30 close
            ("2026-11-13 13:31:00", 100, 100, 100, 100, 7),        # the closing-auction print, stamped 13:30
            ("2026-11-13 13:33:00", 100, 100, 100, 100, 9)])       # after the close: must never become a bar
    assert [t.strftime("%H:%M") for t in bars_from_kbars(k)] == ["13:29", "13:30"]
