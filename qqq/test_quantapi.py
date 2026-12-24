"""Unit tests for qqq/quantapi.py (/api/quant)."""
import os
import sys
import unittest
from unittest.mock import patch

D = os.path.dirname(os.path.abspath(__file__))
if D not in sys.path:
    sys.path.insert(0, D)

import quantapi as Q


def _fake_quotes(now_et):
    return {
        "QQQ": {"symbol": "QQQ", "last": 677.26, "prev_close": 669.18, "change": 8.08, "change_pct": 1.21,
                "session_label": "常规时段", "timestamp_et": "12-23 16:00", "source": "Longbridge", "is_proxy": False},
        "SPY": {"symbol": "SPY", "last": 734.46, "prev_close": 728.70, "change": 5.76, "change_pct": 0.79,
                "session_label": "常规时段", "timestamp_et": "12-23 16:00", "source": "Longbridge", "is_proxy": False},
        "SPX": {"symbol": "SPX", "last": 7378.44, "prev_close": 7318.07, "change": 60.37, "change_pct": 0.82,
                "session_label": "常规时段", "timestamp_et": "12-23 16:00", "source": "Longbridge", "is_proxy": False},
        "VIX": {"symbol": "VIX", "last": 16.45, "prev_close": 17.80, "change": -1.35, "change_pct": -7.58,
                "session_label": "常规时段", "timestamp_et": "12-23 16:00", "source": "Longbridge", "is_proxy": False},
    }


def _fake_bars(base=670.0, n=30):
    bars = []
    for i in range(n):
        c = base + i * 0.25
        bars.append({"t": 1766500000 + i * 300, "o": c - 0.1, "h": c + 0.3, "l": c - 0.3, "c": c,
                     "v": 10000 + i * 500, "ma5": c, "ma10": c - 0.1, "ma20": c - 0.2, "sess": "Intraday"})
    return {"source": "Longbridge", "tf": "5m", "bars": bars, "count": len(bars), "note": None}


def _fake_opt_rows(center=677.0):
    rows = []
    for k in (center - 7, center - 2, center, center + 3, center + 8):
        rows.append({
            "strike_price": str(k), "direction": "Call", "open_interest": 5000 if k == center + 3 else 1200,
            "volume": 18000 if k == center else 2400, "implied_volatility": 0.21, "last": 2.40,
        })
        rows.append({
            "strike_price": str(k), "direction": "Put", "open_interest": 6500 if k == center - 2 else 1100,
            "volume": 15000 if k == center - 2 else 1800, "implied_volatility": 0.23, "last": 1.95,
        })
    return rows


class QuantApiTests(unittest.TestCase):
    def setUp(self):
        Q._CACHE.clear()
        Q._INFLIGHT.clear()

    def test_norm_helpers(self):
        self.assertEqual(Q._norm_sym("spx"), "SPX")
        self.assertEqual(Q._norm_sym("SPY.US"), "SPY")
        self.assertEqual(Q._norm_sym("INVALID"), "QQQ")
        self.assertEqual(Q._norm_tf("1d"), "1D")
        self.assertEqual(Q._norm_tf("60m"), "1h")
        self.assertEqual(Q._norm_tf("30m"), "30m")

    def test_unusual_flow_sorting_and_pc_ratio(self):
        rows = _fake_opt_rows(677.0)
        fl = Q._build_unusual_flow(rows, "2026-12-24", scale=1.0)
        self.assertEqual(fl["basis"], "volume")
        self.assertEqual(fl["n_contracts"], 10)
        self.assertGreater(fl["total_call_vol"], 0)
        self.assertGreater(fl["total_put_vol"], 0)
        self.assertIsNotNone(fl["pc_vol_ratio"])
        self.assertEqual(fl["rows"][0]["strike"], 677.0)
        self.assertEqual(fl["rows"][0]["cp"], "C")

    def test_payload_qqq_spy_spx(self):
        for sym, center in (("QQQ", 677.0), ("SPY", 734.0), ("SPX", 734.0)):
            Q._CACHE.clear()
            rows = _fake_opt_rows(center)
            with patch.object(Q, "_fetch_core_quotes", side_effect=_fake_quotes), \
                 patch.object(Q, "_fetch_kline", return_value=_fake_bars(center)), \
                 patch.object(Q, "_fetch_vix_extra", return_value={"pctl_52w": 42.0, "spark": [17.0, 16.45]}), \
                 patch.object(Q, "_fetch_hv20", return_value=0.18), \
                 patch.object(Q, "_fetch_iv_radar", return_value={"updated_bj": "10:00:00", "indices": [], "stocks": []}), \
                 patch.object(Q.ST, "_exps", return_value=["2026-12-24", "2026-12-26"]), \
                 patch.object(Q.ST, "_option_quotes", return_value=(rows, [])):
                res = Q.payload(sym, "5m")
                self.assertTrue(res["ok"])
                self.assertEqual(res["symbol"], sym)
                self.assertEqual(res["tf"], "5m")
                self.assertTrue(res["options"]["ok"])
                self.assertGreater(len(res["kline"]["bars"]), 10)
                self.assertGreater(len(res["gex_heatmap"]["bars"]), 0)
                self.assertGreater(len(res["unusual_flow"]["rows"]), 0)
                self.assertIsNotNone(res["levels"]["call_wall"])
                self.assertIsNotNone(res["levels"]["put_wall"])
                self.assertGreater(len(res["volatility"]["smile"]), 0)
                if sym == "SPX":
                    self.assertEqual(res["options"]["chain_source"], "spy-proxy")
                    self.assertIn("SPY", res["options"]["approx"])
                else:
                    self.assertEqual(res["options"]["chain_source"], "longbridge")

    def test_graceful_fallback_when_options_fail(self):
        with patch.object(Q, "_fetch_core_quotes", side_effect=_fake_quotes), \
             patch.object(Q, "_fetch_kline", return_value=_fake_bars(677.0)), \
             patch.object(Q, "_fetch_vix_extra", return_value={"pctl_52w": 42.0, "spark": [17.0, 16.45]}), \
             patch.object(Q, "_fetch_hv20", return_value=0.18), \
             patch.object(Q, "_fetch_iv_radar", return_value={"updated_bj": "10:00:00", "indices": [], "stocks": []}), \
             patch.object(Q, "_fetch_options_bundle", side_effect=RuntimeError("opra timeout")):
            res = Q.payload("QQQ", "15m")
            self.assertTrue(res["ok"])
            self.assertFalse(res["options"]["ok"])
            self.assertIn("options", res["errors"])
            self.assertGreater(len(res["kline"]["bars"]), 10)

    def test_singleflight_cache_hit(self):
        calls = {"n": 0}
        def _fn():
            calls["n"] += 1
            return {"v": calls["n"]}
        a = Q._cached("test_k", 60, _fn)
        b = Q._cached("test_k", 60, _fn)
        self.assertEqual(a, b)
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()
