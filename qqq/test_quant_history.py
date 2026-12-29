"""Unit tests for quant_history and quant_recorder (persistence, resend, gap handling, metrics)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import quant_history as QH
import quant_recorder as QR

ET = ZoneInfo("America/New_York")


class TestQuantHistory(unittest.TestCase):
    def setUp(self):
        QH.clear()

    def test_local_persist_dedup_and_full_day_resend(self):
        with tempfile.TemporaryDirectory() as tmp:
            t0 = 1798468200  # 09:30 ET
            s1 = {"t": t0, "rth": True, "spot": 7400.0, "call_turn": 100000.0, "put_turn": 80000.0,
                  "call_vol": 500, "put_vol": 400, "strikes": [[7400.0, 5e6, 2e6], [7410.0, 9e6, 4e6]]}
            s1_dup = {"t": t0 + 60, "rth": True, "spot": 7402.0, "call_turn": 120000.0, "put_turn": 85000.0,
                      "call_vol": 550, "put_vol": 420, "strikes": [[7400.0, 6e6, 2.5e6]]}
            s2 = {"t": t0 + 300, "rth": True, "spot": 7408.0, "call_turn": 250000.0, "put_turn": 110000.0,
                  "call_vol": 900, "put_vol": 520, "strikes": [[7400.0, 7e6, 3e6], [7410.0, 11e6, 5e6]]}
            QH.append_local_snapshot(tmp, "SPX", "2026-12-29", s1)
            QH.append_local_snapshot(tmp, "SPX", "2026-12-29", s1_dup)
            QH.append_local_snapshot(tmp, "SPX", "2026-12-29", s2)

            loaded = QH.load_local_day(tmp, "SPX", "2026-12-29")
            # Bucketed by 300s -> s1_dup replaces s1 in same 5m bucket
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded[0]["spot"], 7402.0)
            self.assertEqual(loaded[1]["spot"], 7408.0)

            # Simulate Railway deploy wipe (QH.clear()) followed by full-day resend
            QH.clear()
            self.assertIsNone(QH.get_symbol("SPX"))
            payload = QH.build_push_payload(
                sym="SPX",
                trading_day="2026-12-29",
                source="富途 OPRA 期权链 (US..SPX) + 长桥现货",
                expiries_used=["2026-12-29", "2026-12-30"],
                expiry_0dte="2026-12-29",
                latest={"spot": 7408.0, "strikes": [], "levels": {"call_wall": 7430.0}},
                snapshots=loaded,
                pushed_ts=t0 + 310,
            )
            res = QH.ingest(payload, received_ts=t0 + 311, persist=False)
            self.assertTrue(res["ok"])
            self.assertEqual(res["count"], 2)
            self.assertEqual(res["rth_count"], 2)
            doc = QH.get_symbol("SPX")
            self.assertIsNotNone(doc)
            self.assertEqual(len(doc["snapshots"]), 2)

    def test_gap_handling_no_interpolation(self):
        t0 = 1798468200
        # 09:30, 09:35, then a 25-minute gap -> 10:00, 10:05
        snaps = [
            {"t": t0, "rth": True, "spot": 675.0, "call_turn": 1000, "put_turn": 500, "call_vol": 100, "put_vol": 50, "strikes": [[675.0, 1e6, 5e5]]},
            {"t": t0 + 300, "rth": True, "spot": 676.0, "call_turn": 2200, "put_turn": 900, "call_vol": 240, "put_vol": 90, "strikes": [[675.0, 1.5e6, 7e5]]},
            {"t": t0 + 1800, "rth": True, "spot": 678.0, "call_turn": 8000, "put_turn": 3000, "call_vol": 800, "put_vol": 300, "strikes": [[678.0, 3e6, 1e6]]},
            {"t": t0 + 2100, "rth": True, "spot": 679.0, "call_turn": 9500, "put_turn": 3600, "call_vol": 950, "put_vol": 360, "strikes": [[678.0, 3.5e6, 1.2e6]]},
        ]
        series = QH.build_chart_series({"snapshots": snaps})
        self.assertEqual(series["rth_count"], 4)
        self.assertEqual(series["gaps_count"], 1)
        # No fabricated intermediate points: exactly 4 entries
        self.assertEqual(len(series["drift_est"]), 4)
        self.assertEqual(len(series["flow_est"]), 4)
        # Index 2 is after a 25m gap -> gap=True and volume delta must be None
        self.assertFalse(series["drift_est"][1]["gap"])
        self.assertTrue(series["drift_est"][2]["gap"])
        self.assertIsNone(series["flow_est"][0]["d_call_vol"])
        self.assertEqual(series["flow_est"][1]["d_call_vol"], 140)
        self.assertEqual(series["flow_est"][1]["d_put_vol"], 40)
        self.assertIsNone(series["flow_est"][2]["d_call_vol"])
        self.assertEqual(series["flow_est"][3]["d_call_vol"], 150)

    def test_offhours_not_plotted_as_intraday_dots(self):
        t0 = 1798468200
        snaps = [
            {"t": t0, "rth": False, "spot": 738.0, "call_turn": 5000, "put_turn": 4000, "call_vol": 500, "put_vol": 400, "strikes": [[738.0, 2e6, 1e6]]},
        ]
        series = QH.build_chart_series({"snapshots": snaps})
        self.assertEqual(series["rth_count"], 0)
        self.assertEqual(series["dots"], [])
        self.assertEqual(series["drift_est"], [])
        self.assertEqual(series["flow_est"], [])

    def test_freshness_rth_vs_offhours(self):
        now_rth = datetime(2026, 12, 29, 11, 0, tzinfo=ET)
        now_off = datetime(2026, 12, 29, 19, 0, tzinfo=ET)
        ts_rth = now_rth.timestamp()
        ts_off = now_off.timestamp()

        # 20 min old during RTH -> stale
        fresh, reason = QH.is_fresh({"pushed_ts": ts_rth - 1200}, now=now_rth, now_ts=ts_rth)
        self.assertFalse(fresh)
        self.assertIn("过期", reason)

        # 5 min old during RTH -> fresh
        fresh2, _ = QH.is_fresh({"pushed_ts": ts_rth - 300}, now=now_rth, now_ts=ts_rth)
        self.assertTrue(fresh2)

        # 4 hours old off-hours -> still fresh
        fresh3, _ = QH.is_fresh({"pushed_ts": ts_off - 14400}, now=now_off, now_ts=ts_off)
        self.assertTrue(fresh3)

    def test_recorder_compute_metrics_walls_and_0dte(self):
        quotes = [
            {"expiry": "2026-12-29", "strike": 680.0, "cp": "C", "oi": 5000, "volume": 1200, "turnover": 240000.0, "iv": 0.18, "gamma": 0.04, "last": 2.0, "bid": 1.9, "ask": 2.1},
            {"expiry": "2026-12-30", "strike": 680.0, "cp": "C", "oi": 8000, "volume": 900, "turnover": 270000.0, "iv": 0.19, "gamma": 0.03, "last": 3.0, "bid": 2.9, "ask": 3.1},
            {"expiry": "2026-12-29", "strike": 675.0, "cp": "P", "oi": 6000, "volume": 2500, "turnover": 300000.0, "iv": 0.20, "gamma": 0.04, "last": 1.2, "bid": 1.1, "ask": 1.3},
            {"expiry": "2026-12-30", "strike": 675.0, "cp": "P", "oi": 4000, "volume": 600, "turnover": 120000.0, "iv": 0.20, "gamma": 0.03, "last": 2.0, "bid": 1.9, "ask": 2.1},
        ]
        snap, latest = QR.compute_symbol_metrics(
            sym="QQQ", spot=678.0, quotes=quotes,
            expiries_used=["2026-12-29", "2026-12-30"], expiry_0dte="2026-12-29",
            now_ts=1798468500, rth=True,
        )
        lv = latest["levels"]
        self.assertEqual(lv["call_wall"], 680.0)
        self.assertEqual(lv["call_wall_oi"], 13000)
        self.assertEqual(lv["put_wall"], 675.0)
        self.assertEqual(lv["put_wall_oi"], 10000)
        self.assertEqual(lv["max_vol"], 675.0)
        self.assertEqual(lv["max_vol_qty"], 3100)
        self.assertEqual(snap["call_turn"], 510000.0)
        self.assertEqual(snap["put_turn"], 420000.0)
        # Multi-expiry GEX at 680 > 0DTE GEX at 680
        s680 = [r for r in latest["strikes"] if r["k"] == 680.0][0]
        self.assertGreater(s680["gex_multi"], s680["gex_0dte"])
        self.assertGreater(s680["gex_0dte"], 0)


if __name__ == "__main__":
    unittest.main()
