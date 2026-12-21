"""Telegram bot for the ledger: /buy, /sell, /sync, /trades, /stops.

Long polling (getUpdates), so the server stays bound to localhost: nothing listens on the
network. Only the owner's chat (telegram_chat_id in the notifier secrets) is served; anything
else is ignored without a reply. Every change is shown back and written only after the owner
presses Confirm, and it goes through src/services/trades.py, so the ledger checks (no oversell)
apply exactly as on the web page. Runs only on the publishing host, so two hosts never handle
the same command.

This module holds the pure parts (parsing, summaries, reconciliation, authorisation) and the
loop; the loop talks to Telegram through a small client so tests never touch the network.
"""
import datetime
import json
import re
import secrets
import threading
import time
import zoneinfo
from typing import Callable, Dict, List, Optional, Tuple

import requests
from loguru import logger

from src.domain.symbols import canonical_symbol, currency_of, is_tw
from src.services.trades import estimate_costs

TAIPEI = zoneinfo.ZoneInfo("Asia/Taipei")
NEW_YORK = zoneinfo.ZoneInfo("America/New_York")
EXCHANGE_TZ = {"TWD": TAIPEI, "USD": NEW_YORK}       # the ledger stores exchange-local wall-clock time
STALE_AFTER = datetime.timedelta(minutes=10)
PENDING_TTL_S = 15 * 60
CLOSE_TIME = {"TWD": "13:30", "USD": "16:00"}        # a date without a time = that market's close

USAGE = ("指令：\n"
         "/buy 代號 股數 價格 [日期 [時間]] [fee=手續費] [tax=稅]\n"
         "/sell 代號 股數 價格 [日期 [時間]] [fee=…] [tax=…]\n"
         "  例：/buy 2330 1000 1050　/sell VTI 10 350.5 2026-12-19\n"
         "  台股手續費與稅會自動估算，可用 fee= tax= 覆寫；美股（Firstrade）不收手續費\n"
         "  沒寫日期 = 現在（美股換算成紐約時間）；只寫日期 = 當天收盤；日期時間都是交易所當地時間\n"
         "/sync 比對永豐庫存與帳本\n"
         "/trades 最近 10 筆交易（可刪除）\n"
         "/stops 各持股離停損線與兩平價多遠")


class Usage(ValueError):
    """Bad command input; the message is shown to the user with the usage text."""


# ---- parsing -------------------------------------------------------------------------------

def _num(text: str, what: str) -> float:
    try:
        return float(text.replace(",", ""))
    except ValueError:
        raise Usage(f"{what}「{text}」不是數字")


def parse_trade(text: str, now: datetime.datetime) -> dict:
    """`/buy|/sell SYMBOL SHARES PRICE [YYYY-MM-DD [HH:MM]] [fee=X] [tax=Y]` -> trade fields.
    `now` is Taipei wall-clock time without tzinfo. Without a date the trade is stamped now in
    the exchange's own time (New York for US symbols); a typed date and time are taken as
    exchange-local already, as on the web form."""
    parts = text.strip().split()
    if not parts:
        raise Usage("空白訊息")
    cmd = parts[0].split("@")[0].lower()
    if cmd not in ("/buy", "/sell"):
        raise Usage("不是 /buy 或 /sell")
    opts = {k.lower(): v for k, v in (p.split("=", 1) for p in parts[1:] if "=" in p)}
    args = [p for p in parts[1:] if "=" not in p]
    if len(args) < 3:
        raise Usage("需要 代號 股數 價格")
    symbol = canonical_symbol(args[0])
    shares, price = _num(args[1], "股數"), _num(args[2], "價格")
    if shares <= 0 or shares != int(shares):
        raise Usage("股數必須是正整數")
    if price <= 0:
        raise Usage("價格必須大於 0")
    currency = currency_of(symbol)
    if len(args) >= 4:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[3]):
            raise Usage(f"日期「{args[3]}」格式應為 YYYY-MM-DD")
        hhmm = args[4] if len(args) >= 5 else CLOSE_TIME[currency]
        if not re.fullmatch(r"\d{1,2}:\d{2}", hhmm):
            raise Usage(f"時間「{hhmm}」格式應為 HH:MM")
        ts = f"{args[3]}T{int(hhmm.split(':')[0]):02d}:{hhmm.split(':')[1]}"
    else:
        local = now.replace(tzinfo=TAIPEI).astimezone(EXCHANGE_TZ[currency]).replace(tzinfo=None)
        ts = local.strftime("%Y-%m-%dT%H:%M")
    action = "BUY" if cmd == "/buy" else "SELL"
    fee, tax = estimate_costs(symbol, action, int(shares), price)
    if "fee" in opts:
        fee = _num(opts["fee"], "手續費")
    if "tax" in opts:
        tax = _num(opts["tax"], "稅")
    if fee < 0 or tax < 0:
        raise Usage("手續費與稅不能是負數")
    return {"action": action, "symbol": symbol, "shares": int(shares), "price": price, "timestamp": ts,
            "fee": fee, "tax": tax, "currency": currency}


