import datetime

import pytest

from src.services import telegram_bot as B

NOW = datetime.datetime(2026, 12, 21, 10, 5, 0)


# ---- parsing ------------------------------------------------------------------------------

@pytest.mark.parametrize("text,expect", [
    ("/buy 2330 1000 1050", {"action": "BUY", "symbol": "2330", "shares": 1000, "price": 1050.0, "timestamp": "2026-12-21T10:05"}),
    ("/sell vti 10 350.5", {"action": "SELL", "symbol": "VTI", "shares": 10, "price": 350.5}),
    ("/buy 2330 1,000 1050", {"shares": 1000}),                                  # thousands separator
    ("/buy 2330 1000 1050 2026-12-19", {"timestamp": "2026-12-19T13:30"}),         # date only: TW close
    ("/buy VTI 5 350 2026-12-19", {"timestamp": "2026-12-19T16:00"}),              # date only: US close
    ("/buy 2330 1000 1050 2026-12-19 09:15", {"timestamp": "2026-12-19T09:15"}),
    ("/buy 2330 1000 1050 fee=1400", {"fee": 1400.0}),                             # override the estimate
    ("/buy@tw_finlab_bot 2330 1000 1050", {"symbol": "2330"}),                     # group-style mention
])
def test_parse_trade(text, expect):
    got = B.parse_trade(text, NOW)
    assert {k: got[k] for k in expect} == expect


@pytest.mark.parametrize("text", ["/buy", "/buy 2330", "/buy 2330 abc 10", "/buy 2330 10 -5", "/buy 2330 0 10",
                                  "/buy 2330 10 10 notadate", "/buy 2330 10 10 fee=-1"])
def test_parse_trade_rejects_bad_input_with_a_usage_hint(text):
    with pytest.raises(B.Usage):
        B.parse_trade(text, NOW)


def test_tw_costs_are_estimated_when_not_given():
    t = B.parse_trade("/sell 2330 1000 1050", NOW)
    assert (t["fee"], t["tax"]) == (1496.0, 3150.0)


# ---- confirmation summary ---------------------------------------------------------------

def test_summary_shows_the_trade_its_costs_and_the_position_after():
    t = B.parse_trade("/buy 2330 1000 1050", NOW)
    text = B.summarize(t, before=(1000, 1000.0), after=(2000, 1025.75))
    assert "買進 2330" in text and "1,000 股" in text and "1,050" in text and "1,496" in text
    assert "1,000 → 2,000 股" in text and "1,025.75" in text


# ---- comparing broker positions with the ledger -----------------------------------------

def test_reconcile_proposes_the_missing_buys_and_sells_only_for_tw_stocks():
    broker = {"0050": (15700, 98.0), "2379": (200, 0.0), "2330": (1000, 1040.0)}
    ledger = {"0050": (14700, 93.6), "2379": (200, 529.9), "2454": (40, 3688.0), "VTI": (10, 340.0)}
    out = {p["symbol"]: p for p in B.reconcile(broker, ledger)}
    assert set(out) == {"0050", "2330", "2454"}                     # 2379 matches; VTI is not at this broker
    assert out["0050"]["action"] == "BUY" and out["0050"]["shares"] == 1000
    assert out["2330"]["action"] == "BUY" and out["2330"]["shares"] == 1000 and out["2330"]["price"] == 1040.0
    assert out["2454"]["action"] == "SELL" and out["2454"]["shares"] == 40
    assert out["2454"]["price"] is None                              # unknown: the user must supply it


# ---- who may talk to the bot -------------------------------------------------------------

def test_only_the_owner_chat_is_served():
    assert B.authorised({"message": {"chat": {"id": 42}, "from": {"id": 7}}}, owner_chat="42")
    assert not B.authorised({"message": {"chat": {"id": 99}, "from": {"id": 7}}}, owner_chat="42")
    assert not B.authorised({"callback_query": {"message": {"chat": {"id": 99}}}}, owner_chat="42")
    assert B.authorised({"callback_query": {"message": {"chat": {"id": 42}}}}, owner_chat="42")


