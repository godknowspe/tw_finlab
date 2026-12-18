import datetime
import json

import pytest

from src.services import stop_alerts as sa

TPE = sa.TAIPEI


def stop(price, line, kind="stop_loss"):
    return {"kind": kind, "stop_price": line, "last": price, "triggered": price <= line, "distance_pct": round((price / line - 1) * 100, 2)}


# ---- which changes produce a message ------------------------------------------------------

def test_only_a_new_breach_alerts_and_recovery_rearms_it():
    alerts, armed = sa.transitions(set(), {"2379": stop(680, 688), "0050": stop(95, 90)})
    assert [a["symbol"] for a in alerts] == ["2379"] and armed == {"2379"}
    alerts, armed = sa.transitions(armed, {"2379": stop(675, 688), "0050": stop(95, 90)})
    assert alerts == [] and armed == {"2379"}                      # still below: no repeat
    alerts, armed = sa.transitions(armed, {"2379": stop(700, 688), "0050": stop(95, 90)})
    assert alerts == [] and armed == set()                         # recovered: re-armed
    alerts, armed = sa.transitions(armed, {"2379": stop(686, 688)})
    assert [a["symbol"] for a in alerts] == ["2379"]               # a second breach alerts again


def test_a_sold_holding_or_one_without_a_stop_is_forgotten_not_alerted():
    alerts, armed = sa.transitions({"2379", "VTI"}, {"2379": stop(680, 688)})
    assert alerts == [] and armed == {"2379"}                      # VTI no longer held
    alerts, armed = sa.transitions({"2379"}, {"2379": None})
    assert alerts == [] and armed == set()


def test_message_names_the_holding_the_price_the_line_and_the_kind():
    text = sa.format_alerts([{"symbol": "2379", **stop(680.0, 688.0)}, {"symbol": "VTI", **stop(340.5, 345.0, "warning")}],
                            {"2379": "TWD", "VTI": "USD"})
    assert "2379" in text and "680.00" in text and "688.00" in text and "停損" in text
    assert "VTI" in text and "US$340.50" in text and "警示" in text


# ---- when to look ------------------------------------------------------------------------

@pytest.mark.parametrize("when,markets,open_", [
    ((2026, 12, 17, 10, 0), {"TW"}, True),
    ((2026, 12, 17, 13, 45), {"TW"}, False),          # TW closed after 13:30
    ((2026, 12, 19, 10, 0), {"TW"}, False),           # Saturday
    ((2026, 12, 17, 23, 0), {"US"}, True),            # 10:00 New York (winter)
    ((2026, 12, 17, 23, 0), {"TW"}, False),
    ((2026, 7, 17, 22, 0), {"US"}, True),             # 10:00 New York (summer time)
])
def test_market_hours(when, markets, open_):
    assert sa.any_open(markets, datetime.datetime(*when, tzinfo=TPE)) is open_


# ---- the worker -------------------------------------------------------------------------

class Box:
    def __init__(self, value=""):
        self.value = value

    def load(self):
        return self.value

    def save(self, v):
        self.value = v


def test_worker_sends_once_and_remembers_across_a_restart():
    sent, box = [], Box()
    stops = {"2379": stop(680, 688)}
    check = lambda: (stops, {"2379": "TWD"})
    w = sa.StopAlertWorker(check, lambda m: sent.append(m) or True, box.load, box.save, start=False)
    w.check_once(); w.check_once()
    assert len(sent) == 1 and json.loads(box.value) == ["2379"]
    w2 = sa.StopAlertWorker(check, lambda m: sent.append(m) or True, box.load, box.save, start=False)
    w2.check_once()
    assert len(sent) == 1                                          # the new process knows it already told you


def test_a_failed_send_is_retried_on_the_next_check():
    attempts, box = [], Box()
    ok = [False]
    w = sa.StopAlertWorker(lambda: ({"2379": stop(680, 688)}, {"2379": "TWD"}), lambda m: attempts.append(m) or ok[0], box.load, box.save, start=False)
    w.check_once()
    assert len(attempts) == 1 and box.value in ("", "[]") and w.status["state"] == "failed"
    ok[0] = True
    w.check_once()
    assert len(attempts) == 2 and json.loads(box.value) == ["2379"]


