"""Unit tests for the /qqq/m5 5-minute price-action rules.

Uses a frozen Longbridge SPY 5m fixture (2026-11-17 through 2026-11-25).
No live network calls.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

DIR = os.path.dirname(os.path.abspath(__file__))
if DIR not in sys.path:
    sys.path.insert(0, DIR)

import m5rules as R

ET = ZoneInfo('America/New_York')
FIX = os.path.join(DIR, 'testdata', 'spy_5m_20261117_1125.json')


def _load():
    with open(FIX) as f:
        return json.load(f)['bars']


def _split(bars, day):
    sess, hist = [], []
    for b in bars:
        d = datetime.fromtimestamp(b['t'], ET).date().isoformat()
        if d == day:
            sess.append(b)
        elif d < day:
            hist.append(b)
    return sess, hist


class HelpersTest(unittest.TestCase):
    def test_buy_above_matches_reference_tick(self):
        # 11/25 bar 4 high 699.019 → buy 699.03
        self.assertEqual(R.buy_above(699.019), 699.03)
        # bar 37 high 708.360 → 708.37
        self.assertEqual(R.buy_above(708.360), 708.37)

    def test_ema_warms_up(self):
        vals = list(range(1, 31))
        e = R.ema(vals, 20)
        self.assertEqual(len(e), 30)
        self.assertGreater(e[-1], e[19])

    def test_short_mirror_open_reversal_synthetic(self):
        # 3 up bars, then a bearish bar that makes the day high with an upper wick.
        t0 = 1764077400  # 2026-11-25 09:30 ET
        bars = []
        px = 100.0
        # flat history so EMA exists
        hist = []
        for i in range(40):
            hist.append({'t': t0 - (40 - i) * 300, 'o': 100, 'h': 100.2, 'l': 99.8, 'c': 100, 'v': 1})
        sess = [
            {'t': t0, 'o': 100.0, 'h': 101.0, 'l': 99.9, 'c': 100.8, 'v': 1},
            {'t': t0 + 300, 'o': 100.8, 'h': 102.0, 'l': 100.7, 'c': 101.8, 'v': 1},
            {'t': t0 + 600, 'o': 101.8, 'h': 103.0, 'l': 101.7, 'c': 102.8, 'v': 1},
            # bar 4: probes 104.0, closes bearish 102.5, upper wick
            {'t': t0 + 900, 'o': 102.9, 'h': 104.0, 'l': 102.4, 'c': 102.5, 'v': 1},
            {'t': t0 + 1200, 'o': 102.5, 'h': 102.6, 'l': 101.0, 'c': 101.2, 'v': 1},
        ]
        out = R.analyze(sess, hist, prior_close=100.0, symbol='TEST')
        sides = [(s['kind'], s['side'], s['bar']) for s in out['signals']]
        self.assertIn(('open_reversal', 'short', 4), sides)
        s = next(x for x in out['signals'] if x['kind'] == 'open_reversal')
        self.assertEqual(s['entry'], R.sell_below(102.4))
        self.assertEqual(s['stop'], 104.0)


class Spy1125Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bars = _load()
        sess, hist = _split(bars, '2026-11-25')
        cls.out = R.analyze(sess, hist, symbol='SPY')
        cls.by_bar = {s['bar']: s for s in cls.out['signals']}

    def test_session_shape(self):
        o = self.out
        self.assertTrue(o['ok'])
        self.assertEqual(o['n_bars'], 78)
        self.assertEqual(o['prior_close'], 718.78)
        self.assertAlmostEqual(o['gap_pct'], -2.17, places=1)
        self.assertIn('跳空低开', o['subtitle'])
        self.assertIn('磨了', o['subtitle'])

    def test_range_box(self):
        box = self.out['range']
        self.assertIsNotNone(box)
        # Around the 697–701, ~100 minute mid-morning box (allow some slack).
        self.assertGreaterEqual(box['low'], 696.5)
        self.assertLessEqual(box['low'], 698.2)
        self.assertGreaterEqual(box['high'], 700.5)
        self.assertLessEqual(box['high'], 703.5)
        self.assertGreaterEqual(box['minutes'], 80)
        self.assertLessEqual(box['minutes'], 130)
        self.assertGreaterEqual(box['bar_start'], 8)
        self.assertLessEqual(box['bar_end'], 35)

    def test_opening_reversal_bar_4(self):
        s = self.by_bar.get(4)
        self.assertIsNotNone(s, f'signals={[ (x["bar"],x["kind"]) for x in self.out["signals"] ]}')
        self.assertEqual(s['kind'], 'open_reversal')
        self.assertEqual(s['side'], 'long')
        self.assertEqual(s['entry'], 699.03)
        self.assertEqual(s['stop'], 695.45)
        self.assertFalse(s['stopped'])
        # First wave in the reference is ~+1.7R (peak at bar 8 high 705.05).
        self.assertGreaterEqual(s['first_wave_r'], 1.4)
        self.assertLessEqual(s['first_wave_r'], 2.0)

    def test_first_range_attempt_stopped(self):
        # A range probe around bar 16 should exist and be stopped out (~-1R).
        probes = [s for s in self.out['signals']
                  if s['kind'] == 'range_probe' and s['side'] == 'long' and 14 <= s['bar'] <= 18]
        self.assertTrue(probes, f'signals={[ (x["bar"],x["kind"],x["status"]) for x in self.out["signals"] ]}')
        s = probes[0]
        self.assertTrue(s['stopped'])
        self.assertLessEqual(s['realized_r'], -0.8)

    def test_confirmed_second_entry_near_bar_29(self):
        confirms = [s for s in self.out['signals']
                    if s['kind'] == 'range_confirm' and s['side'] == 'long' and 26 <= s['bar'] <= 31]
        self.assertTrue(confirms, f'signals={[ (x["bar"],x["kind"]) for x in self.out["signals"] ]}')
        s = confirms[0]
        self.assertEqual(s['bar'], 29)
        self.assertFalse(s['stopped'])
        # After-the-fact max ~+8R in the reference (entry ~700.5, stop ~698.5).
        self.assertGreaterEqual(s['max_r'], 6.5)
        self.assertGreaterEqual(s['score'], 70)

    def test_breakout_pullback_near_bar_37(self):
        pbs = [s for s in self.out['signals']
               if s['kind'] == 'breakout_pullback' and s['side'] == 'long' and 35 <= s['bar'] <= 40]
        self.assertTrue(pbs, f'signals={[ (x["bar"],x["kind"]) for x in self.out["signals"] ]}')
        s = pbs[0]
        self.assertEqual(s['bar'], 37)
        self.assertEqual(s['entry'], 708.37)
        # Raw pullback low is 706.315; half-up to 2 decimals is 706.32
        # (the reference chart printed 706.31).
        self.assertAlmostEqual(s['stop'], 706.31, delta=0.02)
        self.assertFalse(s['stopped'])
        # Reference ~+4.9R to the session high.
        self.assertGreaterEqual(s['max_r'], 4.3)
        self.assertLessEqual(s['max_r'], 5.6)

    def test_cooldown_marks_held(self):
        pushed = [s for s in self.out['signals'] if s['pushed']]
        held = [s for s in self.out['signals'] if s['held']]
        self.assertGreaterEqual(len(self.out['signals']), 3)
        # At least one signal should be held if more than one fires within 60 minutes.
        if len(self.out['signals']) >= 3:
            self.assertEqual(len(pushed) + len(held), len(self.out['signals']))
            self.assertEqual(self.out['pushed_n'], len(pushed))
            self.assertEqual(self.out['held_n'], len(held))

    def test_no_invented_bars(self):
        # Bars come from the fixture only.
        sess, _ = _split(_load(), '2026-11-25')
        self.assertEqual(len(self.out['bars']), len(sess))
        self.assertEqual(self.out['bars'][0]['t'], sess[0]['t'])
        self.assertEqual(self.out['bars'][-1]['t'], sess[-1]['t'])


class EmptyTest(unittest.TestCase):
    def test_empty_session(self):
        out = R.analyze([], [], symbol='QQQ')
        self.assertFalse(out['ok'])
        self.assertEqual(out['signals'], [])


if __name__ == '__main__':
    unittest.main()
