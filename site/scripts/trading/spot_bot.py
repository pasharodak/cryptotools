#!/usr/bin/env python3
"""Spot copies of the strategy signals: long only, stake in USDT, no leverage."""
from __future__ import annotations

from typing import Any

DEFAULT_STAKE = 15.0
DEFAULT_MAX_OPEN = 8


def default_settings() -> dict[str, Any]:
    return {
        "enabled": False,
        "stake_amount": DEFAULT_STAKE,
        "max_open_trades": DEFAULT_MAX_OPEN,
    }


def normalize_settings(raw: Any) -> dict[str, Any]:
    out = default_settings()
    if not isinstance(raw, dict):
        return out
    out["enabled"] = bool(raw.get("enabled", False))
    try:
        stake = float(raw.get("stake_amount", DEFAULT_STAKE))
        if stake > 0:
            out["stake_amount"] = stake
    except (TypeError, ValueError):
        pass
    try:
        out["max_open_trades"] = max(0, int(raw.get("max_open_trades", DEFAULT_MAX_OPEN)))
    except (TypeError, ValueError):
        pass
    # None means "same switches as the futures strategies" until the spot list is saved.
    chosen = raw.get("enabled_strategies")
    if isinstance(chosen, dict):
        out["enabled_strategies"] = {
            str(key): bool(value) for key, value in chosen.items() if str(key).strip()
        }
    else:
        out["enabled_strategies"] = None
    return out


def strategy_allowed(settings: dict[str, Any], strategy_id: str, futures_enabled: dict[str, Any]) -> bool:
    """Spot list wins once it has been saved. Before that, follow the futures switches."""
    sid = str(strategy_id or "")
    base = sid.split(":", 1)[0]
    chosen = settings.get("enabled_strategies") if isinstance(settings, dict) else None
    source = chosen if isinstance(chosen, dict) else futures_enabled
    if not isinstance(source, dict):
        return False
    return bool(source.get(base) or source.get(sid))


def spot_pair(pair: str) -> str:
    """Perp pair BTC/USDT:USDT → spot pair BTC/USDT. A spot pair stays as it is."""
    text = str(pair or "").strip().upper()
    if not text:
        return ""
    if ":" in text:
        text = text.split(":", 1)[0]
    if "/" not in text:
        if text.endswith("USDT") and len(text) > 4:
            return f"{text[:-4]}/USDT"
        return ""
    base, quote = text.split("/", 1)
    if not base or not quote:
        return ""
    return f"{base}/{quote}"


def plan_spot_entry(
    event: dict[str, Any],
    *,
    open_pairs: set[str],
    open_count: int,
    max_open: int,
    stake: float,
) -> dict[str, str | float] | None:
    """One long spot buy, or nothing when the signal is a short or the book is full.

    Strategy on/off, ML and the pair list are checked by the caller. This function
    only decides the spot order the signal can become.
    """
    side = str(event.get("side") or "").lower()
    if side in {"short", "sell"}:
        return None
    if side not in {"long", "buy"}:
        return None
    if max_open <= 0 or open_count >= max_open or stake <= 0:
        return None
    pair = spot_pair(str(event.get("pair") or ""))
    if not pair or pair in open_pairs:
        return None
    tag = str(event.get("entry_tag") or event.get("strategy_id") or "")
    if not tag:
        return None
    return {"pair": pair, "tag": tag, "stake": float(stake)}


def sell_qty(requested: float, balance: float | None) -> float:
    """Coins to sell. A short wallet is not an already-filled close.

    None means the balance could not be read, so the requested size is kept.
    Zero means there is nothing to sell and the trade must stay open.
    """
    try:
        qty = float(requested)
    except (TypeError, ValueError):
        return 0.0
    if qty <= 0:
        return 0.0
    if balance is None:
        return qty
    try:
        held = float(balance)
    except (TypeError, ValueError):
        return qty
    if held <= 0:
        return 0.0
    return min(qty, held)


def exit_reason(
    *,
    profit_ratio: float,
    age_minutes: float | None,
    stoploss: float,
    take_profit: float,
    time_close: dict[str, Any] | None,
) -> str | None:
    """Same exit names as the futures book. Ratios are price moves (no leverage)."""
    if take_profit > 0 and profit_ratio >= take_profit:
        return "roi_take_profit"
    if stoploss < 0 and profit_ratio <= stoploss:
        return "stop_loss"
    profit_leg = (time_close or {}).get("profit") if isinstance(time_close, dict) else None
    if (
        isinstance(profit_leg, dict)
        and age_minutes is not None
        and age_minutes >= float(profit_leg.get("minutes") or 0)
        and profit_ratio > float(profit_leg.get("tp") or 0)
    ):
        return "time_exit"
    return None
