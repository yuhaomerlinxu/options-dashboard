import copy
import json
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import strengthlive as L


def et(value):
    return datetime.fromisoformat(value).replace(tzinfo=L.ET)


class LiveStrength(unittest.TestCase):
    def setUp(self):
        self.saved = (copy.deepcopy(L._Q), copy.deepcopy(L._B), copy.deepcopy(L.D._STATE))
        L._Q.update(data={}, at=0.0, phase=None, failed=False)
        L._B.update(data={}, ratio=None, at=0.0, phase=None)
        self.prices = {"SPX": 7400.0, "SPY": 740.0, "QQQ": 666.0}
        self.closes = {}
        for s, p in self.prices.items():
            self.closes[s] = {
                date(2026, 11, 25): p, date(2026, 11, 27): p,
                date(2026, 12, 24): p, date(2026, 12, 28): p,
                date(2026, 12, 29): p, date(2026, 12, 31): p,
            }
        self.closes["QQQ/SPY"] = {
            d: self.closes["QQQ"][d] / self.closes["SPY"][d] for d in self.closes["SPY"]
        }
        self.refs = {s: {"asof": "2026-12-28", "ma50": p, "ma200": p + 1}
                     for s, p in {**self.prices, "QQQ/SPY": .9}.items()}

    def tearDown(self):
        L._Q.clear(); L._Q.update(self.saved[0])
        L._B.clear(); L._B.update(self.saved[1])
        L.D._STATE.clear(); L.D._STATE.update(self.saved[2])

    def rows(self, symbol, end, days=("2026-12-28", "2026-12-29")):
        rows = []
        for day in days:
            t = et(day + "T03:55:00")
            stop = et(day + "T20:05:00")
            i = 0
            while t <= stop:
                if t.timestamp() <= end.timestamp():
                    multiplier = 1 + .0001 * (i % 7) + (.001 if symbol == "QQQ" else 0)
                    rows.append({"t": int(t.timestamp()), "c": self.prices[symbol] * multiplier})
                t += timedelta(minutes=5)
                i += 1
        return rows

    def prepare(self, now, days=("2026-12-28", "2026-12-29"), quotes=True):
        data = {}
        for s in L.SYMS:
            bars, extra = L.normalize_bars(s, self.rows(s, now, days), now.timestamp())
            data[s] = {"bars": bars, "extra": extra, "meta": {}, "source": "Longbridge",
                       "fetched": now.timestamp(), "failed": False}
        L._B.update(data=data, ratio={"QQQ": data["QQQ"], "SPY": data["SPY"]},
                    at=now.timestamp(), phase=L.phase_key(now))
        q = {}
        if quotes:
            stamp = (now - timedelta(seconds=5)).isoformat()
            for s, p in self.prices.items():
                q[s] = {"last": str(p * 1.01), "prev_close": str(p), "source": "Longbridge",
                        "_fetched": now.timestamp(), "_failed": False}
                ph = L.phase_of(now)
                if s != "SPX" and ph in ("pre", "post"):
                    q[s]["pre_market" if ph == "pre" else "post_market"] = {
                        "last": str(p * 1.02), "timestamp": stamp}
        L._Q.update(data=q, at=now.timestamp(), phase=L.phase_key(now), failed=False)
        return now

    def result(self, now, full=True):
        return L.build(now, include_series=full, daily=(self.refs, self.closes))

    def cards(self, now):
        return {c["id"]: c for c in self.result(now)["cards"]}

    def test_calendar_and_early_close(self):
        expected = {
            "2026-12-29T03:59": "closed", "2026-12-29T04:00": "pre",
            "2026-12-29T09:29": "pre", "2026-12-29T09:30": "regular",
            "2026-12-29T15:59": "regular", "2026-12-29T16:00": "post",
            "2026-12-29T20:00": "closed", "2026-12-24T12:59": "regular",
            "2026-12-24T13:00": "post", "2026-12-24T17:00": "closed",
            "2026-12-25T10:00": "closed", "2027-01-01T05:00": "closed",
            "2026-12-26T10:00": "closed",
        }
        for stamp, phase in expected.items():
            self.assertEqual(L.phase_of(et(stamp)), phase, stamp)
        self.assertEqual(L.target_day(et("2026-12-25T10:00")), date(2026, 12, 24))
        self.assertEqual(L.target_day(et("2026-12-28T03:00")), date(2026, 12, 24))
        # Summer daylight saving: 09:30 ET is 21:30 Beijing.
        self.assertEqual(L.bj(et("2027-06-01T09:30").timestamp()), "2027-06-01 21:30:00")

    def test_premarket_excludes_spx_and_overnight(self):
        now = self.prepare(et("2026-12-29T08:12"))
        p = self.result(now)
        c = {x["id"]: x for x in p["cards"]}
        self.assertEqual(list(c), ["SPX", "SPY", "QQQ", "QQQ/SPY"])
        self.assertEqual(c["SPX"]["session_date"], "2026-12-28")
        self.assertEqual(c["SPX"]["status"], "已收盘")
        self.assertEqual(set(c["SPX"]["series"]["sess"]), {"regular"})
        self.assertIn("2026-12-28", c["SPX"]["note"])
        for s in ("SPY", "QQQ", "QQQ/SPY"):
            self.assertEqual(c[s]["session_date"], "2026-12-29")
            self.assertEqual(c[s]["status"], "盘前")
            self.assertEqual(set(c[s]["series"]["sess"]), {"pre"})
            self.assertEqual(c[s]["prev_date"], "2026-12-28")
        self.assertAlmostEqual(c["SPY"]["price"], 740 * 1.02)
        self.assertEqual(c["SPY"]["time_bj"], "2026-12-29 21:11:55")
        self.assertEqual(c["SPY"]["daily"]["ma50"], 740)
        self.assertIsNone(p["comparison"]["latest"]["SPX"]["pct"])
        self.assertEqual(p["status"], "盘前")

    def test_regular_session_and_comparison(self):
        now = self.prepare(et("2026-12-29T10:02"))
        p = self.result(now)
        c = {x["id"]: x for x in p["cards"]}
        self.assertEqual(p["status"], "实时")
        for s in L.SYMS:
            self.assertEqual(c[s]["session_date"], "2026-12-29")
            self.assertEqual(c[s]["status"], "实时")
            self.assertEqual(c[s]["time_kind"], "quote_untimed")
            self.assertAlmostEqual(c[s]["price"], self.prices[s] * 1.01)
            self.assertAlmostEqual(p["comparison"]["latest"][s]["pct"], 1.)
        comp = p["comparison"]
        i = len(comp["t"]) - 1
        self.assertIsNotNone(comp["lines"]["SPX"][i])
        self.assertAlmostEqual(comp["gap_line"][i], comp["lines"]["QQQ"][i] - comp["lines"]["SPY"][i])
        self.assertEqual(c["SPY"]["series"]["sess"][0], "pre")
        self.assertEqual(c["SPY"]["series"]["sess"][-1], "regular")
        json.dumps(p, allow_nan=False)

    def test_early_close_and_postmarket(self):
        day = ("2026-11-25", "2026-11-27")
        now = self.prepare(et("2026-11-27T13:10"), days=day)
        c = self.cards(now)
        self.assertEqual(c["SPX"]["status"], "已收盘")
        self.assertEqual(c["SPX"]["time_bj"], "2026-11-28 02:00:00")
        self.assertEqual(c["SPY"]["status"], "盘后")
        self.assertEqual(c["SPY"]["price_session"], "post")
        self.assertTrue(c["SPY"]["early_close"])
        self.assertEqual(c["SPY"]["axis"]["close"], int(et("2026-11-27T13:00").timestamp()))
        self.assertEqual(c["SPY"]["prev_date"], "2026-11-25")
        now = self.prepare(et("2026-11-27T17:10"), days=day)
        self.assertTrue(all(x["status"] == "已收盘" for x in self.cards(now).values()))

    def test_previous_session_when_no_current_data(self):
        for stamp in ("2026-12-29T02:00", "2026-12-29T04:01"):
            now = self.prepare(et(stamp), days=("2026-12-28",), quotes=False)
            p = self.result(now)
            self.assertEqual(p["comparison"]["session_date"], "2026-12-28")
            for c in p["cards"]:
                self.assertEqual(c["session_date"], "2026-12-28")
                self.assertTrue(c["previous_session"])
                self.assertTrue(c["note"])
        self.prepare(et("2026-12-24T12:00"), days=("2026-12-24",), quotes=False)
        c = self.cards(et("2026-12-25T11:00"))
        self.assertTrue(all(x["status"] == "已收盘" and x["session_date"] == "2026-12-24"
                            for x in c.values()))

    def test_ratio_uses_only_matching_timestamps(self):
        now = self.prepare(et("2026-12-29T10:02"))
        q, s = L._B["ratio"]["QQQ"], L._B["ratio"]["SPY"]
        missing_q = q["bars"][-3]["t"]
        q["bars"] = [b for b in q["bars"] if b["t"] != missing_q]
        missing_s = s["bars"][-1]["t"]
        s["bars"] = [b for b in s["bars"] if b["t"] != missing_s]
        p = self.result(now)
        ratio = p["cards"][-1]
        qm = {b["t"]: b["c"] for b in q["bars"]}
        sm = {b["t"]: b["c"] for b in s["bars"]}
        t = ratio["ts"]
        self.assertIn(t, qm); self.assertIn(t, sm)
        self.assertLess(t, missing_s)
        self.assertEqual(ratio["legs"], {"QQQ": qm[t], "SPY": sm[t], "t": t})
        self.assertAlmostEqual(ratio["price"], qm[t] / sm[t])
        for t, value in zip(ratio["series"]["t"], ratio["series"]["close"]):
            if t in qm and t in sm:
                self.assertAlmostEqual(value, qm[t] / sm[t])
            else:
                self.assertIsNone(value)
        comp = p["comparison"]
        for t in (missing_q, missing_s):
            self.assertIsNone(comp["gap_line"][comp["t"].index(t)])

    def test_stale_and_failed_data_never_live(self):
        now = self.prepare(et("2026-12-29T10:02"))
        later = self.result(now + timedelta(minutes=12))
        self.assertEqual(later["status"], "数据延迟")
        self.assertTrue(all(c["status"] == "数据延迟" for c in later["cards"]))
        L._Q["data"]["SPY"]["_failed"] = True
        self.assertEqual(self.cards(now)["SPY"]["status"], "数据延迟")
        now = self.prepare(et("2026-12-29T08:02"))
        L._Q["data"]["QQQ"]["pre_market"]["timestamp"] = (now - timedelta(minutes=4)).isoformat()
        L._B["data"]["QQQ"]["bars"] = L._B["data"]["QQQ"]["bars"][:-1]
        self.assertEqual(self.cards(now)["QQQ"]["status"], "数据延迟")

    def test_transition_does_not_label_premarket_as_live(self):
        self.prepare(et("2026-12-29T09:29:59"))
        c = self.cards(et("2026-12-29T09:30:10"))
        self.assertEqual(c["SPY"]["price_session"], "pre")
        self.assertNotEqual(c["SPY"]["status"], "实时")

    def test_partial_response_and_no_data(self):
        now = self.prepare(et("2026-12-29T10:02"))
        p = self.result(now, full=False)
        self.assertTrue(p["partial"])
        self.assertTrue(all("series" not in c and "_bars" not in c for c in p["cards"]))
        L._B.update(data={}, ratio=None)
        L._Q.update(data={})
        p = self.result(now)
        self.assertTrue(all(not c["available"] and c["status"] == "数据延迟" for c in p["cards"]))
        self.assertEqual(p["comparison"]["t"], [])


