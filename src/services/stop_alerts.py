"""Telegram alert when a holding first falls below its trailing stop, or below its break-even.

Runs only on the publishing host (TW_FINLAB_EXPORT=1), so several hosts never send the same
alert. A message goes out on the transition "above -> at or below" the stop line; the set of
breached holdings is persisted, so a restart does not resend, and a holding that recovers above
its line is re-armed. A failed send is retried on the next check instead of being forgotten.
"""
import datetime
import json
import threading
import time
import zoneinfo
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

import requests
from loguru import logger

TAIPEI = zoneinfo.ZoneInfo("Asia/Taipei")
NEW_YORK = zoneinfo.ZoneInfo("America/New_York")
OPEN_INTERVAL_S = 120          # while a market with holdings is open
CLOSED_INTERVAL_S = 1800       # otherwise: the line can still move after the daily close
STATE_KEY = "stop_alerts_triggered"

SESSIONS = {"TW": (TAIPEI, datetime.time(9, 0), datetime.time(13, 30)),
            "US": (NEW_YORK, datetime.time(9, 30), datetime.time(16, 0))}


def any_open(markets, now: datetime.datetime) -> bool:
    """Weekday session hours only; exchange holidays are not modelled (a check on a holiday just
    finds nothing new)."""
    for m in markets:
        tz, start, end = SESSIONS[m]
        local = now.astimezone(tz)
        if local.weekday() < 5 and start <= local.time() <= end:
            return True
    return False


def breakeven_checks(positions: Dict[str, dict], disabled=()) -> Dict[str, dict]:
    """Break-even line per holding: `positions[sym]` has `break_even` and `last`. A holding
    whose break-even is <= 0 (realised gains already exceed what is still invested) has nothing
    to break, and a holding switched off by the user is skipped."""
    out = {}
    for sym, p in positions.items():
        be, last = p.get("break_even"), p.get("last")
        if sym in disabled or not be or be <= 0 or not last:
            continue
        out[sym] = {"kind": "breakeven", "stop_price": be, "last": last, "triggered": last < be,
                    "distance_pct": round((last / be - 1) * 100, 2)}
    return out


def combine(trailing: Dict[str, Optional[dict]], breakeven: Dict[str, dict]) -> Dict[str, Optional[dict]]:
    """One map of alert lines keyed independently: a trailing stop under the bare symbol (the
    key persisted before break-even alerts existed, so old state keeps its meaning) and a
    break-even line under "SYM:breakeven"."""
    out = dict(trailing)
    out.update({f"{sym}:breakeven": line for sym, line in breakeven.items()})
    return out


def transitions(armed: Set[str], stops: Dict[str, Optional[dict]]) -> Tuple[List[dict], Set[str]]:
    """New breaches to report, and the breached set to remember. Lines that disappeared (sold,
    no stop, alert switched off) drop out of the set, so they re-arm."""
    now_triggered = {k for k, st in stops.items() if st and st.get("triggered")}
    alerts = [{"key": k, "symbol": k.split(":")[0], **stops[k]} for k in sorted(now_triggered - armed)]
    return alerts, now_triggered


def format_alerts(alerts: List[dict], currencies: Dict[str, str]) -> str:
    lines = ["tw_finlab 停損提醒"]
    for a in alerts:
        cur = "US$" if currencies.get(a["symbol"]) == "USD" else "NT$"
        if a.get("kind") == "breakeven":
            lines.append(f"📉 {a['symbol']} 跌破兩平價：現價 {cur}{a['last']:.2f} < {cur}{a['stop_price']:.2f}（{a['distance_pct']:+.1f}%）")
            continue
        label = "警示（ETF）" if a.get("kind") == "warning" else "停損"
        lines.append(f"{'⚠️' if a.get('kind') == 'warning' else '⛔'} {a['symbol']} 跌破{label}線："
                     f"現價 {cur}{a['last']:.2f} ≤ {cur}{a['stop_price']:.2f}（{a['distance_pct']:+.1f}%）")
    lines.append("價格回到線上之後再跌破，才會再提醒一次。")
    return "\n".join(lines)


def telegram_sender(secrets_path) -> Optional[Callable[[str], bool]]:
    """A send function using the notifier's secrets.json, or None if it is missing/incomplete."""
    try:
        s = json.loads(Path(secrets_path).read_text())
    except (OSError, ValueError):
        return None
    token, chat = s.get("telegram_bot_token"), s.get("telegram_chat_id")
    if not (token and chat):
        return None

    def send(text: str) -> bool:
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat, "text": text}, timeout=15)
        except requests.RequestException as e:
            logger.warning(f"Telegram send failed: {type(e).__name__}")       # never log the URL: it holds the token
            return False
        if not r.ok:
            logger.warning(f"Telegram send failed: HTTP {r.status_code} {r.text[:120]}")
        return r.ok
    return send


class StopAlertWorker:
    """`check()` returns (stops by symbol, currency by symbol) for the current holdings.
    `load()` / `save(text)` persist the breached set (JSON list)."""

    def __init__(self, check, send, load, save, markets=lambda: {"TW", "US"}, start=True):
        self._check, self._send, self._load, self._save, self._markets = check, send, load, save, markets
        self.status = {"state": "idle", "error": None, "last_check": None, "armed": []}
        if start:
            threading.Thread(target=self._run, name="stop-alerts", daemon=True).start()

    def _armed(self) -> Set[str]:
        try:
            return set(json.loads(self._load() or "[]"))
        except ValueError:
            return set()

    def check_once(self):
        try:
            stops, currencies = self._check()
        except Exception as e:
            self.status.update(state="failed", error=f"price check: {e}")
            logger.warning(f"Stop alert check failed: {e}")
            return
        alerts, now_triggered = transitions(self._armed(), stops)
        self.status["last_check"] = datetime.datetime.now(TAIPEI).isoformat(timespec="seconds")
        if alerts and not self._send(format_alerts(alerts, currencies)):
            # Remember only what was already known; the new breaches are retried next time.
            self._save(json.dumps(sorted(now_triggered - {a["key"] for a in alerts})))
            self.status.update(state="failed", error="telegram send failed; will retry")
            return
        self._save(json.dumps(sorted(now_triggered)))
        self.status.update(state="ok", error=None, armed=sorted(now_triggered))
        for a in alerts:
            logger.info(f"Stop alert sent: {a['key']} {a['last']} <= {a['stop_price']}")

    def _run(self):
        time.sleep(30)                                   # let the server finish starting
        while True:
            self.check_once()
            now = datetime.datetime.now(TAIPEI)
            time.sleep(OPEN_INTERVAL_S if any_open(self._markets(), now) else CLOSED_INTERVAL_S)
