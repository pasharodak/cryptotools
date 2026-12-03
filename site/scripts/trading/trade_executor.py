#!/usr/bin/env python3
"""Execute shared signal-engine entries per user Bybit keys."""
from __future__ import annotations
import sys
from pathlib import Path as _BootstrapPath

_scripts_root = _BootstrapPath(__file__).resolve().parents[1]
if str(_scripts_root) not in sys.path:
    sys.path.insert(0, str(_scripts_root))

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import signal
import sqlite3
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

BASE = Path(os.environ.get("CT_BASE", "/home/cryptotools/app"))
SCRIPTS = BASE / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(BASE / "user_data") not in sys.path:
    sys.path.insert(0, str(BASE / "user_data"))

import trading.signal_bus as signal_bus  # noqa: E402
import tenants.tenant_manager as tm  # noqa: E402
import trading.trade_exit_monitor as trade_exit_monitor  # noqa: E402
import control.user_trading as user_trading  # noqa: E402
import trading.pair_entry_guard as pair_entry_guard  # noqa: E402
import trading.entry_constraints as entry_constraints  # noqa: E402
import trading.entry_policy as entry_policy  # noqa: E402
from trading.reconcile_positions import archive_trade_in_db  # noqa: E402
from exchange.user_exchange import (  # noqa: E402
    UserBybitExchange,
    UserBinanceExchange,
    fetch_public_klines,
    ft_pair_to_symbol,
    make_user_exchange,
)

try:
    from ml.gate import allow_trade_entry, get_live_ml_gate  # noqa: E402
except ImportError:
    allow_trade_entry = None  # type: ignore
    get_live_ml_gate = None  # type: ignore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s UTC - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