def test_stale_messages_are_not_acted_on_blindly():
    sent = NOW - datetime.timedelta(minutes=30)
    assert B.is_stale(sent.timestamp(), NOW) and not B.is_stale((NOW - datetime.timedelta(minutes=2)).timestamp(), NOW)


# ---- the bot loop, against a fake Telegram and a fake ledger ----------------------------

from tests.test_trades_service import Store                     # noqa: E402  (minimal StateStore stand-in)

OWNER = 42


class FakeTelegram:
    def __init__(self):
        self.sent, self.edited, self.answered = [], [], []

    def send(self, chat, text, buttons=None):
        self.sent.append({"chat": chat, "text": text, "buttons": buttons})
        return len(self.sent)

    def edit(self, chat, message_id, text):
        self.edited.append({"chat": chat, "id": message_id, "text": text})

    def answer(self, callback_id, text=""):
        self.answered.append(callback_id)


def msg(text, chat=OWNER, when=NOW):
    return {"update_id": 1, "message": {"message_id": 5, "chat": {"id": chat}, "date": when.replace(tzinfo=B.TAIPEI).timestamp(), "text": text}}


def press(data, chat=OWNER):
    return {"update_id": 2, "callback_query": {"id": "cb1", "data": data, "message": {"message_id": 1, "chat": {"id": chat}}}}


def bot(store=None, **kw):
    tg = FakeTelegram()
    b = B.LedgerBot(tg, owner_chat=OWNER, store=store or Store(), now=lambda: NOW, **kw)
    return b, tg


def button(tg, label):
    return next(cb for row in tg.sent[-1]["buttons"] for (text, cb) in row if label in text)


def test_buy_asks_first_and_writes_only_after_confirm():
    store = Store()
    b, tg = bot(store)
    b.handle(msg("/buy 2330 1000 1050"))
    assert store.state["trades"] == [] and "確認" in tg.sent[-1]["text"] + str(tg.sent[-1]["buttons"])
    b.handle(press(button(tg, "確認")))
    (t,) = store.state["trades"]
    assert (t["symbol"], t["shares"], t["price"], t["fee"], t.get("source")) == ("2330", 1000, 1050.0, 1496.0, "telegram")
    assert "已記錄" in tg.edited[-1]["text"]


def test_cancel_and_double_press_write_nothing_more():
    store = Store()
    b, tg = bot(store)
    b.handle(msg("/buy 2330 1000 1050"))
    cb = button(tg, "取消")
    ok = button(tg, "確認")
    b.handle(press(cb))
    b.handle(press(ok))                                            # a confirm after cancel finds nothing pending
    assert store.state["trades"] == [] and "已取消" in tg.edited[0]["text"] and "已失效" in tg.edited[-1]["text"]


def test_an_oversell_is_refused_before_any_confirm_button():
    store = Store()
    b, tg = bot(store)
    b.handle(msg("/sell 2330 10 1000"))
    assert store.state["trades"] == [] and "無法記錄" in tg.sent[-1]["text"] and not tg.sent[-1]["buttons"]


def test_a_trade_that_became_invalid_while_waiting_is_refused_on_confirm():
    store = Store()
    from src.services import trades as T
    buy = T.add_trade(store, symbol="2330", action="BUY", shares=10, price=1000, timestamp="2026-12-20T10:00")
    b, tg = bot(store)
    b.handle(msg("/sell 2330 10 1100"))
    ok = button(tg, "確認")
    T.delete_trade(store, buy["uid"])                              # e.g. the buy was removed on the other host meanwhile
    b.handle(press(ok))
    assert store.state["trades"] == [] and "未記錄" in tg.edited[-1]["text"]


def test_strangers_get_no_reply_and_no_write():
    store = Store()
    b, tg = bot(store)
    b.handle(msg("/buy 2330 1000 1050", chat=999))
    b.handle(press("confirm:anything", chat=999))
    assert tg.sent == [] and tg.edited == [] and store.state["trades"] == []