class SharedCache(unittest.TestCase):
    setUp = LiveStrength.setUp
    tearDown = LiveStrength.tearDown
    rows = LiveStrength.rows

    def test_concurrent_viewers_share_fetches_and_keep_failed_data(self):
        now = et("2026-12-29T10:02")
        raw = {s: self.rows(s, now) for s in L.SYMS}
        quotes = [{"symbol": L.D.SYMBOLS[s][0], "last": str(self.prices[s])} for s in L.SYMS]
        calls = []
        lock = threading.Lock()

        def cli(args, timeout):
            with lock:
                calls.append(tuple(args))
            if args[0] == "quote":
                return copy.deepcopy(quotes)
            symbol = next(s for s in L.SYMS if L.D.SYMBOLS[s][0] == args[1])
            return copy.deepcopy(raw[symbol])

        with patch.object(L.R5, "_cli_json", side_effect=cli), \
             patch.object(L.time, "time", return_value=now.timestamp()) as clock, \
             patch.dict(sys.modules, {"quantapi": None}):
            with ThreadPoolExecutor(max_workers=12) as pool:
                list(pool.map(lambda _: (L.refresh_quotes(now), L.refresh_bars(now)), range(24)))
            self.assertEqual(sum(c[0] == "quote" for c in calls), 1)
            self.assertEqual(sum(c[0] == "kline" for c in calls), 3)

            clock.return_value = now.timestamp() + 11
            L.refresh_quotes(now); L.refresh_bars(now)
            self.assertEqual(sum(c[0] == "quote" for c in calls), 2)
            self.assertEqual(sum(c[0] == "kline" for c in calls), 3)

            clock.return_value = now.timestamp() + 61
            with patch.object(L.R5, "_cli_json", side_effect=RuntimeError("offline")), \
                 patch.object(L, "fetch_yahoo", side_effect=RuntimeError("offline")):
                L.refresh_quotes(now); L.refresh_bars(now)
            self.assertTrue(L._Q["data"]["SPY"]["_failed"])
            self.assertTrue(L._B["data"]["SPY"]["failed"])
            self.assertTrue(L._B["data"]["SPY"]["bars"])

    def test_different_providers_use_consistent_ratio_pair(self):
        now = et("2026-12-29T10:02")
        raw = {s: self.rows(s, now) for s in L.SYMS}

        def lb(s):
            if s == "QQQ":
                raise RuntimeError("offline")
            return raw[s]

        with patch.object(L, "fetch_lb_bars", side_effect=lb), \
             patch.object(L, "fetch_yahoo", side_effect=lambda s: (raw[s], {})):
            L.refresh_bars(now)
        self.assertEqual(L._B["data"]["QQQ"]["source"], "Yahoo Finance")
        self.assertEqual(L._B["data"]["SPY"]["source"], "Longbridge")
        self.assertEqual({v["source"] for v in L._B["ratio"].values()}, {"Yahoo Finance"})

    def test_live_route_is_read_only(self):
        root = Path(__file__).resolve().parent.parent
        server = (root / "server.py").read_text()
        self.assertIn('p == "/api/strength/live"', server)
        self.assertNotIn("/api/strength/live", server[server.index("def do_POST"):])



if __name__ == "__main__":
    unittest.main()
