import copy
import math
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

import strengthapi as S

ET = S.T.ET


class Calculations(unittest.TestCase):
    def setUp(self):
        self.days = S.sessions(date(2026, 12, 28), 700)

    def test_moving_average_and_visible_warmup(self):
        a = [float(i + 1) for i in range(700)]
        c = S.calculate(self.days, a)
        self.assertEqual(len(c["series"]["dates"]), 252)
        self.assertAlmostEqual(c["ma50"], sum(a[-50:]) / 50)
        self.assertAlmostEqual(c["ma200"], sum(a[-200:]) / 200)
        self.assertAlmostEqual(c["series"]["ma200"][0], sum(a[249:449]) / 200)
        self.assertNotIn(None, c["series"]["ma200"])

    def test_wilder_rsi(self):
        # Worked textbook example, first values from a standard 14-period series.
        a = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42,
             45.84, 46.08, 45.89, 46.03, 45.83, 46.08, 45.89, 46.03, 45.61]
        out = S.wilder_rsi(a)
        dif = [a[i] - a[i-1] for i in range(1, len(a))]
        g = sum(max(x, 0) for x in dif[:14]) / 14
        l = sum(max(-x, 0) for x in dif[:14]) / 14
        self.assertIsNone(out[13])
        self.assertAlmostEqual(out[14], 100 - 100 / (1 + g / l))
        g = (13*g + max(dif[14], 0)) / 14
        l = (13*l + max(-dif[14], 0)) / 14
        self.assertAlmostEqual(out[15], 100 - 100 / (1 + g / l))
        self.assertEqual(S.wilder_rsi([3.] * 20)[-1], 50)
        self.assertEqual(S.wilder_rsi([float(i+1) for i in range(20)])[-1], 100)
        self.assertEqual(S.wilder_rsi([float(30-i) for i in range(20)])[-1], 0)

    def test_returns_use_trading_days(self):
        a = [100. + i for i in range(700)]
        c = S.changes(self.days, a)
        self.assertEqual(c["d1_base"], "2026-12-24")
        self.assertEqual(c["m1_base"], "2026-11-25")
        self.assertEqual(c["y1_base"], "2025-12-24")
        for k, lag in (("d1", 1), ("m1", 21), ("y1", 252)):
            self.assertAlmostEqual(c[k], (a[-1] / a[-1-lag] - 1) * 100)

    def test_ratio_only_same_dates_and_missing_values(self):
        d = self.days[-4:]
        q = {d[0]: 10., d[1]: 11., d[3]: 13.}
        s = {d[0]: 5., d[2]: 6., d[3]: 6.5}
        r = S.aligned_ratio(q, s)
        self.assertEqual(r, {d[0]: 2., d[3]: 2.})
        a = [10.] * 60
        a[-2] = None
        self.assertIsNone(S.sma(a, 50)[-1])
        self.assertIsNone(S.wilder_rsi(a)[-1])
        self.assertIsNone(S.changes(self.days[-60:], a)["d1"])

    def test_historical_calendar(self):
        self.assertFalse(S.is_trading_day(date(2025, 1, 9)))
        self.assertFalse(S.is_trading_day(date(2025, 4, 18)))
        self.assertFalse(S.is_trading_day(date(2025, 12, 25)))
        self.assertTrue(S.is_trading_day(date(2025, 12, 26)))
        for d in (date(2026, 1, 1) + timedelta(days=i) for i in range(365)):
            historical = d.weekday() < 5 and d not in S._historical_holidays(d.year)
            self.assertEqual(historical, S.CAL.is_trading_day(d), str(d))

    def zone_data(self):
        a = [100 + 10 * math.sin(i * math.pi / 12) for i in range(120)]
        return self.days[-120:], a

    def test_zones_confirmed_and_on_correct_side(self):
        days, a = self.zone_data()
        z = S.swing_zones(days, a)
        self.assertTrue(z["supply"])
        self.assertTrue(z["demand"])
        self.assertEqual(z, S.swing_zones(days, a))
        for side in ("supply", "demand"):
            self.assertLessEqual(len(z[side]), 2)
            for zone in z[side]:
                if side == "supply":
                    self.assertGreater(zone["low"], a[-1])
                else:
                    self.assertLess(zone["high"], a[-1])
                self.assertLessEqual(zone["high"], zone["low"] * 1.01 + 1e-9)
                for p in zone["points"]:
                    i = days.index(date.fromisoformat(p["date"]))
                    self.assertLess(i + 5, len(a))
                    self.assertEqual(p["confirmed"], days[i+5].isoformat())

    def test_unconfirmed_and_absent_zones(self):
        days = self.days[-30:]
        a = [100.] * 30
        a[-3] = 120.
        z = S.swing_zones(days, a)
        self.assertEqual(z, {"supply": [], "demand": []})
        a = [float(i+1) for i in range(30)]
        self.assertEqual(S.swing_zones(days, a), {"supply": [], "demand": []})
        a = [100.] * 20 + [110.] + [105., 104., 103., 102.] 
        days = self.days[-len(a):]
        self.assertFalse(S.swing_zones(days, a)["supply"])
        a.append(101.)
        days = self.days[-len(a):]
        z = S.swing_zones(days, a)
        self.assertEqual(z["supply"][0]["low"], 110.)

    def test_unfinished_bars_and_invalid_values_excluded(self):
        now = datetime(2026, 12, 29, 11, 0, tzinfo=ET)
        cutoff = S.T.last_completed_session(now)
        self.assertEqual(cutoff, date(2026, 12, 28))
        raw = {cutoff: 10., date(2026, 12, 29): 99., date(2026, 12, 24): float("nan"),
               date(2026, 12, 23): 0.}
        self.assertEqual(S._clean(raw, cutoff), {cutoff: 10.})
        early = datetime(2026, 12, 24, 13, 19, tzinfo=ET)
        self.assertEqual(S.T.last_completed_session(early), date(2026, 12, 23))
        self.assertEqual(S.T.last_completed_session(early + timedelta(minutes=1)), date(2026, 12, 24))

    def test_state_is_factual(self):
        self.assertEqual(S.state_label(3, 2, 1), "高于50日和200日均线")
        self.assertEqual(S.state_label(2, 1, 3), "高于50日均线，低于200日均线")
        self.assertEqual(S.state_label(2, None, 3), "—")


