"""Standalone QQQ/SPY 5-minute price-action page data (/qqq/m5).

Read-only Longbridge market data via ../lbsafe. Does not change /qqq,
/qqq/m15, /echo, or QQQ signal rule v3.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import m5rules
import us_market_calendar as cal

ET = ZoneInfo('America/New_York')
BJ = ZoneInfo('Asia/Shanghai')
LB = os.environ.get(
    'LBSAFE',
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'lbsafe'),
)

SYMS = {
    'QQQ': 'QQQ.US',
    'SPY': 'SPY.US',
}
LOOKBACK_CAL_DAYS = 22  # enough 5m bars for a warm EMA120
CACHE_TTL_LIVE = 15
CACHE_TTL_CLOSED = 120

_lk = threading.Lock()
_cache = {}


def _run(args, timeout=45):
    r = subprocess.run([LB] + args + ['--format', 'json'], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or 'lbsafe failed')[:400])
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


def _norm_sym(s):
    s = (s or 'QQQ').strip().upper()
    if s in ('QQQ.US',):
        s = 'QQQ'
    if s in ('SPY.US',):
        s = 'SPY'
    if s not in SYMS:
        return None
    return s


def _ts(iso):
    return int(datetime.fromisoformat(str(iso).replace('Z', '+00:00')).timestamp())


def _et(ts):
    return datetime.fromtimestamp(int(ts), ET)


def _as_bar(b):
    t = b.get('time') or b.get('timestamp')
    return {
        't': _ts(t),
        'o': float(b['open']),
        'h': float(b['high']),
        'l': float(b['low']),
        'c': float(b['close']),
        'v': float(b.get('volume') or 0),
    }


def _trading_calendar(start, end):
    def fn():
        try:
            d = _run(['trading', 'days', 'US', '--start', start.isoformat(), '--end', end.isoformat()], 20)
            days = list(d.get('trading_days') or [])
            half = list(d.get('half_trading_days') or [])
            # Longbridge lists half days separately; include them in the session list.
            all_days = sorted(set(days) | set(half))
            return {'days': all_days, 'half': half, 'source': 'Longbridge'}
        except Exception:
            # Local NYSE calendar fallback so the date picker still works.
            days, half = [], []
            cur = start
            while cur <= end:
                if cal.is_trading_day(cur):
                    days.append(cur.isoformat())
                    if cal.is_early_close(cur):
                        half.append(cur.isoformat())
                cur += timedelta(days=1)
            return {'days': days, 'half': half, 'source': 'NYSE calendar'}
    return _cached(('cal', start.isoformat(), end.isoformat()), 3600, fn)


def _session_close_known(d):
    try:
        return cal.is_early_close(d)
    except Exception:
        return False


def _history(lb_sym, start, end):
    def fn():
        raw = _run([
            'kline', 'history', lb_sym,
            '--period', '5m',
            '--start', start.isoformat(),
            '--end', end.isoformat(),
            '--session', 'intraday',
        ], 50)
        bars = [_as_bar(b) for b in (raw or [])]
        bars.sort(key=lambda x: x['t'])
        # de-dup timestamps
        out, seen = [], set()
        for b in bars:
            if b['t'] in seen:
                continue
            seen.add(b['t'])
            out.append(b)
        return out
    return _cached(('h', lb_sym, start.isoformat(), end.isoformat()), 60, fn)


def _quote(lb_sym):
    def fn():
        d = _run(['quote', lb_sym], 12)
        return d[0] if isinstance(d, list) else d
    return _cached(('q', lb_sym), 5, fn)


def _split_day(bars, day):
    sess, hist = [], []
    for b in bars:
        d = _et(b['t']).date().isoformat()
        if d == day:
            sess.append(b)
        elif d < day:
            hist.append(b)
    return sess, hist


def _in_rth(now=None):
    now = now or datetime.now(ET)
    if now.weekday() >= 5 or cal.is_holiday(now.date()):
        return False
    close = cal.EARLY_CLOSE if cal.is_early_close(now.date()) else cal.REGULAR_CLOSE
    m = now.hour * 60 + now.minute
    open_m = 9 * 60 + 30
    close_m = close.hour * 60 + close.minute
    return open_m <= m < close_m


def _default_day(caldoc, today):
    days = caldoc.get('days') or []
    half = set(caldoc.get('half') or [])
    # If today is a session day and the regular open has been reached (or it's
    # still the calendar date in ET after the open), default to today; else
    # the previous session.
    today_s = today.isoformat()
    now = datetime.now(ET)
    if today_s in days:
        open_dt = datetime(today.year, today.month, today.day, 9, 30, tzinfo=ET)
        if now >= open_dt:
            return today_s
    prev = [d for d in days if d < today_s]
    return prev[-1] if prev else today_s


def _forming(sess, now=None):
    """If the last bar is still in progress, split it off."""
    if not sess:
        return sess, None
    now = now or datetime.now(ET)
    last = sess[-1]
    end = _et(last['t']) + timedelta(minutes=5)
    if now < end and _et(last['t']).date() == now.date() and _in_rth(now):
        return sess[:-1], last
    return sess, None


def payload(symbol='QQQ', day=None):
    name = _norm_sym(symbol)
    if not name:
        return {'ok': False, 'error': '只支持 QQQ 或 SPY', 'signals': []}
    lb_sym = SYMS[name]
    today = datetime.now(ET).date()
    cal_start = today - timedelta(days=45)
    cal_end = today + timedelta(days=10)
    caldoc = _trading_calendar(cal_start, cal_end)
    days = caldoc.get('days') or []
    half = set(caldoc.get('half') or [])

    if day:
        day = str(day).strip()[:10]
        try:
            date.fromisoformat(day)
        except ValueError:
            return {'ok': False, 'error': '日期格式无效', 'symbol': name, 'signals': []}
    else:
        day = _default_day(caldoc, today)

    live = day == today.isoformat()
    ttl = CACHE_TTL_LIVE if (live and _in_rth()) else CACHE_TTL_CLOSED

    def build():
        start = date.fromisoformat(day) - timedelta(days=LOOKBACK_CAL_DAYS)
        end = date.fromisoformat(day)
        try:
            bars = _history(lb_sym, start, end)
        except Exception as e:
            return {'ok': False, 'error': 'K线获取失败：%s' % str(e)[:200], 'symbol': name, 'date': day, 'signals': []}
        sess, hist = _split_day(bars, day)
        closed, forming = _forming(sess) if live else (sess, None)
        if not closed and not forming:
            return {
                'ok': False,
                'error': '没有 %s 这一天的 5 分钟K线' % day,
                'symbol': name,
                'date': day,
                'days': days[-15:],
                'signals': [],
                'source': 'Longbridge',
            }
        # Prior close: last hist bar, else quote prev_close.
        prior = hist[-1]['c'] if hist else None
        quote_err = None
        last = px = chg = None
        try:
            q = _quote(lb_sym)
            last = float(q.get('last') or 0) or None
            if prior is None:
                try:
                    prior = float(q.get('prev_close') or 0) or None
                except (TypeError, ValueError):
                    prior = None
        except Exception as e:
            quote_err = str(e)[:200]
        half_day = day in half or _session_close_known(date.fromisoformat(day))
        out = m5rules.analyze(
            closed, hist, prior_close=prior, symbol=name,
            session_date=day, half_day=half_day,
        )
        if forming:
            # Chart the in-progress bar, but do not run rules on it.
            fb = {
                't': forming['t'], 'o': forming['o'], 'h': forming['h'],
                'l': forming['l'], 'c': forming['c'], 'v': forming['v'],
                'e20': None, 'e120': None, 'forming': True,
            }
            # Extend EMA from the last closed bar if present.
            if out.get('bars'):
                prev_e20 = out['bars'][-1].get('e20')
                prev_e120 = out['bars'][-1].get('e120')
                if prev_e20 is not None:
                    k20 = 2 / (m5rules.EMA_FAST + 1)
                    fb['e20'] = round(forming['c'] * k20 + prev_e20 * (1 - k20), 4)
                if prev_e120 is not None:
                    k120 = 2 / (m5rules.EMA_SLOW + 1)
                    fb['e120'] = round(forming['c'] * k120 + prev_e120 * (1 - k120), 4)
                out['bars'] = list(out['bars']) + [fb]
            else:
                out['bars'] = [fb]
            out['forming'] = True
        else:
            out['forming'] = False
        past = [d for d in days if d <= today.isoformat()]
        out['days'] = past[-15:]
        out['half_days'] = [d for d in out['days'] if d in half]
        out['source'] = 'Longbridge'
        out['server_time'] = int(time.time())
        out['server_time_bj'] = datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S')
        out['live'] = bool(live and _in_rth())
        if last is not None:
            out['quote_last'] = last
        if quote_err:
            out['quote_error'] = quote_err
        out['lb_symbol'] = lb_sym
        return out

    return _cached(('p', name, day, int(time.time() // ttl)), ttl, build)


def prewarm():
    try:
        payload('QQQ')
    except Exception as e:
        print('m5 prewarm failed:', repr(e), flush=True)