# ---- texts ---------------------------------------------------------------------------------

def _money(v: float, cur: str) -> str:
    return f"{'US$' if cur == 'USD' else 'NT$'}{v:,.2f}" if cur == "USD" else f"NT${v:,.0f}"


def summarize(t: dict, before: Tuple[int, float], after: Tuple[int, float]) -> str:
    cur = t["currency"]
    verb = "買進" if t["action"] == "BUY" else "賣出"
    price = f"{t['price']:,.2f}" if cur == "USD" or t["price"] != int(t["price"]) else f"{t['price']:,.0f}"
    lines = [f"{verb} {t['symbol']} {t['shares']:,} 股 @ {price}",
             f"時間 {t['timestamp'].replace('T', ' ')}",
             f"金額 {_money(t['shares'] * t['price'], cur)}，手續費 {_money(t['fee'], cur)}" + (f"，稅 {_money(t['tax'], cur)}" if t["tax"] else ""),
             f"持股 {before[0]:,} → {after[0]:,} 股" + (f"，均價 {after[1]:,.2f}" if after[0] else "")]
    return "\n".join(lines)


def describe_trade(t: dict) -> str:
    verb = "買" if t["action"] == "BUY" else "賣"
    return f"{t['timestamp'].replace('T', ' ')} {verb} {t['symbol']} {t['shares']:,} @ {t['price']:,.2f}"


# ---- reconciliation with the broker --------------------------------------------------------

def reconcile(broker: Dict[str, Tuple[int, float]], ledger: Dict[str, Tuple[int, float]]) -> List[dict]:
    """Trades that would make the ledger match the broker's share counts, for TW stocks only
    (US holdings are at Firstrade, not this broker). A buy is priced at the broker's average
    cost when it reports one; a sale has no known price, so the user must give it."""
    out = []
    for sym in sorted(set(broker) | {s for s in ledger if is_tw(s) and not s.startswith("^")}):
        have = ledger.get(sym, (0, 0.0))[0]
        want, avg = broker.get(sym, (0, 0.0))
        if want == have:
            continue
        if want > have:
            out.append({"symbol": sym, "action": "BUY", "shares": want - have, "price": avg if avg > 0 else None})
        else:
            out.append({"symbol": sym, "action": "SELL", "shares": have - want, "price": None})
    return out


# ---- authorisation and staleness -----------------------------------------------------------

def _chat_of(update: dict):
    if "message" in update:
        return update["message"].get("chat", {}).get("id")
    if "callback_query" in update:
        return update["callback_query"].get("message", {}).get("chat", {}).get("id")
    return None


def authorised(update: dict, owner_chat) -> bool:
    chat = _chat_of(update)
    return chat is not None and str(chat) == str(owner_chat)


def is_stale(sent_epoch: float, now: datetime.datetime) -> bool:
    sent = datetime.datetime.fromtimestamp(sent_epoch, TAIPEI).replace(tzinfo=None)
    return now - sent > STALE_AFTER


# ---- Telegram client -----------------------------------------------------------------------

class TelegramClient:
    """The few Bot API calls the bot needs. The token is part of every URL, so URLs and request
    errors are never logged, only the method name and status."""

    def __init__(self, token: str, timeout: int = 30):
        self._base = f"https://api.telegram.org/bot{token}/"
        self._timeout = timeout

    def _call(self, method: str, **params):
        try:
            r = requests.post(self._base + method, json=params, timeout=self._timeout + 10)
        except requests.RequestException as e:
            logger.warning(f"Telegram {method} failed: {type(e).__name__}")
            return None
        if not r.ok:
            logger.warning(f"Telegram {method} failed: HTTP {r.status_code}")
            return None
        return r.json().get("result")

    def updates(self, offset: Optional[int]) -> List[dict]:
        return self._call("getUpdates", offset=offset, timeout=self._timeout, allowed_updates=["message", "callback_query"]) or []

    def send(self, chat, text, buttons=None) -> Optional[int]:
        params = {"chat_id": chat, "text": text}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        res = self._call("sendMessage", **params)
        return res.get("message_id") if res else None

    def edit(self, chat, message_id, text):
        self._call("editMessageText", chat_id=chat, message_id=message_id, text=text)

    def answer(self, callback_id, text=""):
        self._call("answerCallbackQuery", callback_query_id=callback_id, text=text)


