"""History account_mode=all must not list a tenant's live trades twice.

The stats warmer rebuilds a ``user:<login>:demo`` cache entry with the login
user. That login id reads the live sqlite. Merging live+demo then repeats
every closed trade. Demo keys have to be built as ``<login>__demo``.
"""

from __future__ import annotations
import sys
from pathlib import Path as _BootstrapPath

_scripts_root = _BootstrapPath(__file__).resolve().parents[1]
if str(_scripts_root) not in sys.path:
    sys.path.insert(0, str(_scripts_root))

import unittest

import tenants.tenant_context as tc
import control.pair_config_server as srv


class StatsBundleContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self._build = srv.build_stats_bundle
        srv._stats_cache.pop("user:pasha:live", None)
        srv._stats_cache.pop("user:pasha:demo", None)

    def tearDown(self) -> None:
        srv.build_stats_bundle = self._build
        srv._stats_cache.pop("user:pasha:live", None)
        srv._stats_cache.pop("user:pasha:demo", None)

    def test_demo_rebuild_does_not_copy_live_trades(self) -> None:
        user = {"id": "pasha", "role": "user", "username": "pasha"}

        def fake_build(limit: int = 0) -> dict:
            uid = str((tc.current_user() or {}).get("id") or "")
            trades = (
                [{"trade_id": 1514, "pair": "MINA/USDT:USDT"}] if uid == "pasha" else []
            )
            return {
                "finder": [],
                "strategy": trades,
                "grid": [],
                "bybit_history": [],
            }

        srv.build_stats_bundle = fake_build
        live = srv._build_and_store_stats("user:pasha:live", user, 0)
        demo = srv._build_and_store_stats("user:pasha:demo", user, 0)
        merged = srv._merge_stats_bundles(live, demo)
        self.assertEqual([t["trade_id"] for t in merged["strategy"]], [1514])
        self.assertEqual(srv._stats_cache["user:pasha:demo"]["user_id"], "pasha")

    def test_admin_demo_house_key_is_the_demo_book(self) -> None:
        user = {"id": "admin", "role": "admin", "username": "admin"}
        srv._stats_cache.pop("admin:live", None)
        srv._stats_cache.pop("admin:demo", None)

        def fake_build(limit: int = 0) -> dict:
            uid = str((tc.current_user() or {}).get("id") or "")
            trades = [{"trade_id": 7, "pair": "BTC/USDT:USDT"}] if uid == "admin" else []
            return {
                "finder": [],
                "strategy": trades,
                "grid": [],
                "bybit_history": [],
            }

        srv.build_stats_bundle = fake_build
        orig = srv.tm.admin_house_key_mode
        srv.tm.admin_house_key_mode = lambda: "demo"
        try:
            live = srv._build_and_store_stats("admin:live", user, 0)
            demo = srv._build_and_store_stats("admin:demo", user, 0)
            merged = srv._merge_stats_bundles(live, demo)
            self.assertEqual(live["strategy"], [])
            self.assertEqual([t["trade_id"] for t in demo["strategy"]], [7])
            self.assertEqual([t["trade_id"] for t in merged["strategy"]], [7])
            self.assertTrue(srv._account_mode_matches("admin", "demo"))
            self.assertFalse(srv._account_mode_matches("admin", "live"))
        finally:
            srv.tm.admin_house_key_mode = orig
            srv._stats_cache.pop("admin:live", None)
            srv._stats_cache.pop("admin:demo", None)


class AdminDemoSecretsLabelTests(unittest.TestCase):
    def test_house_demo_key_is_reported_on_the_demo_slot(self) -> None:
        import tenants.tenant_manager as tm

        house = {
            "user_id": "admin",
            "has_secrets": True,
            "demo_trading": True,
            "profiles": [{"name": "Demo"}],
        }
        orig_admin = tm.admin_secrets_status
        orig_status = tm.secrets_status

        def fake_status(cid: str) -> dict:
            return {
                "user_id": cid,
                "has_secrets": False,
                "demo_trading": str(cid).endswith("__demo"),
                "profiles": [],
            }

        tm.admin_secrets_status = lambda: dict(house)
        tm.secrets_status = fake_status
        try:
            dual = tm.dual_secrets_status("admin")
        finally:
            tm.admin_secrets_status = orig_admin
            tm.secrets_status = orig_status
        self.assertFalse(dual["has_live_secrets"])
        self.assertTrue(dual["has_demo_secrets"])
        self.assertFalse(dual["live"]["has_secrets"])
        self.assertTrue(dual["demo"]["has_secrets"])
        self.assertTrue(dual["demo"]["demo_trading"])
        self.assertEqual(dual["demo"]["mode"], "demo")

    def test_house_live_key_stays_on_the_live_slot(self) -> None:
        import tenants.tenant_manager as tm

        house = {"user_id": "admin", "has_secrets": True, "demo_trading": False, "profiles": []}
        orig_admin = tm.admin_secrets_status
        orig_status = tm.secrets_status
        tm.admin_secrets_status = lambda: dict(house)
        tm.secrets_status = lambda cid: {
            "user_id": cid,
            "has_secrets": False,
            "demo_trading": str(cid).endswith("__demo"),
            "profiles": [],
        }
        try:
            dual = tm.dual_secrets_status("admin")
        finally:
            tm.admin_secrets_status = orig_admin
            tm.secrets_status = orig_status
        self.assertTrue(dual["has_live_secrets"])
        self.assertFalse(dual["has_demo_secrets"])
        self.assertTrue(dual["live"]["has_secrets"])


if __name__ == "__main__":
    unittest.main()
