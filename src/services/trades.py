"""Add and delete trades through the StateStore, with the ledger checks. Used by the web API and
the Telegram bot so both write the same way. Raises TradeError (bad input, would oversell) and
TradeNotFound; callers translate them (HTTP 422/404, a chat reply)."""
import math
import uuid

from src.domain.ledger import validate_trades
from src.domain.symbols import canonical_symbol, currency_of
from src.schemas.state import normalize_timestamp

TW_FEE, TW_MIN_FEE, TW_STOCK_TAX, TW_ETF_TAX = 0.001425, 20.0, 0.003, 0.001


class TradeError(ValueError):
    pass


class TradeNotFound(LookupError):
    pass


def estimate_costs(symbol: str, action: str, shares: int, price: float):
    """(fee, tax) a TW broker would charge, rounded down to whole dollars as brokers do; US trades
    go through Firstrade, which charges no commission. An estimate: discounts are not modelled."""
    sym = canonical_symbol(symbol)
    if currency_of(sym) != "TWD":
        return 0.0, 0.0
    notional = shares * price
    fee = float(max(math.floor(notional * TW_FEE), TW_MIN_FEE))
    tax = float(math.floor(notional * (TW_ETF_TAX if sym.startswith("00") else TW_STOCK_TAX))) if action == "SELL" else 0.0
    return fee, tax


def _commit(store, mutator):
    def apply(s):
        result = mutator(s)
        err = validate_trades(s["trades"])
        if err:
            raise TradeError(err)
        return result
    return store.mutate(apply)


def add_trade(store, symbol, action, shares, price, timestamp, fee=0.0, tax=0.0, source=None) -> dict:
    sym = canonical_symbol(str(symbol))
    if not sym:
        raise TradeError("symbol is empty")
    if action not in ("BUY", "SELL"):
        raise TradeError("action must be BUY or SELL")
    try:
        shares, price, fee, tax = int(shares), float(price), float(fee), float(tax)
    except (TypeError, ValueError):
        raise TradeError("shares, price, fee and tax must be numbers")
    if shares <= 0 or not (price > 0 and math.isfinite(price)) or fee < 0 or tax < 0 or not (math.isfinite(fee) and math.isfinite(tax)):
        raise TradeError("shares and price must be positive; fee and tax must not be negative")
    try:
        ts = normalize_timestamp(timestamp)
    except ValueError as e:
        raise TradeError(f"invalid timestamp: {e}")

    def apply(s):
        trade = {"symbol": sym, "action": action, "shares": shares, "price": price, "timestamp": ts,
                 "fee": fee, "tax": tax, "currency": currency_of(sym), "uid": str(uuid.uuid4()),
                 "id": max([t["id"] for t in s["trades"]], default=0) + 1}
        if source:
            trade["source"] = source
        s["trades"].append(trade)
        return trade
    return _commit(store, apply)


def delete_trade(store, uid: str) -> dict:
    """By uid: `id` numbers can repeat after another host's trades are merged in."""
    def apply(s):
        hit = [t for t in s["trades"] if t["uid"] == uid]
        if not hit:
            raise TradeNotFound("trade not found (it may have been deleted on another host)")
        s["trades"] = [t for t in s["trades"] if t["uid"] != uid]
        return hit[0]
    return _commit(store, apply)
