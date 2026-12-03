# pragma pylint: disable=missing-docstring, invalid-name
"""Combines signals from enabled sub-strategies (see user_data/enabled_strategies.json)."""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_APP_TZ = timezone(timedelta(hours=3))  # UTC+3

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from pandas import DataFrame

import talib.abstract as ta
from ctengine.persistence import Trade
from ctengine.strategy import IStrategy

logger = logging.getLogger(__name__)

# OHLCV / signal columns skipped when snapshotting strategy indicators for entry logs.
_ENTRY_LOG_SKIP_COLS = frozenset(
    {
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "enter_long",
        "enter_short",
        "enter_tag",
        "exit_long",
        "exit_short",
        "exit_tag",
    }
)
_ENTRY_LOG_MAX_INDICATORS = 16

from AdxMomentumStrategy import AdxMomentumStrategy
from BollingerRsiStrategy import BollingerRsiStrategy
from DonchianAdxVolComboStrategy import DonchianAdxVolComboStrategy
from ElderRayStrategy import ElderRayStrategy
from FibPullbackStrategy import FibPullbackStrategy
from HeikinAshiFlipStrategy import HeikinAshiFlipStrategy
from HmaPpoAtrComboStrategy import HmaPpoAtrComboStrategy
from MacdEmaStrategy import MacdEmaStrategy
from ObvEmaCrossStrategy import ObvEmaCrossStrategy
from PsaraFlipStrategy import PsaraFlipStrategy
from SupertrendStrategy import SupertrendStrategy
from TripleEmaStrategy import TripleEmaStrategy
# 1h clones retired from live registry; keep ids/helpers for history / residual exits.
from control.htf1h_catalog import HTF1H_IDS, sltp_ratios  # noqa: E402
from trading.entry_constraints import cap_reached, test_ids, uses_full_pair_universe  # noqa: E402

_USER_DATA = Path(__file__).resolve().parent.parent
# Prefer site/user_data/ml over simulation/ml when repo root is on PYTHONPATH.
_ud = str(_USER_DATA)
if _ud in sys.path:
    sys.path.remove(_ud)
sys.path.insert(0, _ud)
# Drop shadowed simulation.ml if it was imported too early.
if "ml" in sys.modules:
    _ml_file = str(getattr(sys.modules["ml"], "__file__", "") or "")
    if "simulation" in _ml_file.replace("\\", "/"):
        del sys.modules["ml"]
        for _k in list(sys.modules):
            if _k.startswith("ml."):
                del sys.modules[_k]
from ml.gate import allow_trade_entry, get_live_ml_gate, persist_entry_ml  # noqa: E402
from _sim_live import PROD_STRATEGY_MINIMAL_ROI, PROD_STRATEGY_STOPLOSS  # noqa: E402
try:
    from _pair_guard import claim_entry, pair_busy  # noqa: E402
except Exception:  # noqa: BLE001
    def claim_entry(bot: str, pair: str, side: str) -> bool:  # type: ignore[misc]
        # Fail-closed: never open/signal if cross-bot guard cannot load.
        return False

    def pair_busy(pair: str, side: str, *, bot: str | None = None) -> str | None:  # type: ignore[misc]
        return "pair_entry_guard недоступен"

from ctengine.strategy import stoploss_from_open

def _user_data_dir(config: dict | None = None) -> Path:
    """Tenant dir when CT_ENABLED_STRATEGIES or config db_url points at tenants/{id}."""
    env = os.environ.get("CT_ENABLED_STRATEGIES")
    if env:
        return Path(env).resolve().parent
    cfg = config if isinstance(config, dict) else {}
    raw = cfg.get("user_data_dir")
    if raw:
        p = Path(str(raw))
        if p.is_dir():
            return p.resolve()
    db = str(cfg.get("db_url") or "").replace("\\", "/")
    marker = "user_data/tenants/"
    if marker in db:
        tid = db.split(marker, 1)[1].split("/")[0]
        if tid:
            return (Path(__file__).resolve().parent.parent / "tenants" / tid).resolve()
    return Path(__file__).resolve().parent.parent


def _json_in_user_data(filename: str, env_key: str, config: dict | None = None) -> Path:
    env = os.environ.get(env_key)
    if env:
        return Path(env)
    return _user_data_dir(config) / filename


# Import-time aliases (tenant env CT_ENABLED_STRATEGIES). Runtime loaders re-resolve.
ENABLED_FILE = _json_in_user_data("enabled_strategies.json", "CT_ENABLED_STRATEGIES")
DUAL_HEDGE_FILE = _json_in_user_data("dual_hedge.json", "CT_DUAL_HEDGE")
MAX_PER_STRATEGY_FILE = _json_in_user_data(
    "max_open_trades_per_strategy.json", "CT_MAX_OPEN_TRADES_PER_STRATEGY"
)
TEST_SETTINGS_FILE = _json_in_user_data("test_strategy_settings.json", "CT_TEST_STRATEGY_SETTINGS")
PLACEMENT_FILE = _json_in_user_data("strategy_ui_placement.json", "CT_STRATEGY_UI_PLACEMENT")
HEDGE_TAG_SUFFIX = ":hedge"
INV_TAG_SUFFIX = ":inv"


def is_signal_only(config: dict | None = None) -> bool:
    cfg = config if isinstance(config, dict) else {}
    if cfg.get("signal_only"):
        return True
    return os.environ.get("CT_SIGNAL_ONLY", "").strip().lower() in ("1", "true", "yes")


def _signal_needs_claim(pair: str, strategy_id: str, side: str, current_time: datetime) -> bool:
    """False when this 5m bucket was already published. Do not refresh the pair claim."""
    scripts = _ROOT / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    from trading.signal_bus import entry_recently_published  # noqa: WPS433

    return not entry_recently_published(
        pair=pair,
        strategy_id=strategy_id,
        side=side,
        timestamp=current_time,
    )


def _release_shared_claim(pair: str, side: str) -> None:
    try:
        from _pair_guard import release_entry  # noqa: WPS433

        release_entry("strategy", pair, side)
    except Exception:
        logger.exception("release shared claim failed %s", pair)


def _publish_shared_entry_signal(
    *,
    pair: str,
    side: str,
    strategy_id: str,
    rate: float,
    entry_tag: str | None,
    scenario: dict | None,
    indicators: dict[str, str],
    current_time: datetime,
    ml: dict | None = None,
) -> dict:
    scripts = _ROOT / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    from trading.signal_bus import publish_entry_signal  # noqa: WPS433

    return publish_entry_signal(
        pair=pair,
        side=side,
        strategy_id=strategy_id,
        rate=rate,
        entry_tag=entry_tag,
        scenario=scenario,
        indicators=indicators,
        ml=ml,
        timestamp=current_time,
    )


DEFAULT_TEST_SETTINGS: dict = {
    "max_open_trades": 8,
    "max_open_trades_per_strategy": 2,
    "stake_amount": 5.0,
    "stoploss": -0.02,
    "take_profit": 0.02,
}

# No test-panel strategies on prod. Fallback is empty when placement file is missing.
_FALLBACK_TEST_STRATEGY_TAGS = frozenset()

# Strategies with built-in neural gate (skip LightGBM pnl_classifier).
NEURAL_GATE_TAGS = frozenset({"GruBarrierStrategy"})


def load_test_strategy_tags() -> frozenset[str]:
    """Strategies currently in the Тестовые panel (not in main, not hidden).

    Matches pair_config_server.effective_ui_panel: anything outside main+hidden
    is treated as test (limits / stake / fallback SL-TP from test_strategy_settings).
    """
    path = _json_in_user_data("strategy_ui_placement.json", "CT_STRATEGY_UI_PLACEMENT")
    if not path.is_file():
        return _FALLBACK_TEST_STRATEGY_TAGS
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return _FALLBACK_TEST_STRATEGY_TAGS
    # Prefer full registry so promoted live strategies in the test panel get test limits.
    catalog = set(STRATEGY_REGISTRY.keys()) if STRATEGY_REGISTRY else set(_FALLBACK_TEST_STRATEGY_TAGS)
    if not catalog:
        catalog = set(_FALLBACK_TEST_STRATEGY_TAGS)
    return test_ids(catalog, data, htf_ids=HTF1H_IDS)