# Windows redirected stdout/stderr often uses a legacy codepage; force UTF-8 for Cyrillic logs.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
# Dedicated UTF-8 file (Start-Process redirects often corrupt Cyrillic).
try:
    _log_dir = BASE / "user_data" / "logs"
    _log_dir.mkdir(parents=True, exist_ok=True)
    _fh = RotatingFileHandler(
        _log_dir / "trade-executor.log", maxBytes=50 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    _fh.setFormatter(
        logging.Formatter("%(asctime)s UTC - %(levelname)s - %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    logging.getLogger().addHandler(_fh)
except Exception:
    pass
log = logging.getLogger("trade_executor")

_running = True
_processed: set[str] = set()
_exchanges: dict[str, UserBybitExchange | UserBinanceExchange] = {}
_ohlcv_cache: dict[str, tuple[float, Any]] = {}
_pair_entry_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
# (monotonic_ts, category) — for STATUS “why no trades” summary in UI logs
_recent_skip_cats: deque[tuple[float, str]] = deque(maxlen=400)
_recent_entry_ok = 0
OHLCV_CACHE_TTL = 60.0
MAX_EVENTS_PER_LOOP = 80
EXIT_INTERVAL_SEC = float(os.environ.get("CT_EXIT_INTERVAL_SEC", "30"))
HEARTBEAT_PATH = BASE / "user_data" / "logs" / "trade-executor.heartbeat"


def _skip_category(reason: str) -> str:
    r = (reason or "").lower()
    if "ml gate" in r:
        return "ML gate"
    if "whitelist" in r:
        return "whitelist"
    if "биржа" in r and "выключена" in r:
        return "trade_on"
    if "выключена" in r or "enabled" in r:
        return "strategy off"
    if "лимит" in r or "max_open" in r:
        return "лимит сделок"
    if "уже есть" in r or "позици" in r:
        return "уже в позиции"
    if "api" in r or "ключ" in r or "readOnly" in r or "permission" in r:
        return "API/ключ"
    if "stoploss" in r or "order fail" in r:
        return "биржа/ордер"
    return "другое"


def _is_quiet_trade_on_skip(reason: str) -> bool:
    """Exchange not selected for this panel — expected; don't spam SKIP lines."""
    return entry_policy.is_quiet_skip(reason)


def _record_skip(reason: str) -> None:
    _recent_skip_cats.append((time.monotonic(), _skip_category(reason)))


def _skip_summary(window_sec: float = 300.0) -> str:
    now = time.monotonic()
    counts = Counter(cat for ts, cat in _recent_skip_cats if now - ts <= window_sec)
    if not counts:
        return "за 5м отказов нет (мало сигналов или все прошли gate)"
    parts = [f"{cat}×{n}" for cat, n in counts.most_common(6)]
    return "за 5м отказы: " + ", ".join(parts)


def _touch_heartbeat() -> None:
    try:
        HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
        HEARTBEAT_PATH.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def _stop(*_args: object) -> None:
    global _running
    _running = False


if threading.current_thread() is threading.main_thread():
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)


def tenant_dir(user_id: str) -> Path:
    if user_id == "admin":
        return BASE / "user_data"
    return tm.tenant_user_data(user_id)


def load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def load_user_config(user_id: str) -> dict[str, Any]:
    return load_json(tenant_dir(user_id) / "config_strategy.json", {})


def _positive_stake(value: Any) -> float | None:
    try:
        stake = float(value)
    except (TypeError, ValueError):
        return None
    if stake > 0:
        return stake
    return None


def _strategy_stake(user_id: str, tag: str, cfg: dict[str, Any]) -> float:
    """Stake for a strategy order.

    1h entries use the 1h stake. Test-panel tags use the test-block stake.
    Everything else uses the main strategy stake from the login's bot_limits,
    then the context config.
    """
    base = trade_exit_monitor.base_enter_tag(tag)
    try:
        from control.htf1h_catalog import HTF1H_IDS
    except Exception:
        HTF1H_IDS = frozenset()
    try:
        import control.user_prefs as up
    except Exception:
        up = None  # type: ignore
    if base in HTF1H_IDS and up is not None:
        try:
            blob = up.load_bot_limits_payload(user_id)
            raw = blob.get("htf_stake_amount") if isinstance(blob, dict) else None
            htf = _positive_stake(raw)
            if htf is not None:
                return htf
        except Exception:
            pass
    is_test = False
    if up is not None:
        try:
            test_ids = load_test_strategy_ids(user_id)
            is_test = base in test_ids or tag in test_ids
        except Exception:
            is_test = False
    if is_test and up is not None:
        try:
            test_stake = _positive_stake(up.load_test_settings(user_id).get("stake_amount"))
            if test_stake is not None:
                return test_stake
        except Exception:
            pass
    if up is not None:
        try:
            blob = up.load_bot_limits_payload(user_id)
            stakes = blob.get("stake_amount") if isinstance(blob, dict) else None
            if isinstance(stakes, dict):
                main = _positive_stake(stakes.get("strategy"))
                if main is not None:
                    return main
        except Exception:
            pass
    try:
        return float(cfg.get("stake_amount") or 5)
    except (TypeError, ValueError):
        return 5.0


def load_enabled(user_id: str) -> dict[str, bool]:
    try:
        import control.user_prefs as up

        payload = up.load_enabled_payload(user_id)
        enabled = payload.get("enabled") if isinstance(payload, dict) else {}
        if not isinstance(enabled, dict):
            return {}
        return {str(k): bool(v) for k, v in enabled.items()}
    except Exception:
        data = load_json(tenant_dir(user_id) / "enabled_strategies.json", {})
        enabled = data.get("enabled") if isinstance(data, dict) else {}
        if not isinstance(enabled, dict):
            return {}
        return {str(k): bool(v) for k, v in enabled.items()}


def load_inverted(user_id: str) -> dict[str, bool]:
    """Per-user long↔short invert flags (UI «Инвертировать»)."""
    try:
        import control.user_prefs as up

        payload = up.load_enabled_payload(user_id)
        inverted = payload.get("inverted") if isinstance(payload, dict) else {}
        if not isinstance(inverted, dict):
            return {}
        return {str(k): bool(v) for k, v in inverted.items()}
    except Exception:
        data = load_json(tenant_dir(user_id) / "enabled_strategies.json", {})
        inverted = data.get("inverted") if isinstance(data, dict) else {}
        if not isinstance(inverted, dict):
            return {}
        return {str(k): bool(v) for k, v in inverted.items()}


def _strategy_base_id(sid: str) -> str:
    raw = str(sid or "")
    while True:
        low = raw.lower()
        if low.endswith(":hedge"):
            raw = raw[: -len(":hedge")]
        elif low.endswith(":inv"):
            raw = raw[: -len(":inv")]
        else:
            return raw


def _normalize_signal_side(side: str) -> str:
    raw = str(side or "long").strip().lower()
    if raw in {"short", "sell"}:
        return "short"
    return "long"


def _flip_side(side: str) -> str:
    return "short" if _normalize_signal_side(side) == "long" else "long"


def _tag_has_suffix(tag: str, suffix: str) -> bool:
    t = str(tag or "").lower()
    s = str(suffix or "").lower()
    return bool(s) and s in t


def apply_user_strategy_invert(user_id: str, ev: dict[str, Any]) -> dict[str, Any]:
    """Copy of strategy entry signal with this user's invert preference applied.

    Shared signal-engine publishes the natural strategy side (no global invert).
    Older feeds may still carry ``:inv`` from the previous shared-router behavior —
    those are normalized back to the natural side before the user flag is applied.
    """
    bot = str(ev.get("bot") or "strategy")
    if bot != "strategy":
        return ev
    out = dict(ev)
    raw_sid = str(out.get("strategy_id") or "")
    raw_tag = str(out.get("entry_tag") or raw_sid)
    base = _strategy_base_id(raw_sid) or _strategy_base_id(raw_tag)
    if not base:
        return out
    signal_was_inv = _tag_has_suffix(raw_tag, ":inv") or _tag_has_suffix(raw_sid, ":inv")
    has_hedge = _tag_has_suffix(raw_tag, ":hedge") or _tag_has_suffix(raw_sid, ":hedge")
    side = _normalize_signal_side(out.get("side"))
    natural_side = _flip_side(side) if signal_was_inv else side
    want_inv = bool(load_inverted(user_id).get(base, False))
    final_side = _flip_side(natural_side) if want_inv else natural_side
    tag = f"{base}:inv" if want_inv else base
    if has_hedge:
        tag = f"{tag}:hedge"
    out["side"] = final_side
    out["strategy_id"] = base
    out["entry_tag"] = tag
    return out


def _normalize_allowed_side(value: Any) -> str:
    raw = str(value or "both").strip().lower()
    if raw in {"long", "buy"}:
        return "long"
    if raw in {"short", "sell"}:
        return "short"
    return "both"


def entry_side_skip(allowed: str, signal_side: str, strategy_id: str) -> str | None:
    """None when the published side is allowed. Filter is after invert."""
    want = _normalize_allowed_side(allowed)
    got = _normalize_signal_side(signal_side)
    if want in {"long", "short"} and got != want:
        label = "лонг" if want == "long" else "шорт"
        got_label = "шорт" if got == "short" else "лонг"
        name = strategy_id or "стратегия"
        return f"{name}: направление {got_label} выключено (только {label})"
    return None


def load_entry_sides(user_id: str) -> dict[str, str]:
    try:
        import control.user_prefs as up

        data = up.load_enabled_payload(user_id)
    except Exception:
        data = load_json(tenant_dir(user_id) / "enabled_strategies.json", {})
    raw = data.get("entry_sides") if isinstance(data, dict) else {}
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            side = _normalize_allowed_side(value)
            if side != "both":
                out[str(key)] = side
    return out


def load_ml_confidence(user_id: str) -> dict[str, float]:
    try:
        import control.user_prefs as up

        data = up.load_enabled_payload(user_id)
    except Exception:
        data = load_json(tenant_dir(user_id) / "enabled_strategies.json", {})
    raw = data.get("ml_confidence") if isinstance(data, dict) else {}
    out: dict[str, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                out[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
    return out


def load_test_settings(user_id: str) -> dict[str, Any]:
    try:
        import control.user_prefs as up

        return up.load_test_settings(user_id)
    except Exception:
        return load_json(tenant_dir(user_id) / "test_strategy_settings.json", {})


def load_test_strategy_ids(user_id: str) -> set[str]:
    """Test-panel strategy ids from shared placement (parent login), not in main/hidden."""
    owner = tm.parent_user_id_of_context(user_id)
    try:
        import control.user_prefs as up

        placement = up.load_placement(owner)
        # Enabled map is per trading context; union with parent for catalog breadth.
        payload = up.load_enabled_payload(user_id)
        catalog = set((payload.get("enabled") or {}).keys())
        if not catalog:
            catalog = set(load_enabled(user_id).keys())
        try:
            parent_payload = up.load_enabled_payload(owner)
            catalog |= set((parent_payload.get("enabled") or {}).keys())
        except Exception:
            pass
        strat_dir = Path(__file__).resolve().parents[2] / "user_data" / "strategies"
        if strat_dir.is_dir():
            for p in strat_dir.glob("*Strategy.py"):
                catalog.add(p.stem)
        return set(entry_constraints.test_ids(catalog, placement))
    except Exception:
        path = tenant_dir(owner) / "strategy_ui_placement.json"
        data = load_json(path, {})
        fallback = set(load_enabled(user_id).keys())
        placement_doc = data if isinstance(data, dict) else {}
        return set(entry_constraints.test_ids(fallback, placement_doc))


def load_limits(user_id: str) -> dict[str, int]:
    """Slot caps from SQLite user_settings.bot_limits (never live show_config).

    Main and test pools are separate: test_max must NOT inflate the main
    strategy ceiling (that previously made UI/executor show open=N/100 while
    bot_limits.strategy was 1).
    """
    max_open = 0
    per = 0
    try:
        import control.user_prefs as up

        bl = up.load_bot_limits_payload(user_id)
        trades = bl.get("max_open_trades") if isinstance(bl, dict) else {}
        if isinstance(trades, dict) and trades.get("strategy") is not None:
            max_open = int(trades["strategy"])
        per_blob = up.load_max_per_strategy(user_id)
        per = max(0, int(per_blob.get("value") or 0))
        if isinstance(bl, dict) and bl.get("max_open_trades_per_strategy") is not None:
            try:
                per = max(0, int(bl["max_open_trades_per_strategy"]))
            except (TypeError, ValueError):
                pass
    except Exception:
        cfg = load_user_config(user_id)
        max_open = int(cfg.get("max_open_trades") or 0)
        per_path = tenant_dir(user_id) / "max_open_trades_per_strategy.json"
        per = 0
        data = load_json(per_path, {})
        if isinstance(data, dict):
            try:
                per = max(0, int(data.get("value") or 0))
            except (TypeError, ValueError):
                per = 0
    test = load_test_settings(user_id)
    try:
        test_max = max(0, int(test.get("max_open_trades") or 0))
    except (TypeError, ValueError):
        test_max = 0
    try:
        test_per = max(0, int(test.get("max_open_trades_per_strategy") or 0))
    except (TypeError, ValueError):
        test_per = 0
    return {
        "max_open_trades": max_open,
        "max_per_strategy": per,
        "test_max_open_trades": test_max,
        "test_max_per_strategy": test_per,
    }


# AdxMomentum shorts underperform live — allow long only (main + test tags).
ADX_LONG_ONLY_TAGS = frozenset({"AdxMomentumStrategy", "AdxMomentumTestStrategy"})


def db_path(user_id: str) -> Path:
    cfg = load_user_config(user_id)
    raw = str(cfg.get("db_url") or "sqlite:///tradesv3-strategy.sqlite")
    rel = raw.replace("sqlite:///", "").lstrip("/")
    path = Path(rel)
    if path.is_absolute():
        return path
    # Prefer user_data/<name> for bare filenames (local Windows cwd quirks).
    name = Path(rel).name
    ud = tenant_dir(user_id) / name
    legacy = BASE / rel
    if ud.is_file():
        return ud
    if legacy.is_file():
        return legacy
    return ud


def ensure_trades_db(user_id: str, *, path: Path | None = None) -> Path:
    """Create admin/tenant trades DB with ctengine-compatible schema if missing."""
    path = path or db_path(user_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    created = not path.is_file()
    schema_trades = """
    CREATE TABLE IF NOT EXISTS trades (
        id INTEGER NOT NULL PRIMARY KEY,
        exchange VARCHAR(25) NOT NULL,
        pair VARCHAR(25) NOT NULL,
        base_currency VARCHAR(25),
        stake_currency VARCHAR(25),
        is_open BOOLEAN NOT NULL,
        fee_open FLOAT NOT NULL,
        fee_open_cost FLOAT,
        fee_open_currency VARCHAR(25),
        fee_close FLOAT NOT NULL,
        fee_close_cost FLOAT,
        fee_close_currency VARCHAR(25),
        open_rate FLOAT NOT NULL,
        open_rate_requested FLOAT,
        open_trade_value FLOAT,
        close_rate FLOAT,
        close_rate_requested FLOAT,
        realized_profit FLOAT,
        close_profit FLOAT,
        close_profit_abs FLOAT,
        stake_amount FLOAT NOT NULL,
        max_stake_amount FLOAT,
        amount FLOAT NOT NULL,
        amount_requested FLOAT,
        open_date DATETIME NOT NULL,
        close_date DATETIME,
        stop_loss FLOAT,
        stop_loss_pct FLOAT,
        initial_stop_loss FLOAT,
        initial_stop_loss_pct FLOAT,
        is_stop_loss_trailing BOOLEAN NOT NULL,
        max_rate FLOAT,
        min_rate FLOAT,
        exit_reason VARCHAR(255),
        exit_order_status VARCHAR(100),
        strategy VARCHAR(100),
        enter_tag VARCHAR(255),
        timeframe INTEGER,
        trading_mode VARCHAR(7),
        amount_precision FLOAT,
        price_precision FLOAT,
        precision_mode INTEGER,
        precision_mode_price INTEGER,
        contract_size FLOAT,
        leverage FLOAT,
        is_short BOOLEAN NOT NULL,
        liquidation_price FLOAT,
        interest_rate FLOAT NOT NULL,
        funding_fees FLOAT,
        funding_fee_running FLOAT,
        record_version INTEGER NOT NULL
    )
    """
    schema_custom = """
    CREATE TABLE IF NOT EXISTS trade_custom_data (
        id INTEGER NOT NULL PRIMARY KEY,
        ft_trade_id INTEGER NOT NULL,
        cd_key VARCHAR(255) NOT NULL,
        cd_type VARCHAR(25) NOT NULL,
        cd_value TEXT NOT NULL,
        created_at DATETIME NOT NULL,
        updated_at DATETIME,
        UNIQUE (ft_trade_id, cd_key)
    )
    """
    schema_orders = """
    CREATE TABLE IF NOT EXISTS orders (
        id INTEGER NOT NULL PRIMARY KEY,
        ft_trade_id INTEGER NOT NULL,
        ft_order_side VARCHAR(25) NOT NULL,
        ft_pair VARCHAR(25) NOT NULL,
        ft_is_open BOOLEAN NOT NULL DEFAULT 1,
        ft_amount FLOAT NOT NULL,
        ft_price FLOAT NOT NULL,
        ft_cancel_reason VARCHAR(255),
        order_id VARCHAR(255) NOT NULL,
        status VARCHAR(255),
        symbol VARCHAR(25),
        order_type VARCHAR(50),
        side VARCHAR(25),
        price FLOAT,
        average FLOAT,
        amount FLOAT,
        filled FLOAT,
        remaining FLOAT,
        cost FLOAT,
        stop_price FLOAT,
        order_date DATETIME,
        order_filled_date DATETIME,
        order_update_date DATETIME,
        funding_fee FLOAT,
        ft_fee_base FLOAT,
        ft_order_tag VARCHAR(255)
    )
    """
    with sqlite3.connect(path) as conn:
        conn.execute(schema_trades)
        conn.execute(schema_custom)
        conn.execute(schema_orders)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_trade_custom_data_ft_trade_id "
            "ON trade_custom_data (ft_trade_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_orders_ft_trade_id ON orders (ft_trade_id)"
        )
        conn.commit()
    if created:
        log.info("created trades DB %s", path)
    return path


def spot_db_path(user_id: str) -> Path:
    return tenant_dir(user_id) / "tradesv3-spot.sqlite"


def ensure_spot_db(user_id: str) -> Path:
    return ensure_trades_db(user_id, path=spot_db_path(user_id))


def get_exchange(user_id: str) -> UserBybitExchange | UserBinanceExchange | None:
    if user_id in _exchanges:
        return _exchanges[user_id]
    key = ""
    secret = ""
    demo_trading = False
    exchange_id = tm.context_exchange(user_id) if user_id != "admin" else "bybit"
    if user_id == "admin":
        blob = tm._load_secrets_blob("admin")
        key = str(blob.get("bybit_api_key") or "").strip()
        secret = str(blob.get("bybit_api_secret") or "").strip()
        demo_trading = bool(tm._as_bool(blob.get("bybit_demo_trading")))
        exchange_id = str(blob.get("exchange") or "bybit")
        if not key or not secret:
            key, secret, demo_trading = tm._admin_env_credentials()
            exchange_id = "bybit"
    else:
        sec = tm.load_user_secrets(user_id)
        if sec:
            key = str(sec.get("bybit_api_key") or sec.get("api_key") or "").strip()
            secret = str(sec.get("bybit_api_secret") or sec.get("api_secret") or "").strip()
            demo_trading = tm._as_bool(sec.get("bybit_demo_trading")) or tm.is_demo_context_id(
                user_id
            )
            exchange_id = str(sec.get("exchange") or tm.context_exchange(user_id))
        if not key or not secret:
            env_path = tenant_dir(user_id) / ".env"
            if env_path.is_file():
                for line in env_path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k in ("BYBIT_API_KEY", "BINANCE_API_KEY", "CTENGINE__EXCHANGE__KEY") and not key:
                        key = v
                    elif (
                        k in ("BYBIT_API_SECRET", "BINANCE_API_SECRET", "CTENGINE__EXCHANGE__SECRET")
                        and not secret
                    ):
                        secret = v
                    elif k in (
                        "BYBIT_DEMO_TRADING",
                        "CTENGINE__EXCHANGE__DEMO_TRADING",
                        "BINANCE_DEMO_TRADING",
                    ):
                        demo_trading = v.lower() in ("1", "true", "t", "yes", "y", "on")
                    elif k == "CT_EXCHANGE":
                        exchange_id = v.lower() or exchange_id
        if not exchange_id:
            exchange_id = tm.context_exchange(user_id)
    if not key or not secret:
        return None
    try:
        ex = make_user_exchange(
            exchange_id, key, secret, demo_trading=demo_trading
        )
        try:
            skew = ex.sync_time()
            log.info(
                "%s time sync user=%s demo=%s skew_ms=%s base=%s",
                exchange_id,
                user_id,
                demo_trading,
                skew,
                ex.api_base,
            )
        except Exception as exc:
            log.warning("%s time sync failed user=%s: %s", exchange_id, user_id, exc)
    except ValueError:
        return None
    _exchanges[user_id] = ex
    return ex


def balance_cap_skip_reason(user_id: str, stake: float, *, test: bool) -> str | None:
    """Block a new entry when this panel's allocated sum, including add reserves, is full."""
    import trading.risk_budget as risk_budget

    try:
        budget = risk_budget.load_panel_budget(user_id, test=test)
    except Exception:
        return None
    cap = budget.get("balance_cap") if isinstance(budget, dict) else None
    scale = budget.get("scale_in") if isinstance(budget, dict) else None
    if not isinstance(cap, dict) or not cap.get("enabled"):
        return None
    if not isinstance(scale, dict):
        scale = {"enabled": False, "repeats": 0}
    try:
        open_commit = _panel_open_commitment(user_id, test=test, scale=scale)
    except Exception as exc:
        return f"не удалось проверить ограничение по балансу: {exc}"
    new_commit = risk_budget.entry_commitment(
        stake,
        enabled=bool(scale.get("enabled")),
        repeats=int(scale.get("repeats") or 0),
    )
    return risk_budget.entry_block_reason(
        open_commitment=open_commit,
        new_commitment=new_commit,
        cap_amount=float(cap.get("amount") or 0),
        reserve=bool(scale.get("enabled")),
    )


def _panel_open_commitment(user_id: str, *, test: bool, scale: dict[str, Any]) -> float:
    import trading.risk_budget as risk_budget

    test_ids = load_test_strategy_ids(user_id)
    path = db_path(user_id)
    if not path.is_file():
        return 0.0
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        rows = list(
            conn.execute(
                "SELECT id, enter_tag, strategy, stake_amount FROM trades WHERE is_open=1"
            )
        )
        custom: dict[int, dict[str, Any]] = {}
        try:
            for item in conn.execute(
                """
                SELECT ft_trade_id, cd_key, cd_value FROM trade_custom_data
                WHERE cd_key IN ('scale_in_count', 'scale_unit_stake')
                """
            ):
                custom.setdefault(int(item["ft_trade_id"]), {})[str(item["cd_key"])] = item["cd_value"]
        except sqlite3.Error:
            custom = {}
    enabled = bool(scale.get("enabled"))
    repeats = int(scale.get("repeats") or 0)
    total = 0.0
    for row in rows:
        tag = trade_exit_monitor.base_enter_tag(str(row["enter_tag"] or row["strategy"] or ""))
        if (tag in test_ids) != test:
            continue
        meta = custom.get(int(row["id"]), {})
        try:
            adds = int(float(meta.get("scale_in_count") or 0))
        except (TypeError, ValueError):
            adds = 0
        unit: float | None = None
        if meta.get("scale_unit_stake") not in (None, ""):
            try:
                unit = float(meta["scale_unit_stake"])
            except (TypeError, ValueError):
                unit = None
        total += risk_budget.trade_commitment(
            stake_amount=float(row["stake_amount"] or 0),
            adds_done=adds,
            stored_unit=unit,
            repeats=repeats,
            enabled=enabled,
        )
    return total


def count_open_by_panel(user_id: str, *, test: bool) -> int:
    """Count open trades in main vs test panel (by enter_tag / strategy id)."""
    test_ids = load_test_strategy_ids(user_id)
    path = db_path(user_id)
    if not path.is_file():
        return 0
    try:
        with sqlite3.connect(path) as conn:
            rows = conn.execute(
                "SELECT enter_tag, strategy FROM trades WHERE is_open=1"
            ).fetchall()
    except sqlite3.Error:
        return 0
    n = 0
    for enter_tag, strategy in rows:
        tag = trade_exit_monitor.base_enter_tag(str(enter_tag or strategy or ""))
        is_test = tag in test_ids
        if is_test == test:
            n += 1
    return n


def count_open_on_pair_by_panel(user_id: str, pair: str, *, test: bool) -> int:
    """Open trades on ``pair`` belonging to main or test panel only."""
    if not pair:
        return 0
    test_ids = load_test_strategy_ids(user_id)
    path = db_path(user_id)
    if not path.is_file():
        return 0
    try:
        with sqlite3.connect(path) as conn:
            rows = conn.execute(
                "SELECT enter_tag, strategy FROM trades WHERE is_open=1 AND pair=?",
                (pair,),
            ).fetchall()
    except sqlite3.Error:
        return 0
    n = 0
    for enter_tag, strategy in rows:
        tag = trade_exit_monitor.base_enter_tag(str(enter_tag or strategy or ""))
        is_test = tag in test_ids
        if is_test == test:
            n += 1
    return n


def _llm_open_count(user_id: str) -> int:
    path = db_path(user_id)
    if not path.is_file():
        return 0
    try:
        with sqlite3.connect(path) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) FROM trades
                WHERE is_open=1 AND (
                    enter_tag LIKE 'DeepseekLlmStrategy%'
                    OR strategy='DeepseekLlmStrategy'
                )
                """
            ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0] if row else 0)


def _llm_skip_reason(user_id: str, ev: dict[str, Any]) -> str | None:
    import retired.llm_settings as llm_settings

    pair = str(ev.get("pair") or "")
    side = str(ev.get("side") or "long")
    allowed = set(llm_settings.pairs_for(user_id))
    if pair not in allowed:
        return f"DeepSeek не торгует {pair or '?'}"
    settings = llm_settings.load(user_id)
    conf = llm_settings.signal_confidence(ev)
    need = float(settings["min_confidence"])
    if conf is None:
        return "DeepSeek: в сигнале нет уверенности"
    if conf < need:
        return f"DeepSeek уверенность {conf * 100:.0f}% ниже порога {need * 100:.0f}%"
    cap = int(settings["max_open_trades"])
    if cap <= 0:
        return "DeepSeek: макс. сделок = 0"
    open_n = _llm_open_count(user_id)
    if open_n >= cap:
        return f"DeepSeek лимит открытых сделок {open_n}/{cap}"
    if count_open_on_pair(user_id, pair) > 0:
        return f"уже есть открытая сделка по {pair} в БД"
    try:
        if exchange_has_position(user_id, pair, side):
            return f"на бирже уже есть позиция {side} по {pair}"
    except Exception as exc:
        return f"не удалось проверить позиции на бирже: {exc}"
    busy = pair_entry_guard.busy_reason(
        pair,
        side,
        bot="llm",
        tenant_id=user_id,
        check_bybit=(user_id == "admin"),
    )
    if busy:
        return busy
    return None


def _llm50_skip_reason(user_id: str, ev: dict[str, Any]) -> str | None:
    import retired.llm_book as llm_book

    pair = str(ev.get("pair") or "")
    side = str(ev.get("side") or "long")
    if pair not in set(llm_book.pairs()):
        return f"DeepSeek 50 не торгует {pair or '?'}"
    positions = llm_book.open_positions(llm_book.trades_db_for(user_id))
    if any(row["pair"] == pair for row in positions):
        return f"DeepSeek 50 уже держит {pair}"
    try:
        stake = float(ev.get("stake_usdt") or 0)
    except (TypeError, ValueError):
        stake = 0.0
    free = llm_book.free_margin(positions)
    if stake < llm_book.MIN_STAKE or stake > free + 1e-6:
        return f"DeepSeek 50 бюджет: нужно {stake:.2f}, свободно {free:.2f} из {llm_book.BUDGET_USDT:.0f}"
    if count_open_on_pair(user_id, pair) > 0:
        return f"уже есть открытая сделка по {pair} в БД"
    try:
        if exchange_has_position(user_id, pair, side):
            return f"на бирже уже есть позиция {side} по {pair}"
    except Exception as exc:
        return f"не удалось проверить позиции на бирже: {exc}"
    busy = pair_entry_guard.busy_reason(
        pair,
        side,
        bot="llm50",
        tenant_id=user_id,
        check_bybit=(user_id == "admin"),
    )
    if busy:
        return busy
    return None


def _cursor_open_count(user_id: str) -> int:
    path = db_path(user_id)
    if not path.is_file():
        return 0
    try:
        with sqlite3.connect(path) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) FROM trades
                WHERE is_open=1 AND (
                    enter_tag LIKE 'CursorLlmStrategy%'
                    OR strategy='CursorLlmStrategy'
                )
                """
            ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0] if row else 0)


def _cursor_skip_reason(user_id: str, ev: dict[str, Any]) -> str | None:
    import retired.cursor_settings as cursor_settings

    pair = str(ev.get("pair") or "")
    side = str(ev.get("side") or "long")
    allowed = set(cursor_settings.pairs_for(user_id))
    if pair not in allowed:
        return f"Cursor не торгует {pair or '?'}"
    settings = cursor_settings.load(user_id)
    conf = cursor_settings.signal_confidence(ev)
    need = float(settings["min_confidence"])
    if conf is None:
        return "Cursor: в сигнале нет уверенности"
    if conf < need:
        return f"Cursor уверенность {conf * 100:.0f}% ниже порога {need * 100:.0f}%"
    cap = int(settings["max_open_trades"])
    if cap <= 0:
        return "Cursor: макс. сделок = 0"
    open_n = _cursor_open_count(user_id)
    if open_n >= cap:
        return f"Cursor лимит открытых сделок {open_n}/{cap}"
    if count_open_on_pair(user_id, pair) > 0:
        return f"уже есть открытая сделка по {pair} в БД"
    try:
        if exchange_has_position(user_id, pair, side):
            return f"на бирже уже есть позиция {side} по {pair}"
    except Exception as exc:
        return f"не удалось проверить позиции на бирже: {exc}"
    busy = pair_entry_guard.busy_reason(
        pair,
        side,
        bot="cursor",
        tenant_id=user_id,
        check_bybit=(user_id == "admin"),
    )
    if busy:
        return busy
    return None


def _cursor50_skip_reason(user_id: str, ev: dict[str, Any]) -> str | None:
    import retired.cursor_book as cursor_book

    pair = str(ev.get("pair") or "")
    side = str(ev.get("side") or "long")
    if pair not in set(cursor_book.pairs()):
        return f"Cursor 50 не торгует {pair or '?'}"
    positions = cursor_book.open_positions(cursor_book.trades_db_for(user_id))
    if any(row["pair"] == pair for row in positions):
        return f"Cursor 50 уже держит {pair}"
    try:
        stake = float(ev.get("stake_usdt") or 0)
    except (TypeError, ValueError):
        stake = 0.0
    free = cursor_book.free_margin(positions)
    if stake < cursor_book.MIN_STAKE or stake > free + 1e-6:
        return f"Cursor 50 бюджет: нужно {stake:.2f}, свободно {free:.2f} из {cursor_book.BUDGET_USDT:.0f}"
    if count_open_on_pair(user_id, pair) > 0:
        return f"уже есть открытая сделка по {pair} в БД"
    try:
        if exchange_has_position(user_id, pair, side):
            return f"на бирже уже есть позиция {side} по {pair}"
    except Exception as exc:
        return f"не удалось проверить позиции на бирже: {exc}"
    busy = pair_entry_guard.busy_reason(
        pair,
        side,
        bot="cursor50",
        tenant_id=user_id,
        check_bybit=(user_id == "admin"),
    )
    if busy:
        return busy
    return None


def uses_demo_api(user_id: str) -> bool:
    """True when this context sends orders to a Demo API.

    ``{uid}__demo`` contexts are always demo. Admin is special: the house
    Bybit keys live on user id ``admin`` (not ``admin__demo``) and may
    themselves be Bybit demo keys.
    """
    if tm.is_demo_context_id(user_id):
        return True
    if user_id != "admin":
        return False
    try:
        blob = tm._load_secrets_blob("admin")
    except Exception:
        blob = {}
    has_blob = bool(
        str(blob.get("bybit_api_key") or "").strip()
        and str(blob.get("bybit_api_secret") or "").strip()
    )
    if has_blob:
        return bool(tm._as_bool(blob.get("bybit_demo_trading")))
    try:
        _key, _secret, demo = tm._admin_env_credentials()
    except Exception:
        return False
    return bool(demo)


def skip_reason(user_id: str, ev: dict[str, Any]) -> str | None:
    """Human-readable why this signal will not open a trade (None = allowed)."""
    decision = entry_policy.evaluate_entry(user_id, ev)
    if isinstance(decision, entry_policy.Allowed):
        return None
    return decision.reason



def should_enter(user_id: str, ev: dict[str, Any]) -> bool:
    return skip_reason(user_id, ev) is None


def execute_for_user(user_id: str, ev: dict[str, Any]) -> None:
    ev = apply_user_strategy_invert(user_id, ev)
    pair = str(ev.get("pair") or "")
    side = str(ev.get("side") or "long")
    lock_key = f"{user_id}:{pair}:{side.lower()}"
    with _pair_entry_locks[lock_key]:
        decision = entry_policy.evaluate_entry(user_id, ev)
        if isinstance(decision, entry_policy.Skipped):
            _record_skip(decision.reason)
            # trade_on off for this panel: expected — STATUS reminder only, no SKIP spam
            if not decision.quiet:
                log.info(
                    "SKIP user=%s %s %s tag=%s — %s",
                    user_id,
                    side,
                    pair or "?",
                    ev.get("entry_tag") or ev.get("strategy_id") or "?",
                    decision.reason,
                )
            return
        ex = get_exchange(user_id)
        if ex is None:
            _record_skip("нет API-ключей Bybit")
            log.warning(
                "SKIP user=%s %s %s — нет API-ключей Bybit (Настройки → Секреты)",
                user_id,
                side,
                pair,
            )
            return
        block = ex.trade_block_reason()
        if block:
            _record_skip(block)
            log.error(
                "SKIP user=%s %s %s tag=%s — %s",
                user_id,
                side,
                pair,
                ev.get("strategy_id") or "?",
                block,
            )
            return
        bot_name = str(ev.get("bot") or "")
        if bot_name == "llm":
            claim_bot = "llm"
        elif bot_name == "llm50":
            claim_bot = "llm50"
        elif bot_name == "cursor":
            claim_bot = "cursor"
        elif bot_name == "cursor50":
            claim_bot = "cursor50"
        else:
            claim_bot = "strategy"
        ok_claim, claim_reason = pair_entry_guard.claim_pair(
            claim_bot,
            pair,
            side,
            tenant_id=user_id,
            check_bybit=(user_id == "admin"),
        )
        if not ok_claim:
            _record_skip(claim_reason or "pair busy")
            log.info(
                "SKIP user=%s %s %s tag=%s — %s",
                user_id,
                side,
                pair,
                ev.get("strategy_id") or "?",
                claim_reason,
            )
            return
        cfg = load_user_config(user_id)
        tag = str(ev.get("entry_tag") or ev.get("strategy_id") or "")
        leverage = 3.0
        if bot_name == "llm":
            import retired.llm_settings as llm_settings

            stake = float(llm_settings.load(user_id)["stake_amount"])
        elif bot_name == "llm50":
            stake = float(ev.get("stake_usdt") or 0)
        elif bot_name == "cursor":
            import retired.cursor_settings as cursor_settings

            stake = float(cursor_settings.load(user_id)["stake_amount"])
        elif bot_name == "cursor50":
            stake = float(ev.get("stake_usdt") or 0)
        else:
            stake = _strategy_stake(user_id, tag, cfg)
        if bot_name in {"llm50", "cursor50"}:
            sl = float(ev.get("stop_loss_ratio"))
            tp = float(ev.get("take_profit_ratio"))
        else:
            sl, tp = trade_exit_monitor.risk_thresholds(
                user_id,
                trade_exit_monitor.base_enter_tag(tag),
                tenant_dir=tenant_dir,
                load_json=load_json,
                load_user_config=load_user_config,
            )
        try:
            ensure_trades_db(user_id)
            res = ex.market_entry(
                pair=pair,
                side=side,
                stake_usdt=stake,
                leverage=leverage,
                stop_loss=sl,
                take_profit=tp,
            )
        except Exception as exc:
            pair_entry_guard.release_pair(claim_bot, pair, side, tenant_id=user_id)
            log.error(
                "ORDER FAIL user=%s %s %s tag=%s stake=%.2f — %s",
                user_id,
                side,
                pair,
                tag,
                stake,
                exc,
            )
            try:
                import telegram.telegram_links as tg_links

                tg_links.notify_user(
                    user_id,
                    tg_links.format_order_fail_ru(
                        pair=pair,
                        side=side,
                        strategy=tag,
                        error=str(exc),
                    ),
                    kind="other",
                )
            except Exception:
                pass
            return
        price = float(res.get("price") or ev.get("rate") or 0)
        qty = float(res.get("qty") or 0)
        try:
            insert_trade_row(
                user_id,
                pair=pair,
                strategy_id=str(ev.get("strategy_id") or tag),
                entry_tag=tag,
                is_short=side.lower() in ("short", "sell"),
                open_rate=price,
                stake_amount=stake,
                amount=qty,
                leverage=leverage,
                stop_loss_ratio=sl,
                take_profit_ratio=tp,
                ml_meta=_ml_meta_from_event(user_id, ev),
            )
        except Exception as exc:
            log.error(
                "DB FAIL after order user=%s pair=%s: %s — reconciling from exchange",
                user_id,
                pair,
                exc,
            )
            _reconcile_user_positions(user_id, bot_pairs={pair})
            return
        global _recent_entry_ok
        _recent_entry_ok += 1
        log.info(
            "ENTRY OK user=%s %s %s tag=%s stake=%.2f price=%.6f qty=%s order=%s demo=%s",
            user_id,
            side,
            pair,
            tag,
            stake,
            price,
            qty,
            res.get("order_id"),
            getattr(ex, "demo_trading", False),
        )
        try:
            import telegram.telegram_links as tg_links

            tg_links.notify_user(
                user_id,
                tg_links.format_entry_ru(
                    pair=pair,
                    side=side,
                    strategy=str(ev.get("strategy_id") or tag),
                    price=price,
                    stake=stake,
                    qty=qty,
                    demo=bool(getattr(ex, "demo_trading", False)),
                    order_id=str(res.get("order_id") or "") or None,
                ),
                kind="trade_open",
            )
        except Exception:
            pass


def _flat_close_from_exchange(
    ex: Any, pair: str, open_rate: float
) -> tuple[float, float | None]:
    """When position is already flat: Bybit avgExitPrice + closedPnl, else ticker."""
    sym = ft_pair_to_symbol(pair)
    close_rate = open_rate
    profit_abs: float | None = None
    got_exit = False
    try:
        closed = ex.latest_closed_pnl(sym)
        if closed:
            exit_px = float(closed.get("avgExitPrice") or 0)
            if exit_px > 0:
                close_rate = exit_px
                got_exit = True
            if closed.get("closedPnl") is not None:
                profit_abs = float(closed["closedPnl"])
    except Exception:
        pass
    if not got_exit:
        try:
            close_rate = float(ex.last_price(sym) or open_rate)
        except Exception:
            close_rate = open_rate
    return close_rate, profit_abs


def force_close_trade(user_id: str, trade_id: int) -> dict[str, Any]:
    """Manual UI close for shared-stack strategy trades (Bybit market + sqlite archive)."""
    tid = int(trade_id)
    uid = str(user_id)
    path = db_path(uid)
    if not path.is_file():
        raise FileNotFoundError(f"trades db missing for {uid}")
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM trades WHERE id=? AND is_open=1",
            (tid,),
        ).fetchone()
    if not row:
        raise KeyError(f"open trade #{tid} not found")
    pair = str(row["pair"] or "")
    is_short = bool(row["is_short"])
    open_rate = float(row["open_rate"] or 0)
    stake = float(row["stake_amount"] or 0)
    amount = float(row["amount"] or 0)
    tag = str(row["enter_tag"] or row["strategy"] or "")
    side = "short" if is_short else "long"

    ex = get_exchange(uid)
    if ex is None:
        raise RuntimeError("нет API-ключей Bybit")
    block = ex.trade_block_reason()
    if block:
        raise RuntimeError(block)

    close_rate = open_rate
    order_id = None
    closed_on_exchange = False
    try:
        res = ex.market_close(pair=pair, is_short=is_short, qty=amount if amount > 0 else None)
        closed_on_exchange = bool(res.get("closed"))
        close_rate = float(res.get("price") or open_rate)
        order_id = res.get("order_id")
        if not closed_on_exchange and res.get("reason") in ("no_position", "zero_size"):
            close_rate, _ = _flat_close_from_exchange(ex, pair, open_rate)
    except Exception as exc:
        msg = str(exc)
        # If exchange says flat / already closed, archive anyway
        low = msg.lower()
        if "110017" in msg or "position is zero" in low or "position idx" in low:
            close_rate, _ = _flat_close_from_exchange(ex, pair, open_rate)
        else:
            raise

    # Gross (price) PnL — UI applies fixed fee % for «С комиссией».
    if is_short and open_rate > 0:
        ratio = (open_rate - close_rate) / open_rate
    elif open_rate > 0:
        ratio = (close_rate - open_rate) / open_rate
    else:
        ratio = 0.0
    lev = float(row["leverage"] or 1) or 1.0
    ratio *= lev
    profit_abs = ratio * stake

    archived = archive_trade_in_db(
        path,
        tid,
        close_rate=close_rate,
        profit_abs=profit_abs,
        exit_reason="force_exit",
        tenant_id=uid,
    )
    try:
        pair_entry_guard.release_pair("strategy", pair, side, tenant_id=uid)
    except Exception:
        pass

    log.info(
        "FORCE CLOSE user=%s #%s %s %s rate=%.6f pnl=%.4f order=%s exchange_closed=%s",
        uid,
        tid,
        side,
        pair,
        close_rate,
        profit_abs,
        order_id,
        closed_on_exchange,
    )
    try:
        import telegram.telegram_links as tg_links

        fee_info = tg_links.pnl_with_fees(
            profit_abs,
            amount=amount or None,
            open_rate=open_rate or None,
            close_rate=close_rate,
            stake_amount=stake or None,
            leverage=lev,
            profit_pct=ratio * 100,
        )
        tg_links.notify_user(
            uid,
            tg_links.format_exit_ru(
                pair=pair,
                strategy=trade_exit_monitor.base_enter_tag(tag),
                reason="force_exit",
                pnl_pct=ratio * 100,
                pnl_usdt=profit_abs,
                stake=stake or None,
                is_short=is_short,
                close_rate=close_rate,
                amount=amount or None,
                open_rate=open_rate or None,
                leverage=lev,
            ),
            kind="trade_close",
            pnl_pct=fee_info["net_pct"],
        )
    except Exception:
        pass
    return {
        "ok": True,
        "result": "force_exit",
        "trade_id": tid,
        "pair": pair,
        "close_rate": close_rate,
        "profit_abs": round(profit_abs, 6),
        "order_id": order_id,
        "closed_on_exchange": closed_on_exchange,
        "archived": archived,
    }


