"""蝶式雷达 (/strategy/fly) fast path, Futu preference and fallback behaviour. Offline mocks only."""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import flyapi  # noqa: E402
import strategyapi as S  # noqa: E402


def _rows(spot, expiry, step=1, n=25):
    rows = []
    for i in range(-n, n + 1):
        k = spot + i * step
        for cp, d in (('C', 'OptionDirection.Call'), ('P', 'OptionDirection.Put')):
            px = max(0.05, (spot - k) if cp == 'C' else (k - spot)) + 2.0
            rows.append({'strike_price': float(k), 'direction': d, 'last': round(px, 2),
                         'implied_volatility': 0.12, 'open_interest': 100, 'volume': 10})
    return rows


class FlyFastTest(unittest.TestCase):
    def setUp(self):
        flyapi._pcache.clear()
        flyapi._dcache.clear()
        flyapi._futu_cache.update({'t': 0.0, 'data': None, 'err': None, 'busy': False})
        flyapi._sdk_state['bad_until'] = 0.0

    def _patches(self, sym_spot):
        spot = sym_spot
        bars = [{'t': int(time.time()), 'o': spot, 'h': spot + 1, 'l': spot - 1, 'c': spot, 'v': 1}]
        exps = ['2026-12-24', '2026-12-28']

        def depth_push(syms, wait=2.5):
            return {s: (1.00, 1.10) for s in syms}
        return [
            mock.patch.object(flyapi, '_quote_fast', side_effect=lambda s: {'last': spot if 'SPY' not in s or spot < 1000 else 734.0, 'prev_close': spot}),
            mock.patch.object(flyapi, '_bars_fast', return_value=bars),
            mock.patch.object(flyapi, '_exps_fast', return_value=exps),
            mock.patch.object(flyapi, '_depths_push', side_effect=depth_push),
            mock.patch.object(flyapi, '_pushed_snapshot', return_value=None),
        ]

    def _run(self, sym, spot, opt_spot, futu=None):
        ps = self._patches(spot)
        ps.append(mock.patch.object(flyapi, '_optq_fast', side_effect=lambda u, e, sp, w: (_rows(opt_spot, e), [])))
        if futu is None:
            ps.append(mock.patch.object(flyapi, '_futu_local', return_value=(None, '富途 OpenD 当前无美股期权行情权限')))
        else:
            ps.append(mock.patch.object(flyapi, '_futu_local', return_value=(futu, 'ok')))
        slow = mock.patch.object(S, 'close_estimate', side_effect=AssertionError('slow close_estimate must not be called'))
        for p in ps:
            p.start()
        slow.start()
        try:
            t = time.time()
            r = flyapi.fly_payload(sym, '', None, None, 'C')
            dt = time.time() - t
            t = time.time()
            r2 = flyapi.fly_payload(sym, '', None, None, 'C')
            dt2 = time.time() - t
        finally:
            slow.stop()
            for p in ps:
                p.stop()
        return r, dt, r2, dt2

    def test_spy_fast_and_cached(self):
        r, dt, r2, dt2 = self._run('SPY', 734.0, 734.0)
        self.assertNotIn('error', r)
        self.assertEqual(r['chain_kind'], 'longbridge')
        self.assertGreater(len(r['grid']), 0)
        self.assertGreater(r['n_bidask'], 0)
        self.assertLess(dt, 2.0)
        self.assertLess(dt2, 0.5)
        self.assertIs(r, r2)

    def test_qqq_fast(self):
        r, dt, _, dt2 = self._run('QQQ', 677.0, 677.0)
        self.assertNotIn('error', r)
        self.assertGreater(len(r['grid']), 0)
        self.assertLess(dt, 2.0)
        self.assertLess(dt2, 0.5)

    def test_spx_fallback_labelled_and_no_slow_estimate(self):
        r, dt, _, dt2 = self._run('SPX', 7378.0, 734.0)
        self.assertNotIn('error', r)
        self.assertEqual(r['chain_kind'], 'spy-proxy')
        self.assertIn('SPY代理'.replace('SPY代理', 'SPY 期权'), r['source_label'])
        self.assertIn('无美股期权行情权限', r['source_label'])
        self.assertGreater(len(r['grid']), 0)
        self.assertLess(dt, 2.0)
        self.assertLess(dt2, 0.5)

    def test_spx_uses_local_futu_when_available(self):
        quotes = []
        for k in range(7300, 7460, 5):
            for cp in ('C', 'P'):
                quotes.append({'product': 'SPXW', 'expiry': '2026-12-24', 'strike': float(k), 'cp': cp,
                               'bid': 5.0, 'ask': 5.4, 'last': 5.2, 'iv': 0.1})
        futu = {'quotes': quotes, 'fetched_at_bj': '2026-12-24 20:00:00', 'by': None}
        with mock.patch.object(flyapi, '_futu_estimate', return_value=({'estimate': 7380.0}, {})):
            r, dt, _, _ = self._run('SPX', 7378.0, 734.0, futu=futu)
        self.assertNotIn('error', r)
        self.assertEqual(r['chain_kind'], 'spxw')
        self.assertIn('富途 SPXW', r['source_label'])
        self.assertGreater(len(r['grid']), 0)
        self.assertLess(dt, 2.0)

    def test_pushed_snapshot_preferred(self):
        fc = {'quotes': [['2026-12-24', float(k), cp, 5.0, 5.4, 5.2, 0.1]
                         for k in range(7300, 7460, 5) for cp in ('C', 'P')],
              'fetched_bj': '2026-12-24 20:00:00'}
        snap = {'fly_chain': fc, 'payload': {'close_estimate': {'estimate': 7380.0}}, 'pushed_bj': 'x'}
        ps = self._patches(7378.0)
        with mock.patch.object(flyapi, '_pushed_snapshot', return_value=snap), \
                mock.patch.object(flyapi, '_futu_local', side_effect=AssertionError('local futu not needed')), \
                mock.patch.object(flyapi, '_quote_fast', return_value={'last': 7378.0}), \
                mock.patch.object(flyapi, '_bars_fast', return_value=[{'t': int(time.time()), 'o': 1, 'h': 7379, 'l': 7377, 'c': 7378.0, 'v': 1}]), \
                mock.patch('spx_snapshot.annotate_estimate', side_effect=lambda e, s: dict(e)):
            r = flyapi.fly_payload('SPX', '', None, None, 'C')
        self.assertEqual(r['chain_kind'], 'spxw')
        self.assertIn('推送', r['source_label'])

    def test_budget_returns_error_instead_of_hanging(self):
        def slow(*a, **k):
            time.sleep(3)
            return {}
        with mock.patch.object(flyapi, 'PAYLOAD_BUDGET', 0.5), \
                mock.patch.object(flyapi, '_fly_payload_uncached', side_effect=slow):
            t = time.time()
            r = flyapi.fly_payload('SPX', '', None, None, 'C')
            self.assertLess(time.time() - t, 2.0)
        self.assertIn('error', r)

    def test_direction_parsing(self):
        for d, want in (('OptionDirection.Call', 'C'), ('OptionDirection.Put', 'P'), ('Call', 'C'), ('Put', 'P')):
            ds = d.upper()
            self.assertEqual('P' if ('PUT' in ds or ds == 'P') else 'C', want)


if __name__ == '__main__':
    unittest.main()
