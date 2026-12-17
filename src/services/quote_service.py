import time
from typing import Dict, Iterable, Optional, Tuple

import yfinance as yf
from loguru import logger

from src.domain.symbols import is_tw, yf_ticker
from src.providers.factory import ProviderFactory
from src.services.config_service import ConfigService

# (last, previous close) per symbol; previous close may be None
Quotes = Dict[str, Tuple[float, Optional[float]]]

_cache: Dict[str, Tuple[float, Tuple[float, Optional[float]]]] = {}
CACHE_SECONDS = 20


def shioaji_api_if_enabled(config: ConfigService):
    if config.get_config("ds_realtime", "yfinance") != "Shioaji":
        return None
    try:
        return ProviderFactory.get_provider(
            "shioaji",
            api_key=config.get_config("ds_shioaji_api_key", ""),
            api_secret=config.get_config("ds_shioaji_api_secret", ""),
        ).api
    except Exception as e:
        logger.error(f"Shioaji unavailable for quotes: {e}")
        return None


# The native layer raises a plain ShioajiError for a dead session ("Session error ... NotReady",
# "transient transport failure"), so the exception class alone does not tell it from a real
# error such as a permission problem. Only these messages mean "log in again".
_SESSION_DEAD_HINTS = ("session", "notready", "transport", "not connected", "connection", "token")


def session_dead(e: Exception) -> bool:
    import shioaji as sj
    if isinstance(e, (sj.ShioajiConnectionError, sj.ShioajiTimeoutError, sj.TokenError)):
        return True
    return isinstance(e, sj.ShioajiError) and not isinstance(e, sj.ShioajiPermissionError) and any(h in str(e).lower() for h in _SESSION_DEAD_HINTS)


def shioaji_quotes(symbols, api_factory, reset) -> Quotes:
    """Shioaji snapshots for TW stocks (indexes have none). A dead session is reset and the
    call retried once on a fresh one, so a caller that must be live is not silently served
    20-minute-old yfinance prices. Any other failure is raised."""
    wanted = [s for s in symbols if is_tw(s) and not s.startswith("^")]
    if not wanted:
        return {}
    for attempt in (1, 2):
        api = api_factory()
        try:
            return _shioaji_quotes(api, wanted)
        except Exception as e:
            if attempt == 2 or not session_dead(e):
                raise
            logger.warning(f"Shioaji session lost during snapshots ({str(e)[:80]}); logging in again")
            reset(api)


def _shioaji_quotes(api, symbols) -> Quotes:
    contracts = [c for c in (api.Contracts.Stocks.get(s) for s in symbols) if c]
    out = {}
    if contracts:
        for contract, snap in zip(contracts, api.snapshots(contracts)):
            if snap and snap.close > 0:
                ref = float(contract.reference) if getattr(contract, "reference", None) else None
                out[contract.code] = (float(snap.close), ref)
    return out


def _yf_quote(symbol: str) -> Optional[Tuple[float, Optional[float]]]:
    info = yf.Ticker(yf_ticker(symbol)).fast_info
    if "lastPrice" not in info:
        return None
    prev = float(info["previousClose"]) if "previousClose" in info else None
    return float(info["lastPrice"]), prev


def get_quotes(symbols: Iterable[str], shioaji_api=None) -> Quotes:
    """Latest price and previous close. TW symbols via Shioaji snapshots when enabled, the
    rest via yfinance. Results are cached briefly so page refreshes do not hammer yfinance."""
    now = time.time()
    wanted = sorted(set(symbols))
    out: Quotes = {s: _cache[s][1] for s in wanted if s in _cache and now - _cache[s][0] < CACHE_SECONDS}
    missing = [s for s in wanted if s not in out]

    if shioaji_api:
        tw = [s for s in missing if is_tw(s) and not s.startswith("^")]  # Shioaji has no index snapshots
        if tw:
            try:
                out.update(_shioaji_quotes(shioaji_api, tw))
            except Exception as e:
                logger.error(f"Shioaji snapshot error: {e}")

    for s in [s for s in missing if s not in out]:
        try:
            q = _yf_quote(s)
            if q:
                out[s] = q
        except Exception as e:
            logger.warning(f"yfinance quote failed for {s}: {e}")

    for s in missing:
        if s in out:
            _cache[s] = (now, out[s])
    return out
