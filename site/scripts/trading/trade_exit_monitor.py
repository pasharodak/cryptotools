#!/usr/bin/env python3
"""Monitor and close open strategy trades for shared-bot users."""
from __future__ import annotations
import sys
from pathlib import Path as _BootstrapPath

_scripts_root = _BootstrapPath(__file__).resolve().parents[1]
if str(_scripts_root) not in sys.path:
    sys.path.insert(0, str(_scripts_root))

import importlib
import json
import logging
import math
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd

log = logging.getLogger("trade_exit_monitor")

# Bybit tick rounding can leave the exchange price slightly off the target.
# 0.1% of price is enough to notice a 0.5% stake step at 3x, and the cooldown
# stops a retry every monitor tick when the exchange cannot match exactly.
_STOP_SYNC_AT: dict[tuple, float] = {}
_STOP_SYNC_INTERVAL = 30.0
_SCALE_IN_BUSY: set[tuple[str, int]] = set()
_SCALE_IN_FAIL_AT: dict[tuple[str, int], float] = {}
_SCALE_IN_HALTED: set[tuple[str, int]] = set()
_SCALE_IN_FAIL_COOLDOWN = 20.0
_STOP_MOVE_EPS = 0.001


def _price_move_off(exchange_price: str, open_rate: float, expect_move: float) -> bool:
    raw = str(exchange_price or "").strip()
    if not raw or raw in ("0", "0.0"):
        return expect_move > 0
    if open_rate <= 0 or expect_move <= 0:
        return False
    try:
        actual = abs(float(raw) - open_rate) / open_rate
    except (TypeError, ValueError):
        return True
    return abs(actual - expect_move) > _STOP_MOVE_EPS

HEDGE_SUFFIX = ":hedge"
INV_SUFFIX = ":inv"
PA_TAGS = frozenset({"PaTrendPullback", "PaLiquiditySweep"})


def base_enter_tag(tag: str | None) -> str:
    if not tag:
        return ""
    t = str(tag)
    for suffix in (HEDGE_SUFFIX, INV_SUFFIX):
        while t.endswith(suffix):
            t = t[: -len(suffix)]
    return t


def is_test_tag(tag: str) -> bool:
    return tag.endswith("TestStrategy")


def _repo_roots() -> list[Path]:
    here = Path(__file__).resolve()
    site = here.parents[2]  # .../site
    return [site.parent, site, here.parents[3]]


