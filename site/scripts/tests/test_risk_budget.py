"""Scale-in steps and the balance cap that reserves those steps."""

from __future__ import annotations
import sys
from pathlib import Path as _BootstrapPath

_scripts_root = _BootstrapPath(__file__).resolve().parents[1]
if str(_scripts_root) not in sys.path:
    sys.path.insert(0, str(_scripts_root))

import sqlite3
import tempfile
import unittest
from pathlib import Path

import trading.risk_budget as rb
import trading.trade_exit_monitor as mon


class ScaleInDueTests(unittest.TestCase):
    def test_adds_once_the_loss_reaches_the_step(self) -> None:
        self.assertTrue(rb.scale_in_due(-0.10, 0.10, 0, 2))
        self.assertTrue(rb.scale_in_due(-0.12, 0.10, 1, 3))
        self.assertFalse(rb.scale_in_due(-0.099, 0.10, 0, 2))

    def test_stops_after_the_repeat_count(self) -> None:
        self.assertFalse(rb.scale_in_due(-0.50, 0.10, 2, 2))
        self.assertFalse(rb.scale_in_due(-0.50, 0.10, 0, 0))


class CommitmentTests(unittest.TestCase):
    def test_each_open_trade_keeps_room_for_remaining_adds(self) -> None:
        # 100 in, two adds still ahead → 300 reserved.
        self.assertAlmostEqual(
            rb.trade_commitment(
                stake_amount=100, adds_done=0, stored_unit=100, repeats=2, enabled=True
            ),
            300,
        )
        # One add already filled: 200 in the position, one add left.
        self.assertAlmostEqual(
            rb.trade_commitment(
                stake_amount=200, adds_done=1, stored_unit=100, repeats=2, enabled=True
            ),
            300,
        )
        self.assertAlmostEqual(
            rb.trade_commitment(
                stake_amount=300, adds_done=2, stored_unit=100, repeats=2, enabled=True
            ),
            300,
        )

    def test_disabled_scale_in_counts_only_the_stake_already_open(self) -> None:
        self.assertAlmostEqual(
            rb.trade_commitment(
                stake_amount=200, adds_done=1, stored_unit=100, repeats=2, enabled=False
            ),
            200,
        )

    def test_missing_unit_is_the_opening_stake(self) -> None:
        self.assertAlmostEqual(rb.unit_stake(30, 1, None), 15)
        self.assertAlmostEqual(rb.unit_stake(30, 1, 10), 10)

    def test_new_trade_reserves_its_own_adds(self) -> None:
        self.assertAlmostEqual(rb.entry_commitment(40, enabled=True, repeats=3), 160)
        self.assertAlmostEqual(rb.entry_commitment(40, enabled=False, repeats=3), 40)

    def test_refuses_a_new_trade_that_would_spend_the_open_trades_reserve(self) -> None:
        # One open trade of 100 with 3 adds still reserved (400). Cap 450.
        # A new 40 looks small, but it also needs 3 adds (160) → 560 > 450.
        open_commit = rb.trade_commitment(
            stake_amount=100, adds_done=0, stored_unit=100, repeats=3, enabled=True
        )
        new_commit = rb.entry_commitment(40, enabled=True, repeats=3)
        reason = rb.entry_block_reason(
            open_commitment=open_commit,
            new_commitment=new_commit,
            cap_amount=450,
            reserve=True,
        )
        self.assertIsNotNone(reason)
        self.assertIn("резерва", reason or "")

    def test_allows_an_entry_that_fits_with_its_reserve(self) -> None:
        reason = rb.entry_block_reason(
            open_commitment=600,
            new_commitment=300,
            cap_amount=1000,
            reserve=True,
        )
        self.assertIsNone(reason)

    def test_cap_without_scale_in_is_the_sum_of_stakes(self) -> None:
        reason = rb.entry_block_reason(
            open_commitment=80,
            new_commitment=30,
            cap_amount=100,
            reserve=False,
        )
        self.assertIsNotNone(reason)
        self.assertNotIn("резерва", reason or "")
        self.assertIsNone(
            rb.entry_block_reason(
                open_commitment=70,
                new_commitment=30,
                cap_amount=100,
                reserve=False,
            )
        )


class BlendTests(unittest.TestCase):
    def test_average_moves_toward_the_add(self) -> None:
        # 1 coin at 100 plus 1 coin at 90 → 95. Next −10% is from 95, not from 100.
        avg = rb.blend_open_rate(1, 100, 1, 90)
        self.assertAlmostEqual(avg, 95)

    def test_stake_weights_when_qty_is_missing(self) -> None:
        avg = rb.blend_open_rate(0, 100, 0, 90, old_stake=10, add_stake=10)
        self.assertAlmostEqual(avg, 95)


class NormalizeTests(unittest.TestCase):
    def test_rejects_a_loss_outside_the_slider_range(self) -> None:
        with self.assertRaises(ValueError):
            rb.normalize_scale_in({"enabled": True, "loss": 0.8, "repeats": 2})

    def test_enabled_cap_needs_a_positive_amount(self) -> None:
        with self.assertRaises(ValueError):
            rb.normalize_balance_cap({"enabled": True, "amount": 0})
        off = rb.normalize_balance_cap({"enabled": False, "amount": 0})
        self.assertFalse(off["enabled"])
        self.assertEqual(off["amount"], 0)