def test_a_stale_command_is_shown_but_needs_a_fresh_confirmation():
    store = Store()
    b, tg = bot(store)
    b.handle(msg("/buy 2330 1000 1050", when=NOW - datetime.timedelta(hours=3)))
    assert "3 小時前" in tg.sent[-1]["text"] or "以前" in tg.sent[-1]["text"]
    assert store.state["trades"] == []


def test_bad_input_replies_with_usage():
    b, tg = bot()
    b.handle(msg("/buy 2330 abc 10"))
    assert "不是數字" in tg.sent[-1]["text"] and "/buy 代號" in tg.sent[-1]["text"]


def test_trades_lists_recent_and_delete_is_confirmed():
    store = Store()
    from src.services import trades as T
    buy = T.add_trade(store, symbol="2330", action="BUY", shares=100, price=1000, timestamp="2026-12-20T10:00")
    b, tg = bot(store)
    b.handle(msg("/trades"))
    assert "2330" in tg.sent[-1]["text"]
    b.handle(press(button(tg, "刪除")))
    assert len(store.state["trades"]) == 1                          # first press only asks
    b.handle(press(button(tg, "確認刪除")))
    assert store.state["trades"] == []


def test_sync_proposes_each_difference_as_its_own_confirmable_trade():
    store = Store()
    from src.services import trades as T
    T.add_trade(store, symbol="0050", action="BUY", shares=14700, price=93.6, timestamp="2026-12-01T10:00")
    b, tg = bot(store, broker_positions=lambda: {"0050": (15700, 98.0)})
    b.handle(msg("/sync"))
    assert "0050" in tg.sent[-1]["text"] and "1,000" in tg.sent[-1]["text"]
    b.handle(press(button(tg, "確認")))
    assert sum(t["shares"] for t in store.state["trades"]) == 15700
    assert store.state["trades"][-1]["source"] == "telegram-sync"


def test_sync_sale_without_a_known_price_asks_for_one_instead_of_guessing():
    store = Store()
    from src.services import trades as T
    T.add_trade(store, symbol="2454", action="BUY", shares=40, price=3688, timestamp="2026-12-01T10:00")
    b, tg = bot(store, broker_positions=lambda: {})
    b.handle(msg("/sync"))
    assert "/sell 2454 40" in tg.sent[-1]["text"] and tg.sent[-1]["buttons"] in (None, [])


def test_pending_confirmations_expire():
    store = Store()
    clock = [NOW]
    tg = FakeTelegram()
    b = B.LedgerBot(tg, owner_chat=OWNER, store=store, now=lambda: clock[0])
    b.handle(msg("/buy 2330 1000 1050"))
    ok = button(tg, "確認")
    clock[0] = NOW + datetime.timedelta(seconds=B.PENDING_TTL_S + 1)
    b.handle(press(ok))
    assert store.state["trades"] == [] and "已失效" in tg.edited[-1]["text"]


def test_us_trades_default_to_new_york_time_tw_trades_to_taipei():
    taipei_late = datetime.datetime(2026, 12, 21, 23, 30)                   # 10:30 in New York (winter, UTC-5)
    assert B.parse_trade("/buy VTI 5 350", taipei_late)["timestamp"] == "2026-12-21T10:30"
    assert B.parse_trade("/buy 2330 1 1000", taipei_late)["timestamp"] == "2026-12-21T23:30"
    early = datetime.datetime(2026, 12, 22, 2, 0)                            # 13:00 the previous day in New York
    assert B.parse_trade("/sell VTI 5 350", early)["timestamp"] == "2026-12-21T13:00"
    summer = datetime.datetime(2026, 7, 21, 22, 0)                           # 10:00 New York daylight time (UTC-4)
    assert B.parse_trade("/buy VTI 5 350", summer)["timestamp"] == "2026-07-21T10:00"
