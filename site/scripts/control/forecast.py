"""Forecast: run live strategy rules on the last closed 5m candle.

The result is an entry decision (long, short, or stay out) and the same
stop/take the executor would attach at 3x. It is not a prediction of a
future price path.
"""
from __future__ import annotations

import importlib.util
import logging
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("forecast")

_SITE = Path(__file__).resolve().parents[2]
_STRAT_DIR = _SITE / "user_data" / "strategies"
_TF_MS = 5 * 60 * 1000
_BARS = 360
_STALE_BARS = 6
_LEVERAGE = 3.0
_FALLBACK_SL = -0.15
_FALLBACK_TP = 0.05
_CACHE_TTL = 30.0
_BASE_RE = re.compile(r"^[A-Z0-9]{2,20}$")

_lock = threading.Lock()
_classes: dict[str, type] = {}
_cache: dict[tuple, tuple[float, dict[str, Any]]] = {}


def normalize_pair(raw: str) -> str:
    text = str(raw or "").strip().upper().replace(" ", "").replace("-", "/")
    if not text:
        raise ValueError("укажите пару")
    if ":" in text:
        text = text.split(":", 1)[0]
    if "/" in text:
        base, quote = text.split("/", 1)
        if quote != "USDT":
            raise ValueError("только пары USDT")
    elif text.endswith("USDT") and len(text) > 4:
        base = text[:-4]
    else:
        base = text
    if not _BASE_RE.fullmatch(base):
        raise ValueError("непонятная пара")
    return f"{base}/USDT:USDT"


