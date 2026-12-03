"""Time-close stays armed after the deadline.

Admin test trades were left open once they missed a 5-minute slice at the
deadline, even after profit later crossed the threshold.
"""

from __future__ import annotations
import sys
from pathlib import Path as _BootstrapPath

_scripts_root = _BootstrapPath(__file__).resolve().parents[1]
if str(_scripts_root) not in sys.path:
    sys.path.insert(0, str(_scripts_root))

import unittest

import trading.trade_exit_monitor as mon


class TimeCloseWindowTests(unittest.TestCase):
    def test_still_due_hours_after_the_deadline(self) -> None:
        self.assertTrue(mon.time_close_window_open(120.0, 60.0))
        self.assertTrue(mon.time_close_window_open(4756.0, 60.0))

    def test_due_at_the_deadline_and_not_before(self) -> None:
        self.assertTrue(mon.time_close_window_open(60.0, 60.0))
        self.assertFalse(mon.time_close_window_open(59.9, 60.0))
        self.assertFalse(mon.time_close_window_open(None, 60.0))


if __name__ == "__main__":
    unittest.main()