def _load_trained_risk_catalog() -> dict[str, dict[str, Any]]:
    """SL/TP keyed by strategy class — same sources as pair_config / TAG_RISK."""
    out: dict[str, dict[str, Any]] = {}
    for root in _repo_roots():
        pack_path = root / "simulation" / "config" / "prod_top30_pack.json"
        if not pack_path.is_file():
            continue
        try:
            pack = json.loads(pack_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for s in pack.get("strategies") or []:
            cls = s.get("class_name")
            if not cls:
                continue
            out[str(cls)] = {
                "stoploss": float(s.get("stoploss") or 0),
                "tp": float(s.get("tp") or 0),
                "minimal_roi": s.get("minimal_roi") or {"0": float(s.get("tp") or 0)},
            }
        break
    for root in _repo_roots():
        sc_path = root / "simulation" / "config" / "player_scenarios.json"
        if not sc_path.is_file():
            continue
        try:
            scenarios = json.loads(sc_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(scenarios, list):
            break
        for sc in scenarios:
            if not isinstance(sc, dict):
                continue
            cls = sc.get("strategy")
            if not cls or cls in out:
                continue
            sl = sc.get("stoploss")
            roi = sc.get("minimal_roi")
            if sl is None and not isinstance(roi, dict):
                continue
            tp = 0.0
            if isinstance(roi, dict) and roi:
                try:
                    tp = float(roi.get("0") or next(iter(roi.values())))
                except (TypeError, ValueError, StopIteration):
                    tp = 0.0
            out[str(cls)] = {
                "stoploss": float(sl or 0),
                "tp": float(tp),
                "minimal_roi": roi if isinstance(roi, dict) else {"0": float(tp)},
            }
        break
    return out


def risk_from_trained(tag: str) -> tuple[float, float] | None:
    catalog = _load_trained_risk_catalog()
    risk = catalog.get(tag)
    if not risk:
        return None
    sl = float(risk.get("stoploss") or 0)
    if sl > 0:
        sl = -abs(sl)
    elif sl == 0:
        return None
    tp = float(risk.get("tp") or 0)
    if tp <= 0:
        mroi = risk.get("minimal_roi") or {}
        if isinstance(mroi, dict) and mroi:
            try:
                tp = abs(float(next(iter(mroi.values()))))
            except (TypeError, ValueError, StopIteration):
                tp = 0.0
    if tp <= 0:
        return None
    return sl, abs(tp)


def _trained_risk_from_payload(tag: str, data: dict[str, Any]) -> bool | None:
    """True when «Свой SL/TP» is on for this strategy. Missing key means off."""
    stored = data.get("trained_risk") or {}
    if not isinstance(stored, dict) or tag not in stored:
        return False
    return bool(stored[tag])


def _trained_risk_enabled(user_id: str, tag: str, *, tenant_dir, load_json) -> bool:
    try:
        import control.user_prefs as up

        data = up.load_enabled_payload(user_id)
        if isinstance(data, dict):
            return bool(_trained_risk_from_payload(tag, data))
    except Exception:
        pass
    candidates = [
        tenant_dir(user_id) / "enabled_strategies.json",
        Path(__file__).resolve().parents[2] / "user_data" / "enabled_strategies.json",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = load_json(path, {})
        except Exception:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
        if not isinstance(data, dict):
            continue
        stored = data.get("trained_risk") or {}
        if isinstance(stored, dict) and tag in stored:
            return bool(stored[tag])
        return False
    return False


@dataclass
class TradeRow:
    id: int
    pair: str
    is_short: bool
    amount: float
    open_rate: float
    stake_amount: float
    enter_tag: str
    strategy: str
    leverage: float
    open_date: str | None = None
    stop_loss_ratio: float | None = None
    take_profit_ratio: float | None = None
    scale_in_count: int = 0
    scale_unit_stake: float | None = None
    first_open_rate: float = 0.0
    position_origin: str = ""
    opened_by_executor: bool = False


def load_open_trades(db_path) -> list[TradeRow]:
    if not db_path.is_file():
        return []
    out: list[TradeRow] = []
    try:
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = list(
                conn.execute(
                    """
                    SELECT id, pair, is_short, amount, open_rate, open_rate_requested,
                           stake_amount, enter_tag, strategy, leverage, stop_loss_pct, open_date
                    FROM trades WHERE is_open = 1 ORDER BY id
                    """
                )
            )
            custom: dict[int, dict[str, float]] = {}
            origins: dict[int, str] = {}
            executor_ids: set[int] = set()
            try:
                for r in conn.execute(
                    """
                    SELECT ft_trade_id, cd_key, cd_value FROM trade_custom_data
                    WHERE cd_key IN (
                        'stop_loss_ratio', 'take_profit_ratio',
                        'scale_in_count', 'scale_unit_stake', 'first_open_rate',
                        'position_origin', 'ml_min_confidence', 'ml_confidence'
                    )
                    """
                ):
                    trade_key = int(r["ft_trade_id"])
                    cd_key = str(r["cd_key"])
                    if cd_key == "position_origin":
                        origins[trade_key] = str(r["cd_value"] or "")
                        continue
                    if cd_key in ("scale_unit_stake", "first_open_rate", "ml_min_confidence", "ml_confidence"):
                        executor_ids.add(trade_key)
                    try:
                        value = float(r["cd_value"])
                    except (TypeError, ValueError):
                        continue
                    custom.setdefault(trade_key, {})[cd_key] = value
            except sqlite3.Error:
                custom = {}
                origins = {}
                executor_ids = set()
            for r in rows:
                meta = custom.get(int(r["id"]), {})
                sl_ratio = meta.get("stop_loss_ratio")
                if sl_ratio is None and r["stop_loss_pct"] is not None:
                    sl_ratio = float(r["stop_loss_pct"])
                scale_count = meta.get("scale_in_count")
                scale_unit = meta.get("scale_unit_stake")
                first_open = meta.get("first_open_rate")
                if not first_open:
                    try:
                        requested = float(r["open_rate_requested"] or 0)
                    except (TypeError, ValueError, KeyError):
                        requested = 0.0
                    if requested > 0:
                        first_open = requested
                if not first_open:
                    first_open = float(r["open_rate"] or 0)
                out.append(
                    TradeRow(
                        id=int(r["id"]),
                        pair=str(r["pair"]),
                        is_short=bool(r["is_short"]),
                        amount=float(r["amount"] or 0),
                        open_rate=float(r["open_rate"] or 0),
                        stake_amount=float(r["stake_amount"] or 0),
                        enter_tag=str(r["enter_tag"] or ""),
                        strategy=str(r["strategy"] or ""),
                        leverage=float(r["leverage"] or 1),
                        open_date=str(r["open_date"]) if r["open_date"] else None,
                        stop_loss_ratio=sl_ratio,
                        take_profit_ratio=meta.get("take_profit_ratio"),
                        scale_in_count=int(scale_count or 0),
                        scale_unit_stake=float(scale_unit) if scale_unit else None,
                        first_open_rate=float(first_open or 0),
                        position_origin=origins.get(int(r["id"]), ""),
                        opened_by_executor=int(r["id"]) in executor_ids,
                    )
                )
    except sqlite3.Error as exc:
        log.warning("load open trades %s: %s", db_path, exc)
    return out


def profit_ratio(trade: TradeRow, rate: float) -> float:
    """PnL against the current average. SL and scale-in use this."""
    if not trade.open_rate or not rate:
        return 0.0
    import trading.risk_budget as risk_budget

    return risk_budget.stake_profit_ratio(
        trade.open_rate, rate, trade.leverage, is_short=bool(trade.is_short)
    )


def entry_profit_ratio(trade: TradeRow, rate: float) -> float:
    """PnL against the first fill. Take-profit and the timed profit close use this."""
    anchor = float(trade.first_open_rate or 0) or float(trade.open_rate or 0)
    if not anchor or not rate:
        return 0.0
    import trading.risk_budget as risk_budget

    return risk_budget.stake_profit_ratio(
        anchor, rate, trade.leverage, is_short=bool(trade.is_short)
    )


def update_mark_pnl(
    db_path,
    trade_id: int,
    ratio: float,
    abs_pnl: float,
    *,
    mark: float | None = None,
) -> None:
    """Update mark PnL; also widen min_rate/max_rate when mark is known."""
    try:
        with sqlite3.connect(db_path) as conn:
            if mark is not None and mark > 0:
                conn.execute(
                    """
                    UPDATE trades SET
                        close_profit = ?,
                        close_profit_abs = ?,
                        max_rate = CASE
                            WHEN max_rate IS NULL OR max_rate <= 0 THEN ?
                            WHEN ? > max_rate THEN ?
                            ELSE max_rate
                        END,
                        min_rate = CASE
                            WHEN min_rate IS NULL OR min_rate <= 0 THEN ?
                            WHEN ? < min_rate THEN ?
                            ELSE min_rate
                        END
                    WHERE id = ? AND is_open = 1
                    """,
                    (ratio, abs_pnl, mark, mark, mark, mark, mark, mark, trade_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE trades SET close_profit = ?, close_profit_abs = ?
                    WHERE id = ? AND is_open = 1
                    """,
                    (ratio, abs_pnl, trade_id),
                )
            conn.commit()
    except sqlite3.Error:
        pass


def _is_test_panel_tag(user_id: str, tag: str, *, tenant_dir, load_json) -> bool:
    try:
        from control.htf1h_catalog import HTF1H_IDS
    except Exception:
        HTF1H_IDS = frozenset()
    if tag in HTF1H_IDS:
        return False
    data = None
    try:
        import control.user_prefs as up

        data = up.load_placement(user_id)
    except Exception:
        data = None
    if not isinstance(data, dict):
        data = load_json(tenant_dir(user_id) / "strategy_ui_placement.json", {})
    if not isinstance(data, dict):
        return False
    main = {str(x) for x in (data.get("main") or [])}
    hidden = {str(x) for x in (data.get("hidden") or [])}
    return tag not in main and tag not in hidden


def _parse_time_close_leg(
    *,
    enabled: Any,
    minutes_raw: Any,
    tp_raw: Any,
) -> dict[str, float] | None:
    """One time-close leg (profit or loss). None = off / invalid."""
    if enabled is not True:
        return None
    try:
        minutes = float(minutes_raw or 0)
        tp = float(tp_raw or 0)
    except (TypeError, ValueError):
        return None
    if not (1 <= minutes <= 10080) or not minutes.is_integer() or not (0.005 <= tp <= 0.5):
        return None
    return {"minutes": minutes, "tp": tp}


def _test_time_close_settings(user_id: str) -> dict[str, Any] | None:
    """«Закрытие по истечению времени» тестового блока. None = оба варианта выкл."""
    try:
        import control.user_prefs as up

        ts = up.load_test_settings(user_id)
    except Exception:
        return None
    if not isinstance(ts, dict):
        return None
    profit = _parse_time_close_leg(
        enabled=ts.get("time_close_enabled"),
        minutes_raw=ts.get("time_close_minutes"),
        tp_raw=ts.get("time_close_tp"),
    )
    loss = _parse_time_close_leg(
        enabled=ts.get("time_close_loss_enabled"),
        minutes_raw=ts.get("time_close_loss_minutes"),
        tp_raw=ts.get("time_close_loss_tp"),
    )
    if profit is None and loss is None:
        return None
    return {"profit": profit, "loss": loss}


def _strategy_time_close_settings(user_id: str) -> dict[str, Any] | None:
    """«Закрытие по истечению времени» основного блока (per-user bot_limits)."""
    try:
        import control.user_prefs as up

        data = up.load_bot_limits_payload(user_id)
    except Exception:
        return None
    tc = data.get("strategy_time_close") if isinstance(data, dict) else None
    if not isinstance(tc, dict):
        return None
    profit = _parse_time_close_leg(
        enabled=tc.get("enabled"),
        minutes_raw=tc.get("minutes"),
        tp_raw=tc.get("tp"),
    )
    loss = _parse_time_close_leg(
        enabled=tc.get("loss_enabled"),
        minutes_raw=tc.get("loss_minutes"),
        tp_raw=tc.get("loss_tp"),
    )
    if profit is None and loss is None:
        return None
    return {"profit": profit, "loss": loss}


def _panel_scale_in(user_id: str, *, test: bool) -> dict[str, Any] | None:
    """«Распределение рисков» for one panel. None = выкл."""
    try:
        import trading.risk_budget as risk_budget

        budget = risk_budget.load_panel_budget(user_id, test=test)
    except Exception:
        return None
    scale = budget.get("scale_in") if isinstance(budget, dict) else None
    if not isinstance(scale, dict) or not scale.get("enabled"):
        return None
    return scale


def _koly_time_close_settings(user_id: str) -> dict[str, Any] | None:
    """Profit-only time close for KolyShort. Strategy panel timers do not apply."""
    try:
        import control.user_prefs as user_prefs

        cfg = user_prefs.load_koly_settings(user_id)
    except Exception:
        return {"profit": {"minutes": 60, "tp": 0.10}}
    if not cfg.get("time_close_enabled"):
        return None
    return {
        "profit": {
            "minutes": int(cfg["time_close_minutes"]),
            "tp": float(cfg["time_close_tp"]),
        }
    }


def _scale_for_tag(user_id: str, tag: str, *, tenant_dir, load_json) -> dict[str, Any] | None:
    if tag in PA_TAGS or tag == "KolyShort":
        return None
    is_test = _is_test_panel_tag(user_id, tag, tenant_dir=tenant_dir, load_json=load_json)
    return _panel_scale_in(user_id, test=is_test)


def _trade_age_minutes(open_date: str | None) -> float | None:
    if not open_date:
        return None
    try:
        opened = datetime.fromisoformat(str(open_date).strip())
    except ValueError:
        return None
    if opened.tzinfo is not None:
        opened = opened.astimezone(UTC).replace(tzinfo=None)
    now = datetime.now(UTC).replace(tzinfo=None)
    return (now - opened).total_seconds() / 60.0


def time_close_window_open(
    age_minutes: float | None,
    after_minutes: float,
    *,
    grace_minutes: float = 5.0,
) -> bool:
    """True once this trade is at least ``after_minutes`` old.

    Each trade uses its own open time. The check repeats on later passes, so a
    trade that crosses the profit or loss threshold after the deadline still
    closes. ``grace_minutes`` is unused and kept for callers that still pass it.
    """
    del grace_minutes
    if age_minutes is None:
        return False
    try:
        start = float(after_minutes)
        age = float(age_minutes)
    except (TypeError, ValueError):
        return False
    if start < 0:
        return False
    return age >= start


def _global_sl_tp(user_id: str, cfg: dict[str, Any]) -> tuple[float, float]:
    """Global SL/TP from SQLite bot_limits, then config_strategy.json."""
    sl = float(cfg.get("stoploss") or -0.15)
    roi = cfg.get("minimal_roi") or {"0": 0.05}
    tp = float(roi.get("0") or roi.get(0) or 0.05)
    try:
        import control.user_prefs as up

        data = up.load_bot_limits_payload(user_id)
    except Exception:
        data = {}
    stored = data.get("strategy_risk") if isinstance(data, dict) else None
    if isinstance(stored, dict):
        if stored.get("stoploss") is not None:
            try:
                sl = float(stored["stoploss"])
            except (TypeError, ValueError):
                pass
        if stored.get("take_profit") is not None:
            try:
                tp = abs(float(stored["take_profit"]))
            except (TypeError, ValueError):
                pass
    return sl, tp


def _enabled_payload(user_id: str, *, tenant_dir, load_json) -> dict:
    try:
        import control.user_prefs as up

        data = up.load_enabled_payload(user_id)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    data = load_json(tenant_dir(user_id) / "enabled_strategies.json", {})
    return data if isinstance(data, dict) else {}


def _explicit_sltp(user_id: str, tag: str, *, tenant_dir, load_json) -> tuple[float, float] | None:
    """User-picked stop/take for this strategy. Beats trained and the block default."""
    try:
        from control.htf1h_catalog import sltp_ratios
    except Exception:
        return None
    data = _enabled_payload(user_id, tenant_dir=tenant_dir, load_json=load_json)
    raw_map = data.get("sltp")
    if not isinstance(raw_map, dict):
        return None
    raw = raw_map.get(tag)
    if not isinstance(raw, dict):
        return None
    if raw.get("sl") is None and raw.get("tp") is None:
        return None
    return sltp_ratios(tag, raw)


def _htf_default_sltp(tag: str) -> tuple[float, float] | None:
    try:
        from control.htf1h_catalog import HTF1H_IDS, sltp_ratios
    except Exception:
        return None
    if tag not in HTF1H_IDS:
        return None
    return sltp_ratios(tag, None)


def risk_thresholds(user_id: str, tag: str, *, tenant_dir, load_json, load_user_config) -> tuple[float, float]:
    """Return (stoploss_ratio < 0, take_profit_ratio > 0) for entry + exit monitor.

    Priority:
      1) DeepSeek / Cursor own settings
      2) «Свой SL/TP» on: the stop and take chosen on that strategy row
         (1h catalog default if that row has no saved choice)
      3) «Свой SL/TP» off: general block SL/TP (test block for test-panel tags)
    """
    tag = base_enter_tag(tag)
    if tag == "KolyShort":
        try:
            import control.user_prefs as user_prefs

            cfg = user_prefs.load_koly_settings(user_id)
            return float(cfg["stoploss"]), float(cfg["take_profit"])
        except Exception:
            return -0.15, 0.15
    if tag == "DeepseekLlmStrategy":
        try:
            import retired.llm_settings as llm_settings

            cfg = llm_settings.load(user_id)
            return float(cfg["stoploss"]), float(cfg["take_profit"])
        except Exception:
            return -0.02, 0.03
    if tag == "CursorLlmStrategy":
        try:
            import retired.cursor_settings as cursor_settings

            cfg = cursor_settings.load(user_id)
            return float(cfg["stoploss"]), float(cfg["take_profit"])
        except Exception:
            return -0.02, 0.03
    own = _trained_risk_enabled(user_id, tag, tenant_dir=tenant_dir, load_json=load_json)
    if own:
        explicit = _explicit_sltp(user_id, tag, tenant_dir=tenant_dir, load_json=load_json)
        if explicit is not None:
            return explicit
        htf = _htf_default_sltp(tag)
        if htf is not None:
            return htf
    cfg = load_user_config(user_id)
    if not isinstance(cfg, dict):
        cfg = {}
    sl, tp = _global_sl_tp(user_id, cfg)

    if _is_test_panel_tag(user_id, tag, tenant_dir=tenant_dir, load_json=load_json):
        ts = None
        try:
            import control.user_prefs as up

            ts = up.load_test_settings(user_id)
        except Exception:
            ts = None
        if not isinstance(ts, dict):
            ts = load_json(tenant_dir(user_id) / "test_strategy_settings.json", {})
        if isinstance(ts, dict):
            if ts.get("stoploss") is not None:
                sl = -abs(float(ts["stoploss"]))
            if ts.get("take_profit") is not None:
                tp = abs(float(ts["take_profit"]))
    return sl, tp


def _open_epoch_ms(open_date: str | None) -> int | None:
    """Trade open time as epoch ms. Naive timestamps are UTC, matching the executor."""
    if not open_date:
        return None
    try:
        opened = datetime.fromisoformat(str(open_date).strip())
    except ValueError:
        return None
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=UTC)
    else:
        opened = opened.astimezone(UTC)
    return int(opened.timestamp() * 1000)


def _closed_row_ms(row: dict[str, Any]) -> int | None:
    for key in ("updatedTime", "createdTime", "time"):
        raw = row.get(key)
        if raw is None:
            continue
        try:
            ms = int(raw)
        except (TypeError, ValueError):
            continue
        if ms > 0:
            return ms
    return None


def exit_price_after_open(rows: list[dict[str, Any]] | None, open_date: str | None) -> float | None:
    """Exit price from a close that happened after this trade opened.

    Exchange history is newest-first. A row from an earlier trade on the same
    symbol is ignored. None means the caller should keep the mark price.
    """
    opened_ms = _open_epoch_ms(open_date)
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        closed_ms = _closed_row_ms(row)
        if opened_ms is not None and closed_ms is not None and closed_ms + 2000 < opened_ms:
            continue
        try:
            price = float(row.get("avgExitPrice") or 0)
        except (TypeError, ValueError):
            price = 0.0
        if price > 0:
            return price
    return None


def fetch_exit_klines(ex: Any, symbol: str, fetch_public_klines: Any) -> list[list[Any]]:
    """Candles for a strategy exit. Binance positions use Binance klines."""
    if type(ex).__name__ == "UserBinanceExchange":
        from exchange.user_exchange import fetch_binance_public_klines

        return fetch_binance_public_klines(symbol, interval="5m", limit=250)
    return fetch_public_klines(symbol, interval="5", limit=250)


def context_ids_with_open_trades(
    users: list[dict[str, Any]],
    *,
    count_open: Any,
    expand_contexts: Any,
) -> list[str]:
    """Login users plus each live/demo × bybit/binance context that still has a trade.

    The executor writes demo and Binance fills under those context ids. Watching
    only the login id leaves those rows open after the exchange position is gone.
    """
    found: list[str] = []
    seen: set[str] = set()
    for user in users:
        if not isinstance(user, dict):
            continue
        uid = str(user.get("id") or "")
        if not uid or not user.get("enabled", True):
            continue
        candidates = [uid]
        try:
            extra = expand_contexts(uid) or []
        except Exception:
            extra = []
        for cid in [*candidates, *list(extra)]:
            cid = str(cid or "")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            try:
                n = int(count_open(cid) or 0)
            except Exception:
                n = 0
            if n > 0:
                found.append(cid)
    return sorted(found)


def klines_to_df(rows: list[list[Any]]) -> pd.DataFrame | None:
    if not rows:
        return None
    df = pd.DataFrame(
        rows,
        columns=["date_ms", "open", "high", "low", "close", "volume", "turnover"],
    )
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["date"] = pd.to_datetime(df["date_ms"].astype(int), unit="ms", utc=True)
    return df


def try_strategy_exit(tag: str, df: pd.DataFrame, trade: TradeRow, rate: float) -> str | None:
    strategies_dir = Path(__file__).resolve().parents[2] / "user_data" / "strategies"
    if str(strategies_dir) not in sys.path:
        sys.path.insert(0, str(strategies_dir))
    try:
        mod = importlib.import_module(tag)
        cls = getattr(mod, tag, None)
        if cls is None:
            return None
        inst = cls({})
        fn = getattr(inst, "exit_reason_from_ohlcv", None)
        if not callable(fn):
            return None
        stub = SimpleNamespace(
            pair=trade.pair,
            is_short=trade.is_short,
            open_rate=trade.open_rate,
            enter_tag=trade.enter_tag,
        )
        ind = getattr(inst, "populate_indicators", None)
        work = df
        if callable(ind):
            work = ind(df.copy(), {"pair": trade.pair})
        reason = fn(work, stub, rate)
        return str(reason) if reason else None
    except Exception as exc:
        log.debug("custom exit %s: %s", tag, exc)
        return None


def _upsert_trade_custom(conn: sqlite3.Connection, trade_id: int, meta: dict[str, Any]) -> None:
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    rows: list[tuple[Any, ...]] = []
    for key, value in meta.items():
        if value is None:
            continue
        if isinstance(value, bool):
            cd_type, cd_value = "bool", "true" if value else "false"
        elif isinstance(value, int) and not isinstance(value, bool):
            cd_type, cd_value = "int", str(value)
        elif isinstance(value, float):
            cd_type, cd_value = "float", str(value)
        else:
            cd_type, cd_value = "str", str(value)
        rows.append((trade_id, str(key), cd_type, cd_value, now))
    if not rows:
        return
    conn.executemany(
        """
        INSERT OR REPLACE INTO trade_custom_data
            (ft_trade_id, cd_key, cd_type, cd_value, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, NULL)
        """,
        rows,
    )


def record_scale_in(
    db_path,
    trade: TradeRow,
    *,
    add_qty: float,
    add_price: float,
    add_stake: float,
    sl_ratio: float | None = None,
    open_rate_override: float | None = None,
) -> float | None:
    """Blend the add, then place the same SL% on the new average.

    Returns the recalculated stop price, or None when this trade has no SL.
    """
    import trading.risk_budget as risk_budget

    unit = risk_budget.unit_stake(trade.stake_amount, trade.scale_in_count, trade.scale_unit_stake)
    new_amount = float(trade.amount or 0) + float(add_qty or 0)
    new_stake = float(trade.stake_amount or 0) + float(add_stake or 0)
    new_open = risk_budget.blend_open_rate(
        trade.amount,
        trade.open_rate,
        add_qty,
        add_price,
        old_stake=trade.stake_amount,
        add_stake=add_stake,
    )
    new_count = int(trade.scale_in_count or 0) + 1
    if open_rate_override is not None and float(open_rate_override) > 0:
        new_open = float(open_rate_override)
    ratio = sl_ratio if sl_ratio is not None else trade.stop_loss_ratio
    sl_price = risk_budget.stop_price(
        new_open,
        float(ratio) if ratio is not None else 0.0,
        trade.leverage,
        is_short=bool(trade.is_short),
    )
    with sqlite3.connect(db_path) as conn:
        if sl_price is None:
            conn.execute(
                """
                UPDATE trades SET
                    stake_amount = ?, amount = ?, open_rate = ?, open_trade_value = ?
                WHERE id = ? AND is_open = 1
                """,
                (new_stake, new_amount, new_open, new_stake, int(trade.id)),
            )
        else:
            conn.execute(
                """
                UPDATE trades SET
                    stake_amount = ?, amount = ?, open_rate = ?, open_trade_value = ?,
                    stop_loss = ?, initial_stop_loss = ?
                WHERE id = ? AND is_open = 1
                """,
                (
                    new_stake,
                    new_amount,
                    new_open,
                    new_stake,
                    sl_price,
                    sl_price,
                    int(trade.id),
                ),
            )
        _upsert_trade_custom(
            conn,
            int(trade.id),
            {"scale_in_count": new_count, "scale_unit_stake": float(unit)},
        )
        conn.commit()
    trade.amount = new_amount
    trade.stake_amount = new_stake
    trade.open_rate = new_open
    trade.scale_in_count = new_count
    trade.scale_unit_stake = float(unit) if unit else None
    if ratio is not None and float(ratio) < 0:
        trade.stop_loss_ratio = float(ratio)
    return sl_price


def _forget_stop_sync(user_id: str, trade_id: int) -> None:
    """Drop the cooldown so the next pass can push the recalculated stop."""
    for key in list(_STOP_SYNC_AT):
        if len(key) >= 2 and key[0] == user_id and key[1] == trade_id:
            _STOP_SYNC_AT.pop(key, None)


def _first_entry_rate(trade: TradeRow) -> float:
    return float(trade.first_open_rate or 0) or float(trade.open_rate or 0)


def _push_trading_stop(ex: Any, trade: TradeRow, *, sl: float, tp: float) -> None:
    ex.set_trading_stop(
        pair=trade.pair,
        is_short=bool(trade.is_short),
        open_rate=float(trade.open_rate),
        leverage=float(trade.leverage or 1) or 1.0,
        stop_loss=sl if sl < 0 else None,
        take_profit=tp if tp > 0 else None,
        take_profit_rate=_first_entry_rate(trade),
    )


def _exchange_entry_price(ex: Any, trade: TradeRow) -> float | None:
    """Position average on the exchange after the add, when the API has it."""
    try:
        from exchange.user_exchange import ft_pair_to_symbol

        sym = ft_pair_to_symbol(trade.pair)
        side = "sell" if trade.is_short else "buy"
        pos = ex.positions_map().get((sym, side)) or {}
        for key in ("avgPrice", "entryPrice"):
            px = float(pos.get(key) or 0)
            if px > 0:
                return px
    except Exception:
        return None
    return None


def _move_stop_for_add(
    ex: Any,
    trade: TradeRow,
    *,
    ratio: float,
    unit: float,
    sl: float,
    tp: float,
) -> None:
    """Shift the exchange stop to the post-add average before the order fills.

    Otherwise the stop from the first entry can close the position while the
    add is in flight.
    """
    if sl >= 0:
        return
    import trading.risk_budget as risk_budget

    lev = float(trade.leverage or 1) or 1.0
    mark = risk_budget.mark_from_ratio(
        trade.open_rate, ratio, lev, is_short=bool(trade.is_short)
    )
    if mark <= 0:
        return
    add_qty = unit * lev / mark
    estimated = risk_budget.blend_open_rate(
        trade.amount,
        trade.open_rate,
        add_qty,
        mark,
        old_stake=trade.stake_amount,
        add_stake=unit,
    )
    if estimated <= 0:
        return
    try:
        ex.set_trading_stop(
            pair=trade.pair,
            is_short=bool(trade.is_short),
            open_rate=estimated,
            leverage=lev,
            stop_loss=sl,
            take_profit=tp if tp > 0 else None,
            take_profit_rate=_first_entry_rate(trade),
        )
    except Exception as exc:
        log.debug("scale-in pre-stop %s: %s", trade.pair, exc)


def try_scale_in(
    user_id: str,
    trade: TradeRow,
    *,
    db_path,
    ex: Any,
    ratio: float,
    sl: float,
    tp: float,
    scale: dict[str, Any] | None,
) -> bool:
    """Buy one more tranche when the sliding loss step is reached.

    The stop is moved to the same percent under the new average. A hard stop
    that was calculated from the previous average does not block the add.
    """
    if not scale:
        return False
    if not scale_in_due_settings(ratio, scale, trade):
        return False
    key = (str(user_id), int(trade.id))
    if key in _SCALE_IN_BUSY or key in _SCALE_IN_HALTED:
        return False
    now = time.monotonic()
    failed_at = _SCALE_IN_FAIL_AT.get(key)
    if failed_at is not None and now - failed_at < _SCALE_IN_FAIL_COOLDOWN:
        return False
    import trading.risk_budget as risk_budget

    unit = risk_budget.unit_stake(trade.stake_amount, trade.scale_in_count, trade.scale_unit_stake)
    if unit <= 0:
        return False
    _SCALE_IN_BUSY.add(key)
    filled = False
    try:
        side = "short" if trade.is_short else "long"
        _move_stop_for_add(ex, trade, ratio=ratio, unit=unit, sl=sl, tp=tp)
        res = ex.market_entry(
            pair=trade.pair,
            side=side,
            stake_usdt=unit,
            leverage=float(trade.leverage or 1) or 1.0,
            stop_loss=None,
            take_profit=None,
        )
        fill = float(res.get("price") or 0)
        qty = float(res.get("qty") or 0)
        filled = True
        if fill <= 0 or qty <= 0:
            raise RuntimeError(f"пустой fill price={fill} qty={qty}")
        repeats = int(scale["repeats"])
        blended = risk_budget.blend_open_rate(
            trade.amount,
            trade.open_rate,
            qty,
            fill,
            old_stake=trade.stake_amount,
            add_stake=unit,
        )
        average = blended
        ex_avg = _exchange_entry_price(ex, trade)
        if ex_avg and trade.open_rate > 0 and fill > 0:
            lo, hi = sorted((float(trade.open_rate), fill))
            if lo <= ex_avg <= hi and abs(ex_avg - float(trade.open_rate)) / float(trade.open_rate) > 1e-6:
                average = ex_avg
        new_stop = record_scale_in(
            db_path,
            trade,
            add_qty=qty,
            add_price=fill,
            add_stake=unit,
            sl_ratio=sl,
            open_rate_override=average,
        )
        _push_trading_stop(ex, trade, sl=sl, tp=tp)
        _forget_stop_sync(user_id, int(trade.id))
        log.info(
            "SCALE-IN user=%s #%s %s add=%s/%s stake=%.2f price=%.6f avg=%.6f sl=%s pnl=%.2f%%",
            user_id,
            trade.id,
            trade.pair,
            trade.scale_in_count,
            repeats,
            unit,
            fill,
            trade.open_rate,
            f"{new_stop:.8f}" if new_stop else "-",
            ratio * 100,
        )
        try:
            import telegram.telegram_links as tg_links

            tg_links.notify_user(
                user_id,
                (
                    f"Докупка {trade.pair} ({side}): убыток {ratio * 100:.1f}% "
                    f"→ +{unit:.2f} USDT ({trade.scale_in_count}/{repeats}), "
                    f"средняя {trade.open_rate:.6f}"
                    + (f", стоп {new_stop:.6f}" if new_stop else "")
                ),
                kind="trade_open",
            )
        except Exception:
            pass
        _SCALE_IN_FAIL_AT.pop(key, None)
        return True
    except Exception as exc:
        if filled:
            # The exchange position grew. Retrying would buy again.
            _SCALE_IN_HALTED.add(key)
            log.error(
                "SCALE-IN filled but not saved user=%s #%s %s: %s",
                user_id,
                trade.id,
                trade.pair,
                exc,
            )
        else:
            _SCALE_IN_FAIL_AT[key] = time.monotonic()
            log.error("SCALE-IN failed user=%s #%s %s: %s", user_id, trade.id, trade.pair, exc)
        return False
    finally:
        _SCALE_IN_BUSY.discard(key)


def scale_in_due_settings(ratio: float, scale: dict[str, Any], trade: TradeRow) -> bool:
    import trading.risk_budget as risk_budget

    return risk_budget.scale_in_due(
        ratio,
        float(scale.get("loss") or 0),
        int(trade.scale_in_count or 0),
        int(scale.get("repeats") or 0),
    )


def trade_opened_by_bot(trade: TradeRow) -> bool:
    """True when the executor placed this fill.

    Imported exchange positions are not bot trades, even if a later signal
    suggested a strategy name for the pair.
    """
    origin = (trade.position_origin or "").strip().lower()
    if origin == "external":
        return False
    if origin == "bot":
        return True
    if base_enter_tag(trade.enter_tag or trade.strategy).lower() == "importedposition":
        return False
    return bool(trade.opened_by_executor)


def _position_tpsl_set(pos: dict[str, Any]) -> bool:
    def live(raw: Any) -> bool:
        text = str(raw or "").strip()
        if not text or text in ("0", "0.0", "0.00"):
            return False
        try:
            return float(text) != 0.0
        except (TypeError, ValueError):
            return True

    return live(pos.get("stopLoss")) or live(pos.get("takeProfit"))


def _forget_stored_stops(db_path, trade: TradeRow) -> None:
    """Drop SL/TP stored on a position the bot did not open."""
    if (trade.position_origin or "").strip().lower() == "external" and trade.stop_loss_ratio is None:
        return
    try:
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                """
                UPDATE trades SET
                    stop_loss = NULL, stop_loss_pct = NULL,
                    initial_stop_loss = NULL, initial_stop_loss_pct = NULL
                WHERE id = ? AND is_open = 1
                """,
                (int(trade.id),),
            )
            conn.execute(
                """
                DELETE FROM trade_custom_data
                WHERE ft_trade_id = ? AND cd_key IN ('stop_loss_ratio', 'take_profit_ratio')
                """,
                (int(trade.id),),
            )
            _upsert_trade_custom(conn, int(trade.id), {"position_origin": "external"})
            conn.commit()
    except sqlite3.Error as exc:
        log.debug("forget stops #%s: %s", trade.id, exc)


def _clear_foreign_stops(
    user_id: str,
    ex: Any,
    pos_map: dict[tuple[str, str], dict[str, Any]],
    bot_keys: set[tuple[str, str]],
) -> None:
    """Remove exchange TP/SL from positions this bot did not open."""
    for (sym, side_key), pos in pos_map.items():
        if (sym, side_key) in bot_keys:
            continue
        if float(pos.get("size") or 0) <= 0:
            continue
        # Bybit reports the prices on the position. Binance keeps them as orders,
        # so a missing field still needs a cancel attempt.
        if ("stopLoss" in pos or "takeProfit" in pos) and not _position_tpsl_set(pos):
            continue
        sync_key = (str(user_id), "clear-tpsl", sym, side_key)
        now = time.monotonic()
        last = _STOP_SYNC_AT.get(sync_key)
        if last is not None and now - last < _STOP_SYNC_INTERVAL:
            continue
        _STOP_SYNC_AT[sync_key] = now
        try:
            cleared = ex.clear_trading_stop(pair=sym, is_short=side_key == "sell")
        except Exception as exc:
            log.warning("clear tp/sl user=%s %s: %s", user_id, sym, exc)
            continue
        if cleared.get("cleared"):
            log.info(
                "CLEAR TP/SL user=%s %s (position not opened by the bot)",
                user_id,
                sym,
            )


def monitor_user_exits(user_id: str, ctx: dict[str, Any]) -> None:
    get_exchange = ctx["get_exchange"]
    db_path_fn = ctx["db_path"]
    tenant_dir = ctx["tenant_dir"]
    load_json = ctx["load_json"]
    load_user_config = ctx["load_user_config"]
    archive_trade_in_db = ctx["archive_trade_in_db"]
    ft_pair_to_symbol = ctx["ft_pair_to_symbol"]
    fetch_public_klines = ctx["fetch_public_klines"]

    path = db_path_fn(user_id)
    trades = load_open_trades(path)
    if not trades:
        return
    ex = get_exchange(user_id)
    if ex is None:
        return
    time_close_test: dict[str, Any] | None = None
    time_close_main: dict[str, Any] | None = None
    time_close_test_loaded = False
    time_close_main_loaded = False
    scale_in_test: dict[str, Any] | None = None
    scale_in_main: dict[str, Any] | None = None
    scale_in_test_loaded = False
    scale_in_main_loaded = False
    try:
        pos_map = ex.positions_map()
    except Exception as exc:
        log.warning("positions user=%s: %s", user_id, exc)
        return

    bot_keys: set[tuple[str, str]] = set()
    for trade in trades:
        sym = ft_pair_to_symbol(trade.pair)
        side_key = "sell" if trade.is_short else "buy"
        pos = pos_map.get((sym, side_key))
        try:
            mark = ex.last_price(sym)
        except Exception:
            mark = trade.open_rate
        ratio = profit_ratio(trade, mark)
        entry_ratio = entry_profit_ratio(trade, mark)
        abs_pnl = ratio * (trade.stake_amount or 0)
        update_mark_pnl(path, trade.id, ratio, abs_pnl, mark=float(mark) if mark else None)

        if not pos or float(pos.get("size") or 0) <= 0:
            close_rate = mark
            try:
                recent = getattr(ex, "recent_closed_pnls", None)
                rows = list(recent(sym) or []) if callable(recent) else []
                if not rows:
                    closed = ex.latest_closed_pnl(sym)
                    if closed:
                        rows = [closed]
                exit_px = exit_price_after_open(rows, trade.open_date)
                if exit_px:
                    close_rate = exit_px
            except Exception as exc:
                log.debug("closed-pnl user=%s %s: %s", user_id, trade.pair, exc)
            final_ratio = profit_ratio(trade, close_rate)
            profit_abs = final_ratio * (trade.stake_amount or 0)
            archive_trade_in_db(
                path,
                trade.id,
                close_rate=close_rate,
                profit_abs=profit_abs,
                exit_reason="exchange_flat",
                tenant_id=user_id,
            )
            log.info("ARCHIVE user=%s #%s %s (flat on exchange)", user_id, trade.id, trade.pair)
            try:
                import telegram.telegram_links as tg_links

                stake_f = float(trade.stake_amount or 0) or None
                fee_info = tg_links.pnl_with_fees(
                    profit_abs,
                    amount=float(trade.amount or 0) or None,
                    open_rate=float(trade.open_rate or 0) or None,
                    close_rate=close_rate,
                    stake_amount=stake_f,
                    leverage=float(trade.leverage or 1) or None,
                    profit_pct=final_ratio * 100,
                )
                tg_links.notify_user(
                    user_id,
                    tg_links.format_exit_ru(
                        pair=trade.pair,
                        strategy=base_enter_tag(trade.enter_tag or trade.strategy),
                        reason="exchange_flat",
                        pnl_pct=final_ratio * 100,
                        pnl_usdt=profit_abs,
                        stake=stake_f,
                        is_short=bool(trade.is_short),
                        close_rate=close_rate,
                        amount=float(trade.amount or 0) or None,
                        open_rate=float(trade.open_rate or 0) or None,
                        leverage=float(trade.leverage or 1) or None,
                    ),
                    kind="trade_close",
                    pnl_pct=fee_info["net_pct"],
                )
            except Exception:
                pass
            continue

        bot_trade = trade_opened_by_bot(trade)
        if bot_trade:
            bot_keys.add((sym, side_key))
        else:
            _forget_stored_stops(path, trade)

        tag = base_enter_tag(trade.enter_tag or trade.strategy)
        if (
            tag in PA_TAGS
            and trade.stop_loss_ratio is not None
            and trade.take_profit_ratio is not None
        ):
            sl = float(trade.stop_loss_ratio)
            tp = abs(float(trade.take_profit_ratio))
        else:
            sl, tp = risk_thresholds(
                user_id, tag, tenant_dir=tenant_dir, load_json=load_json, load_user_config=load_user_config
            )
        # Exchange SL/TP only for fills the executor opened. A position that was
        # already on the exchange keeps neither, including the soft exit.
        if bot_trade:
            try:
                from exchange.user_exchange import UserBybitExchange

                ex_sl = str(pos.get("stopLoss") or "").strip()
                ex_tp = str(pos.get("takeProfit") or "").strip()
                open_rate = float(trade.open_rate or 0)
                lev = float(trade.leverage or 1) or 1.0
                expect_sl = UserBybitExchange.stake_risk_to_price_move(sl, lev) if sl < 0 else 0.0
                expect_tp = UserBybitExchange.stake_risk_to_price_move(tp, lev) if tp > 0 else 0.0
                tp_anchor = _first_entry_rate(trade) or open_rate
                need_sl = _price_move_off(ex_sl, open_rate, expect_sl)
                need_tp = _price_move_off(ex_tp, tp_anchor, expect_tp)
                if need_sl or need_tp:
                    sync_key = (
                        user_id,
                        int(trade.id),
                        round(float(sl), 6),
                        round(float(tp), 6),
                        round(float(open_rate), 8),
                        round(float(tp_anchor), 8),
                    )
                    now = time.monotonic()
                    last = _STOP_SYNC_AT.get(sync_key)
                    if last is not None and now - last < _STOP_SYNC_INTERVAL:
                        need_sl = False
                        need_tp = False
                    else:
                        _STOP_SYNC_AT[sync_key] = now
                if need_sl or need_tp:
                    anchored = ex.set_trading_stop(
                        pair=trade.pair,
                        is_short=bool(trade.is_short),
                        open_rate=open_rate,
                        leverage=lev,
                        stop_loss=sl if sl < 0 else None,
                        take_profit=tp if tp > 0 else None,
                        take_profit_rate=tp_anchor,
                    )
                    log.info(
                        "EXCHANGE TP/SL user=%s #%s %s sl=%s tp=%s",
                        user_id,
                        trade.id,
                        trade.pair,
                        anchored.get("stopLoss"),
                        anchored.get("takeProfit"),
                    )
            except Exception as exc:
                log.debug("set_trading_stop user=%s %s: %s", user_id, trade.pair, exc)

        exit_reason: str | None = None
        # Take-profit stays on the first fill. A hit closes the whole position,
        # including every later add. The exchange order is also close-all.
        if bot_trade and tp > 0 and entry_ratio >= tp:
            exit_reason = "roi_take_profit"
        elif bot_trade and sl < 0 and ratio <= sl:
            # The old stop is from the previous average. Buy the next tranche
            # first, then the same SL% is applied to the new average.
            scale_in = _scale_for_tag(user_id, tag, tenant_dir=tenant_dir, load_json=load_json)
            if (
                scale_in
                and scale_in_due_settings(ratio, scale_in, trade)
                and try_scale_in(
                    user_id,
                    trade,
                    db_path=path,
                    ex=ex,
                    ratio=ratio,
                    sl=sl,
                    tp=tp,
                    scale=scale_in,
                )
            ):
                continue
            exit_reason = "stop_loss"

        if not exit_reason and tag not in PA_TAGS:
            is_test = _is_test_panel_tag(user_id, tag, tenant_dir=tenant_dir, load_json=load_json)
            if tag == "KolyShort":
                time_close = _koly_time_close_settings(user_id)
            elif is_test:
                if not time_close_test_loaded:
                    time_close_test = _test_time_close_settings(user_id)
                    time_close_test_loaded = True
                time_close = time_close_test
            else:
                if not time_close_main_loaded:
                    time_close_main = _strategy_time_close_settings(user_id)
                    time_close_main_loaded = True
                time_close = time_close_main
            # Price arithmetic can make equal profit/loss thresholds differ by a rounding bit.
            # Each open trade is checked on its own clock (open_date + minutes).
            # After that deadline the leg stays armed: a later pass still closes
            # the trade once profit or loss crosses the threshold.
            if time_close:
                age = _trade_age_minutes(trade.open_date)
                if age is not None:
                    profit_leg = time_close.get("profit")
                    loss_leg = time_close.get("loss")
                    if (
                        profit_leg
                        and entry_ratio > profit_leg["tp"]
                        and not math.isclose(entry_ratio, profit_leg["tp"], rel_tol=1e-12)
                        and time_close_window_open(age, profit_leg["minutes"])
                    ):
                        exit_reason = "time_exit"
                    elif (
                        loss_leg
                        and ratio < -loss_leg["tp"]
                        and not math.isclose(ratio, -loss_leg["tp"], rel_tol=1e-12)
                        and time_close_window_open(age, loss_leg["minutes"])
                    ):
                        exit_reason = "time_exit_loss"

        if not exit_reason and tag not in PA_TAGS and tag != "KolyShort":
            try:
                rows = fetch_exit_klines(ex, sym, fetch_public_klines)
                df = klines_to_df(rows)
                if df is not None and not df.empty:
                    custom = try_strategy_exit(tag, df, trade, mark)
                    if custom:
                        exit_reason = str(custom)
            except Exception as exc:
                log.debug("klines exit user=%s %s: %s", user_id, trade.pair, exc)

        if bot_trade and not exit_reason and tag not in PA_TAGS and tag != "KolyShort":
            is_test_scale = _is_test_panel_tag(
                user_id, tag, tenant_dir=tenant_dir, load_json=load_json
            )
            if is_test_scale:
                if not scale_in_test_loaded:
                    scale_in_test = _panel_scale_in(user_id, test=True)
                    scale_in_test_loaded = True
                scale_in = scale_in_test
            else:
                if not scale_in_main_loaded:
                    scale_in_main = _panel_scale_in(user_id, test=False)
                    scale_in_main_loaded = True
                scale_in = scale_in_main
            if try_scale_in(
                user_id,
                trade,
                db_path=path,
                ex=ex,
                ratio=ratio,
                sl=sl,
                tp=tp,
                scale=scale_in,
            ):
                continue

        if not exit_reason:
            continue

        try:
            res = ex.market_close(pair=trade.pair, is_short=trade.is_short)
            close_rate = float(res.get("price") or mark)
            if res.get("closed"):
                # Gross price PnL; UI applies fixed Bybit fee % for «С комиссией».
                final_ratio = profit_ratio(trade, close_rate)
                pnl_abs = final_ratio * (trade.stake_amount or 0)
                archive_trade_in_db(
                    path,
                    trade.id,
                    close_rate=close_rate,
                    profit_abs=pnl_abs,
                    exit_reason=exit_reason,
                    tenant_id=user_id,
                )
                log.info(
                    "EXIT user=%s #%s %s reason=%s pnl=%.2f%% abs=%.4f",
                    user_id,
                    trade.id,
                    trade.pair,
                    exit_reason,
                    final_ratio * 100,
                    pnl_abs,
                )
                try:
                    import telegram.telegram_links as tg_links

                    stake_f = float(trade.stake_amount or 0) or None
                    fee_info = tg_links.pnl_with_fees(
                        pnl_abs,
                        amount=float(trade.amount or 0) or None,
                        open_rate=float(trade.open_rate or 0) or None,
                        close_rate=close_rate,
                        stake_amount=stake_f,
                        leverage=float(trade.leverage or 1) or None,
                        profit_pct=final_ratio * 100,
                    )
                    tg_links.notify_user(
                        user_id,
                        tg_links.format_exit_ru(
                            pair=trade.pair,
                            strategy=tag,
                            reason=exit_reason,
                            pnl_pct=final_ratio * 100,
                            pnl_usdt=pnl_abs,
                            stake=stake_f,
                            is_short=bool(trade.is_short),
                            close_rate=close_rate,
                            amount=float(trade.amount or 0) or None,
                            open_rate=float(trade.open_rate or 0) or None,
                            leverage=float(trade.leverage or 1) or None,
                        ),
                        kind="trade_close",
                        pnl_pct=fee_info["net_pct"],
                    )
                except Exception:
                    pass
        except Exception as exc:
            log.error("close failed user=%s #%s: %s", user_id, trade.id, exc)

    _clear_foreign_stops(user_id, ex, pos_map, bot_keys)


def monitor_all_users(ctx: dict[str, Any]) -> None:
    import tenants.tenant_manager as tm

    users = context_ids_with_open_trades(
        tm.load_users(),
        count_open=ctx["count_open_trades"],
        expand_contexts=tm.iter_user_contexts,
    )
    for uid in users:
        try:
            monitor_user_exits(uid, ctx)
        except Exception as exc:
            log.exception("exit monitor user=%s: %s", uid, exc)
