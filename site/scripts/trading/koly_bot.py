#!/usr/bin/env python3
"""Short the screener's no-pullback pumps. Search stays collect_koly.

After a stop, the pair stays closed while price is still above that entry.
A new high is the same squeeze, not a new short.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

TAG = "KolyShort"
DEFAULT_MAX_OPEN = 8
DEFAULT_STAKE = 5.0
DEFAULT_STOPLOSS = -0.15
DEFAULT_TAKE_PROFIT = 0.15
DEFAULT_TIME_CLOSE_MINUTES = 60
DEFAULT_TIME_CLOSE_TP = 0.10
DEFAULT_RETRACE_CAP = 0.08
# A short that loses this much in price froze the name. 3% is inside the
# 5% hard stop, so scratches do not count and gap-throughs do.
STOP_PRICE_FRACTION = 0.03
# Still the same high: at or above the stopped entry.
CEILING_BLOCK_RATIO = 0.995
# Price has given the high back. The name can be shorted again.
CEILING_CLEAR_RATIO = 0.98
# The freeze remembers the squeeze, then forgets it. A later pump is a new trade.
STOP_MEMORY = timedelta(days=7)


def default_settings() -> dict[str, Any]:
    return {
        "enabled": False,
        "max_open_trades": DEFAULT_MAX_OPEN,
        "stake_amount": DEFAULT_STAKE,
        "stoploss": DEFAULT_STOPLOSS,
        "take_profit": DEFAULT_TAKE_PROFIT,
        "time_close_enabled": True,
        "time_close_minutes": DEFAULT_TIME_CLOSE_MINUTES,
        "time_close_tp": DEFAULT_TIME_CLOSE_TP,
    }


def normalize_settings(raw: Any) -> dict[str, Any]:
    """Clamp a saved or edited settings document onto the koly defaults."""
    out = default_settings()
    if not isinstance(raw, dict):
        return out
    out["enabled"] = bool(raw.get("enabled", False))
    try:
        out["max_open_trades"] = max(0, int(raw.get("max_open_trades", DEFAULT_MAX_OPEN)))
    except (TypeError, ValueError):
        pass
    try:
        stake = float(raw.get("stake_amount", DEFAULT_STAKE))
        if stake > 0:
            out["stake_amount"] = stake
    except (TypeError, ValueError):
        pass
    try:
        sl = abs(float(raw.get("stoploss", DEFAULT_STOPLOSS)))
        if 0.005 <= sl <= 0.5:
            out["stoploss"] = -sl
    except (TypeError, ValueError):
        pass
    try:
        tp = abs(float(raw.get("take_profit", DEFAULT_TAKE_PROFIT)))
        if 0.005 <= tp <= 0.5:
            out["take_profit"] = tp
    except (TypeError, ValueError):
        pass
    out["time_close_enabled"] = bool(raw.get("time_close_enabled", True))
    try:
        minutes = int(raw.get("time_close_minutes", DEFAULT_TIME_CLOSE_MINUTES))
        if 1 <= minutes <= 10080:
            out["time_close_minutes"] = minutes
    except (TypeError, ValueError):
        pass
    try:
        close_tp = abs(float(raw.get("time_close_tp", DEFAULT_TIME_CLOSE_TP)))
        if 0.005 <= close_tp <= 0.5:
            out["time_close_tp"] = close_tp
    except (TypeError, ValueError):
        pass
    return out


def symbol_to_pair(symbol: str) -> str:
    """Bybit linear symbol BTCUSDT → ctengine pair BTC/USDT:USDT."""
    sym = str(symbol or "").upper().replace("/", "").replace(":USDT", "")
    if not sym.endswith("USDT"):
        return ""
    base = sym[: -len("USDT")]
    if not base:
        return ""
    return f"{base}/USDT:USDT"


def hold_hits(payload: dict[str, Any] | None, *, retrace_cap: float | None = None) -> list[dict[str, Any]]:
    """Screener rows still at the high: retrace at or under the hold cap."""
    if not isinstance(payload, dict):
        return []
    cap = retrace_cap
    if cap is None:
        try:
            cap = float(payload.get("max_retrace_hold", DEFAULT_RETRACE_CAP))
        except (TypeError, ValueError):
            cap = DEFAULT_RETRACE_CAP
    rows: list[dict[str, Any]] = []
    for hit in payload.get("hits") or []:
        if not isinstance(hit, dict):
            continue
        try:
            retrace = float(hit.get("retrace") or 0)
        except (TypeError, ValueError):
            continue
        if retrace > cap:
            continue
        pair = symbol_to_pair(str(hit.get("symbol") or ""))
        if not pair:
            continue
        rows.append(
            {
                "symbol": str(hit.get("symbol") or ""),
                "pair": pair,
                "retrace": retrace,
                "gain": hit.get("gain"),
                "last": hit.get("last"),
            }
        )
    return rows


def _parse_trade_time(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[:26], fmt)
        except ValueError:
            continue
    return None


def _as_utc_naive(moment: datetime | None) -> datetime:
    if moment is None:
        moment = datetime.now(timezone.utc)
    if moment.tzinfo is not None:
        return moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def stop_ceilings(
    closes: list[dict[str, Any]] | None,
    *,
    now: datetime | None = None,
    memory: timedelta = STOP_MEMORY,
) -> dict[str, float]:
    """Pair -> entry we must trade back under before shorting that pair again.

    A stop freezes the ceiling at its entry. Later closes at or above that
    price are the re-shorts this rule would have skipped, so they do not
    move the ceiling. A later close back under the high clears it. The
    freeze expires after ``memory`` so a new pump is not blocked by an old one.
    """
    now_dt = _as_utc_naive(now)
    state: dict[str, tuple[float, datetime]] = {}
    ordered = sorted(closes or [], key=lambda row: str(row.get("open_date") or ""))
    for row in ordered:
        if not isinstance(row, dict):
            continue
        pair = str(row.get("pair") or "")
        try:
            opened = float(row.get("open_rate") or 0)
            closed = float(row.get("close_rate") or 0)
        except (TypeError, ValueError):
            continue
        if not pair or opened <= 0 or closed <= 0:
            continue
        opened_at = _parse_trade_time(row.get("open_date"))
        cap = state.get(pair)
        if cap is not None and opened_at is not None and opened_at - cap[1] > memory:
            state.pop(pair, None)
            cap = None
        if cap is not None and opened >= cap[0] * CEILING_BLOCK_RATIO:
            continue
        move = (opened - closed) / opened
        if move <= -STOP_PRICE_FRACTION:
            stopped_at = _parse_trade_time(row.get("close_date")) or opened_at or now_dt
            state[pair] = (opened, stopped_at)
        elif cap is not None and opened < cap[0] * CEILING_CLEAR_RATIO:
            state.pop(pair, None)
    fresh: dict[str, float] = {}
    for pair, (price, stopped_at) in state.items():
        if now_dt - stopped_at > memory:
            continue
        fresh[pair] = price
    return fresh


def hits_below_stop_ceiling(
    hits: list[dict[str, Any]],
    ceilings: dict[str, float] | None,
) -> list[dict[str, Any]]:
    """Drop holds whose price is still at or above the pair's stopped entry."""
    if not ceilings:
        return list(hits)
    kept: list[dict[str, Any]] = []
    for hit in hits:
        pair = str(hit.get("pair") or "")
        cap = ceilings.get(pair)
        if cap is None or cap <= 0:
            kept.append(hit)
            continue
        try:
            price = float(hit.get("last") or 0)
        except (TypeError, ValueError):
            price = 0.0
        if price <= 0 or price < cap * CEILING_BLOCK_RATIO:
            kept.append(hit)
    return kept


def pairs_to_short(
    hits: list[dict[str, Any]],
    *,
    open_pairs: set[str],
    open_count: int,
    max_open: int,
) -> list[str]:
    """New short pairs, skipping names already open and stopping at the slot cap."""
    if max_open <= 0 or open_count >= max_open:
        return []
    room = max_open - open_count
    chosen: list[str] = []
    seen = set(open_pairs)
    for hit in hits:
        pair = str(hit.get("pair") or "")
        if not pair or pair in seen:
            continue
        chosen.append(pair)
        seen.add(pair)
        if len(chosen) >= room:
            break
    return chosen