# ---- the bot -------------------------------------------------------------------------------

class LedgerBot:
    """Handles one Telegram update at a time. `store` is the StateStore; `broker_positions()`
    returns {code: (shares, avg_cost)} from the broker; `stops_text()` the /stops reply."""

    def __init__(self, tg, owner_chat, store, now=lambda: datetime.datetime.now(TAIPEI).replace(tzinfo=None),
                 broker_positions: Optional[Callable[[], Dict[str, Tuple[int, float]]]] = None,
                 stops_text: Optional[Callable[[], str]] = None):
        self.tg, self.owner, self.store, self.now = tg, owner_chat, store, now
        self.broker_positions, self.stops_text = broker_positions, stops_text
        self._pending: Dict[str, Tuple[datetime.datetime, str, dict]] = {}     # token -> (created, kind, payload)
        self.status = {"state": "idle", "error": None}

    # pending confirmations: a random token in the button, so a forged callback cannot hit one
    def _remember(self, kind: str, payload: dict) -> str:
        tok = secrets.token_urlsafe(8)
        self._pending[tok] = (self.now(), kind, payload)
        return tok

    def _take(self, tok: str):
        item = self._pending.pop(tok, None)
        if item is None:
            return None
        created, kind, payload = item
        return None if (self.now() - created).total_seconds() > PENDING_TTL_S else (kind, payload)

    def handle(self, update: dict):
        if not authorised(update, self.owner):
            return                                                   # strangers get nothing, not even an error
        try:
            if "callback_query" in update:
                self._on_button(update["callback_query"])
            elif "message" in update and update["message"].get("text"):
                self._on_text(update["message"])
        except Exception as e:                                       # one bad update must not stop the bot
            logger.error(f"Telegram bot error: {type(e).__name__}: {e}")
            self.tg.send(self.owner, f"處理失敗：{e}")

    # ---- text commands ----
    def _on_text(self, m: dict):
        text = m["text"].strip()
        cmd = text.split()[0].split("@")[0].lower()
        stale = is_stale(m.get("date", 0), self.now())
        if cmd in ("/buy", "/sell"):
            try:
                t = parse_trade(text, self.now())
            except Usage as e:
                self.tg.send(self.owner, f"{e}\n\n{USAGE}")
                return
            self._propose_trade(t, source="telegram", stale_since=m.get("date") if stale else None)
        elif cmd == "/sync":
            self._sync()
        elif cmd == "/trades":
            self._list_trades()
        elif cmd == "/stops":
            self.tg.send(self.owner, self.stops_text() if self.stops_text else "停損資料目前無法取得")
        else:
            self.tg.send(self.owner, USAGE)

    def _position(self, trades, symbol):
        from src.domain.ledger import replay
        p = replay(trades).positions.get(symbol)
        return (int(p.shares), p.avg_cost) if p else (0, 0.0)

    def _propose_trade(self, t: dict, source: str, stale_since: Optional[float] = None):
        from src.domain.ledger import replay
        trades = self.store.snapshot()["trades"]
        before = self._position(trades, t["symbol"])
        probe = trades + [{**t, "uid": "probe", "id": 10 ** 9}]
        try:
            after_p = replay(probe).positions.get(t["symbol"])
            after = (int(after_p.shares), after_p.avg_cost) if after_p else (0, 0.0)
        except ValueError as e:
            self.tg.send(self.owner, f"無法記錄：{e}")
            return
        head = ""
        if stale_since:
            hours = (self.now() - datetime.datetime.fromtimestamp(stale_since, TAIPEI).replace(tzinfo=None)).total_seconds() / 3600
            head = f"⏰ 這是 {hours:.0f} 小時前送出的指令，確認內容仍要記錄再按確認。\n\n" if hours >= 1 else "⏰ 這是稍早送出的指令，請再確認一次。\n\n"
        tok = self._remember("trade", {**t, "source": source})
        self.tg.send(self.owner, head + summarize(t, before, after), buttons=[[("✅ 確認", f"ok:{tok}"), ("取消", f"no:{tok}")]])

    def _sync(self):
        if not self.broker_positions:
            self.tg.send(self.owner, "沒有設定永豐（Shioaji），無法比對")
            return
        try:
            broker = self.broker_positions()
        except Exception as e:
            self.tg.send(self.owner, f"讀取永豐庫存失敗：{e}")
            return
        from src.domain.ledger import replay
        ledger = {s: (int(p.shares), p.avg_cost) for s, p in replay(self.store.snapshot()["trades"]).open_positions().items()}
        diffs = reconcile(broker, ledger)
        if not diffs:
            self.tg.send(self.owner, "✅ 永豐庫存與帳本一致（台股）")
            return
        for d in diffs:
            if d["price"] is None:
                verb = "/sell" if d["action"] == "SELL" else "/buy"
                self.tg.send(self.owner, f"{d['symbol']}：永豐比帳本{'少' if d['action'] == 'SELL' else '多'} {d['shares']:,} 股，"
                                         f"不知道成交價，請用指令補上：\n{verb} {d['symbol']} {d['shares']} 價格 [日期]")
                continue
            t = parse_trade(f"/{d['action'].lower()} {d['symbol']} {d['shares']} {d['price']}", self.now())
            self.tg.send(self.owner, f"永豐比帳本多 {d['shares']:,} 股 {d['symbol']}（價格用永豐的平均成本，可取消後用 /buy 自己輸入）")
            self._propose_trade(t, source="telegram-sync")

    def _list_trades(self):
        from src.domain.ledger import trade_sort_key
        trades = sorted(self.store.snapshot()["trades"], key=trade_sort_key, reverse=True)[:10]
        if not trades:
            self.tg.send(self.owner, "還沒有交易")
            return
        rows = [[(f"🗑 刪除 {i + 1}", f"del:{self._remember('delete', {'uid': t['uid'], 'text': describe_trade(t)})}")] for i, t in enumerate(trades)]
        body = "\n".join(f"{i + 1}. {describe_trade(t)}" for i, t in enumerate(trades))
        self.tg.send(self.owner, "最近 10 筆交易：\n" + body, buttons=rows)

    # ---- buttons ----
    def _on_button(self, q: dict):
        self.tg.answer(q["id"])
        data = q.get("data", "")
        verb, _, tok = data.partition(":")
        mid = q.get("message", {}).get("message_id")
        if verb == "no":
            self._take(tok)
            self.tg.edit(self.owner, mid, "已取消，沒有記錄任何交易")
            return
        item = self._take(tok)
        if item is None:
            self.tg.edit(self.owner, mid, "這個按鈕已失效（已處理、已取消或超過 15 分鐘），請重新送出指令")
            return
        kind, payload = item
        from src.services import trades as T
        from src.services.state_store import StateConflictError
        try:
            if kind == "trade":
                t = T.add_trade(self.store, symbol=payload["symbol"], action=payload["action"], shares=payload["shares"],
                                price=payload["price"], timestamp=payload["timestamp"], fee=payload["fee"], tax=payload["tax"],
                                source=payload["source"])
                self.tg.edit(self.owner, mid, f"✅ 已記錄：{describe_trade(t)}")
            elif kind == "delete":
                tok2 = self._remember("delete_ok", payload)
                self.tg.send(self.owner, f"確定刪除這筆？\n{payload['text']}", buttons=[[("🗑 確認刪除", f"dok:{tok2}"), ("取消", f"no:{tok2}")]])
            elif kind == "delete_ok":
                T.delete_trade(self.store, payload["uid"])
                self.tg.edit(self.owner, mid, f"🗑 已刪除：{payload['text']}")
        except (T.TradeError, T.TradeNotFound, StateConflictError) as e:
            self.tg.edit(self.owner, mid, f"未記錄：{e}")

    # ---- loop ----
    def run_forever(self):
        offset = None
        while True:
            try:
                for u in self.tg.updates(offset):
                    offset = u["update_id"] + 1
                    self.handle(u)
                self.status.update(state="ok", error=None)
            except Exception as e:
                self.status.update(state="failed", error=str(e)[:200])
                logger.warning(f"Telegram polling error: {type(e).__name__}")
                time.sleep(10)