# Deprecated name kept for imports; prefer load_test_strategy_tags().
TEST_STRATEGY_TAGS = _FALLBACK_TEST_STRATEGY_TAGS

STRATEGY_REGISTRY: dict[str, type[IStrategy]] = {
    "PsaraFlipStrategy": PsaraFlipStrategy,
    "DonchianAdxVolComboStrategy": DonchianAdxVolComboStrategy,
    "ObvEmaCrossStrategy": ObvEmaCrossStrategy,
    "ElderRayStrategy": ElderRayStrategy,
    "HeikinAshiFlipStrategy": HeikinAshiFlipStrategy,
    "HmaPpoAtrComboStrategy": HmaPpoAtrComboStrategy,
    "AdxMomentumStrategy": AdxMomentumStrategy,
    "BollingerRsiStrategy": BollingerRsiStrategy,
    "MacdEmaStrategy": MacdEmaStrategy,
    "SupertrendStrategy": SupertrendStrategy,
    "TripleEmaStrategy": TripleEmaStrategy,
    "FibPullbackStrategy": FibPullbackStrategy,
}

# Per-tag risk for ML pack — SL/ROI as in player_scenarios (sim test).
TAG_RISK: dict[str, dict] = {
    "AltVolumeBreakoutStrategy": {
        "stoploss": -0.009,
        "tp": 0.012,
        "minimal_roi": {"0": 0.012, "25": 0.006, "75": 0.0},
    },
    "AltVolumeBreakoutTestStrategy": {
        "stoploss": -0.006,
        "tp": 0.012,
        "minimal_roi": {"0": 0.012, "60": 0.008, "180": 0.005, "480": 0.0},
    },
    "PsaraFlipStrategy": {
        "stoploss": -0.014,
        "tp": 0.022,
        "minimal_roi": {"0": 0.022, "120": 0.012, "360": 0.006, "720": 0.0},
    },
    "PsaraFlipTestStrategy": {
        "stoploss": -0.014,
        "tp": 0.02,
        "minimal_roi": {"0": 0.02, "90": 0.012, "240": 0.006, "480": 0.0},
    },
    "AtrChannelBreakoutStrategy": {"stoploss": -0.008, "tp": 0.014, "minimal_roi": {"0": 0.014, "60": 0.007, "180": 0.0}},
    "AtrChannelBreakoutTestStrategy": {
        "stoploss": -0.006,
        "tp": 0.012,
        "minimal_roi": {"0": 0.012, "45": 0.007, "120": 0.0},
    },
    "CmfZeroCrossStrategy": {"stoploss": -0.005, "tp": 0.011, "minimal_roi": {"0": 0.011, "45": 0.0055, "130": 0.0}},
    "CmfZeroCrossTestStrategy": {
        "stoploss": -0.014,
        "tp": 0.02,
        "minimal_roi": {"0": 0.02, "60": 0.012, "180": 0.006, "480": 0.0},
    },
    "ScalpEmaCrossStrategy": {"stoploss": -0.004, "tp": 0.008, "minimal_roi": {"0": 0.008, "20": 0.004, "60": 0.0}},
    "ScalpEmaCrossTestStrategy": {
        "stoploss": -0.006,
        "tp": 0.012,
        "minimal_roi": {"0": 0.012, "60": 0.008, "180": 0.005, "480": 0.0},
    },
    "GruBarrierStrategy": {
        "stoploss": -0.004,
        "tp": 0.008,
        "minimal_roi": {"0": 0.008, "20": 0.004, "60": 0.0},
    },
    "OkalaRange8020Strategy": {
        "stoploss": -0.004,
        "tp": 0.015,
        "minimal_roi": {"0": 0.015, "40": 0.008, "120": 0.0},
    },
    "ChaikinOscStrategy": {"stoploss": -0.005, "tp": 0.011, "minimal_roi": {"0": 0.011, "45": 0.0055, "130": 0.0}},
    "ChaikinOscTestStrategy": {
        "stoploss": -0.014,
        "tp": 0.02,
        "minimal_roi": {"0": 0.02, "60": 0.012, "180": 0.006, "480": 0.0},
    },
    "DonchianBreakoutStrategy": {"stoploss": -0.012, "tp": 0.018, "minimal_roi": {"0": 0.018, "90": 0.009, "240": 0.0}},
    "DonchianBreakoutTestStrategy": {
        "stoploss": -0.006,
        "tp": 0.012,
        "minimal_roi": {"0": 0.012, "60": 0.008, "180": 0.005, "480": 0.0},
    },
    "PpoSignalStrategy": {"stoploss": -0.004, "tp": 0.01, "minimal_roi": {"0": 0.01, "40": 0.005, "120": 0.0}},
    "PpoSignalTestStrategy": {
        "stoploss": -0.014,
        "tp": 0.02,
        "minimal_roi": {"0": 0.02, "60": 0.012, "180": 0.006, "480": 0.0},
    },
    "DonchianAdxVolComboStrategy": {"stoploss": -0.016, "tp": 0.018, "minimal_roi": {"0": 0.018, "70": 0.009, "200": 0.0}},
    "DonchianAdxVolComboTestStrategy": {
        "stoploss": -0.006,
        "tp": 0.012,
        "minimal_roi": {"0": 0.012, "60": 0.008, "180": 0.005, "480": 0.0},
    },
    "ObvEmaCrossStrategy": {"stoploss": -0.006, "tp": 0.012, "minimal_roi": {"0": 0.012, "55": 0.006, "160": 0.0}},
    "ObvEmaCrossTestStrategy": {
        "stoploss": -0.014,
        "tp": 0.02,
        "minimal_roi": {"0": 0.02, "60": 0.012, "180": 0.006, "480": 0.0},
    },
    "ElderRayStrategy": {"stoploss": -0.005, "tp": 0.011, "minimal_roi": {"0": 0.011, "45": 0.0055, "130": 0.0}},
    "ElderRayTestStrategy": {
        "stoploss": -0.006,
        "tp": 0.012,
        "minimal_roi": {"0": 0.012, "60": 0.008, "180": 0.005, "480": 0.0},
    },
    "ScalpMacdHistStrategy": {"stoploss": -0.006, "tp": 0.009, "minimal_roi": {"0": 0.009, "30": 0.0045, "90": 0.0}},
    "KeltnerBreakoutStrategy": {"stoploss": -0.014, "tp": 0.015, "minimal_roi": {"0": 0.015, "60": 0.008, "180": 0.0}},
    "HeikinAshiFlipStrategy": {"stoploss": -0.01, "tp": 0.011, "minimal_roi": {"0": 0.011, "45": 0.0055, "120": 0.0}},
    "VortexCrossStrategy": {"stoploss": -0.007, "tp": 0.013, "minimal_roi": {"0": 0.013, "55": 0.0065, "160": 0.0}},
    "AwesomeOscStrategy": {"stoploss": -0.005, "tp": 0.011, "minimal_roi": {"0": 0.011, "45": 0.0055, "130": 0.0}},
    "KeltnerStochVolComboStrategy": {"stoploss": -0.014, "tp": 0.015, "minimal_roi": {"0": 0.015, "55": 0.0075, "160": 0.0}},
    "TemaCrossStrategy": {"stoploss": -0.006, "tp": 0.012, "minimal_roi": {"0": 0.012, "50": 0.006, "150": 0.0}},
    "TrixSignalStrategy": {"stoploss": -0.005, "tp": 0.011, "minimal_roi": {"0": 0.011, "45": 0.0055, "130": 0.0}},
    "RocMomentumStrategy": {"stoploss": -0.004, "tp": 0.01, "minimal_roi": {"0": 0.01, "40": 0.005, "120": 0.0}},
    "HmaPpoAtrComboStrategy": {"stoploss": -0.012, "tp": 0.014, "minimal_roi": {"0": 0.014, "50": 0.007, "150": 0.0}},
    "WilliamsRReclaimStrategy": {"stoploss": -0.009, "tp": 0.01, "minimal_roi": {"0": 0.01, "40": 0.005, "100": 0.0}},
    "BbSqueezeBreakoutStrategy": {"stoploss": -0.012, "tp": 0.013, "minimal_roi": {"0": 0.013, "50": 0.006, "150": 0.0}},
    "EmaRsiAtrComboStrategy": {"stoploss": -0.012, "tp": 0.014, "minimal_roi": {"0": 0.014, "50": 0.007, "150": 0.0}},
    "AroonCrossStrategy": {"stoploss": -0.006, "tp": 0.012, "minimal_roi": {"0": 0.012, "50": 0.006, "150": 0.0}},
    "AdxMacdVolComboStrategy": {"stoploss": -0.014, "tp": 0.016, "minimal_roi": {"0": 0.016, "60": 0.008, "180": 0.0}},
    "EngulfingTrendStrategy": {"stoploss": -0.01, "tp": 0.011, "minimal_roi": {"0": 0.011, "40": 0.0055, "110": 0.0}},
    "AdxDiCrossStrategy": {"stoploss": -0.008, "tp": 0.014, "minimal_roi": {"0": 0.014, "60": 0.007, "180": 0.0}},
    "MfiReclaimStrategy": {"stoploss": -0.009, "tp": 0.01, "minimal_roi": {"0": 0.01, "40": 0.005, "110": 0.0}},
    "IchimokuTkCrossStrategy": {"stoploss": -0.01, "tp": 0.016, "minimal_roi": {"0": 0.016, "80": 0.008, "200": 0.0}},
    "SupertrendRsiObvComboStrategy": {"stoploss": -0.013, "tp": 0.015, "minimal_roi": {"0": 0.015, "55": 0.0075, "160": 0.0}},
    # Legacy Jul set — april-cut retrain (appended to pack as #32–39)
    "AdxMomentumStrategy": {
        "stoploss": -0.016,
        "tp": 0.03,
        "minimal_roi": {"0": 0.03, "180": 0.015, "480": 0.008, "960": 0},
    },
    "AdxMomentumTestStrategy": {
        "stoploss": -0.014,
        "tp": 0.02,
        "minimal_roi": {"0": 0.02, "60": 0.012, "180": 0.008, "480": 0},
    },
    "BollingerRsiStrategy": {
        "stoploss": -0.014,
        "tp": 0.025,
        "minimal_roi": {"0": 0.025, "60": 0.015, "180": 0.008, "720": 0},
    },
    "BollingerRsiTestStrategy": {
        "stoploss": -0.014,
        "tp": 0.02,
        "minimal_roi": {"0": 0.02, "60": 0.012, "180": 0.006, "480": 0.0},
    },
    "MacdEmaStrategy": {
        "stoploss": -0.019,
        "tp": 0.03,
        "minimal_roi": {"0": 0.03, "180": 0.015, "480": 0.008, "960": 0},
    },
    "MacdEmaTestStrategy": {
        "stoploss": -0.014,
        "tp": 0.02,
        "minimal_roi": {"0": 0.02, "60": 0.012, "180": 0.006, "480": 0.0},
    },
    "SupertrendStrategy": {
        "stoploss": -0.019,
        "tp": 0.03,
        "minimal_roi": {"0": 0.03, "120": 0.015, "360": 0.008, "720": 0},
    },
    "SupertrendTestStrategy": {
        "stoploss": -0.006,
        "tp": 0.016,
        "minimal_roi": {"0": 0.016, "60": 0.012, "180": 0.006, "480": 0},
    },
    "TripleEmaStrategy": {
        "stoploss": -0.019,
        "tp": 0.04,
        "minimal_roi": {"0": 0.04, "240": 0.02, "720": 0.01, "1440": 0},
    },
    "LiteRangeStrategy": {
        "stoploss": -0.012,
        "tp": 0.022,
        "minimal_roi": {"0": 0.022, "40": 0.012, "100": 0},
    },
    "LiteIntradayStrategy": {
        "stoploss": -0.016,
        "tp": 0.022,
        "minimal_roi": {"0": 0.022, "480": 0.012, "960": 0},
    },
    "FibPullbackStrategy": {
        "stoploss": -0.024,
        "tp": 0.035,
        "minimal_roi": {"0": 0.035, "360": 0.02, "720": 0.01, "1440": 0},
    },
}

