import pytest

from src.services import trades as T


# ---- fee and tax estimates shown before confirming ------------------------------------

@pytest.mark.parametrize("sym,action,shares,price,fee,tax", [
    ("2330", "BUY", 1000, 1050.0, 1496.0, 0.0),        # 0.1425% of 1,050,000
    ("2330", "SELL", 1000, 1050.0, 1496.0, 3150.0),    # + 0.3% tax on a stock sale
    ("0050", "SELL", 1000, 90.0, 128.0, 90.0),         # ETF: 0.1% tax
    ("2330", "BUY", 1, 100.0, 20.0, 0.0),              # NT$20 minimum fee
    ("VTI", "BUY", 10, 350.0, 0.0, 0.0),               # Firstrade: no commission
    ("VTI", "SELL", 10, 350.0, 0.0, 0.0),
])
def test_estimated_costs(sym, action, shares, price, fee, tax):
    assert T.estimate_costs(sym, action, shares, price) == (fee, tax)


# ---- add / delete through the store, with the ledger checks ---------------------------

class Store:
    """Minimal StateStore stand-in: mutate(fn) runs fn on a copy and keeps it on success."""
    def __init__(self, trades=()):
        import copy
        self._copy = copy.deepcopy
        self.state = {"trades": list(trades), "settings": {}, "cash": {}, "watchlist": []}

    def mutate(self, fn):
        s = self._copy(self.state)
        out = fn(s)
        self.state = s
        return out

    def snapshot(self):
        return self._copy(self.state)


def test_add_trade_normalises_and_assigns_ids():
    st = Store()
    t = T.add_trade(st, symbol="2330.tw", action="BUY", shares=1000, price=1050, timestamp="2026-12-21 10:05", fee=1496)
    assert t["symbol"] == "2330" and t["currency"] == "TWD" and t["timestamp"] == "2026-12-21T10:05" and t["id"] == 1 and t["uid"]
    assert st.state["trades"] == [t]


def test_an_oversell_is_refused_and_nothing_is_written():
    st = Store()
    T.add_trade(st, symbol="2330", action="BUY", shares=100, price=1000, timestamp="2026-12-21T10:00")
    with pytest.raises(T.TradeError, match="(?i)sell|oversell|short|more"):
        T.add_trade(st, symbol="2330", action="SELL", shares=200, price=1000, timestamp="2026-12-21T11:00")
    assert len(st.state["trades"]) == 1


def test_bad_input_is_a_trade_error_not_a_crash():
    st = Store()
    for kw in ({"shares": 0}, {"price": -1}, {"timestamp": "yesterday"}, {"action": "HOLD"}):
        args = {**dict(symbol="2330", action="BUY", shares=10, price=100, timestamp="2026-12-21T10:00"), **kw}
        with pytest.raises(T.TradeError):
            T.add_trade(st, **args)
    assert st.state["trades"] == []


def test_delete_by_uid_and_refuse_a_delete_that_would_break_the_ledger():
    st = Store()
    buy = T.add_trade(st, symbol="2330", action="BUY", shares=100, price=1000, timestamp="2026-12-21T10:00")
    T.add_trade(st, symbol="2330", action="SELL", shares=100, price=1100, timestamp="2026-12-21T11:00")
    with pytest.raises(T.TradeError):
        T.delete_trade(st, buy["uid"])                      # removing the buy leaves a sale of shares never bought
    with pytest.raises(T.TradeNotFound):
        T.delete_trade(st, "no-such-uid")
    assert len(st.state["trades"]) == 2