def count_open_trades(user_id: str, *, tag: str | None = None) -> int:
    path = db_path(user_id)
    if not path.is_file():
        return 0
    try:
        with sqlite3.connect(path) as conn:
            if tag:
                rows = conn.execute(
                    "SELECT COUNT(*) FROM trades WHERE is_open=1 AND enter_tag LIKE ?",
                    (f"{tag}%",),
                ).fetchone()
            else:
                rows = conn.execute(
                    "SELECT COUNT(*) FROM trades WHERE is_open=1"
                ).fetchone()
            return int(rows[0] if rows else 0)
    except sqlite3.Error:
        return 0


def count_open_on_pair(user_id: str, pair: str) -> int:
    path = db_path(user_id)
    if not path.is_file():
        return 0
    try:
        with sqlite3.connect(path) as conn:
            rows = conn.execute(
                "SELECT COUNT(*) FROM trades WHERE is_open=1 AND pair=?",
                (pair,),
            ).fetchone()
            return int(rows[0] if rows else 0)
    except sqlite3.Error:
        return 0


def exchange_has_position(user_id: str, pair: str, side: str) -> bool:
    """True when this account already has that side open.

    A failed position read is raised, not treated as "flat". Callers skip the
    entry when they cannot see the exchange, so a blip cannot open a second
    position on top of one that is already there.
    """
    ex = get_exchange(user_id)
    if ex is None:
        return False
    sym = ft_pair_to_symbol(pair)
    side_key = "sell" if side.lower() in ("short", "sell") else "buy"
    return (sym, side_key) in ex.positions_map()


