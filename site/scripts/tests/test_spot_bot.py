#!/usr/bin/env python3
"""Spot strategy lane: long only, 15 USDT, same exit ratios the futures book uses."""
from __future__ import annotations
import sys
from pathlib import Path as _BootstrapPath

_scripts_root = _BootstrapPath(__file__).resolve().parents[1]
if str(_scripts_root) not in sys.path:
    sys.path.insert(0, str(_scripts_root))

import unittest

from trading.spot_bot import (
    exit_reason,
    normalize_settings,
    plan_spot_entry,
    sell_qty,
    spot_pair,
    strategy_allowed,
)


class SpotBotTest(unittest.TestCase):
    def test_perp_pair_becomes_spot_pair(self) -> None:
        self.assertEqual(spot_pair("BLUR/USDT:USDT"), "BLUR/USDT")
        self.assertEqual(spot_pair("BTC/USDT"), "BTC/USDT")
        self.assertEqual(spot_pair(""), "")

    def test_long_signal_buys_fifteen_usdt_until_the_book_is_full(self) -> None:
        event = {"pair": "BLUR/USDT:USDT", "side": "long", "entry_tag": "PsaraFlipStrategy"}
        plan = plan_spot_entry(
            event,
            open_pairs=set(),
            open_count=0,
            max_open=8,
            stake=15,
        )
        self.assertEqual(plan, {"pair": "BLUR/USDT", "tag": "PsaraFlipStrategy", "stake": 15.0})
        self.assertIsNone(
            plan_spot_entry(
                event,
                open_pairs={"BLUR/USDT"},
                open_count=1,
                max_open=8,
                stake=15,
            )
        )
        self.assertIsNone(
            plan_spot_entry(event, open_pairs=set(), open_count=8, max_open=8, stake=15)
        )

    def test_short_signal_is_not_a_spot_order(self) -> None:
        self.assertIsNone(
            plan_spot_entry(
                {"pair": "BLUR/USDT:USDT", "side": "short", "entry_tag": "PsaraFlipStrategy:inv"},
                open_pairs=set(),
                open_count=0,
                max_open=8,
                stake=15,
            )
        )

    def test_defaults_stake_is_fifteen_and_the_lane_starts_off(self) -> None:
        settings = normalize_settings({})
        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["stake_amount"], 15.0)
        self.assertEqual(settings["max_open_trades"], 8)
        self.assertIsNone(settings["enabled_strategies"])

    def test_saved_strategy_list_replaces_the_futures_switches(self) -> None:
        settings = normalize_settings({"enabled_strategies": {"PsaraFlipStrategy": True, "ObvStrategy": False}})
        futures = {"PsaraFlipStrategy": False, "ObvStrategy": True}
        self.assertTrue(strategy_allowed(settings, "PsaraFlipStrategy", futures))
        self.assertFalse(strategy_allowed(settings, "ObvStrategy", futures))
        self.assertTrue(strategy_allowed(normalize_settings({}), "ObvStrategy", futures))

    def test_exits_use_the_same_thresholds_as_a_one_times_long(self) -> None:
        self.assertEqual(
            exit_reason(
                profit_ratio=0.15,
                age_minutes=10,
                stoploss=-0.15,
                take_profit=0.15,
                time_close=None,
            ),
            "roi_take_profit",
        )
        self.assertEqual(
            exit_reason(
                profit_ratio=-0.15,
                age_minutes=10,
                stoploss=-0.15,
                take_profit=0.15,
                time_close=None,
            ),
            "stop_loss",
        )
        self.assertEqual(
            exit_reason(
                profit_ratio=0.11,
                age_minutes=61,
                stoploss=-0.15,
                take_profit=0.15,
                time_close={"profit": {"minutes": 60, "tp": 0.10}},
            ),
            "time_exit",
        )
        self.assertIsNone(
            exit_reason(
                profit_ratio=0.11,
                age_minutes=30,
                stoploss=-0.15,
                take_profit=0.15,
                time_close={"profit": {"minutes": 60, "tp": 0.10}},
            )
        )

    def test_sell_uses_the_wallet_when_the_book_amount_is_larger(self) -> None:
        # Buy fee is taken from the coin, so the wallet is slightly under the stored amount.
        self.assertEqual(sell_qty(2572.9, 2570.3), 2570.3)
        self.assertEqual(sell_qty(10, 15), 10)
        self.assertEqual(sell_qty(10, None), 10)

    def test_empty_wallet_is_not_a_sell(self) -> None:
        self.assertEqual(sell_qty(2572.9, 0), 0.0)
        self.assertEqual(sell_qty(0, 10), 0.0)


if __name__ == "__main__":
    unittest.main()
