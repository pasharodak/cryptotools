"""Seams for open/close fixes: context exits, account pair block, login prefs."""

from __future__ import annotations
import sys
from pathlib import Path as _BootstrapPath

_scripts_root = _BootstrapPath(__file__).resolve().parents[1]
if str(_scripts_root) not in sys.path:
    sys.path.insert(0, str(_scripts_root))

import importlib.util
import os
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import trading.entry_policy as entry_policy
import trading.pair_entry_guard as pair_entry_guard
import trading.signal_bus as signal_bus
import trading.trade_executor as trade_executor
import trading.trade_exit_monitor as mon
from trading.reconcile_positions import archive_trade_in_db


def _load_pair_guard():
    path = _BootstrapPath(__file__).resolve().parents[2] / "user_data" / "strategies" / "_pair_guard.py"
    spec = importlib.util.spec_from_file_location("pair_guard_under_test", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _open_grid(path: Path, pair: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            CREATE TABLE trades (
                id INTEGER PRIMARY KEY,
                pair TEXT,
                is_open INTEGER,
                enter_tag TEXT,
                strategy TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO trades (pair, is_open, enter_tag, strategy) VALUES (?, 1, ?, ?)",
            (pair, "grid", "VolatilityGridStrategy"),
        )


class ContextExitWatchTests(unittest.TestCase):
    def test_demo_context_with_an_open_trade_is_watched(self) -> None:
        users = [{"id": "pasha", "enabled": True}, {"id": "off", "enabled": False}]

        def count_open(uid: str) -> int:
            return 1 if uid == "pasha__demo" else 0

        def expand(uid: str) -> list[str]:
            if uid != "pasha":
                return []
            return ["pasha", "pasha__demo", "pasha__binance", "pasha__binance__demo"]

        watched = mon.context_ids_with_open_trades(
            users, count_open=count_open, expand_contexts=expand
        )
        self.assertEqual(watched, ["pasha__demo"])

    def test_login_with_no_contexts_still_watched_when_it_has_trades(self) -> None:
        watched = mon.context_ids_with_open_trades(
            [{"id": "admin", "enabled": True}],
            count_open=lambda uid: 2 if uid == "admin" else 0,
            expand_contexts=lambda uid: [uid, f"{uid}__demo"],
        )
        self.assertEqual(watched, ["admin"])


class AccountPairBlockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.base_patch = patch.object(pair_entry_guard, "get_base", return_value=self.base)
        self.base_patch.start()
        pair_entry_guard._OPEN_BY_BOT_CACHE.clear()
        _open_grid(self.base / "user_data" / "tradesv3-grid.sqlite", "ETH/USDT:USDT")
        _open_grid(
            self.base / "user_data" / "tenants" / "pasha__demo" / "tradesv3-grid.sqlite",
            "BTC/USDT:USDT",
        )

    def tearDown(self) -> None:
        self.base_patch.stop()
        pair_entry_guard._OPEN_BY_BOT_CACHE.clear()
        self.tmp.cleanup()

    def test_other_account_grid_does_not_block_this_account(self) -> None:
        admin_blocked = pair_entry_guard.pairs_blocked_for("strategy", tenant_id="admin")
        demo_blocked = pair_entry_guard.pairs_blocked_for("strategy", tenant_id="pasha__demo")
        self.assertEqual(admin_blocked, {"ETH/USDT:USDT"})
        self.assertEqual(demo_blocked, {"BTC/USDT:USDT"})

    def test_process_env_picks_the_tenant_directory(self) -> None:
        guard = _load_pair_guard()
        demo_env = str(
            self.base / "user_data" / "tenants" / "pasha__demo" / "enabled_strategies.json"
        )
        with patch.dict(os.environ, {"CT_ENABLED_STRATEGIES": demo_env}):
            self.assertEqual(guard.account_tenant_id(), "pasha__demo")
        with patch.dict(os.environ, {"CT_ENABLED_STRATEGIES": ""}):
            self.assertEqual(guard.account_tenant_id(), "admin")


class ClosedPriceTests(unittest.TestCase):
    def test_skips_a_close_from_before_this_trade(self) -> None:
        rows = [
            {"avgExitPrice": "101", "updatedTime": "2000"},
            {"avgExitPrice": "90", "updatedTime": "500"},
        ]
        # open at 1500 ms. Newest row is after the open.
        self.assertEqual(
            mon.exit_price_after_open(rows, "1970-01-01T00:00:01.500000+00:00"),
            101.0,
        )

    def test_older_only_history_does_not_supply_a_price(self) -> None:
        rows = [{"avgExitPrice": "90", "updatedTime": "500"}]
        # Open is minutes later. A 2s clock skew must not adopt the previous trade.
        self.assertIsNone(
            mon.exit_price_after_open(rows, "1970-01-01T00:10:00+00:00")
        )


class BinanceKlineTests(unittest.TestCase):
    def test_binance_rows_match_the_exit_dataframe_shape(self) -> None:
        from exchange.user_exchange import binance_rest_klines_to_rows

        raw = [
            [2000, "2", "3", "1", "2.5", "9"],
            [1000, "1", "2", "0.5", "1.5", "8"],
        ]
        rows = binance_rest_klines_to_rows(raw)
        self.assertEqual(rows[0][0], 1000)
        self.assertEqual(rows[1][4], "2.5")
        frame = mon.klines_to_df(rows)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(len(frame), 2)

    def test_binance_exchange_does_not_ask_bybit_for_candles(self) -> None:
        class UserBinanceExchange:
            pass

        def bybit_fetch(*_a, **_k):
            raise AssertionError("bybit klines")

        with patch(
            "exchange.user_exchange.fetch_binance_public_klines",
            return_value=[[1000, "1", "1", "1", "1", "1", 0]],
        ):
            rows = mon.fetch_exit_klines(UserBinanceExchange(), "BTCUSDT", bybit_fetch)
        self.assertEqual(rows[0][0], 1000)


class SignalClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.feed = str(Path(self.tmp.name) / "feed.jsonl")
        self.env = patch.dict(os.environ, {"CT_SIGNAL_FEED": self.feed})
        self.env.start()
        signal_bus._recent_publish.clear()

    def tearDown(self) -> None:
        signal_bus._recent_publish.clear()
        self.env.stop()
        self.tmp.cleanup()

    def test_repeat_in_the_same_bucket_must_not_claim_again(self) -> None:
        when = datetime(2026, 11, 12, 18, 1, tzinfo=UTC)
        self.assertFalse(
            signal_bus.entry_recently_published(
                pair="ETH/USDT:USDT",
                strategy_id="MacdEmaStrategy",
                side="long",
                timestamp=when,
            )
        )
        signal_bus.publish_entry_signal(
            pair="ETH/USDT:USDT",
            side="long",
            strategy_id="MacdEmaStrategy",
            rate=1.0,
            timestamp=when,
        )
        self.assertTrue(
            signal_bus.entry_recently_published(
                pair="ETH/USDT:USDT",
                strategy_id="MacdEmaStrategy",
                side="long",
                timestamp=when,
            )
        )
        self.assertFalse(
            signal_bus.entry_recently_published(
                pair="ETH/USDT:USDT",
                strategy_id="MacdEmaStrategy",
                side="short",
                timestamp=when,
            )
        )


class LoginPrefTests(unittest.TestCase):
    def test_demo_context_reads_the_login_limits(self) -> None:
        import control.user_prefs as up

        seen: dict[str, str] = {}

        def fake(uid, key, default=None):
            seen["uid"] = uid
            seen["key"] = key
            return {"max_open_trades": {"strategy": 4}, "stake_amount": {"strategy": 25}}

        with patch.object(up.cp, "get_user_setting", side_effect=fake):
            data = up.load_bot_limits_payload("pasha__binance__demo")
        self.assertEqual(seen["uid"], "pasha")
        self.assertEqual(data["max_open_trades"]["strategy"], 4)

    def test_test_panel_stake_is_not_the_main_config_stake(self) -> None:
        import control.user_prefs as up

        with (
            patch.object(trade_executor, "load_test_strategy_ids", return_value={"FooStrategy"}),
            patch.object(up, "load_test_settings", return_value={"stake_amount": 11}),
            patch.object(
                up,
                "load_bot_limits_payload",
                return_value={"stake_amount": {"strategy": 50}},
            ),
        ):
            stake = trade_executor._strategy_stake(
                "pasha__demo",
                "FooStrategy",
                {"stake_amount": 50},
            )
        self.assertEqual(stake, 11.0)


class ArchiveClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.base_patch = patch.object(pair_entry_guard, "get_base", return_value=self.base)
        self.base_patch.start()

    def tearDown(self) -> None:
        self.base_patch.stop()
        self.tmp.cleanup()

    def _seed_claim(self, tenant_id: str, pair: str) -> None:
        conn = pair_entry_guard._connect(tenant_id)
        try:
            conn.execute(
                "INSERT INTO claims(key, bot, pair, side, ts) VALUES (?, ?, ?, ?, ?)",
                (pair, "grid", pair, "buy", 1.0),
            )
            conn.commit()
        finally:
            conn.close()

    def _has_claim(self, tenant_id: str, pair: str) -> bool:
        conn = pair_entry_guard._connect(tenant_id)
        try:
            row = conn.execute("SELECT 1 FROM claims WHERE pair = ?", (pair,)).fetchone()
            return row is not None
        finally:
            conn.close()

    def test_archiving_a_demo_trade_does_not_release_the_admin_claim(self) -> None:
        pair = "ETH/USDT:USDT"
        self._seed_claim("admin", pair)
        self._seed_claim("pasha__demo", pair)
        db = self.base / "trades.sqlite"
        with sqlite3.connect(db) as conn:
            conn.execute(
                """
                CREATE TABLE trades (
                    id INTEGER PRIMARY KEY,
                    pair TEXT,
                    is_short INTEGER,
                    open_rate REAL,
                    amount REAL,
                    stake_amount REAL,
                    is_open INTEGER,
                    close_date TEXT,
                    close_rate REAL,
                    close_profit REAL,
                    close_profit_abs REAL,
                    realized_profit REAL,
                    exit_reason TEXT,
                    exit_order_status TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO trades (
                    id, pair, is_short, open_rate, amount, stake_amount, is_open
                ) VALUES (1, ?, 0, 100, 1, 10, 1)
                """,
                (pair,),
            )
        result = archive_trade_in_db(
            db, 1, close_rate=101, profit_abs=1, exit_reason="roi_take_profit", tenant_id="pasha__demo"
        )
        self.assertTrue(result["ok"])
        self.assertTrue(self._has_claim("admin", pair))
        self.assertFalse(self._has_claim("pasha__demo", pair))


class ExchangeCheckTests(unittest.TestCase):
    def test_position_read_error_skips_the_entry(self) -> None:
        ev = {
            "strategy_id": "FooStrategy",
            "pair": "BTC/USDT:USDT",
            "side": "long",
            "bot": "strategy",
        }
        limits = {
            "max_open_trades": 5,
            "max_per_strategy": 0,
            "test_max_open_trades": 0,
            "test_max_per_strategy": 0,
        }
        panels = {"trade_on_main": "bybit", "trade_on_test": "bybit"}
        with (
            patch.object(trade_executor, "load_enabled", return_value={"FooStrategy": True}),
            patch.object(trade_executor, "load_entry_sides", return_value={}),
            patch.object(trade_executor, "pair_block_reason", return_value=None),
            patch.object(trade_executor, "load_limits", return_value=limits),
            patch.object(trade_executor, "load_test_strategy_ids", return_value=set()),
            patch.object(trade_executor, "count_open_by_panel", return_value=0),
            patch.object(trade_executor, "count_open_on_pair_by_panel", return_value=0),
            patch.object(
                trade_executor,
                "exchange_has_position",
                side_effect=RuntimeError("timeout"),
            ),
            patch("control.user_prefs.load_trade_on_panels", return_value=panels),
        ):
            decision = entry_policy.evaluate_entry("pasha", ev)
        self.assertIsInstance(decision, entry_policy.Skipped)
        self.assertIn("timeout", decision.reason)


if __name__ == "__main__":
    unittest.main()