_SHARED_WL_CACHE: tuple[float, set[str]] | None = None


def shared_strategy_pairs() -> set[str]:
    """Pairs the shared signal-engine is allowed to watch (admin whitelist)."""
    global _SHARED_WL_CACHE
    now = time.monotonic()
    if _SHARED_WL_CACHE is not None and now - _SHARED_WL_CACHE[0] < 30.0:
        return _SHARED_WL_CACHE[1]
    pairs: set[str] = set()
    try:
        import control.user_prefs as up

        raw = up.load_strategy_whitelist().get("pairs") or []
        pairs = {str(p) for p in raw if str(p).strip()}
    except Exception:
        pairs = set()
    if not pairs:
        data = load_json(BASE / "user_data" / "config_signal_engine.json", {})
        raw = (data.get("exchange") or {}).get("pair_whitelist") or []
        pairs = {str(p) for p in raw if str(p).strip()}
    _SHARED_WL_CACHE = (now, pairs)
    return pairs


def selected_strategy_pairs(user_id: str, strategy_id: str) -> list[str] | None:
    """Tickers chosen for a main-panel strategy. None when the user has no pair map."""
    try:
        import control.user_prefs as up

        data = up.load_enabled_payload(user_id)
    except Exception:
        data = load_json(tenant_dir(user_id) / "enabled_strategies.json", {})
    if not isinstance(data, dict):
        return None
    raw = data.get("pairs")
    if not isinstance(raw, dict) or strategy_id not in raw:
        return None
    return [str(p) for p in (raw.get(strategy_id) or []) if str(p).strip()]


