import math
import os
import random
import sys
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

D = os.path.dirname(os.path.abspath(__file__))
if D not in sys.path:
    sys.path.insert(0, D)

import quantapi as Q
import squeeze as S

ET = ZoneInfo("America/New_York")


def ts(text):
    return int(datetime.fromisoformat(text).replace(tzinfo=ET).timestamp())


def regular_bars(n=120, seed=7):
    rng = random.Random(seed)
    out = []
    t = ts("2026-12-22T09:30:00")
    c = 100.0
    while len(out) < n:
        dt = datetime.fromtimestamp(t, ET)
        if not S.cal.is_trading_day(dt.date()) or dt.hour * 60 + dt.minute >= (13 if S.cal.is_early_close(dt.date()) else 16) * 60:
            nd = S.cal.next_trading_day(dt.date())
            t = int(datetime(nd.year, nd.month, nd.day, 9, 30, tzinfo=ET).timestamp())
            continue
        amp = 1.8 if (len(out) // 25) % 2 == 0 else 0.15
        o = c
        c = c + rng.uniform(-amp, amp)
        out.append({"t": t, "o": o, "h": max(o, c) + 0.3, "l": min(o, c) - 0.3,
                    "c": c, "v": 100, "sess": "Intraday"})
        t += 300
    return out


class SqueezeTests(unittest.TestCase):
    def prepared(self, bars, tf="5m", session="rth"):
        return S._prepare(bars, tf, bars[-1]["t"] + 300 if bars else 0, session)

    def test_independent_reference(self):
        bars = regular_bars()
        got = S.calculate(self.prepared(bars))
        self.assertTrue(all(x["level"] is None for x in got[:19]))
        self.assertTrue(all(x["mom"] is None for x in got[:38]))
        self.assertIsNotNone(got[38]["mom"])
        delta = {}
        for i in range(19, len(bars)):
            w = bars[i - 19:i + 1]
            close = [b["c"] for b in w]
            mean = math.fsum(close) / 20
            sd = math.sqrt(math.fsum((c - mean) ** 2 for c in close) / 20)
            tr = []
            for j in range(i - 19, i + 1):
                b = bars[j]
                if j == 0:
                    tr.append(b["h"] - b["l"])
                else:
                    pc = bars[j - 1]["c"]
                    tr.append(max(b["h"] - b["l"], abs(b["h"] - pc), abs(b["l"] - pc)))
            atr = math.fsum(tr) / 20
            expected = 0
            for level, mult in ((1, 2.0), (2, 1.5), (3, 1.0)):
                if mean + 2 * sd <= mean + mult * atr and mean - 2 * sd >= mean - mult * atr:
                    expected = level
            self.assertEqual(got[i]["level"], expected)
            center = ((max(b["h"] for b in w) + min(b["l"] for b in w)) / 2 + mean) / 2
            delta[i] = bars[i]["c"] - center
            if i >= 38:
                ys = [delta[j] for j in range(i - 19, i + 1)]
                xs = list(range(20))
                mx, my = math.fsum(xs) / 20, math.fsum(ys) / 20
                slope = math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.fsum((x - mx) ** 2 for x in xs)
                self.assertAlmostEqual(got[i]["mom"], my + slope * (19 - mx), places=9)

    def test_no_future_data_and_future_bar_excluded(self):
        bars = regular_bars(100)
        full = S.calculate(self.prepared(bars))
        for cut in (39, 40, 65, 99):
            self.assertEqual(S.calculate(self.prepared(bars[:cut])), full[:cut])
        now = bars[70]["t"] + 60
        k = {"source": "Longbridge", "bars": bars}
        result = S.build(k, "5m", now=now)
        self.assertEqual(result["t"], bars[70]["t"])
        self.assertTrue(result["in_progress"])
        self.assertEqual(result["latest"], full[70])

    def test_levels_colors_and_release(self):
        flat = regular_bars(45)
        for b in flat:
            b.update(o=100, h=101, l=99, c=100)
        got = S.calculate(self.prepared(flat))
        self.assertEqual(got[-1]["level"], 3)
        self.assertEqual(got[-1]["count"], 45 - 19)
        self.assertEqual(got[-1]["dir"], 0)
        self.assertEqual(got[-1]["color"], "pos_down")

        bars = regular_bars(400, seed=3)
        # Add directional segments to cover all histogram states.
        c = 100.0
        for i, b in enumerate(bars):
            c += math.sin(i / 9.0) * (2 if (i // 40) % 2 else 0.2)
            b.update(o=c, c=c, h=c + 1, l=c - 1)
        got = S.calculate(self.prepared(bars))
        colors = {x["color"] for x in got if x["color"]}
        self.assertEqual(colors, {"pos_up", "pos_down", "neg_up", "neg_down"})
        self.assertEqual({x["level"] for x in got if x["level"] is not None}, {0, 1, 2, 3})
        for i in range(1, len(got)):
            a, b = got[i - 1], got[i]
            if a["level"] and b["level"] == 0:
                self.assertEqual(b["released_bars"], 1)
                self.assertEqual(b["previous_count"], a["count"])

    def test_regular_and_extended_sessions_and_early_close(self):
        bars = regular_bars(160)
        ext = {"t": ts("2026-12-23T08:00:00"), "o": 500, "h": 501, "l": 499, "c": 500,
               "v": 1, "sess": "Pre"}
        half = {"t": ts("2026-12-24T13:00:00"), "o": 500, "h": 501, "l": 499, "c": 500,
                "v": 1, "sess": "Intraday"}
        combined = sorted(bars + [ext, half], key=lambda b: b["t"])
        k = {"source": "test", "bars": combined}
        now = combined[-1]["t"] + 300
        clean = S.build({"source": "test", "bars": bars}, "5m", now=now)
        filtered = S.build(k, "5m", now=now)
        self.assertEqual(clean["series"], [x for x in filtered["series"]])
        all_ = S.build(k, "5m", now=now, session="all")
        self.assertIn(ext["t"], [x["t"] for x in all_["series"]])
        self.assertNotIn(half["t"], [x["t"] for x in filtered["series"]])

    def test_missing_stale_closed_market_and_invalid_bar(self):
        self.assertEqual(S.build({"bars": []}, "5m")["status"], "missing")
        bars = regular_bars(60)
        k = {"source": "test", "bars": bars}
        now = bars[-1]["t"] + 300
        self.assertEqual(S.build(k, "5m", now=now)["status"], "ok")
        stale = S.build(k, "5m", now=now + 301)
        self.assertEqual(stale["status"], "stale")
        self.assertIsNone(stale["latest"])

        day = regular_bars(78)
        self.assertEqual(day[-1]["t"], ts("2026-12-22T15:55:00"))
        kday = {"source": "test", "bars": day}
        self.assertEqual(S.build(kday, "5m", now=ts("2026-12-22T20:00:00"))["status"], "ok")
        self.assertFalse(S.build(kday, "5m", now=ts("2026-12-22T20:00:00"))["in_progress"])
        self.assertEqual(S.build(kday, "5m", now=ts("2026-12-23T09:36:00"))["status"], "stale")

        friday = dict(day[-1], t=ts("2026-12-24T12:55:00"))
        # Thursday Dec 24 was an early close; Dec 25 is a holiday.
        self.assertEqual(S.stale_after(friday, "5m"), ts("2026-12-28T09:35:00"))

        broken = [dict(b) for b in bars]
        broken[-1]["c"] = None
        self.assertEqual(S.build({"bars": broken}, "5m", now=now)["status"], "missing")

    def test_reuses_cached_candles_and_hides_private_history(self):
        bars = regular_bars(230)
        Q._CACHE.clear()
        try:
            with patch.object(Q, "_lb_kline", return_value=[dict(b) for b in bars]) as fetch:
                k = Q._fetch_kline("QQQ", "5m")
                self.assertIs(S._table_kline(Q, "QQQ", "5m"), k)
                self.assertEqual(fetch.call_count, 1)
            public, result = S.attach(k, "5m")
            self.assertEqual(len(public["bars"]), 180)
            self.assertFalse(any(key.startswith("_") for key in public))
            self.assertIn("_squeeze_history", k)
            original = [dict(b) for b in bars[-220:]]
            closes = [b["c"] for b in original]
            self.assertEqual(public["bars"][-1]["ma20"], Q._sma(closes, 20)[-1])
            self.assertIn("rth", result)
        finally:
            Q._CACHE.clear()

    def test_table_missing_data(self):
        S._TABLE.clear()
        try:
            with patch.object(S, "_table_kline", side_effect=RuntimeError("offline")):
                d = S.table("rth")
            self.assertEqual(set(d["rows"]), {"SPX", "QQQ", "SPY"})
            for row in d["rows"].values():
                self.assertEqual(set(row), {"5m", "15m", "1h", "1D"})
                for cell in row.values():
                    self.assertEqual(cell["status"], "missing")
                    self.assertIsNone(cell["latest"])
        finally:
            S._TABLE.clear()


if __name__ == "__main__":
    unittest.main()