MEAN_REV_ADX_TAGS = frozenset({"BollingerRsiStrategy", "BollingerRsiTestStrategy", "LiteRangeStrategy", "CriptoPairsStrategy"})

SCENARIO_BY_TAG: dict[str, dict[str, str]] = {
    "TripleEmaStrategy": {
        "scenario_id": "trend_ema",
        "scan_type": "strategy",
        "group": "trend",
        "strategy": "TripleEmaStrategy",
        "label": "EMA 50/200 (4H)",
    },
    "BollingerRsiStrategy": {
        "scenario_id": "lite_mean_rev",
        "scan_type": "strategy",
        "group": "lite",
        "strategy": "BollingerRsiStrategy",
        "label": "Mean-reversion (BB)",
    },
    "BollingerRsiTestStrategy": {
        "scenario_id": "lite_mean_rev_test",
        "scan_type": "strategy",
        "group": "lite_test",
        "strategy": "BollingerRsiTestStrategy",
        "label": "Mean-reversion (BB) (test) wide",
    },
    "AdxMomentumStrategy": {
        "scenario_id": "trend_breakout",
        "scan_type": "strategy",
        "group": "trend",
        "strategy": "AdxMomentumStrategy",
        "label": "Breakout-Retest",
    },
    "AdxMomentumTestStrategy": {
        "scenario_id": "trend_breakout_test",
        "scan_type": "strategy",
        "group": "trend_test",
        "strategy": "AdxMomentumTestStrategy",
        "label": "Breakout-Retest (test wide)",
    },
    "LiteIntradayStrategy": {
        "scenario_id": "lite_intraday",
        "scan_type": "strategy",
        "group": "lite",
        "strategy": "LiteIntradayStrategy",
        "label": "Внутридневная",
    },
    "LiteRangeStrategy": {
        "scenario_id": "lite_range",
        "scan_type": "strategy",
        "group": "lite",
        "strategy": "LiteRangeStrategy",
        "label": "Диапазонная",
    },
    "SupertrendStrategy": {
        "scenario_id": "trend_supertrend",
        "scan_type": "strategy",
        "group": "trend",
        "strategy": "SupertrendStrategy",
        "label": "Supertrend (ATR) (ML Gate)",
    },
    "SupertrendTestStrategy": {
        "scenario_id": "trend_supertrend_test",
        "scan_type": "strategy",
        "group": "trend_test",
        "strategy": "SupertrendTestStrategy",
        "label": "Supertrend (ATR) (test wide)",
    },
    "MacdEmaStrategy": {
        "scenario_id": "trend_macd_ema",
        "scan_type": "strategy",
        "group": "trend",
        "strategy": "MacdEmaStrategy",
        "label": "MACD + EMA200 (ML Gate)",
    },
    "MacdEmaTestStrategy": {
        "scenario_id": "trend_macd_ema_test",
        "scan_type": "strategy",
        "group": "trend_test",
        "strategy": "MacdEmaTestStrategy",
        "label": "MACD + EMA200 (test) wide",
    },
    "FibPullbackStrategy": {
        "scenario_id": "trend_fib",
        "scan_type": "strategy",
        "group": "trend",
        "strategy": "FibPullbackStrategy",
        "label": "Fib pullback (DCA) (ML Gate)",
    },
    "AltVolumeBreakoutStrategy": {
        "scenario_id": "scalp_liq_breakout",
        "scan_type": "strategy",
        "group": "scalp_liq",
        "strategy": "AltVolumeBreakoutStrategy",
        "label": "Alt volume breakout",
    },
    "AltVolumeBreakoutTestStrategy": {
        "scenario_id": "scalp_liq_breakout_test",
        "scan_type": "strategy",
        "group": "scalp_liq_test",
        "strategy": "AltVolumeBreakoutTestStrategy",
        "label": "Alt volume breakout (test) wide",
    },
    "PsaraFlipStrategy": {
        "scenario_id": "new_psar",
        "scan_type": "strategy",
        "group": "newset",
        "strategy": "PsaraFlipStrategy",
        "label": "Parabolic SAR flip",
    },
    "PsaraFlipTestStrategy": {
        "scenario_id": "new_psar_test",
        "scan_type": "strategy",
        "group": "newset_test",
        "strategy": "PsaraFlipTestStrategy",
        "label": "Parabolic SAR flip (test wide)",
    },
    "AtrChannelBreakoutStrategy": {
        "scenario_id": "chart3_atrch",
        "scan_type": "strategy",
        "group": "chart3",
        "strategy": "AtrChannelBreakoutStrategy",
        "label": "ATR channel breakout",
    },
    "AtrChannelBreakoutTestStrategy": {
        "scenario_id": "chart3_atrch_test",
        "scan_type": "strategy",
        "group": "chart3_test",
        "strategy": "AtrChannelBreakoutTestStrategy",
        "label": "ATR channel breakout (test wide)",
    },
    "CmfZeroCrossStrategy": {
        "scenario_id": "chart2_cmf",
        "scan_type": "strategy",
        "group": "chart2",
        "strategy": "CmfZeroCrossStrategy",
        "label": "CMF zero cross",
    },
    "CmfZeroCrossTestStrategy": {
        "scenario_id": "chart2_cmf_test",
        "scan_type": "strategy",
        "group": "chart2_test",
        "strategy": "CmfZeroCrossTestStrategy",
        "label": "CMF zero cross (test wide)",
    },
    "ScalpEmaCrossStrategy": {
        "scenario_id": "scalp_ema",
        "scan_type": "strategy",
        "group": "scalp",
        "strategy": "ScalpEmaCrossStrategy",
        "label": "Scalp EMA 8/21",
    },
    "ScalpEmaCrossTestStrategy": {
        "scenario_id": "scalp_ema_test",
        "scan_type": "strategy",
        "group": "scalp_test",
        "strategy": "ScalpEmaCrossTestStrategy",
        "label": "Scalp EMA 8/21 (test) wide",
    },
    "GruBarrierStrategy": {
        "scenario_id": "seq_gru_gate",
        "scan_type": "strategy",
        "group": "ml_seq",
        "strategy": "GruBarrierStrategy",
        "label": "GRU seq-gate (EMA)",
    },
    "OkalaRange8020Strategy": {
        "scenario_id": "pro_okala_8020",
        "scan_type": "strategy",
        "group": "protrader",
        "strategy": "OkalaRange8020Strategy",
        "label": "Okala 80/20 range (test)",
    },
    "ChaikinOscStrategy": {
        "scenario_id": "chart3_adosc",
        "scan_type": "strategy",
        "group": "chart3",
        "strategy": "ChaikinOscStrategy",
        "label": "Chaikin Oscillator",
    },
    "ChaikinOscTestStrategy": {
        "scenario_id": "chart3_adosc_test",
        "scan_type": "strategy",
        "group": "chart3_test",
        "strategy": "ChaikinOscTestStrategy",
        "label": "Chaikin Oscillator (test) wide",
    },
    "DonchianBreakoutStrategy": {
        "scenario_id": "new_donchian",
        "scan_type": "strategy",
        "group": "newset",
        "strategy": "DonchianBreakoutStrategy",
        "label": "Donchian / Turtle",
    },
    "DonchianBreakoutTestStrategy": {
        "scenario_id": "new_donchian_test",
        "scan_type": "strategy",
        "group": "newset_test",
        "strategy": "DonchianBreakoutTestStrategy",
        "label": "Donchian / Turtle (test) wide",
    },
    "PpoSignalStrategy": {
        "scenario_id": "chart3_ppo",
        "scan_type": "strategy",
        "group": "chart3",
        "strategy": "PpoSignalStrategy",
        "label": "PPO signal cross",
    },
    "PpoSignalTestStrategy": {
        "scenario_id": "chart3_ppo_test",
        "scan_type": "strategy",
        "group": "chart3_test",
        "strategy": "PpoSignalTestStrategy",
        "label": "PPO signal cross (test) wide",
    },
    "DonchianAdxVolComboStrategy": {
        "scenario_id": "combo_don_adx_vol",
        "scan_type": "strategy",
        "group": "combo",
        "strategy": "DonchianAdxVolComboStrategy",
        "label": "Donchian+ADX+Vol",
    },
    "DonchianAdxVolComboTestStrategy": {
        "scenario_id": "combo_don_adx_vol_test",
        "scan_type": "strategy",
        "group": "combo_test",
        "strategy": "DonchianAdxVolComboTestStrategy",
        "label": "Donchian+ADX+Vol (test) wide",
    },
    "ObvEmaCrossStrategy": {
        "scenario_id": "chart2_obv",
        "scan_type": "strategy",
        "group": "chart2",
        "strategy": "ObvEmaCrossStrategy",
        "label": "OBV EMA cross",
    },
    "ObvEmaCrossTestStrategy": {
        "scenario_id": "chart2_obv_test",
        "scan_type": "strategy",
        "group": "chart2_test",
        "strategy": "ObvEmaCrossTestStrategy",
        "label": "OBV EMA cross (test) wide",
    },
    "ElderRayStrategy": {
        "scenario_id": "chart3_elder",
        "scan_type": "strategy",
        "group": "chart3",
        "strategy": "ElderRayStrategy",
        "label": "Elder Ray Bull/Bear",
    },
    "ElderRayTestStrategy": {
        "scenario_id": "chart3_elder_test",
        "scan_type": "strategy",
        "group": "chart3_test",
        "strategy": "ElderRayTestStrategy",
        "label": "Elder Ray Bull/Bear (test) wide",
    },
    "ScalpMacdHistStrategy": {
        "scenario_id": "scalp_macd",
        "scan_type": "strategy",
        "group": "scalp",
        "strategy": "ScalpMacdHistStrategy",
        "label": "Scalp MACD hist",
    },
    "KeltnerBreakoutStrategy": {
        "scenario_id": "new_keltner",
        "scan_type": "strategy",
        "group": "newset",
        "strategy": "KeltnerBreakoutStrategy",
        "label": "Keltner breakout",
    },
    "HeikinAshiFlipStrategy": {
        "scenario_id": "chart_ha",
        "scan_type": "strategy",
        "group": "chart",
        "strategy": "HeikinAshiFlipStrategy",
        "label": "Heikin Ashi flip",
    },
    "VortexCrossStrategy": {
        "scenario_id": "chart2_vortex",
        "scan_type": "strategy",
        "group": "chart2",
        "strategy": "VortexCrossStrategy",
        "label": "Vortex VI+/VI−",
    },
    "AwesomeOscStrategy": {
        "scenario_id": "chart3_ao",
        "scan_type": "strategy",
        "group": "chart3",
        "strategy": "AwesomeOscStrategy",
        "label": "Awesome Oscillator",
    },
    "KeltnerStochVolComboStrategy": {
        "scenario_id": "combo_kc_stoch_vol",
        "scan_type": "strategy",
        "group": "combo",
        "strategy": "KeltnerStochVolComboStrategy",
        "label": "Keltner+Stoch+Vol",
    },
    "TemaCrossStrategy": {
        "scenario_id": "chart3_tema",
        "scan_type": "strategy",
        "group": "chart3",
        "strategy": "TemaCrossStrategy",
        "label": "TEMA fast/slow",
    },
    "TrixSignalStrategy": {
        "scenario_id": "chart2_trix",
        "scan_type": "strategy",
        "group": "chart2",
        "strategy": "TrixSignalStrategy",
        "label": "TRIX signal cross",
    },
    "RocMomentumStrategy": {
        "scenario_id": "chart3_roc",
        "scan_type": "strategy",
        "group": "chart3",
        "strategy": "RocMomentumStrategy",
        "label": "ROC momentum",
    },
    "HmaPpoAtrComboStrategy": {
        "scenario_id": "combo_hma_ppo_atr",
        "scan_type": "strategy",
        "group": "combo",
        "strategy": "HmaPpoAtrComboStrategy",
        "label": "HMA+PPO+ATR",
    },
    "WilliamsRReclaimStrategy": {
        "scenario_id": "chart_willr",
        "scan_type": "strategy",
        "group": "chart",
        "strategy": "WilliamsRReclaimStrategy",
        "label": "Williams %R reclaim",
    },
    "BbSqueezeBreakoutStrategy": {
        "scenario_id": "chart_squeeze",
        "scan_type": "strategy",
        "group": "chart",
        "strategy": "BbSqueezeBreakoutStrategy",
        "label": "BB squeeze breakout",
    },
    "EmaRsiAtrComboStrategy": {
        "scenario_id": "combo_ema_rsi_atr",
        "scan_type": "strategy",
        "group": "combo",
        "strategy": "EmaRsiAtrComboStrategy",
        "label": "EMA+RSI+ATR triad",
    },
    "AroonCrossStrategy": {
        "scenario_id": "chart2_aroon",
        "scan_type": "strategy",
        "group": "chart2",
        "strategy": "AroonCrossStrategy",
        "label": "Aroon Up/Down cross",
    },
    "AdxMacdVolComboStrategy": {
        "scenario_id": "combo_adx_macd_vol",
        "scan_type": "strategy",
        "group": "combo",
        "strategy": "AdxMacdVolComboStrategy",
        "label": "ADX+MACD+Vol",
    },
    "EngulfingTrendStrategy": {
        "scenario_id": "chart2_engulf",
        "scan_type": "strategy",
        "group": "chart2",
        "strategy": "EngulfingTrendStrategy",
        "label": "Engulfing + EMA",
    },
    "AdxDiCrossStrategy": {
        "scenario_id": "chart_adxdi",
        "scan_type": "strategy",
        "group": "chart",
        "strategy": "AdxDiCrossStrategy",
        "label": "ADX DI+/DI− cross",
    },
    "MfiReclaimStrategy": {
        "scenario_id": "chart2_mfi",
        "scan_type": "strategy",
        "group": "chart2",
        "strategy": "MfiReclaimStrategy",
        "label": "MFI reclaim",
    },
    "IchimokuTkCrossStrategy": {
        "scenario_id": "new_ichimoku",
        "scan_type": "strategy",
        "group": "newset",
        "strategy": "IchimokuTkCrossStrategy",
        "label": "Ichimoku TK cross",
    },
    "SupertrendRsiObvComboStrategy": {
        "scenario_id": "combo_st_rsi_obv",
        "scan_type": "strategy",
        "group": "combo",
        "strategy": "SupertrendRsiObvComboStrategy",
        "label": "Supertrend+RSI+OBV",
    },
}