def test_a_failing_price_check_neither_alerts_nor_forgets():
    box = Box(json.dumps(["2379"]))
    def boom():
        raise RuntimeError("no prices")
    w = sa.StopAlertWorker(boom, lambda m: pytest.fail("must not send"), box.load, box.save, start=False)
    w.check_once()
    assert json.loads(box.value) == ["2379"] and w.status["state"] == "failed"


# ---- telegram ---------------------------------------------------------------------------

def test_telegram_sender_reads_the_notifier_secrets_and_posts(tmp_path, monkeypatch):
    p = tmp_path / "secrets.json"
    p.write_text(json.dumps({"telegram_bot_token": "T0K", "telegram_chat_id": "42", "portfolio_url": "x"}))
    calls = []

    class Resp:
        ok = True
        status_code = 200
        text = "{}"

    monkeypatch.setattr(sa.requests, "post", lambda url, json=None, timeout=None: calls.append((url, json, timeout)) or Resp())
    send = sa.telegram_sender(p)
    assert send("hello") is True
    url, body, timeout = calls[0]
    assert url == "https://api.telegram.org/botT0K/sendMessage" and body["chat_id"] == "42" and body["text"] == "hello" and timeout


def test_telegram_sender_is_none_without_secrets(tmp_path):
    assert sa.telegram_sender(tmp_path / "missing.json") is None
    (tmp_path / "partial.json").write_text(json.dumps({"telegram_bot_token": "x"}))
    assert sa.telegram_sender(tmp_path / "partial.json") is None


def test_shioaji_quotes_reset_a_dead_session_and_retry_once(monkeypatch):
    import shioaji as sj
    from src.services import quote_service as qs
    qs._cache.clear()
    resets = []
    calls = {"n": 0}

    def fake_snap(api, symbols):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sj.ShioajiError("Session error SolClient ... NotReady")
        return {s: (100.0, 99.0) for s in symbols}

    monkeypatch.setattr(qs, "_shioaji_quotes", fake_snap)
    monkeypatch.setattr(qs, "_yf_quote", lambda s: pytest.fail("must not fall back to delayed yfinance while Shioaji can be revived"))
    apis = iter(["dead", "fresh"])
    out = qs.shioaji_quotes(["2379"], api_factory=lambda: next(apis), reset=lambda api: resets.append(api))
    assert out == {"2379": (100.0, 99.0)} and resets == ["dead"]


# ---- break-even alerts ------------------------------------------------------------------

def test_breakeven_alert_triggers_below_break_even_and_skips_non_positive_or_disabled():
    pos = {"2379": {"break_even": 690.0, "last": 680.0}, "0050": {"break_even": 95.0, "last": 96.0},
           "QQQ": {"break_even": -12.0, "last": 650.0}, "VTI": {"break_even": 360.0, "last": 350.0}}
    out = sa.breakeven_checks(pos, disabled={"VTI"})
    assert out["2379"]["triggered"] and not out["0050"]["triggered"]
    assert "QQQ" not in out and "VTI" not in out                     # nothing to break / switched off
    assert out["2379"]["kind"] == "breakeven" and out["2379"]["stop_price"] == 690.0


def test_breakeven_and_trailing_alerts_are_tracked_separately():
    trailing = {"2379": stop(680, 688)}
    breakeven = {"2379": {"kind": "breakeven", "stop_price": 690.0, "last": 680.0, "triggered": True, "distance_pct": -1.45}}
    alerts, armed = sa.transitions(set(), sa.combine(trailing, breakeven))
    assert {a["key"] for a in alerts} == {"2379", "2379:breakeven"} and armed == {"2379", "2379:breakeven"}
    text = sa.format_alerts(alerts, {"2379": "TWD"})
    assert "跌破兩平價" in text and "690.00" in text and "停損" in text


def test_old_persisted_state_keeps_meaning_after_the_upgrade():
    # entries saved before break-even alerts existed are plain symbols = trailing-stop breaches
    alerts, armed = sa.transitions({"2379"}, sa.combine({"2379": stop(680, 688)}, {}))
    assert alerts == [] and armed == {"2379"}