def forecast_pair(
    pair: str,
    strategy_ids: list[str],
    *,
    user_id: str,
    names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return a verdict for one pair and the chosen strategies."""
    pair = normalize_pair(pair)
    ids = []
    seen: set[str] = set()
    for raw in strategy_ids:
        sid = str(raw or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        ids.append(sid)
    if not ids:
        raise ValueError("выберите хотя бы одну стратегию")
    if len(ids) > 12:
        raise ValueError("не больше 12 стратегий за раз")

    cache_key = (pair, tuple(ids), str(user_id or "admin"))
    now = time.monotonic()
    with _lock:
        hit = _cache.get(cache_key)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]

    candles = _fetch_closed(pair)
    frame = _frame(candles)
    labels = names or {}
    rows = [
        _one(frame, pair, sid, user_id=user_id, name=labels.get(sid) or sid)
        for sid in ids
    ]
    payload = _assemble(pair, candles, rows)
    with _lock:
        if len(_cache) > 80:
            _cache.clear()
        _cache[cache_key] = (time.monotonic(), payload)
    return payload


def _fetch_closed(pair: str) -> list[dict[str, Any]]:
    from exchange.user_exchange import fetch_klines_range

    end_ms = int(time.time() * 1000)
    start_ms = end_ms - _TF_MS * _BARS
    rows = fetch_klines_range(pair, interval="5", start_ms=start_ms, end_ms=end_ms)
    closed = [row for row in rows if int(row["t"]) + _TF_MS <= end_ms]
    if len(closed) < 80:
        raise ValueError("мало свечей по этой паре")
    return closed


def _frame(candles: list[dict[str, Any]]):
    import pandas as pd

    return pd.DataFrame(
        {
            "date": pd.to_datetime([c["t"] for c in candles], unit="ms", utc=True),
            "open": [c["o"] for c in candles],
            "high": [c["h"] for c in candles],
            "low": [c["l"] for c in candles],
            "close": [c["c"] for c in candles],
            "volume": [c["v"] for c in candles],
        }
    )


def _load_class(strategy_id: str) -> type:
    with _lock:
        cached = _classes.get(strategy_id)
        if cached is not None:
            return cached
    if str(_STRAT_DIR) not in sys.path:
        sys.path.insert(0, str(_STRAT_DIR))
    path = _STRAT_DIR / f"{strategy_id}.py"
    if not path.is_file():
        raise ValueError(f"нет файла стратегии {strategy_id}")
    spec = importlib.util.spec_from_file_location(f"forecast_{strategy_id}", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"не удалось загрузить {strategy_id}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    cls = getattr(module, strategy_id, None)
    if cls is None:
        raise ValueError(f"в файле нет класса {strategy_id}")
    with _lock:
        _classes[strategy_id] = cls
    return cls


def _minimal_config() -> dict[str, Any]:
    return {
        "stake_amount": 10,
        "stoploss": _FALLBACK_SL,
        "minimal_roi": {"0": _FALLBACK_TP},
        "timeframe": "5m",
        "candle_type_def": "",
    }


def _flag(row, column: str) -> bool:
    import pandas as pd

    if column not in row.index:
        return False
    value = row[column]
    try:
        if pd.isna(value):
            return False
    except TypeError:
        return False
    try:
        return int(value) == 1
    except (TypeError, ValueError):
        return False


def _risk(user_id: str, strategy_id: str) -> tuple[float, float]:
    try:
        from trading.trade_exit_monitor import risk_thresholds

        sl, tp = risk_thresholds(
            user_id or "admin",
            strategy_id,
            tenant_dir=_tenant_dir,
            load_json=_load_json,
            load_user_config=_load_user_config,
        )
        sl = float(sl)
        tp = abs(float(tp))
    except Exception as exc:  # noqa: BLE001
        log.warning("forecast risk %s: %s", strategy_id, exc)
        sl, tp = _FALLBACK_SL, _FALLBACK_TP
    if sl > 0:
        sl = -sl
    if sl >= 0:
        sl = _FALLBACK_SL
    if tp <= 0:
        tp = _FALLBACK_TP
    return sl, tp


def _tenant_dir(user_id: str) -> Path:
    if user_id == "admin":
        return _SITE / "user_data"
    import tenants.tenant_manager as tm

    return tm.tenant_user_data(user_id)


def _load_json(path: Path, default: Any) -> Any:
    import json

    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _load_user_config(user_id: str) -> dict[str, Any]:
    data = _load_json(_tenant_dir(user_id) / "config_strategy.json", {})
    return data if isinstance(data, dict) else {}


def _prices(price: float, side: str, sl: float, tp: float) -> tuple[float, float]:
    from exchange.user_exchange import UserBybitExchange

    stop_move = UserBybitExchange.stake_risk_to_price_move(sl, _LEVERAGE)
    take_move = UserBybitExchange.stake_risk_to_price_move(tp, _LEVERAGE)
    if side == "short":
        return price * (1 + stop_move), price * (1 - take_move)
    return price * (1 - stop_move), price * (1 + take_move)


def _one(
    frame,
    pair: str,
    strategy_id: str,
    *,
    user_id: str,
    name: str,
) -> dict[str, Any]:
    base = {"id": strategy_id, "name": name, "action": "skip", "side": None}
    try:
        cls = _load_class(strategy_id)
        inst = cls(_minimal_config())
        meta = {"pair": pair}
        worked = frame.copy()
        worked = inst.populate_indicators(worked, meta)
        worked = inst.populate_entry_trend(worked, meta)
        worked = inst.populate_exit_trend(worked, meta)
    except Exception as exc:  # noqa: BLE001
        log.warning("forecast %s %s: %s", pair, strategy_id, exc)
        base["reason"] = "error"
        base["error"] = str(exc)[:180]
        return base
    if worked is None or len(worked) < 2:
        base["reason"] = "error"
        base["error"] = "стратегия не вернула свечи"
        return base

    last = worked.iloc[-1]
    price = float(last["close"])
    long_on = _flag(last, "enter_long")
    short_on = _flag(last, "enter_short")
    if long_on and short_on:
        base["reason"] = "both_sides"
        return base
    side = "long" if long_on else "short" if short_on else None
    if side:
        exit_col = "exit_long" if side == "long" else "exit_short"
        if _flag(last, exit_col):
            base["reason"] = "exit_same_bar"
            base["side"] = side
            return base
        sl, tp = _risk(user_id, strategy_id)
        stop, take = _prices(price, side, sl, tp)
        base.update(
            {
                "action": "enter",
                "side": side,
                "reason": "signal",
                "entry": price,
                "stop": stop,
                "take": take,
                "sl_stake": sl,
                "tp_stake": tp,
            }
        )
        return base

    stale = _stale(worked)
    if stale:
        base.update(stale)
        return base
    base["reason"] = "none"
    return base


def _stale(worked) -> dict[str, Any] | None:
    start = max(0, len(worked) - 1 - _STALE_BARS)
    window = worked.iloc[start:-1]
    for bars_ago, (_, row) in enumerate(reversed(list(window.iterrows())), start=1):
        long_on = _flag(row, "enter_long")
        short_on = _flag(row, "enter_short")
        if long_on and short_on:
            continue
        if not long_on and not short_on:
            continue
        return {
            "reason": "stale",
            "side": "long" if long_on else "short",
            "stale_bars": bars_ago,
        }
    return None


def _forecast_row_rank(row: dict[str, Any]) -> int:
    """Strategies with a live entry stay above the ones that say stay out."""
    if row.get("action") == "enter":
        return 0
    if row.get("reason") == "stale":
        return 1
    return 2


def _assemble(pair: str, candles: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    last = candles[-1]
    enters = [row for row in rows if row.get("action") == "enter"]
    sides = {row.get("side") for row in enters}
    conflict = len(sides) > 1
    if conflict or not enters:
        verdict = "skip"
        side = None
    else:
        verdict = "enter"
        side = enters[0].get("side")
    rows = sorted(rows, key=_forecast_row_rank)
    return {
        "pair": pair,
        "timeframe": "5m",
        "leverage": _LEVERAGE,
        "candle_open_ms": int(last["t"]),
        "candle_close_ms": int(last["t"]) + _TF_MS,
        "price": float(last["c"]),
        "verdict": verdict,
        "side": side,
        "conflict": conflict,
        "rows": rows,
    }