def load_enabled_map() -> dict[str, bool]:
    if not ENABLED_FILE.is_file():
        return {sid: sid == "CriptoPairsStrategy" for sid in STRATEGY_REGISTRY}
    data = json.loads(ENABLED_FILE.read_text(encoding="utf-8"))
    enabled = data.get("enabled", {})
    return {sid: bool(enabled.get(sid, False)) for sid in STRATEGY_REGISTRY}


def load_inverted_map() -> dict[str, bool]:
    if not ENABLED_FILE.is_file():
        return {sid: False for sid in STRATEGY_REGISTRY}
    try:
        data = json.loads(ENABLED_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {sid: False for sid in STRATEGY_REGISTRY}
    inverted = data.get("inverted", {})
    return {sid: bool(inverted.get(sid, False)) for sid in STRATEGY_REGISTRY}


def load_strategy_pairs_map() -> dict[str, list[str] | None]:
    """Per-strategy tickers. Missing key = unrestricted; [] = no pairs; list = allowlist."""
    if not ENABLED_FILE.is_file():
        return {}
    try:
        data = json.loads(ENABLED_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    raw = data.get("pairs")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str] | None] = {}
    for sid, val in raw.items():
        if not isinstance(val, list):
            continue
        pairs: list[str] = []
        seen: set[str] = set()
        for item in val:
            p = str(item or "").strip()
            if not p or p in seen:
                continue
            seen.add(p)
            pairs.append(p)
        out[str(sid)] = pairs
    return out