class StopRecalcTests(unittest.TestCase):
    def test_same_percent_from_the_new_average(self) -> None:
        # 15% of stake at 3x is a 5% price move. Entry 100 stops at 95.
        self.assertAlmostEqual(rb.stop_price(100, -0.15, 3, is_short=False), 95)
        # After the average falls to 95 the stop is 90.25, not the old 95.
        self.assertAlmostEqual(rb.stop_price(95, -0.15, 3, is_short=False), 90.25)
        self.assertAlmostEqual(rb.stop_price(100, -0.15, 3, is_short=True), 105)


class RecordScaleInTests(unittest.TestCase):
    def test_persists_the_new_average_and_the_add_count(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "trades.sqlite"
            with sqlite3.connect(path) as conn:
                conn.execute(
                    """
                    CREATE TABLE trades (
                        id INTEGER PRIMARY KEY,
                        is_open INTEGER,
                        stake_amount REAL,
                        amount REAL,
                        open_rate REAL,
                        open_trade_value REAL,
                        stop_loss REAL,
                        initial_stop_loss REAL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE trade_custom_data (
                        ft_trade_id INTEGER,
                        cd_key TEXT,
                        cd_type TEXT,
                        cd_value TEXT,
                        created_at TEXT,
                        updated_at TEXT
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO trades VALUES (7, 1, 10, 1, 100, 10, 95, 95)"
                )
            trade = mon.TradeRow(
                id=7,
                pair="BTC/USDT:USDT",
                is_short=False,
                amount=1,
                open_rate=100,
                stake_amount=10,
                enter_tag="Demo",
                strategy="Demo",
                leverage=3,
                stop_loss_ratio=-0.15,
                scale_in_count=0,
                scale_unit_stake=10,
            )
            trade.first_open_rate = 100
            new_stop = mon.record_scale_in(
                path, trade, add_qty=1, add_price=90, add_stake=10, sl_ratio=-0.15
            )
            self.assertAlmostEqual(new_stop, 90.25)
            self.assertAlmostEqual(trade.open_rate, 95)
            self.assertAlmostEqual(trade.first_open_rate, 100)
            self.assertEqual(trade.scale_in_count, 1)
            self.assertAlmostEqual(trade.stake_amount, 20)
            with sqlite3.connect(path) as conn:
                row = conn.execute(
                    "SELECT open_rate, stake_amount, amount, stop_loss, initial_stop_loss FROM trades WHERE id=7"
                ).fetchone()
                count = conn.execute(
                    """
                    SELECT cd_value FROM trade_custom_data
                    WHERE ft_trade_id=7 AND cd_key='scale_in_count'
                    """
                ).fetchone()
            self.assertAlmostEqual(row[0], 95)
            self.assertAlmostEqual(row[1], 20)
            self.assertAlmostEqual(row[2], 2)
            self.assertAlmostEqual(row[3], 90.25)
            self.assertAlmostEqual(row[4], 90.25)
            self.assertEqual(int(float(count[0])), 1)


class TakeProfitAnchorTests(unittest.TestCase):
    def test_profit_target_stays_on_the_first_fill(self) -> None:
        # 3% of stake at 3x is a 1% price move. First entry 100 targets 101.
        self.assertAlmostEqual(rb.take_profit_price(100, 0.03, 3, is_short=False), 101)
        self.assertAlmostEqual(rb.take_profit_price(100, 0.03, 3, is_short=True), 99)
        self.assertAlmostEqual(
            rb.stake_profit_ratio(100, 101, 3, is_short=False), 0.03
        )
        # The new average is 95, so 101 is a larger profit than 3% of the average.
        self.assertGreater(rb.stake_profit_ratio(95, 101, 3, is_short=False), 0.03)

    def test_entry_ratio_ignores_the_blended_average(self) -> None:
        trade = mon.TradeRow(
            id=1,
            pair="BTC/USDT:USDT",
            is_short=False,
            amount=2,
            open_rate=95,
            stake_amount=20,
            enter_tag="Demo",
            strategy="Demo",
            leverage=3,
            first_open_rate=100,
        )
        self.assertAlmostEqual(mon.entry_profit_ratio(trade, 101), 0.03)
        self.assertGreater(mon.profit_ratio(trade, 101), 0.03)
        # Without a stored first fill the current average is the anchor.
        trade.first_open_rate = 0
        self.assertAlmostEqual(mon.entry_profit_ratio(trade, 101), mon.profit_ratio(trade, 101))

    def test_load_keeps_the_first_fill_after_the_average_moves(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "trades.sqlite"
            with sqlite3.connect(path) as conn:
                conn.execute(
                    """
                    CREATE TABLE trades (
                        id INTEGER PRIMARY KEY,
                        pair TEXT,
                        is_short INTEGER,
                        amount REAL,
                        open_rate REAL,
                        open_rate_requested REAL,
                        stake_amount REAL,
                        enter_tag TEXT,
                        strategy TEXT,
                        leverage REAL,
                        stop_loss_pct REAL,
                        open_date TEXT,
                        is_open INTEGER
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE trade_custom_data (
                        ft_trade_id INTEGER,
                        cd_key TEXT,
                        cd_value TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO trades VALUES
                    (1, 'BTC/USDT:USDT', 0, 2, 95, 100, 20, 'Demo', 'Demo', 3, -0.15, '2026-01-01', 1)
                    """
                )
                conn.execute(
                    "INSERT INTO trade_custom_data VALUES (1, 'first_open_rate', '100')"
                )
            loaded = mon.load_open_trades(path)
            self.assertEqual(len(loaded), 1)
            self.assertAlmostEqual(loaded[0].open_rate, 95)
            self.assertAlmostEqual(loaded[0].first_open_rate, 100)
            self.assertAlmostEqual(mon.entry_profit_ratio(loaded[0], 101), 0.03)


if __name__ == "__main__":
    unittest.main()
