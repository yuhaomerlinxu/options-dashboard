"""Standalone QQQ/SPY/SPX EMA 9/21/50 + key-level page data (/qqq/ema).

Read-only Longbridge market data via ../lbsafe. Does not touch /qqq, /qqq/m15,
/qqq/m5 or any other route. No strategy text: numbers and lines only.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import datetime, timedelta, time as dtime
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
BJ = ZoneInfo('Asia/Shanghai')
HERE = os.path.dirname(os.path.abspath(__file__))
LB = os.environ.get('LBSAFE', os.path.join(os.path.dirname(HERE), 'lbsafe'))
SYMS = {'QQQ': 'QQQ.US', 'SPY': 'SPY.US', 'SPX': '.SPX.US'}
NAMES = {'QQQ': 'Invesco QQQ Trust', 'SPY': 'SPDR S&P 500 ETF Trust', 'SPX': 'S&P 500 Index'}
TFS = (1, 2, 3, 5)
EMAS = (9, 21, 50)
# Default "screenshot" levels (user editable in the page; stored in the browser).
DEFAULT_SHOT = {'QQQ': [653.58, 650.22, 649.14, 646.15, 641.50], 'SPY': [], 'SPX': []}

_lk = threading.Lock()
_cache = {}


def _run(args, timeout=40):
    r = subprocess.run([LB] + args + ['--format', 'json'], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or 'lbsafe failed')[:300])
    return json.loads(r.stdout)


def _cached(key, ttl, fn):
    now = time.time()
    with _lk:
        e = _cache.get(key)
        if e and now - e[0] < ttl:
            return e[1]
    v = fn()
    with _lk:
        _cache[key] = (time.time(), v)
    return v


def _ts(iso):
    return int(datetime.fromisoformat(str(iso).replace('Z', '+00:00')).timestamp())


def _norm(s):
    s = (s or 'QQQ').strip().upper().replace('.US', '').lstrip('.')
    return s if s in SYMS else None


def _bars_1m(sym):
    def fn():
        raw = _run(['kline', SYMS[sym], '--period', '1m', '--count', '1000', '--session', 'all'], 45)
        out, seen = [], set()
        for b in raw or []:
            t = _ts(b.get('time') or b.get('timestamp'))
            if t in seen:
                continue
            seen.add(t)
            o, h, l, c = (float(b[k]) for k in ('open', 'high', 'low', 'close'))
            v = float(b.get('volume') or 0)
            ses = b.get('session') or 'Intraday'
            if ses != 'Intraday' and v == 0 and h == l:
                continue  # flat zero-volume overnight filler
            out.append({'t': t, 'o': o, 'h': h, 'l': l, 'c': c, 'v': v, 'ses': ses})
        out.sort(key=lambda x: x['t'])
        return out
    return _cached(('1m', sym), 4, fn)


def _daily(sym):
    def fn():
        raw = _run(['kline', SYMS[sym], '--period', 'day', '--count', '8'], 30)
        out = []
        for b in raw or []:
            t = _ts(b.get('time') or b.get('timestamp'))
            d = (datetime.utcfromtimestamp(t + 6 * 3600)).date()  # 00:00Z / 05:00Z stamps -> that date
            out.append({'d': d, 'h': float(b['high']), 'l': float(b['low']), 'c': float(b['close'])})
        return out
    return _cached(('d', sym), 120, fn)


def _agg(bars, n):
    if n == 1:
        return [dict(b) for b in bars]
    out, cur, key = [], None, None
    for b in bars:
        k = b['t'] - b['t'] % (n * 60)
        if k != key:
            if cur:
                out.append(cur)
            cur = {'t': k, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c'], 'v': b['v'], 'ses': b['ses']}
            key = k
        else:
            cur['h'] = max(cur['h'], b['h']); cur['l'] = min(cur['l'], b['l'])
            cur['c'] = b['c']; cur['v'] += b['v']; cur['ses'] = b['ses']
    if cur:
        out.append(cur)
    return out


def _ema(vals, n):
    k = 2.0 / (n + 1)
    out, e = [], None
    for v in vals:
        e = v if e is None else v * k + e * (1 - k)
        out.append(round(e, 4))
    return out


def _opt_levels(sym):
    """Non-blocking option-chain levels from chartapi (cached 5 min inside). Returns (list, pending, note)."""
    try:
        import chartapi
        v = chartapi.levels_async(sym)
    except Exception as e:
        return [], False, '期权点位不可用'
    if not v or v.get('pending'):
        return [], True, ''
    if not v.get('has_options'):
        return [], False, '期权点位不可用'
    sfx = '(SPY换算)' if sym == 'SPX' else ''
    L = []
    for k, lab, kind in (('call_wall', '看涨墙(OI)', 'wall_c'), ('put_wall', '看跌墙(OI)', 'wall_p'),
                         ('gamma_flip', '伽马翻转', 'flip'), ('max_pain', '最大痛点', 'pain'),
                         ('iv_p1', '隐含+1σ', 'iv'), ('iv_m1', '隐含-1σ', 'iv')):
        if isinstance(v.get(k), (int, float)):
            L.append({'p': round(float(v[k]), 2), 'label': lab + sfx, 'kind': kind})
    return L, False, ''


def payload(sym, tf):
    sym = _norm(sym)
    if not sym:
        return {'ok': False, 'error': '无效品种'}
    try:
        tf = int(tf)
    except (TypeError, ValueError):
        tf = 2
    if tf not in TFS:
        tf = 2
    raw = _bars_1m(sym)
    if not raw:
        return {'ok': False, 'error': '暂无K线数据', 'sym': sym}
    last_et = datetime.fromtimestamp(raw[-1]['t'], ET)
    day = last_et.date() if last_et.time() >= dtime(4, 0) else last_et.date() - timedelta(days=1)
    start_ts = int(datetime.combine(day, dtime(4, 0), ET).timestamp())
    bars = _agg(raw, tf)
    closes = [b['c'] for b in bars]
    em = {n: _ema(closes, n) for n in EMAS}
    out_b = []
    for i, b in enumerate(bars):
        if b['t'] < start_ts:
            continue
        off = int(datetime.fromtimestamp(b['t'], ET).utcoffset().total_seconds())
        out_b.append({'t': b['t'], 'tt': b['t'] + off, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c'],
                      'ext': b['ses'] != 'Intraday', 'e9': em[9][i], 'e21': em[21][i], 'e50': em[50][i]})
    if not out_b:
        return {'ok': False, 'error': '暂无K线数据', 'sym': sym}
    # prior-day levels from daily bars
    levels = []
    pc = None
    try:
        dl = [d for d in _daily(sym) if d['d'] < day]
        if dl:
            p = dl[-1]; pc = p['c']
            tag = '昨'
            levels += [{'p': p['h'], 'label': '昨高', 'kind': 'prior'}, {'p': p['l'], 'label': '昨低', 'kind': 'prior'},
                       {'p': p['c'], 'label': '昨收', 'kind': 'prior'}]
    except Exception:
        pass
    day_b = [b for b in raw if datetime.fromtimestamp(b['t'], ET).date() == day]
    pm = [b for b in day_b if b['ses'] == 'Pre']
    if pm:
        levels += [{'p': max(b['h'] for b in pm), 'label': '盘前高', 'kind': 'pm'},
                   {'p': min(b['l'] for b in pm), 'label': '盘前低', 'kind': 'pm'}]
    rth = [b for b in day_b if b['ses'] == 'Intraday']
    if rth:
        levels.append({'p': rth[0]['o'], 'label': '今开', 'kind': 'open'})
    ol, pending, note = _opt_levels(sym)
    levels += ol
    for l in levels:
        l['p'] = round(float(l['p']), 2)
    last = out_b[-1]
    if pc is None:
        pc = out_b[0]['o']
    return {
        'ok': True, 'sym': sym, 'name': NAMES[sym], 'tf': tf, 'day': day.isoformat(),
        'bars': out_b, 'last': last['c'], 'prev_close': pc,
        'levels': levels, 'opt_pending': pending, 'opt_note': note,
        'shot_default': DEFAULT_SHOT.get(sym, []),
        'has_ext': any(b['ext'] for b in out_b),
        'last_et': datetime.fromtimestamp(last['t'], ET).strftime('%m/%d %H:%M'),
        'last_bj': datetime.fromtimestamp(last['t'], BJ).strftime('%m/%d %H:%M'),
        'server_ts': int(time.time()),
    }