_PAIR_POLICY_CACHE: tuple[float, dict[str, set[str] | None]] | None = None


def _read_user_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _pair_policy() -> dict[str, set[str] | None]:
    """Per strategy: None = every whitelist pair, else the main-panel ticker union.

    A strategy uses all pairs when any user has it enabled in the test panel.
    Main-only strategies keep the tickers those users selected.
    """
    global _PAIR_POLICY_CACHE
    now = time.monotonic()
    if _PAIR_POLICY_CACHE is not None and now - _PAIR_POLICY_CACHE[0] < 30.0:
        return _PAIR_POLICY_CACHE[1]
    policy: dict[str, set[str] | None] = {}

    def consider(user_dir: Path) -> None:
        enabled_doc = _read_user_json(user_dir / "enabled_strategies.json")
        enabled = enabled_doc.get("enabled") or {}
        if not isinstance(enabled, dict):
            return
        placement = _read_user_json(user_dir / "strategy_ui_placement.json")
        stored_pairs = enabled_doc.get("pairs") if isinstance(enabled_doc.get("pairs"), dict) else {}
        for sid, on in enabled.items():
            if not on:
                continue
            sid = str(sid)
            if policy.get(sid) is None and sid in policy:
                continue
            if uses_full_pair_universe(sid, placement):
                policy[sid] = None
                continue
            bucket = policy.get(sid)
            if bucket is None and sid in policy:
                continue
            if not isinstance(bucket, set):
                bucket = set()
                policy[sid] = bucket
            for item in stored_pairs.get(sid) or []:
                pair = str(item or "").strip()
                if pair:
                    bucket.add(pair)

    user_data = Path(__file__).resolve().parents[1]
    consider(user_data)
    tenants = user_data / "tenants"
    if tenants.is_dir():
        for tenant in tenants.iterdir():
            if tenant.is_dir():
                consider(tenant)
    _PAIR_POLICY_CACHE = (now, policy)
    return policy


def strategy_allows_pair(strategy_id: str, pair: str) -> bool:
    """Test panel: any pair on the engine whitelist. Main panel: selected tickers only."""
    policy = _pair_policy()
    if strategy_id in policy:
        allowed = policy[strategy_id]
        if allowed is None:
            return True
        return pair in allowed
    allowed_list = load_strategy_pairs_map().get(strategy_id)
    if allowed_list is None:
        return True
    return pair in allowed_list


def load_trained_risk_map() -> dict[str, bool]:
    """Per-strategy: use TAG_RISK (sim/train SL+ROI) when True; else global config risk."""
    defaults = {sid: (sid in TAG_RISK) for sid in STRATEGY_REGISTRY}
    if not ENABLED_FILE.is_file():
        return defaults
    try:
        data = json.loads(ENABLED_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return defaults
    stored = data.get("trained_risk") or {}
    out = dict(defaults)
    for sid in STRATEGY_REGISTRY:
        if sid in stored:
            out[sid] = bool(stored[sid])
        # Strategies without TAG_RISK cannot use trained risk.
        if sid not in TAG_RISK:
            out[sid] = False
    return out


def htf_risk_ratios(tag: str) -> tuple[float, float] | None:
    """Selected 1h stop/take. File override, else the panel default."""
    if tag not in HTF1H_IDS:
        return None
    stored = None
    if ENABLED_FILE.is_file():
        try:
            data = json.loads(ENABLED_FILE.read_text(encoding="utf-8"))
            bucket = data.get("sltp") if isinstance(data, dict) else None
            if isinstance(bucket, dict):
                stored = bucket.get(tag)
        except (json.JSONDecodeError, OSError):
            stored = None
    return sltp_ratios(tag, stored if isinstance(stored, dict) else None)


def tag_uses_trained_risk(tag: str) -> bool:
    if tag not in TAG_RISK:
        return False
    return bool(load_trained_risk_map().get(tag, True))


def load_dual_hedge_enabled() -> bool:
    if not DUAL_HEDGE_FILE.is_file():
        return False
    try:
        data = json.loads(DUAL_HEDGE_FILE.read_text(encoding="utf-8"))
        return bool(data.get("enabled", False))
    except (json.JSONDecodeError, OSError):
        return False


def load_max_open_trades_per_strategy(config: dict | None = None) -> int:
    """Max concurrent open trades sharing the same strategy enter_tag. 0 = unlimited."""
    path = _json_in_user_data(
        "max_open_trades_per_strategy.json", "CT_MAX_OPEN_TRADES_PER_STRATEGY", config
    )
    if not path.is_file():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return max(0, int(data.get("value", 0)))
    except (json.JSONDecodeError, OSError, TypeError, ValueError):
        return 0


def load_test_strategy_settings(config: dict | None = None) -> dict:
    """Isolated test-block limits / stake / fallback SL-TP (no bot reload)."""
    out = dict(DEFAULT_TEST_SETTINGS)
    path = _json_in_user_data(
        "test_strategy_settings.json", "CT_TEST_STRATEGY_SETTINGS", config
    )
    if not path.is_file():
        return out
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, TypeError):
        return out
    if not isinstance(data, dict):
        return out
    try:
        if "max_open_trades" in data:
            out["max_open_trades"] = max(0, int(data["max_open_trades"]))
        if "max_open_trades_per_strategy" in data:
            out["max_open_trades_per_strategy"] = max(0, int(data["max_open_trades_per_strategy"]))
        if "stake_amount" in data:
            out["stake_amount"] = float(data["stake_amount"])
        if "stoploss" in data:
            out["stoploss"] = -abs(float(data["stoploss"]))
        if "take_profit" in data:
            out["take_profit"] = abs(float(data["take_profit"]))
    except (TypeError, ValueError):
        return dict(DEFAULT_TEST_SETTINGS)
    return out


