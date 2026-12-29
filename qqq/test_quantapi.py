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
        for sym, center in (("QQQ", 677.0), ("SPY", 734.0)):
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

    def _futu_snap(self, with_quant=True):
        levels = {"call_wall": 7450.0, "put_wall": 7350.0, "zero_gamma": 7410.92, "gamma_peak": 7450.0,
                  "core_magnet": 7450.0, "major_pos": 7450.0, "major_neg": 7350.0, "max_pain": 7300.0,
                  "support": 7415.0, "resist": 7420.0, "gex_oi_total": 86033152.07,
                  "gex_vol_total": 280587343.74, "dex_total": 0.0}
        snap = {"chain_source": "futu", "pushed_bj": "2026-12-29 08:34:20", "pushed_ts": 1.0,
                "asof_bj": "2026-12-29 04:59:00", "expiry": "2026-12-29",
                "payload": {"chain_source": "futu", "expiry": "2026-12-29", "levels": levels,
                            "atm_iv": 0.1233, "n_contracts": 850,
                            "gex_bars": [{"k": 7450.0, "gex_oi": 5.0, "gex_vol": 1.0, "dex": 0.0}],
                            "smile": [{"k": 7420.0, "call": 0.12, "put": 0.13}]}}
        if with_quant:
            snap["quant"] = {"chain_source": "futu", "expiry": "2026-12-29", "nearest_expiry": "2026-12-29",
                             "expiries_used": ["2026-12-29", "2026-12-30"], "levels": levels,
                             "call_wall_oi": 9000, "put_wall_oi": 7000, "atm_iv": 0.1233, "n_contracts": 850,
                             "smile": [{"k": 7420.0, "call": 0.12, "put": 0.13}],
                             "strikes": [{"k": 7350.0, "gex_oi": -3.0, "gex_vol": -1.0, "dex": 0.0, "oi_c": 10, "oi_p": 7000, "vol_c": 5, "vol_p": 9},
                                         {"k": 7450.0, "gex_oi": 5.0, "gex_vol": 1.0, "dex": 0.0, "oi_c": 9000, "oi_p": 10, "vol_c": 5, "vol_p": 9}],
                             "quotes": [{"expiry": "2026-12-29", "strike": 7420.0, "cp": "C", "oi": 100, "volume": 500, "iv": 0.12, "last": 10.0},
                                        {"expiry": "2026-12-29", "strike": 7420.0, "cp": "P", "oi": 200, "volume": 300, "iv": 0.13, "last": 9.0},
                                        {"expiry": "2026-12-30", "strike": 7420.0, "cp": "C", "oi": 50, "volume": 20, "iv": 0.14, "last": 20.0}]}
        return snap

    def _spx_payload(self, snap, fresh=True, expiry=None):
        st = {"present": snap is not None, "fresh": fresh, "pushed_bj": (snap or {}).get("pushed_bj")}
        with patch.object(Q, "_futu_snapshot_state", return_value=(snap if fresh else None, st)), \
             patch.object(Q, "_fetch_core_quotes", side_effect=_fake_quotes), \
             patch.object(Q, "_fetch_kline", return_value=_fake_bars(7378.0)), \
             patch.object(Q, "_fetch_vix_extra", return_value={"pctl_52w": 42.0, "spark": []}), \
             patch.object(Q, "_fetch_hv20", return_value=0.18), \
             patch.object(Q, "_fetch_iv_radar", return_value={"updated_bj": "10:00:00", "indices": [], "stocks": []}), \
             patch.object(Q, "_fetch_options_bundle", side_effect=AssertionError("SPX must not use SPY proxy")):
            return Q.payload("SPX", "5m", expiry)

    def test_spx_uses_futu_snapshot(self):
        res = self._spx_payload(self._futu_snap())
        self.assertTrue(res["options"]["ok"])
        self.assertEqual(res["options"]["chain_source"], "futu")
        self.assertIn("富途 SPXW 期权链 + 长桥现货", res["options"]["source"])
        self.assertIn("08:34:20", res["options"]["source"])
        lv = res["levels"]
        self.assertEqual(lv["call_wall"], 7450.0)
        self.assertEqual(lv["put_wall"], 7350.0)
        self.assertEqual(lv["zero_gamma"], 7410.92)
        self.assertEqual(lv["max_pain"], 7300.0)
        self.assertEqual(lv["call_wall_oi"], 9000)
        self.assertEqual(res["volatility"]["atm_iv"], 0.1233)
        self.assertEqual(len(res["gex_heatmap"]["bars"]), 2)
        self.assertEqual(res["gex_heatmap"]["bars"][1]["oi_c"], 9000)
        fl = res["unusual_flow"]
        self.assertEqual(fl["n_contracts"], 2)  # nearest expiry only
        self.assertEqual(fl["total_call_vol"], 500)
        self.assertEqual(res["kline"]["source"], "Longbridge")

    def test_spx_stale_futu_does_not_fall_back_to_spy(self):
        res = self._spx_payload(self._futu_snap(), fresh=False)
        self.assertFalse(res["options"]["ok"])
        self.assertEqual(res["options"]["chain_source"], "futu-stale")
        self.assertIn("不用 SPY", res["options"]["approx"])
        self.assertIsNone(res["levels"].get("call_wall"))
        self.assertEqual(res["gex_heatmap"]["bars"], [])

    def test_spx_other_expiry_not_served_from_spy(self):
        res = self._spx_payload(self._futu_snap(), expiry="2027-03-19")
        self.assertFalse(res["options"]["ok"])
        self.assertNotEqual(res["options"]["chain_source"], "spy-proxy")



if __name__ == "__main__":
    unittest.main()