def _shared_whitelist_block(pair: str) -> str | None:
    wl = shared_strategy_pairs()
    if wl and pair not in wl:
        return f"пара {pair} не в общем списке пар"
    return None


_USER_BL_CACHE: dict[str, tuple[float, set[str]]] = {}


def user_strategy_blacklist(user_id: str) -> set[str]:
    """Personal blacklist. Checked for both main and test entries of that login."""
    owner = tm.parent_user_id_of_context(user_id)
    if not owner or owner == "admin":
        return set()
    now = time.monotonic()
    cached = _USER_BL_CACHE.get(owner)
    if cached is not None and now - cached[0] < 30.0:
        return cached[1]
    pairs: set[str] = set()
    try:
        import control.user_prefs as up

        pairs = {
            str(p)
            for p in up.load_user_strategy_blacklist(owner)
            if str(p).strip()
        }
    except Exception:
        pairs = set()
    _USER_BL_CACHE[owner] = (now, pairs)
    return pairs


def pair_block_reason(user_id: str, strategy_id: str, pair: str) -> str | None:
    """Test panel may use the whole shared list. Main panel only the chosen tickers.

    Users with no tickers chosen trade the shared whitelist. A non-empty ticker
    list, including on 1h strategies, limits entries to those pairs.
    A personal blacklist blocks the pair on both the main and the test bot.
    """
    if pair in user_strategy_blacklist(user_id):
        return f"пара {pair} в чёрном списке"
    try:
        from control.htf1h_catalog import HTF1H_IDS
    except Exception:
        HTF1H_IDS = frozenset()
    selected = selected_strategy_pairs(user_id, strategy_id)
    if user_id != "admin" and not selected:
        return _shared_whitelist_block(pair)
    if strategy_id in HTF1H_IDS and selected:
        if pair not in selected:
            return f"пара {pair} не выбрана для {strategy_id}"
        return None
    if strategy_id in load_test_strategy_ids(user_id):
        return _shared_whitelist_block(pair)
    if selected is None:
        if not pair_allowed(user_id, pair):
            return f"пара {pair} не в whitelist пользователя"
        return None
    if pair not in selected:
        return f"пара {pair} не выбрана для {strategy_id}"
    return None


def pair_allowed(user_id: str, pair: str) -> bool:
    cfg = load_user_config(user_id)
    wl = (cfg.get("exchange") or {}).get("pair_whitelist") or []
    return pair in wl


def clear_exchange_cache(user_id: str | None = None) -> None:
    if user_id is None:
        _exchanges.clear()
    else:
        _exchanges.pop(str(user_id), None)