def is_test_strategy_tag(tag: str | None) -> bool:
    return bool(tag) and str(tag) in load_test_strategy_tags()


def count_open_trades_for_tag(tag: str) -> int:
    if not tag:
        return 0
    n = 0
    for trade in Trade.get_open_trades():
        if base_enter_tag(trade.enter_tag) == tag:
            n += 1
    return n


def count_open_test_trades() -> int:
    n = 0
    for trade in Trade.get_open_trades():
        if is_test_strategy_tag(base_enter_tag(trade.enter_tag)):
            n += 1
    return n


def base_enter_tag(tag: str | None) -> str:
    """Strip :inv / :hedge suffixes to get the strategy id."""
    if not tag:
        return ""
    t = str(tag)
    changed = True
    while changed:
        changed = False
        for suffix in (HEDGE_TAG_SUFFIX, INV_TAG_SUFFIX):
            if t.endswith(suffix):
                t = t[: -len(suffix)]
                changed = True
    return t


def _fmt_entry_num(value: Any) -> str:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(x):
        return str(value)
    ax = abs(x)
    if ax >= 1000:
        return f"{x:.2f}"
    if ax >= 1:
        return f"{x:.4f}".rstrip("0").rstrip(".")
    if ax >= 0.0001:
        return f"{x:.6f}".rstrip("0").rstrip(".")
    return f"{x:.8g}"


def _row_indicator_snapshot(row, *, max_items: int = _ENTRY_LOG_MAX_INDICATORS) -> dict[str, str]:
    """Pick readable numeric indicator fields from a strategy indicator row."""
    preferred_order = (
        "sar",
        "supertrend",
        "st",
        "rsi",
        "rsi_14",
        "adx",
        "ema20",
        "ema50",
        "ema50_m",
        "macd",
        "macdsignal",
        "macdhist",
        "cmf",
        "obv",
        "obv_ema",
        "ppo",
        "atr",
        "bb_lower",
        "bb_mid",
        "bb_upper",
        "don_high",
        "don_mid",
        "don_low",
        "vol_sma",
        "range_pos_1h",
        "above_sar",
        "st_dir",
    )
    cols = [str(c) for c in row.index]
    ranked: list[str] = []
    for name in preferred_order:
        for col in cols:
            if col == name or col.lower() == name or col.lower().startswith(name + "_"):
                if col not in ranked:
                    ranked.append(col)
    for col in cols:
        if col not in ranked:
            ranked.append(col)

    out: dict[str, str] = {}
    for name in ranked:
        if name in _ENTRY_LOG_SKIP_COLS or name.startswith("enter_") or name.startswith("exit_"):
            continue
        if name.endswith("_prev"):
            continue
        val = row[name]
        try:
            if hasattr(val, "item"):
                val = val.item()
        except (ValueError, AttributeError):
            pass
        if isinstance(val, bool):
            out[name] = "1" if val else "0"
        else:
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(num):
                continue
            out[name] = _fmt_entry_num(num)
        if len(out) >= max_items:
            break
    return out


