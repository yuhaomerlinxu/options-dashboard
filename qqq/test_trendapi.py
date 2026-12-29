import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
import trendapi as T

ET = ZoneInfo("America/New_York")


class PensionFormula(unittest.TestCase):
    def test_image_example(self):
        p = T.pension(-0.07, 0.03, 2.0, 0.60)
        self.assertAlmostEqual(p["equity_after_t"], 1.116, places=9)
        self.assertAlmostEqual(p["bond_after_t"], 0.824, places=9)
        self.assertAlmostEqual(p["total_t"], 1.940, places=9)
        self.assertAlmostEqual(p["equity_weight"], 0.5752577, places=6)
        self.assertAlmostEqual(p["flow_b"], 48.0, places=6)
        self.assertEqual(p["direction"], "需买入股票")

    def test_zero(self):
        zr = T.zero_flow_equity_return(0.03, 0.60)
        self.assertAlmostEqual(zr, 0.03, places=9)
        p = T.pension(zr, 0.03, 2.0, 0.60)
        self.assertAlmostEqual(p["flow_b"], 0.0, places=9)
        zr2 = T.zero_flow_equity_return(0.023, 0.5)
        self.assertAlmostEqual(T.pension(zr2, 0.023, 3.0, 0.5)["flow_b"], 0.0, places=9)

    def test_sell_side(self):
        p = T.pension(0.05, 0.0, 2.0, 0.60)
        self.assertEqual(p["direction"], "需卖出股票")
        self.assertLess(p["flow_b"], 0)


class Calendar(unittest.TestCase):
    def test_dec29_morning(self):
        now = datetime(2026, 12, 29, 6, 30, tzinfo=ET)
        self.assertEqual(T.last_completed_session(now).isoformat(), "2026-12-28")
        pe = T.period_ends(now.date())
        self.assertEqual(pe["quarter_base"].isoformat(), "2026-09-30")
        self.assertEqual(pe["month_base"].isoformat(), "2026-11-30")
        self.assertEqual(pe["quarter_end"].isoformat(), "2026-12-31")
        self.assertEqual(T._trading_days_inclusive(now.date(), pe["quarter_end"]), 3)

    def test_after_close(self):
        now = datetime(2026, 12, 29, 16, 30, tzinfo=ET)
        self.assertEqual(T.last_completed_session(now).isoformat(), "2026-12-29")

    def test_holiday_skip(self):
        # 2026-12-25 is an NYSE holiday
        self.assertEqual(T._prev_trading_day(datetime(2026, 12, 28).date()).isoformat(), "2026-12-24")


if __name__ == "__main__":
    unittest.main()
