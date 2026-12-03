"""TP/SL stay on bot fills and come off positions the bot did not open."""
from __future__ import annotations
import sys
from pathlib import Path as _BootstrapPath

_scripts_root = _BootstrapPath(__file__).resolve().parents[1]
if str(_scripts_root) not in sys.path:
    sys.path.insert(0, str(_scripts_root))

import unittest

import trading.trade_exit_monitor as mon
from exchange.user_exchange import UserBinanceExchange, UserBybitExchange


def _trade(**kwargs: object) -> mon.TradeRow:
    base: dict[str, object] = dict(
        id=1,
        pair="BTC/USDT:USDT",
        is_short=False,
        amount=1.0,
        open_rate=1.0,
        stake_amount=1.0,
        enter_tag="FooStrategy",
        strategy="FooStrategy",
        leverage=3.0,
    )
    base.update(kwargs)
    return mon.TradeRow(**base)  # type: ignore[arg-type]


class OpenedByBotTests(unittest.TestCase):
    def test_import_and_external_origin_are_not_bot(self) -> None:
        self.assertFalse(
            mon.trade_opened_by_bot(
                _trade(enter_tag="ImportedPosition", strategy="ImportedPosition")
            )
        )
        self.assertFalse(
            mon.trade_opened_by_bot(
                _trade(position_origin="external", opened_by_executor=True)
            )
        )

    def test_executor_rows_keep_stops(self) -> None:
        self.assertTrue(mon.trade_opened_by_bot(_trade(position_origin="bot")))
        self.assertTrue(mon.trade_opened_by_bot(_trade(opened_by_executor=True)))

    def test_guessed_strategy_without_executor_meta_is_not_bot(self) -> None:
        self.assertFalse(mon.trade_opened_by_bot(_trade(enter_tag="SomeStrategy")))


class ClearTradingStopTests(unittest.TestCase):
    def test_bybit_clears_full_position_and_tpsl_orders(self) -> None:
        ex = UserBybitExchange("k" * 8, "s" * 8)
        calls: list[tuple[str, str, dict]] = []

        def fake(method, path, *, body=None, params=None, retries=3):  # noqa: ANN001
            calls.append((method, path, body or {}))
            if path.endswith("cancel-all"):
                return {"list": [{"orderId": "1"}]}
            return {}

        ex._request = fake  # type: ignore[method-assign]
        out = ex.clear_trading_stop(pair="BTC/USDT:USDT", is_short=False)
        self.assertTrue(out["cleared"])
        self.assertEqual(calls[0][2]["stopLoss"], "0")
        self.assertEqual(calls[0][2]["takeProfit"], "0")
        self.assertEqual(calls[1][2]["orderFilter"], "tpslOrder")
        self.assertEqual(calls[1][2]["symbol"], "BTCUSDT")

    def test_binance_cancels_only_close_stops(self) -> None:
        ex = UserBinanceExchange("k" * 8, "s" * 8, demo_trading=True)
        deleted: list[int] = []

        def fake(method, path, *, params=None, signed=True, retries=3):  # noqa: ANN001
            if method == "GET":
                return [
                    {"orderId": 1, "type": "LIMIT", "reduceOnly": False, "closePosition": False},
                    {"orderId": 2, "type": "STOP_MARKET", "closePosition": True},
                    {"orderId": 3, "type": "TAKE_PROFIT_MARKET", "reduceOnly": True},
                ]
            deleted.append(int(params["orderId"]))
            return {}

        ex._request = fake  # type: ignore[method-assign]
        out = ex.clear_trading_stop(pair="ETHUSDT", is_short=True)
        self.assertEqual(deleted, [2, 3])
        self.assertTrue(out["cleared"])
        self.assertEqual(out["side"], "sell")


class ForeignSweepTests(unittest.TestCase):
    def test_bot_symbol_keeps_stops(self) -> None:
        mon._STOP_SYNC_AT.clear()

        class Ex:
            def __init__(self) -> None:
                self.cleared: list[str] = []

            def clear_trading_stop(self, *, pair: str, is_short: bool) -> dict[str, bool]:
                self.cleared.append(pair)
                return {"cleared": True}

        ex = Ex()
        pos = {
            ("BTCUSDT", "buy"): {"size": 1, "stopLoss": "90", "takeProfit": "110"},
            ("ETHUSDT", "sell"): {"size": 1, "stopLoss": "0", "takeProfit": "0"},
            ("XRPUSDT", "buy"): {"size": 2, "stopLoss": "1", "takeProfit": ""},
        }
        mon._clear_foreign_stops("u", ex, pos, {("BTCUSDT", "buy")})
        self.assertEqual(ex.cleared, ["XRPUSDT"])


if __name__ == "__main__":
    unittest.main()