class DataRefresh(unittest.TestCase):
    def setUp(self):
        self.old = copy.deepcopy(S._STATE)
        S._STATE.clear()
        S._STATE.update(series={}, attempt=0., expected=None, checked=None)
        self.now = datetime(2026, 12, 29, 11, 0, tzinfo=ET)
        self.days = S.sessions(date(2026, 12, 28), 700)
        self.data = {d: 100. + i * .01 + math.sin(i / 8) for i, d in enumerate(self.days)}

    def tearDown(self):
        S._STATE.clear()
        S._STATE.update(self.old)

    def test_longbridge_primary_and_intraday_exclusion(self):
        data = dict(self.data)
        data[date(2026, 12, 29)] = 999.
        with patch.object(S.T, "_lb_daily", return_value=data) as lb,              patch.object(S.T, "_yahoo_daily") as yh:
            S.refresh(self.now)
            p = S.build(self.now)
            yh.assert_not_called()
            self.assertEqual(lb.call_count, 3)
            self.assertTrue(all(c.args[1] == 700 for c in lb.call_args_list))
        self.assertEqual([c["id"] for c in p["cards"]], ["SPX", "SPY", "QQQ", "QQQ/SPY"])
        for c in p["cards"]:
            self.assertEqual(c["source"], "Longbridge")
            self.assertEqual(c["asof"], "2026-12-28")
            self.assertFalse(c["stale"])
        self.assertEqual(p["cards"][-1]["close"], 1.)

    def test_yahoo_fallback_and_retained_stale_data(self):
        with patch.object(S.T, "_lb_daily", side_effect=RuntimeError("offline")),              patch.object(S.T, "_yahoo_daily", return_value=(self.data, [])) as yh:
            S.refresh(self.now)
            self.assertTrue(all(c.args[1] == "3y" for c in yh.call_args_list))
        p = S.build(self.now)
        self.assertTrue(all(c["source"] == "Yahoo Finance" and not c["stale"] for c in p["cards"]))
        with patch.object(S.T, "_lb_daily", side_effect=RuntimeError("offline")),              patch.object(S.T, "_yahoo_daily", side_effect=RuntimeError("offline")):
            S.refresh(self.now)
        p = S.build(self.now)
        self.assertTrue(all(c["stale"] and c["refresh_failed"] for c in p["cards"]))

    def test_missing_data_stale_session_and_refresh_schedule(self):
        with patch.object(S.T, "_lb_daily", return_value={}),              patch.object(S.T, "_yahoo_daily", return_value=({}, [])):
            S.refresh(self.now)
        self.assertTrue(all(not c["available"] for c in S.build(self.now)["cards"]))
        with patch.object(S.T, "_lb_daily", return_value=self.data),              patch.object(S.T, "_yahoo_daily", return_value=(self.data, [])):
            S.refresh(self.now)
        self.assertFalse(S._needs_refresh(date(2026, 12, 28)))
        self.assertTrue(S._needs_refresh(date(2026, 12, 29)))
        S._STATE["attempt"] -= S.TTL + 1
        self.assertTrue(S._needs_refresh(date(2026, 12, 28)))
        p = S.build(datetime(2026, 12, 29, 17, 0, tzinfo=ET))
        self.assertTrue(all(c["stale"] for c in p["cards"]))

    def test_ratio_uses_single_provider(self):
        def lb(code, count):
            if code == "QQQ.US":
                raise RuntimeError("offline")
            return dict(self.data)
        with patch.object(S.T, "_lb_daily", side_effect=lb),              patch.object(S.T, "_yahoo_daily", return_value=(self.data, [])):
            S.refresh(self.now)
        p = S.build(self.now)
        ratio = p["cards"][-1]
        self.assertEqual(ratio["source"], "Yahoo Finance")
        self.assertEqual(p["cards"][1]["source"], "Longbridge")
        self.assertIn("QQQ", ratio["legs"])


class Routes(unittest.TestCase):
    def test_public_reads_and_protected_writes(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        server = (root / "server.py").read_text()
        app = (root / "qqq" / "qqqapp.py").read_text()
        self.assertIn('p == "/strength" or p == "/api/strength"', server)
        self.assertIn("elif p in ('/strength','/qqq/strength'):", app)
        post = server[server.index("def do_POST"):]
        self.assertNotIn("/api/strength", post)
        self.assertIn("if not s.auth(write=True)", post)


if __name__ == "__main__":
    unittest.main()