def insert_trade_row(
    user_id: str,
    *,
    pair: str,
    strategy_id: str,
    entry_tag: str,
    is_short: bool,
    open_rate: float,
    stake_amount: float,
    amount: float,
    leverage: float,
    stop_loss_ratio: float | None = None,
    take_profit_ratio: float | None = None,
    ml_meta: dict[str, Any] | None = None,
    trading_mode: str = "futures",
    book: Path | None = None,
) -> int:
    path = book or ensure_trades_db(user_id)
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    sl_price = None
    sl_pct = None
    if stop_loss_ratio is not None and stop_loss_ratio < 0 and open_rate > 0:
        # stop_loss_pct stays as stake-PnL ratio (TAG_RISK); price uses / leverage.
        sl_pct = float(stop_loss_ratio)
        move = UserBybitExchange.stake_risk_to_price_move(sl_pct, leverage)
        if is_short:
            sl_price = open_rate * (1 + move)
        else:
            sl_price = open_rate * (1 - move)
    with sqlite3.connect(path) as conn:
        cur = conn.execute(
            """
            INSERT INTO trades (
                exchange, pair, base_currency, stake_currency, is_open, fee_open, fee_close,
                open_rate, open_rate_requested, open_trade_value,
                close_profit, close_profit_abs, stake_amount,
                amount, amount_requested, open_date,
                stop_loss, stop_loss_pct, initial_stop_loss, initial_stop_loss_pct,
                max_rate, min_rate,
                strategy, enter_tag, timeframe, trading_mode, leverage,
                is_short, is_stop_loss_trailing, realized_profit, interest_rate, record_version
            ) VALUES (
                'bybit', ?, 'USDT', 'USDT', 1, 0, 0,
                ?, ?, ?,
                NULL, NULL, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?,
                ?, ?, '5m', ?, ?,
                ?, 0, 0, 0, 2
            )
            """,
            (
                pair,
                open_rate,
                open_rate,
                stake_amount,
                stake_amount,
                amount,
                amount,
                now,
                sl_price,
                sl_pct,
                sl_price,
                sl_pct,
                open_rate,
                open_rate,
                strategy_id,
                entry_tag,
                trading_mode,
                leverage,
                1 if is_short else 0,
            ),
        )
        trade_id = int(cur.lastrowid or 0)
        meta = dict(ml_meta or {})
        meta["position_origin"] = "bot"
        if stake_amount and float(stake_amount) > 0:
            meta["scale_unit_stake"] = float(stake_amount)
        if open_rate and float(open_rate) > 0:
            meta["first_open_rate"] = float(open_rate)
        if stop_loss_ratio is not None:
            meta["stop_loss_ratio"] = float(stop_loss_ratio)
        if take_profit_ratio is not None and float(take_profit_ratio) > 0:
            meta["take_profit_ratio"] = float(take_profit_ratio)
        if trade_id and meta:
            _insert_trade_custom_data(conn, trade_id, meta, now=now)
        conn.commit()
    return trade_id


def _insert_trade_custom_data(
    conn: sqlite3.Connection,
    trade_id: int,
    meta: dict[str, Any],
    *,
    now: str,
) -> None:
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


def _ml_meta_from_event(user_id: str, ev: dict[str, Any]) -> dict[str, Any]:
    """Build trade_custom_data payload for UI ML confidence columns."""
    sid = str(ev.get("strategy_id") or "")
    scenario = ev.get("scenario") if isinstance(ev.get("scenario"), dict) else None
    min_conf = _ml_min_conf(user_id, sid, scenario)
    raw = ev.get("ml") if isinstance(ev.get("ml"), dict) else {}
    out: dict[str, Any] = {"ml_min_confidence": float(min_conf)}
    if raw:
        predicted = raw.get("predicted")
        if predicted is not None:
            out["ml_predicted"] = str(predicted)
        conf = raw.get("confidence_profit")
        if conf is not None:
            try:
                conf_f = float(conf)
                out["ml_confidence"] = conf_f
                out["ml_gate_confidence"] = conf_f
            except (TypeError, ValueError):
                pass
    return out


def _reconcile_user_positions(user_id: str, *, bot_pairs: set[str] | None = None) -> None:
    try:
        # New tenants often have no sqlite yet — create before import.
        ensure_trades_db(user_id)
        from exchange.import_exchange_positions import import_positions

        result = import_positions(user_id, bot_pairs=bot_pairs)
        n = int(result.get("imported_count") or 0)
        if n:
            log.warning("reconcile imported %s open position(s) for user=%s", n, user_id)
    except Exception as exc:
        log.error("reconcile failed user=%s: %s", user_id, exc)


def _ohlcv_for_pair(pair: str) -> Any:
    now = time.monotonic()
    cached = _ohlcv_cache.get(pair)
    if cached and now - cached[0] < OHLCV_CACHE_TTL:
        return cached[1]
    df = None
    try:
        sym = ft_pair_to_symbol(pair)
        rows = fetch_public_klines(sym, interval="5", limit=250)
        df = trade_exit_monitor.klines_to_df(rows)
    except Exception as exc:
        log.warning("ohlcv fetch failed %s: %s", pair, exc)
    _ohlcv_cache[pair] = (now, df)
    return df


def _ml_min_conf(user_id: str, strategy_id: str, scenario: dict[str, Any] | None = None) -> float:
    if get_live_ml_gate is not None and scenario:
        try:
            _, min_conf = get_live_ml_gate()._resolve_gate_rules(scenario)
            return float(min_conf)
        except Exception:
            pass
    return float(load_ml_confidence(user_id).get(strategy_id, 0.55))


def _ml_from_signal(ev: dict[str, Any], min_conf: float) -> bool | None:
    raw = ev.get("ml")
    if not isinstance(raw, dict) or not raw:
        return None
    if not raw.get("ready", True):
        return False
    predicted = str(raw.get("predicted") or "")
    conf = float(raw.get("confidence_profit") or 0)
    return predicted == "profit" and conf >= min_conf


def ml_allows(user_id: str, ev: dict[str, Any]) -> bool:
    sid = str(ev.get("strategy_id") or "")
    scenario = ev.get("scenario") or {}
    min_conf = _ml_min_conf(user_id, sid, scenario if isinstance(scenario, dict) else None)
    from_signal = _ml_from_signal(ev, min_conf)
    if from_signal is not None:
        return from_signal
    scenario = ev.get("scenario") or {}
    if not scenario:
        return True
    cfg = load_user_config(user_id)
    stake = _strategy_stake(user_id, sid, cfg)
    side = str(ev.get("side") or "long")
    rate = float(ev.get("rate") or 0)
    tag = trade_exit_monitor.base_enter_tag(sid)
    sl, tp = trade_exit_monitor.risk_thresholds(
        user_id,
        tag,
        tenant_dir=tenant_dir,
        load_json=load_json,
        load_user_config=load_user_config,
    )
    roi = {"0": tp}
    ohlcv_df = _ohlcv_for_pair(str(ev.get("pair") or ""))
    if get_live_ml_gate is not None:
        try:
            gate = get_live_ml_gate()
            ml = gate.score_trade_entry(
                scenario=scenario,
                pair=str(ev.get("pair") or ""),
                rate=rate,
                side=side,
                current_time=datetime.now(UTC),
                stake_usdt=stake,
                stoploss=sl,
                minimal_roi=roi,
                timeframe="5m",
                ohlcv_df=ohlcv_df,
            )
            predicted = str(ml.get("predicted") or "")
            conf = float(ml.get("confidence_profit") or 0)
            if predicted != "profit" or conf < min_conf:
                return False
            return True
        except Exception as exc:
            log.warning("ML score user=%s pair=%s: %s", user_id, ev.get("pair"), exc)
    if allow_trade_entry is None:
        return True
    try:
        return bool(
            allow_trade_entry(
                scenario=scenario,
                pair=str(ev.get("pair") or ""),
                rate=rate,
                side=side,
                current_time=datetime.now(UTC),
                stake_usdt=stake,
                stoploss=sl,
                minimal_roi=roi,
                timeframe="5m",
                ohlcv_df=ohlcv_df,
            )
        )
    except Exception as exc:
        log.warning("ML gate error user=%s pair=%s: %s", user_id, ev.get("pair"), exc)
        return True


