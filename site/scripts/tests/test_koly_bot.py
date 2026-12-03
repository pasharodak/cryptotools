#!/usr/bin/env python3
"""Koly bot: short only the screener rows that have not pulled back."""
from __future__ import annotations
import sys
from pathlib import Path as _BootstrapPath

_scripts_root = _BootstrapPath(__file__).resolve().parents[1]
if str(_scripts_root) not in sys.path:
    sys.path.insert(0, str(_scripts_root))

import unittest

from datetime import datetime, timedelta

from trading.koly_bot import (
    hits_below_stop_ceiling,
    hold_hits,
    normalize_settings,
    pairs_to_short,
    stop_ceilings,
    symbol_to_pair,
)


class KolyBotTest(unittest.TestCase):
    def test_symbol_becomes_usdt_perp_pair(self) -> None:
        self.assertEqual(symbol_to_pair("BLURUSDT"), "BLUR/USDT:USDT")
        self.assertEqual(symbol_to_pair("1000PEPEUSDT"), "1000PEPE/USDT:USDT")
        self.assertEqual(symbol_to_pair(""), "")

    def test_hold_filter_keeps_only_no_pullback(self) -> None:
        payload = {
            "max_retrace_hold": 0.08,
            "hits": [
                {"symbol": "AAAUSDT", "retrace": 0.02, "gain": 0.4},
                {"symbol": "BBBUSDT", "retrace": 0.08, "gain": 0.2},
                {"symbol": "CCCUSDT", "retrace": 0.25, "gain": 0.5},
            ],
        }
        pairs = [row["pair"] for row in hold_hits(payload)]
        self.assertEqual(pairs, ["AAA/USDT:USDT", "BBB/USDT:USDT"])

    def test_slot_cap_skips_names_already_open(self) -> None:
        hits = [
            {"pair": "AAA/USDT:USDT"},
            {"pair": "BBB/USDT:USDT"},
            {"pair": "CCC/USDT:USDT"},
        ]
        self.assertEqual(
            pairs_to_short(hits, open_pairs={"BBB/USDT:USDT"}, open_count=1, max_open=2),
            ["AAA/USDT:USDT"],
        )
        self.assertEqual(
            pairs_to_short(hits, open_pairs=set(), open_count=2, max_open=2),
            [],
        )

    def test_defaults_are_short_risk_the_user_asked_for(self) -> None:
        settings = normalize_settings({})
        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["stoploss"], -0.15)
        self.assertEqual(settings["take_profit"], 0.15)
        self.assertTrue(settings["time_close_enabled"])
        self.assertEqual(settings["time_close_tp"], 0.10)
        self.assertEqual(settings["time_close_minutes"], 60)

    def test_stop_freezes_the_pair_until_price_comes_back(self) -> None:
        # Same shape as EVAA: a win, a stop, then higher re-shorts that must not
        # lift the ceiling. Only a close back under the stopped entry clears it.
        closes = [
            {"pair": "EVAA/USDT:USDT", "open_rate": 2.60, "close_rate": 2.47,
             "open_date": "2026-11-28 19:08:00", "close_date": "2026-11-28 19:20:00"},
            {"pair": "EVAA/USDT:USDT", "open_rate": 2.53, "close_rate": 2.66,
             "open_date": "2026-11-28 19:30:00", "close_date": "2026-11-28 19:40:00"},
            {"pair": "EVAA/USDT:USDT", "open_rate": 3.80, "close_rate": 4.00,
             "open_date": "2026-11-29 13:00:00", "close_date": "2026-11-29 13:10:00"},
        ]
        now = datetime(2026, 11, 29, 18, 0, 0)
        ceilings = stop_ceilings(closes, now=now)
        self.assertAlmostEqual(ceilings["EVAA/USDT:USDT"], 2.53)
        hits = [
            {"pair": "EVAA/USDT:USDT", "last": 4.10},
            {"pair": "VANA/USDT:USDT", "last": 0.75},
            {"pair": "EVAA/USDT:USDT", "last": 2.40},
        ]
        # The second EVAA row is a different signal at a lower price; filter
        # keeps any hold that has already traded back under the stop.
        kept = [row["last"] for row in hits_below_stop_ceiling(hits, ceilings)]
        self.assertEqual(kept, [0.75, 2.40])

    def test_return_under_the_high_clears_the_freeze(self) -> None:
        closes = [
            {"pair": "AAA/USDT:USDT", "open_rate": 10.0, "close_rate": 10.5,
             "open_date": "2026-11-28 12:00:00", "close_date": "2026-11-28 12:10:00"},
            {"pair": "AAA/USDT:USDT", "open_rate": 9.5, "close_rate": 9.0,
             "open_date": "2026-11-28 16:00:00", "close_date": "2026-11-28 16:20:00"},
        ]
        ceilings = stop_ceilings(closes, now=datetime(2026, 11, 28, 18, 0, 0))
        self.assertEqual(ceilings, {})

    def test_a_scratch_does_not_freeze_the_pair(self) -> None:
        closes = [
            {"pair": "AAA/USDT:USDT", "open_rate": 10.0, "close_rate": 10.1,
             "open_date": "2026-11-28 12:00:00", "close_date": "2026-11-28 12:10:00"},
        ]
        self.assertEqual(stop_ceilings(closes, now=datetime(2026, 11, 28, 13, 0, 0)), {})

    def test_freeze_expires_so_a_later_pump_can_be_shorted(self) -> None:
        closes = [
            {"pair": "AAA/USDT:USDT", "open_rate": 10.0, "close_rate": 10.8,
             "open_date": "2026-11-01 12:00:00", "close_date": "2026-11-01 12:10:00"},
        ]
        expired = stop_ceilings(closes, now=datetime(2026, 11, 10, 12, 0, 0))
        self.assertEqual(expired, {})
        fresh = stop_ceilings(closes, now=datetime(2026, 11, 1, 12, 10, 0) + timedelta(days=6))
        self.assertAlmostEqual(fresh["AAA/USDT:USDT"], 10.0)

    def test_percent_inputs_stay_inside_the_exit_monitor_range(self) -> None:
        settings = normalize_settings({"stoploss": -0.9, "take_profit": 0.001, "time_close_tp": 2})
        self.assertEqual(settings["stoploss"], -0.15)
        self.assertEqual(settings["take_profit"], 0.15)
        self.assertEqual(settings["time_close_tp"], 0.10)


if __name__ == "__main__":
    unittest.main()