class MultiStrategyRouter(IStrategy):
    INTERFACE_VERSION = 3

    can_short = True
    timeframe = "5m"
    process_only_new_candles = True
    # 960 so a 1h informative series covers EMA200 on 1h and on the nested 4h.
    startup_candle_count = 960

    minimal_roi = PROD_STRATEGY_MINIMAL_ROI
    stoploss = PROD_STRATEGY_STOPLOSS
    trailing_stop = False
    # Must be True: ctengine only calls custom_exit inside the use_exit_signal branch.
    # populate_exit_trend stays empty — exits come from per-tag custom_exit (SAR flip / retest_fail).
    use_exit_signal = True
    use_custom_stoploss = True
    use_custom_roi = True
    use_custom_exit = True

    # Block entries when market is trending (mean-reversion only)
    adx_max_entry = 25

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._instances: dict[str, IStrategy] = {}
        sl = config.get("stoploss")
        if sl is not None:
            self.stoploss = float(sl)
        roi = config.get("minimal_roi")
        if isinstance(roi, dict) and roi:
            self.minimal_roi = dict(roi)

    @property
    def dual_hedge_entries(self) -> bool:
        """When True, each entry signal opens primary + opposite hedge leg."""
        return load_dual_hedge_enabled()

    def _enabled_ids(self) -> list[str]:
        # Shared signal-engine: emit for union of strategies enabled by any active trader.
        # Per-user filtering happens in trade_executor.
        if is_signal_only(self.config):
            try:
                import control.user_prefs as up
                import control.user_trading as ut

                traders = ut.list_active_traders("strategy")
                return up.union_enabled_strategy_ids(
                    list(STRATEGY_REGISTRY.keys()), traders
                )
            except Exception as exc:
                logger.warning("union enabled ids failed, using local file: %s", exc)
        enabled = load_enabled_map()
        return [sid for sid, on in enabled.items() if on]

    def _get_instance(self, strategy_id: str) -> IStrategy:
        if strategy_id not in self._instances:
            inst = STRATEGY_REGISTRY[strategy_id](self.config)
            inst.dp = self.dp
            self._instances[strategy_id] = inst
        else:
            self._instances[strategy_id].dp = self.dp
        return self._instances[strategy_id]

    def informative_pairs(self):
        if not any(sid in HTF1H_IDS for sid in self._enabled_ids()):
            return []
        try:
            pairs = list(self.dp.current_whitelist())
        except Exception:
            return []
        return [(pair, "1h") for pair in pairs]

    def _strategy_indicator_snapshot(self, tag: str, pair: str) -> dict[str, str]:
        """Recompute sub-strategy indicators for the pair and snapshot the last candle."""
        if not tag or tag not in STRATEGY_REGISTRY:
            return {}
        try:
            ohlcv = self.dp.get_pair_dataframe(pair, self.timeframe)
        except Exception:
            ohlcv = None
        if ohlcv is None or getattr(ohlcv, "empty", True):
            try:
                ohlcv, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            except Exception:
                return {}
        if ohlcv is None or ohlcv.empty:
            return {}
        try:
            inst = self._get_instance(tag)
            ind_df = inst.populate_indicators(ohlcv.copy(), {"pair": pair})
            if ind_df is None or ind_df.empty:
                return {}
            return _row_indicator_snapshot(ind_df.iloc[-1])
        except Exception as exc:
            logger.debug("entry indicator snapshot failed %s %s: %s", tag, pair, exc)
            return {}

    def _log_strategy_entry(
        self,
        *,
        strategy_id: str,
        pair: str,
        side: str,
        rate: float,
        stake_usdt: float | None = None,
        amount: float | None = None,
        entry_tag: str | None = None,
    ) -> None:
        side_l = (side or "").lower()
        side_ru = (
            "лонг"
            if side_l in ("long", "buy")
            else "шорт"
            if side_l in ("short", "sell")
            else side_l
        )
        indicators = self._strategy_indicator_snapshot(base_enter_tag(strategy_id), pair)
        ind_txt = ", ".join(f"{k}={v}" for k, v in indicators.items()) if indicators else "н/д"
        stake_txt = _fmt_entry_num(stake_usdt) if stake_usdt is not None else "н/д"
        amount_txt = _fmt_entry_num(amount) if amount is not None else "н/д"
        tag_txt = entry_tag or strategy_id
        when = datetime.now(timezone.utc).astimezone(_APP_TZ).strftime("%Y-%m-%d %H:%M:%S")
        logger.info(
            "Стратегия %s на паре %s вошла в %s по цене %s, стоимость ~%s USDT "
            "(amount=%s, tag=%s, время=%s UTC+3). Индикаторы: %s",
            strategy_id,
            pair,
            side_ru,
            _fmt_entry_num(rate),
            stake_txt,
            amount_txt,
            tag_txt,
            when,
            ind_txt,
        )

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["adx"] = ta.ADX(dataframe, timeperiod=14)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        dataframe["enter_tag"] = ""

        pair = str((metadata or {}).get("pair") or "")
        try:
            from _pair_guard import pair_open_elsewhere

            if pair_open_elsewhere("strategy", pair):
                return dataframe
        except Exception:
            logger.exception("strategy open-elsewhere check failed for %s", pair)

        # Invert is per-user in trade-executor (UI «Инвертировать»), not from the
        # shared enabled_strategies.json — otherwise admin invert would flip everyone.
        for sid in self._enabled_ids():
            if pair and not strategy_allows_pair(sid, pair):
                continue
            strat = self._get_instance(sid)
            df = strat.populate_indicators(dataframe.copy(), metadata)
            df = strat.populate_entry_trend(df, metadata)

            long_mask = df.get("enter_long", 0).fillna(0).astype(int) == 1
            short_mask = df.get("enter_short", 0).fillna(0).astype(int) == 1
            tag = sid

            first_long = long_mask & (dataframe["enter_long"] != 1)
            first_short = short_mask & (dataframe["enter_short"] != 1)
            dataframe.loc[first_long, "enter_tag"] = tag
            dataframe.loc[first_short, "enter_tag"] = tag
            dataframe.loc[long_mask, "enter_long"] = 1
            dataframe.loc[short_mask, "enter_short"] = 1

        ranging = dataframe["adx"] < self.adx_max_entry
        base_tags = (
            dataframe["enter_tag"]
            .astype(str)
            .map(lambda t: base_enter_tag(t) if t and t != "nan" else "")
        )
        for side_col in ("enter_long", "enter_short"):
            mask = (dataframe[side_col] == 1) & base_tags.isin(MEAN_REV_ADX_TAGS)
            block = mask & ~ranging
            dataframe.loc[block, side_col] = 0
            dataframe.loc[block, "enter_tag"] = ""

        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        return dataframe

    def _pair_ohlcv(self, pair: str) -> DataFrame | None:
        try:
            df = self.dp.get_pair_dataframe(pair, self.timeframe)
        except Exception:
            df = None
        if df is None or getattr(df, "empty", True):
            try:
                df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            except Exception:
                return None
        if df is None or getattr(df, "empty", True):
            return None
        return df

    def custom_exit(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        **kwargs,
    ) -> str | bool | None:
        """Per-tag exits (SAR flip / failed retest) without global exit_signal."""
        tag = base_enter_tag(trade.enter_tag)
        if tag not in STRATEGY_REGISTRY:
            return None
        inst = self._get_instance(tag)
        fn = getattr(inst, "exit_reason_from_ohlcv", None)
        if not callable(fn):
            return None
        df = self._pair_ohlcv(pair)
        if df is None:
            return None
        return fn(df, trade, current_rate)

    def leverage(
        self,
        pair: str,
        current_time,
        current_rate: float,
        proposed_leverage: float,
        max_leverage: float,
        entry_tag,
        side: str,
        **kwargs,
    ) -> float:
        tag = base_enter_tag(entry_tag)
        if tag in STRATEGY_REGISTRY:
            return self._get_instance(tag).leverage(
                pair, current_time, current_rate, proposed_leverage, max_leverage, tag, side, **kwargs
            )
        return min(3.0, max_leverage)

    def custom_stake_amount(
        self,
        pair: str,
        current_time: datetime,
        current_rate: float,
        proposed_stake: float,
        min_stake: float | None,
        max_stake: float,
        leverage: float,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float:
        tag = base_enter_tag(entry_tag)
        if not is_test_strategy_tag(tag):
            return proposed_stake
        stake = float(load_test_strategy_settings(self.config).get("stake_amount") or proposed_stake)
        if min_stake is not None:
            stake = max(float(min_stake), stake)
        return min(stake, float(max_stake))

    def custom_stoploss(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        current_rate: float,
        current_profit: float,
        after_fill: bool,
        **kwargs,
    ) -> float | None:
        tag = base_enter_tag(trade.enter_tag)
        sl: float | None = None
        htf = htf_risk_ratios(tag)
        if htf is not None:
            sl = htf[0]
        elif tag_uses_trained_risk(tag):
            risk = TAG_RISK.get(tag)
            if risk:
                sl = float(risk["stoploss"])
        elif is_test_strategy_tag(tag):
            sl = float(
                load_test_strategy_settings(self.config).get("stoploss")
                or DEFAULT_TEST_SETTINGS["stoploss"]
            )
        if tag in STRATEGY_REGISTRY:
            inst = self._get_instance(tag)
            fn = getattr(inst, "custom_stoploss_from_ohlcv", None)
            if callable(fn):
                df = self._pair_ohlcv(pair)
                if df is not None:
                    try:
                        dyn = fn(df, trade, current_rate, current_profit)
                        if dyn is not None and math.isfinite(float(dyn)):
                            dyn_f = float(dyn)
                            sl = dyn_f if sl is None else max(dyn_f, sl)
                    except Exception:
                        pass
        if sl is None:
            return None
        return stoploss_from_open(
            sl,
            current_profit,
            is_short=trade.is_short,
            leverage=float(trade.leverage or 1.0),
        )

    def custom_roi(
        self,
        pair: str,
        trade: Trade,
        current_time: datetime,
        trade_duration: int,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float | None:
        tag = base_enter_tag(entry_tag or trade.enter_tag)
        htf = htf_risk_ratios(tag)
        if htf is not None:
            return htf[1]
        if tag_uses_trained_risk(tag):
            risk = TAG_RISK.get(tag)
            if not risk:
                return None
            roi_map = risk.get("minimal_roi")
            if isinstance(roi_map, dict) and roi_map:
                keys = sorted((int(k), float(v)) for k, v in roi_map.items())
                chosen = float(keys[0][1])
                for mins, val in keys:
                    if trade_duration >= mins:
                        chosen = val
                return chosen
            return float(risk["tp"])
        if is_test_strategy_tag(tag):
            return float(
                load_test_strategy_settings(self.config).get("take_profit")
                or DEFAULT_TEST_SETTINGS["take_profit"]
            )
        return None

    def confirm_trade_entry(
        self,
        pair: str,
        order_type: str,
        amount: float,
        rate: float,
        time_in_force: str,
        current_time: datetime,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> bool:
        tag = base_enter_tag(entry_tag)
        # Hedge leg always follows the primary — do not re-check ML / cooldown / per-tag cap.
        if entry_tag and HEDGE_TAG_SUFFIX in str(entry_tag):
            return not is_signal_only(self.config)
        if tag and not strategy_allows_pair(tag, pair):
            logger.info(
                "entry blocked (strategy tickers): %s not in pairs for %s",
                pair,
                tag,
            )
            return False
        if is_signal_only(self.config):
            if tag in STRATEGY_REGISTRY:
                inst = self._get_instance(tag)
                cooldown = getattr(inst, "pair_in_cooldown", None)
                if callable(cooldown) and cooldown(pair, current_time):
                    return False
            if not _signal_needs_claim(pair, tag or "", side, current_time):
                return False
            # Claim early (not only read-only busy check) so Finder/Grid lose the
            # race before the signal reaches trade-executor.
            if not claim_entry("strategy", pair, side):
                logger.info(
                    "SIGNAL skipped (pair claim): %s %s %s",
                    tag or "unknown",
                    side,
                    pair,
                )
                return False
            scenario = SCENARIO_BY_TAG.get(tag)
            indicators = self._strategy_indicator_snapshot(tag, pair)
            ml_payload: dict = {}
            if tag in NEURAL_GATE_TAGS:
                # Built-in seq gate already filtered entries — don't re-score LightGBM.
                ml_payload = {
                    "predicted": "profit",
                    "confidence_profit": 0.99,
                    "confidence_loss": 0.01,
                    "ready": True,
                    "model_scope": "builtin:seq_gate",
                }
            elif scenario:
                df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
                test_tag = is_test_strategy_tag(tag)
                if test_tag:
                    test_cfg = load_test_strategy_settings(self.config)
                    stake = float(test_cfg.get("stake_amount") or self.config.get("stake_amount") or 5)
                    sl = float(test_cfg.get("stoploss") or self.stoploss)
                    roi = {"0": float(test_cfg.get("take_profit") or 0.05)}
                else:
                    stake = float(self.config.get("stake_amount") or 5)
                    sl = float(self.stoploss)
                    roi = dict(self.minimal_roi)
                try:
                    ml = get_live_ml_gate().score_trade_entry(
                        scenario=scenario,
                        pair=pair,
                        rate=float(rate),
                        side=side,
                        current_time=current_time,
                        stake_usdt=stake,
                        stoploss=sl,
                        minimal_roi=roi,
                        timeframe=self.timeframe,
                        ohlcv_df=df,
                    )
                    ml_payload = {
                        k: ml.get(k)
                        for k in (
                            "predicted",
                            "confidence_profit",
                            "confidence_loss",
                            "ready",
                            "model_scope",
                        )
                    }
                except Exception as exc:
                    logger.warning("signal ml score failed %s %s: %s", tag, pair, exc)
            try:
                published = _publish_shared_entry_signal(
                    pair=pair,
                    side=side,
                    strategy_id=tag,
                    rate=float(rate),
                    entry_tag=entry_tag,
                    scenario=scenario,
                    indicators=indicators,
                    current_time=current_time,
                    ml=ml_payload,
                )
                if isinstance(published, dict) and published.get("event") == "entry_signal_deduped":
                    _release_shared_claim(pair, side)
                    return False
                ml_pred = ml_payload.get("predicted") or "?"
                ml_conf = float(ml_payload.get("confidence_profit") or 0) * 100
                logger.info(
                    "SIGNAL → executor: %s %s %s rate=%s ml pred=%s profit_conf=%.1f%% "
                    "(сделку откроет trade-executor, если пройдёт gate/лимиты; "
                    "в UI: Логи → Исполнитель)",
                    tag or "unknown",
                    side,
                    pair,
                    rate,
                    ml_pred,
                    ml_conf,
                )
            except Exception as exc:
                _release_shared_claim(pair, side)
                logger.warning("signal publish failed %s %s: %s", tag, pair, exc)
            return False
        test_tag = is_test_strategy_tag(tag)
        if test_tag:
            test_cfg = load_test_strategy_settings(self.config)
            test_cap = int(test_cfg.get("max_open_trades") or 0)
            if cap_reached(count_open_test_trades(), test_cap):
                return False
            per_test = int(test_cfg.get("max_open_trades_per_strategy") or 0)
            if per_test > 0 and tag and count_open_trades_for_tag(tag) >= per_test:
                return False
        else:
            per_strat_limit = load_max_open_trades_per_strategy(self.config)
            if per_strat_limit > 0 and tag and count_open_trades_for_tag(tag) >= per_strat_limit:
                return False
        if tag in STRATEGY_REGISTRY:
            inst = self._get_instance(tag)
            cooldown = getattr(inst, "pair_in_cooldown", None)
            if callable(cooldown) and cooldown(pair, current_time):
                return False
        scenario = SCENARIO_BY_TAG.get(tag)
        if not scenario:
            return claim_entry("strategy", pair, side)
        if tag in NEURAL_GATE_TAGS:
            return claim_entry("strategy", pair, side)
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if test_tag:
            test_cfg = load_test_strategy_settings(self.config)
            stake = float(test_cfg.get("stake_amount") or self.config.get("stake_amount") or 0)
        else:
            stake = float(self.config.get("stake_amount") or 0)
        htf = htf_risk_ratios(tag)
        if htf is not None:
            sl = htf[0]
            roi = {"0": htf[1]}
        elif tag_uses_trained_risk(tag):
            risk = TAG_RISK.get(tag) or {}
            sl = float(risk.get("stoploss", self.stoploss))
            tp = risk.get("tp")
            if isinstance(risk.get("minimal_roi"), dict) and risk["minimal_roi"]:
                roi = {str(k): float(v) for k, v in risk["minimal_roi"].items()}
            else:
                roi = {"0": float(tp)} if tp is not None else dict(self.minimal_roi)
        elif test_tag:
            test_cfg = load_test_strategy_settings(self.config)
            sl = float(test_cfg.get("stoploss") or self.stoploss)
            roi = {"0": float(test_cfg.get("take_profit") or 0.05)}
        else:
            sl = float(self.stoploss)
            roi = dict(self.minimal_roi)
        if not allow_trade_entry(
            scenario=scenario,
            pair=pair,
            rate=rate,
            side=side,
            current_time=current_time,
            stake_usdt=stake,
            stoploss=sl,
            minimal_roi=roi,
            timeframe=self.timeframe,
            ohlcv_df=df,
        ):
            return False
        return claim_entry("strategy", pair, side)

    def order_filled(
        self,
        pair: str,
        trade: Trade,
        order,
        current_time: datetime,
        **kwargs,
    ) -> None:
        if order.ft_order_side != trade.entry_side:
            return
        tag = base_enter_tag(trade.enter_tag)
        side = "short" if trade.is_short else "long"
        fill_rate = float(
            getattr(order, "average", None)
            or getattr(order, "price", None)
            or trade.open_rate
            or 0
        )
        stake = float(getattr(trade, "stake_amount", None) or 0)
        amount = float(getattr(trade, "amount", None) or getattr(order, "filled", None) or 0)
        self._log_strategy_entry(
            strategy_id=tag or str(trade.enter_tag or "unknown"),
            pair=pair,
            side=side,
            rate=fill_rate,
            stake_usdt=stake,
            amount=amount,
            entry_tag=trade.enter_tag,
        )
        scenario = SCENARIO_BY_TAG.get(tag)
        if not scenario:
            return
        test_tag = is_test_strategy_tag(tag)
        if test_tag:
            test_cfg = load_test_strategy_settings(self.config)
            stake_cfg = float(test_cfg.get("stake_amount") or self.config.get("stake_amount") or 0)
        else:
            stake_cfg = float(self.config.get("stake_amount") or 0)
        htf = htf_risk_ratios(tag)
        if htf is not None:
            sl = htf[0]
            roi = {"0": htf[1]}
        elif tag_uses_trained_risk(tag):
            risk = TAG_RISK.get(tag) or {}
            sl = float(risk.get("stoploss", self.stoploss))
            tp = risk.get("tp")
            if isinstance(risk.get("minimal_roi"), dict) and risk["minimal_roi"]:
                roi = {str(k): float(v) for k, v in risk["minimal_roi"].items()}
            else:
                roi = {"0": float(tp)} if tp is not None else dict(self.minimal_roi)
        elif test_tag:
            test_cfg = load_test_strategy_settings(self.config)
            sl = float(test_cfg.get("stoploss") or self.stoploss)
            roi = {"0": float(test_cfg.get("take_profit") or 0.05)}
        else:
            sl = float(self.stoploss)
            roi = dict(self.minimal_roi)
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        persist_entry_ml(
            trade,
            scenario=scenario,
            ohlcv_df=df,
            current_time=current_time,
            stake_usdt=stake_cfg,
            stoploss=sl,
            minimal_roi=roi,
            timeframe=self.timeframe,
        )