def _close_book_pair(user_id: str, pair: str, *, tag: str = "Deepseek50", bot: str = "llm50") -> None:
    path = db_path(user_id)
    if not path.is_file():
        return
    try:
        with sqlite3.connect(path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT id, is_short FROM trades
                WHERE is_open=1 AND pair=? AND (
                    enter_tag LIKE ? OR strategy=?
                )
                ORDER BY id DESC LIMIT 1
                """,
                (pair, f"{tag}%", tag),
            ).fetchone()
    except sqlite3.Error as exc:
        log.warning("%s close lookup user=%s %s: %s", bot, user_id, pair, exc)
        return
    if row is None:
        log.info("%s CLOSE skip user=%s %s — нет открытой сделки", bot, user_id, pair)
        return
    side = "short" if row["is_short"] else "long"
    force_close_trade(user_id, int(row["id"]))
    try:
        pair_entry_guard.release_pair(bot, pair, side, tenant_id=user_id)
    except Exception:
        pass


def _spot_open_rows(user_id: str) -> list[sqlite3.Row]:
    path = spot_db_path(user_id)
    if not path.is_file():
        return []
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return list(
            conn.execute(
                """
                SELECT id, pair, amount, open_rate, stake_amount, enter_tag, strategy, open_date
                FROM trades WHERE is_open = 1 ORDER BY id
                """
            )
        )
    finally:
        conn.close()


def execute_spot_signal(ev: dict[str, Any]) -> None:
    """Admin spot book. Same strategy signal, long only, its own sqlite."""
    import control.user_prefs as user_prefs
    import trading.spot_bot as spot_bot

    user_id = "admin"
    settings = user_prefs.load_spot_settings(user_id)
    if not settings.get("enabled"):
        return
    ev = apply_user_strategy_invert(user_id, ev)
    side = str(ev.get("side") or "")
    if side.lower() in {"short", "sell"}:
        return
    sid = str(ev.get("strategy_id") or "")
    base = _strategy_base_id(sid)
    if not spot_bot.strategy_allowed(settings, sid, load_enabled(user_id)):
        return
    blocked_side = entry_side_skip(load_entry_sides(user_id).get(base, "both"), side, base or sid)
    if blocked_side:
        return
    pair = str(ev.get("pair") or "")
    # Test-style universe: the whole shared list, not the main-panel ticker picks.
    # BTC/USDT on spot is a different market from the futures pair of the same name.
    blocked_pair = _shared_whitelist_block(pair)
    if blocked_pair:
        return
    if not ml_allows(user_id, ev):
        return
    rows = _spot_open_rows(user_id)
    plan = spot_bot.plan_spot_entry(
        ev,
        open_pairs={spot_bot.spot_pair(str(row["pair"])) for row in rows},
        open_count=len(rows),
        max_open=int(settings["max_open_trades"]),
        stake=float(settings["stake_amount"]),
    )
    if not plan:
        return
    ctx = _spot_demo_context(user_id)
    if not ctx:
        log.info("SPOT SKIP %s — нет Demo API", plan["pair"])
        return
    ex = get_exchange(ctx)
    if ex is None or not hasattr(ex, "market_spot_buy") or not getattr(ex, "demo_trading", False):
        log.info("SPOT SKIP %s — спот торгует только Demo", plan["pair"])
        return
    try:
        res = ex.market_spot_buy(pair=str(plan["pair"]), stake_usdt=float(plan["stake"]))
    except Exception as exc:
        log.error("SPOT ORDER FAIL %s tag=%s — %s", plan["pair"], plan["tag"], exc)
        return
    sl, tp = trade_exit_monitor.risk_thresholds(
        user_id,
        trade_exit_monitor.base_enter_tag(str(plan["tag"])),
        tenant_dir=tenant_dir,
        load_json=load_json,
        load_user_config=load_user_config,
    )
    book = ensure_spot_db(user_id)
    insert_trade_row(
        user_id,
        pair=str(plan["pair"]),
        strategy_id=str(ev.get("strategy_id") or plan["tag"]),
        entry_tag=str(plan["tag"]),
        is_short=False,
        open_rate=float(res.get("price") or 0),
        stake_amount=float(plan["stake"]),
        amount=float(res.get("qty") or 0),
        leverage=1.0,
        stop_loss_ratio=sl,
        take_profit_ratio=tp,
        ml_meta=_ml_meta_from_event(user_id, ev),
        trading_mode="spot",
        book=book,
    )
    log.info(
        "SPOT ENTRY user=%s long %s tag=%s stake=%.2f price=%.6f qty=%s demo=%s",
        user_id,
        plan["pair"],
        plan["tag"],
        float(plan["stake"]),
        float(res.get("price") or 0),
        res.get("qty"),
        getattr(ex, "demo_trading", False),
    )


def monitor_spot_user(user_id: str) -> None:
    """Sell the coin when the strategy SL, TP or time-close would close a long."""
    import control.user_prefs as user_prefs
    import trading.spot_bot as spot_bot

    if not user_prefs.load_spot_settings(user_id).get("enabled"):
        return
    rows = _spot_open_rows(user_id)
    if not rows:
        return
    ctx = _spot_demo_context(user_id)
    ex = get_exchange(ctx) if ctx else None
    if ex is None or not hasattr(ex, "market_spot_sell") or not getattr(ex, "demo_trading", False):
        return
    book = spot_db_path(user_id)
    for row in rows:
        pair = str(row["pair"])
        try:
            mark = float(ex.spot_last_price(ft_pair_to_symbol(pair)))
        except Exception as exc:
            log.debug("spot price %s: %s", pair, exc)
            continue
        open_rate = float(row["open_rate"] or 0)
        if open_rate <= 0 or mark <= 0:
            continue
        try:
            with sqlite3.connect(book) as conn:
                conn.execute(
                    """
                    UPDATE trades
                    SET max_rate = CASE WHEN max_rate IS NULL OR ? > max_rate THEN ? ELSE max_rate END,
                        min_rate = CASE WHEN min_rate IS NULL OR ? < min_rate THEN ? ELSE min_rate END
                    WHERE id = ? AND is_open = 1
                    """,
                    (mark, mark, mark, mark, int(row["id"])),
                )
                conn.commit()
        except sqlite3.Error:
            pass
        ratio = (mark - open_rate) / open_rate
        tag = str(row["enter_tag"] or row["strategy"] or "")
        base = trade_exit_monitor.base_enter_tag(tag)
        sl, tp = trade_exit_monitor.risk_thresholds(
            user_id,
            base,
            tenant_dir=tenant_dir,
            load_json=load_json,
            load_user_config=load_user_config,
        )
        is_test = trade_exit_monitor._is_test_panel_tag(
            user_id, base, tenant_dir=tenant_dir, load_json=load_json
        )
        time_close = (
            trade_exit_monitor._test_time_close_settings(user_id)
            if is_test
            else trade_exit_monitor._strategy_time_close_settings(user_id)
        )
        reason = spot_bot.exit_reason(
            profit_ratio=ratio,
            age_minutes=trade_exit_monitor._trade_age_minutes(row["open_date"]),
            stoploss=sl,
            take_profit=tp,
            time_close=time_close,
        )
        if not reason:
            continue
        try:
            res = ex.market_spot_sell(pair=pair, qty=float(row["amount"] or 0))
        except Exception as exc:
            log.error("SPOT CLOSE FAIL %s — %s", pair, exc)
            continue
        if not res.get("closed"):
            log.info(
                "SPOT CLOSE SKIP %s reason=%s balance=%s — trade stays open",
                pair,
                res.get("reason"),
                res.get("balance"),
            )
            continue
        close_rate = float(res.get("price") or mark)
        pnl = ratio * float(row["stake_amount"] or 0)
        archive_trade_in_db(
            book,
            int(row["id"]),
            close_rate=close_rate,
            profit_abs=pnl,
            exit_reason=reason,
            tenant_id=user_id,
        )
        log.info("SPOT EXIT user=%s %s %s price=%.6f", user_id, reason, pair, close_rate)


def force_close_spot_trade(user_id: str, trade_id: int) -> dict[str, Any]:
    """Manual close of one spot long on the demo book."""
    tid = int(trade_id)
    path = spot_db_path(user_id)
    if not path.is_file():
        raise FileNotFoundError(f"spot db missing for {user_id}")
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM trades WHERE id=? AND is_open=1",
            (tid,),
        ).fetchone()
    if not row:
        raise KeyError(f"open spot trade #{tid} not found")
    ctx = _spot_demo_context(user_id)
    ex = get_exchange(ctx) if ctx else None
    if ex is None or not hasattr(ex, "market_spot_sell") or not getattr(ex, "demo_trading", False):
        raise RuntimeError("спот закрывается только на Demo")
    pair = str(row["pair"] or "")
    open_rate = float(row["open_rate"] or 0)
    stake = float(row["stake_amount"] or 0)
    try:
        mark = float(ex.spot_last_price(ft_pair_to_symbol(pair)))
    except Exception:
        mark = open_rate
    reason = "force_exit"
    res = ex.market_spot_sell(pair=pair, qty=float(row["amount"] or 0))
    if not res.get("closed"):
        raise RuntimeError("биржа не закрыла спотовую позицию")
    close_rate = float(res.get("price") or mark or open_rate)
    ratio = (close_rate - open_rate) / open_rate if open_rate > 0 else 0.0
    archive_trade_in_db(
        path,
        tid,
        close_rate=close_rate,
        profit_abs=ratio * stake,
        exit_reason=reason,
        tenant_id=user_id,
    )
    log.info("SPOT FORCE CLOSE user=%s #%s %s price=%.6f", user_id, tid, pair, close_rate)
    return {"ok": True, "result": "closed", "trade_id": tid}


def process_event(ev: dict[str, Any]) -> None:
    eid = str(ev.get("id") or "")
    if not eid or eid in _processed:
        return
    if ev.get("event") == "exit_signal" and str(ev.get("bot") or "") in {"llm50", "cursor50"}:
        book = str(ev.get("bot") or "")
        tag = "Cursor50" if book == "cursor50" else "Deepseek50"
        target = str(ev.get("user_id") or "")
        users = user_trading.list_active_traders(book)
        if target:
            users = [uid for uid in users if uid == target]
        for uid in users:
            try:
                _close_book_pair(uid, str(ev.get("pair") or ""), tag=tag, bot=book)
            except Exception as exc:
                log.exception("%s close user=%s: %s", book, uid, exc)
        _processed.add(eid)
        return
    if ev.get("event") != "entry_signal":
        _processed.add(eid)
        return
    bot = str(ev.get("bot") or "strategy")
    if bot not in ("strategy", "llm", "llm50", "cursor", "cursor50"):
        bot = "strategy"
    users = user_trading.list_active_traders(bot)
    target = str(ev.get("user_id") or "")
    if bot in {"llm50", "cursor50"} and target:
        users = [uid for uid in users if uid == target]
    for uid in users:
        try:
            execute_for_user(uid, ev)
        except Exception as exc:
            log.exception("execute user=%s signal=%s: %s", uid, eid, exc)
    if bot == "strategy":
        try:
            execute_spot_signal(ev)
        except Exception as exc:
            log.exception("spot signal=%s: %s", eid, exc)
    _processed.add(eid)


def _exit_ctx() -> dict[str, Any]:
    return {
        "get_exchange": get_exchange,
        "db_path": db_path,
        "tenant_dir": tenant_dir,
        "load_json": load_json,
        "load_user_config": load_user_config,
        "archive_trade_in_db": archive_trade_in_db,
        "ft_pair_to_symbol": ft_pair_to_symbol,
        "fetch_public_klines": fetch_public_klines,
        "count_open_trades": count_open_trades,
    }


def _trade_on_status_note(user_id: str) -> str | None:
    """One-line reminder when this context's exchange is off for main and/or test."""
    try:
        import control.user_prefs as up

        owner = tm.parent_user_id_of_context(user_id)
        panels = up.load_trade_on_panels(owner)
        ctx_ex = tm.context_exchange(user_id) if user_id != "admin" else "bybit"
        main_on = set(
            user_trading.exchanges_for_trade_on(
                str(panels.get("trade_on_main") or tm.DEFAULT_TRADE_ON)
            )
        )
        test_on = set(
            user_trading.exchanges_for_trade_on(
                str(panels.get("trade_on_test") or tm.DEFAULT_TRADE_ON)
            )
        )
        bits: list[str] = []
        if ctx_ex not in main_on:
            bits.append(
                f"основные не входят на {ctx_ex} "
                f"(trade_on_main={panels.get('trade_on_main')}; "
                f"включите {ctx_ex} или all в панели Основных)"
            )
        if uses_demo_api(user_id) and ctx_ex not in test_on:
            bits.append(
                f"тестовые не входят на {ctx_ex} "
                f"(trade_on_test={panels.get('trade_on_test')}; "
                f"включите {ctx_ex} или all в панели Тестовых)"
            )
        return "; ".join(bits) if bits else None
    except Exception:
        return None


def _log_idle_status(traders: list[str]) -> None:
    """Periodic why-nothing-trades summary (every ~60s) — visible in UI → Логи → Исполнитель."""
    if not traders:
        log.warning(
            "STATUS: нет активных трейдеров — включите торговлю и API-ключи в Настройках"
        )
        return
    feed = signal_bus.feed_path()
    feed_ok = Path(feed).is_file() if feed else False
    feed_lines = 0
    try:
        if feed_ok:
            feed_lines = sum(1 for _ in Path(feed).open(encoding="utf-8", errors="replace"))
    except OSError:
        feed_ok = False
    skips = _skip_summary(300.0)
    for uid in traders:
        note = _trade_on_status_note(uid)
        if note:
            log.info("STATUS user=%s: НАПОМИНАНИЕ — %s", uid, note)
        ex = get_exchange(uid)
        if ex is None:
            log.warning("STATUS user=%s: нет Bybit API-ключей — сделки не открываются", uid)
            continue
        block = None
        try:
            block = ex.trade_block_reason()
        except Exception as exc:
            block = f"ошибка проверки ключа: {exc}"
        if block:
            log.error("STATUS user=%s: сделки не открываются — %s", uid, block)
            continue
        limits = load_limits(uid)
        main_open = count_open_by_panel(uid, test=False)
        test_open = count_open_by_panel(uid, test=True)
        log.info(
            "STATUS user=%s: ключ OK demo=%s open_main=%s/%s open_test=%s/%s feed=%s "
            "(lines=%s) entry_ok=%s — %s. "
            "Стратегии: signal→executor; если мало ENTRY — смотрите SKIP (чаще ML gate).",
            uid,
            ex.demo_trading,
            main_open,
            limits.get("max_open_trades"),
            test_open,
            limits.get("test_max_open_trades"),
            "ok" if feed_ok else "MISSING",
            feed_lines,
            _recent_entry_ok,
            skips,
        )


KOLY_INTERVAL_SEC = 180.0
_koly_lock = threading.Lock()


def _spot_demo_context(login_id: str = "admin") -> str | None:
    """Demo Bybit context, the same book the test strategies use.

    Admin's demo keys live on the login id ``admin``. Other logins keep demo
    keys on ``{uid}__demo``. A live key is never used for this bot.
    """
    import tenants.trading_context as tctx

    if uses_demo_api(login_id):
        return login_id
    demo_id = tctx.demo_context_id(login_id, exchange="bybit")
    if demo_id != login_id and (
        uses_demo_api(demo_id) or tm.has_mode_secrets(login_id, "demo", exchange="bybit")
    ):
        return demo_id
    return None


def _koly_context(user_id: str) -> str | None:
    """Bybit book for this login: live when live keys exist, otherwise demo."""
    import tenants.trading_context as tctx

    if tm.has_mode_secrets(user_id, "live", exchange="bybit"):
        return tctx.live_context_id(user_id, exchange="bybit")
    if tm.has_mode_secrets(user_id, "demo", exchange="bybit"):
        return tctx.demo_context_id(user_id, exchange="bybit")
    return None


def _open_koly_short(user_id: str, pair: str, *, stake: float, sl: float, tp: float) -> None:
    import trading.koly_bot as koly_bot

    if count_open_on_pair(user_id, pair) > 0:
        return
    ex = get_exchange(user_id)
    if ex is None:
        return
    ok_claim, claim_reason = pair_entry_guard.claim_pair(
        "koly",
        pair,
        "short",
        tenant_id=user_id,
        check_bybit=(user_id == "admin"),
    )
    if not ok_claim:
        log.info("KOLY SKIP user=%s %s — %s", user_id, pair, claim_reason)
        return
    leverage = 3.0
    try:
        ensure_trades_db(user_id)
        res = ex.market_entry(
            pair=pair,
            side="short",
            stake_usdt=stake,
            leverage=leverage,
            stop_loss=sl,
            take_profit=tp,
        )
    except Exception as exc:
        pair_entry_guard.release_pair("koly", pair, "short", tenant_id=user_id)
        log.error("KOLY ORDER FAIL user=%s %s stake=%.2f — %s", user_id, pair, stake, exc)
        return
    price = float(res.get("price") or 0)
    qty = float(res.get("qty") or 0)
    try:
        insert_trade_row(
            user_id,
            pair=pair,
            strategy_id=koly_bot.TAG,
            entry_tag=koly_bot.TAG,
            is_short=True,
            open_rate=price,
            stake_amount=stake,
            amount=qty,
            leverage=leverage,
            stop_loss_ratio=sl,
            take_profit_ratio=tp,
        )
    except Exception as exc:
        log.error("KOLY DB FAIL user=%s %s: %s", user_id, pair, exc)
        _reconcile_user_positions(user_id, bot_pairs={pair})
        return
    log.info(
        "KOLY ENTRY user=%s short %s stake=%.2f price=%.6f qty=%s demo=%s",
        user_id,
        pair,
        stake,
        price,
        qty,
        getattr(ex, "demo_trading", False),
    )


def run_koly_cycle() -> None:
    """One shared screener pass, then shorts for users who turned the bot on."""
    import control.user_prefs as user_prefs
    import trading.koly_bot as koly_bot
    from scans.scan_pump_pairs import collect_koly

    enabled: list[tuple[str, dict[str, Any]]] = []
    for user in tm.load_users():
        if not user.get("enabled", True) or tm.is_demo_account(user):
            continue
        uid = str(user.get("id") or "")
        # Open to other logins later. Until then only the admin book can short.
        if uid != "admin":
            continue
        settings = user_prefs.load_koly_settings(uid)
        if not settings.get("enabled"):
            continue
        ctx = _koly_context(uid)
        if not ctx:
            log.info("KOLY SKIP user=%s — нет Bybit ключей", uid)
            continue
        enabled.append((ctx, settings))
    if not enabled:
        return
    try:
        payload = collect_koly(exchange="bybit")
    except Exception as exc:
        log.warning("koly scan: %s", exc)
        return
    hits = koly_bot.hold_hits(payload)
    log.info("koly scan holds=%s users=%s", len(hits), len(enabled))
    for ctx, settings in enabled:
        open_pairs: set[str] = set()
        ceilings: dict[str, float] = {}
        try:
            path = db_path(ctx)
            if path.is_file():
                with sqlite3.connect(path) as conn:
                    rows = conn.execute(
                        "SELECT pair FROM trades WHERE is_open=1"
                    ).fetchall()
                    closed = conn.execute(
                        """
                        SELECT pair, open_rate, close_rate, open_date, close_date
                        FROM trades
                        WHERE is_open=0
                          AND (enter_tag LIKE 'KolyShort%' OR strategy LIKE 'KolyShort%')
                        """
                    ).fetchall()
                open_pairs = {str(row[0]) for row in rows if row and row[0]}
                ceilings = koly_bot.stop_ceilings(
                    [
                        {
                            "pair": row[0],
                            "open_rate": row[1],
                            "close_rate": row[2],
                            "open_date": row[3],
                            "close_date": row[4],
                        }
                        for row in closed
                    ]
                )
        except sqlite3.Error as exc:
            log.warning("koly open pairs user=%s: %s", ctx, exc)
            continue
        tradable = koly_bot.hits_below_stop_ceiling(hits, ceilings)
        allowed = {str(hit.get("pair") or "") for hit in tradable}
        blocked = [
            str(hit.get("pair") or "")
            for hit in hits
            if str(hit.get("pair") or "") not in allowed
        ]
        if blocked:
            log.info("KOLY BLOCK user=%s above stopped entry: %s", ctx, ", ".join(blocked))
        room = koly_bot.pairs_to_short(
            tradable,
            open_pairs=open_pairs,
            open_count=count_open_trades(ctx, tag=koly_bot.TAG),
            max_open=int(settings["max_open_trades"]),
        )
        for pair in room:
            _open_koly_short(
                ctx,
                pair,
                stake=float(settings["stake_amount"]),
                sl=float(settings["stoploss"]),
                tp=float(settings["take_profit"]),
            )


def main() -> None:
    log.info("trade executor started; feed=%s exit_interval=%ss", signal_bus.feed_path(), EXIT_INTERVAL_SEC)
    last_koly = time.monotonic() - KOLY_INTERVAL_SEC
    traders = user_trading.list_active_traders("strategy")
    log.info("active traders for strategy: %s", traders or "(none)")
    if not traders:
        log.warning(
            "нет активных трейдеров — включите торговлю в Настройках и задайте Bybit API ключи"
        )
    for uid in traders:
        try:
            ensure_trades_db(uid)
        except Exception as exc:
            log.warning("ensure db user=%s: %s", uid, exc)
        ex = get_exchange(uid)
        if ex is None:
            log.warning("user=%s: API ключи не загружены", uid)
        else:
            log.info(
                "user=%s: exchange ok demo=%s base=%s",
                uid,
                getattr(ex, "demo_trading", False),
                getattr(ex, "api_base", "?"),
            )
            try:
                block = ex.trade_block_reason()
                if block:
                    log.error("user=%s: ТОРГОВЛЯ ЗАБЛОКИРОВАНА — %s", uid, block)
                else:
                    info = ex.query_api_key()
                    log.info(
                        "user=%s: API key ok note=%r readOnly=%s perms.ContractTrade=%s",
                        uid,
                        info.get("note"),
                        info.get("readOnly"),
                        (info.get("permissions") or {}).get("ContractTrade"),
                    )
            except Exception as exc:
                log.warning("user=%s: не удалось проверить права API-ключа: %s", uid, exc)
        _reconcile_user_positions(uid)
    last_line = signal_bus.read_offset()
    log.info("signal feed offset=%s", last_line)
    last_exit = 0.0
    last_status = 0.0
    exit_ctx = _exit_ctx()
    while _running:
        _touch_heartbeat()
        # Cap per loop but advance offset only through processed events —
        # truncating a full read used to skip the rest of the backlog forever.
        events, last_line = signal_bus.tail_new_events(
            last_line, limit=MAX_EVENTS_PER_LOOP
        )
        for ev in events:
            process_event(ev)
        if events:
            signal_bus.write_offset(last_line)
            log.info("processed %s signal(s), offset=%s", len(events), last_line)
        now = time.monotonic()
        if now - last_exit >= EXIT_INTERVAL_SEC:
            trade_exit_monitor.monitor_all_users(exit_ctx)
            try:
                monitor_spot_user("admin")
            except Exception as exc:
                log.warning("spot monitor: %s", exc)
            for uid in user_trading.list_active_traders("strategy"):
                try:
                    ensure_trades_db(uid)
                except Exception as exc:
                    log.warning("ensure db user=%s: %s", uid, exc)
                _reconcile_user_positions(uid)
            last_exit = now
        if now - last_koly >= KOLY_INTERVAL_SEC and _koly_lock.acquire(blocking=False):
            last_koly = now

            def _koly_job() -> None:
                try:
                    run_koly_cycle()
                except Exception as exc:
                    log.warning("koly cycle: %s", exc)
                finally:
                    _koly_lock.release()

            threading.Thread(target=_koly_job, name="koly", daemon=True).start()
        if now - last_status >= 60.0:
            _log_idle_status(traders if traders else user_trading.list_active_traders("strategy"))
            last_status = now
        time.sleep(1.0)
    signal_bus.write_offset(last_line)
    log.info("trade executor stopped at line=%s", last_line)


if __name__ == "__main__":
    main()
