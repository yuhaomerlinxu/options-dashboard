"""SPY/SPX 5-minute recap page data (/spx/recap5, API /spx/recap5data).

Setup detection is the unchanged daily close-recap v1 logic, vendored as a
byte-identical copy of /workspace/daily_close_recap/make_recap.py in
recap_v1_lib.py. Market data is read-only Longbridge via ../lbsafe
(SPY.US, .SPX.US) — the same source the recap uses for both symbols.
Adds RSI(14) and MACD(12,26,9) on the 5-minute closes, warmed up on prior
sessions. Never places orders.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import threading
import time
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import recap_v1_lib as R

ET = ZoneInfo('America/New_York')
BJ = ZoneInfo('Asia/Shanghai')
LB = os.environ.get(
    'LBSAFE',
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'lbsafe'),
)
SYMS = {'SPY': 'SPY.US', 'SPX': '.SPX.US'}
LOOKBACK_DAYS = 12          # prior sessions for EMA20 / RSI / MACD warm-up
TTL_LIVE = 20
TTL_CLOSED = 300

_lk = threading.Lock()
_cache = {}


def _run(args, timeout=45):
    r = subprocess.run([LB] + list(args) + ['--format', 'json'], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(R._scrub(r.stderr or r.stdout or 'lbsafe failed'))
    return json.loads(r.stdout or '[]')


def _cached(key, ttl, fn):
    now = time.time()
    with _lk:
        e = _cache.get(key)
        if e and now - e[0] < ttl:
            return e[1]
    v = fn()
    with _lk:
        _cache[key] = (time.time(), v)
        if len(_cache) > 200:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:50]:
                _cache.pop(k, None)
    return v


def _norm(s):
    s = (s or 'SPY').strip().upper()
    s = {'SPY.US': 'SPY', '.SPX.US': 'SPX', 'SPX.US': 'SPX'}.get(s, s)
    return s if s in SYMS else None


def _history(lb, start, end, ttl):
    def fn():
        raw = _run(['kline', 'history', lb, '--period', '5m', '--start', start.isoformat(),
                    '--end', end.isoformat(), '--session', 'intraday'], 60)
        return raw or []
    return _cached(('h', lb, start.isoformat(), end.isoformat()), ttl, fn)


def _daily(lb):
    def fn():
        return _run(['kline', lb, '--period', 'day', '--count', '30'], 30) or []
    return _cached(('d', lb), 600, fn)


def _rsi(closes, n=14):
    out = [None] * len(closes)
    if len(closes) < n + 1:
        return out
    g, l = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        g.append(max(d, 0.0)); l.append(max(-d, 0.0))
    ag, al = sum(g[:n]) / n, sum(l[:n]) / n

    def val(a, b):
        if b == 0 and a == 0:
            return 50.0
        if b == 0:
            return 100.0
        return 100.0 - 100.0 / (1.0 + a / b)
    out[n] = val(ag, al)
    for i in range(n, len(g)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + l[i]) / n
        out[i + 1] = val(ag, al)
    return out


def _ema(vals, n):
    k = 2.0 / (n + 1)
    out, e = [], None
    for x in vals:
        if x is None:
            out.append(None); continue
        e = x if e is None else k * x + (1 - k) * e
        out.append(e)
    return out


def _macd(closes, f=12, s=26, g=9):
    ef, es = _ema(closes, f), _ema(closes, s)
    dif = [a - b for a, b in zip(ef, es)]
    dea = _ema(dif, g)
    hist = [a - b for a, b in zip(dif, dea)]
    return dif, dea, hist


def _bj_txt(dt):
    e = dt.astimezone(ET); b = dt.astimezone(BJ)
    return ('次日' if b.date() > e.date() else '') + b.strftime('%H:%M')


def _default_session(now):
    d = now.date()
    if R.is_trading_day(d) and now.time() >= dtime(9, 30):
        return d
    return R.prev_trading_day(d)


def payload(symbol='SPY', day=None):
    name = _norm(symbol)
    if not name:
        return {'ok': False, 'error': '只支持 SPY 或 SPX'}
    now = datetime.now(ET)
    if day:
        try:
            sess_d = date.fromisoformat(str(day).strip()[:10])
        except ValueError:
            return {'ok': False, 'error': '日期格式无效'}
        if not R.is_trading_day(sess_d):
            return {'ok': False, 'error': '%s 不是交易日' % sess_d}
    else:
        sess_d = _default_session(now)
    close_t = R.session_close_time(sess_d)
    close_dt = datetime.combine(sess_d, close_t, tzinfo=ET)
    in_progress = now < close_dt and sess_d == now.date()
    ttl = TTL_LIVE if in_progress else TTL_CLOSED
    return _cached(('p', name, sess_d.isoformat(), int(time.time() // ttl) if in_progress else 0), ttl,
                   lambda: _build(name, sess_d, in_progress, close_t, close_dt))


def _build(name, sess_d, in_progress, close_t, close_dt):
    lb = SYMS[name]
    start = sess_d - timedelta(days=LOOKBACK_DAYS)
    try:
        raw = _history(lb, start, sess_d, 45 if in_progress else 3600)
    except Exception as e:
        return {'ok': False, 'error': 'K线获取失败：%s' % str(e)[:200], 'symbol': name}
    all_bars = R.all_rth_bars(raw, R.session_close_time)
    day_bars = [b for b in all_bars if b.ts.date() == sess_d]
    warmup = [b for b in all_bars if b.ts.date() < sess_d]

    forming = None
    now = datetime.now(ET)
    if in_progress and day_bars:
        last = day_bars[-1]
        if now < last.ts + timedelta(minutes=5):
            forming = day_bars[-1]
            day_bars = day_bars[:-1]

    if not day_bars and forming is None:
        return {'ok': False, 'error': '%s %s 暂无常规时段 5 分钟线' % (name, sess_d), 'symbol': name,
                'session': sess_d.isoformat()}

    # prior close, same preference as the recap
    prior_day = R.prev_trading_day(sess_d)
    pw = [b for b in warmup if b.ts.date() == prior_day]
    prior_5m = pw[-1].c if pw else None
    try:
        prior_daily = R.daily_close_on(_daily(lb), prior_day)
    except Exception:
        prior_daily = None
    prior = prior_daily if prior_daily is not None else prior_5m
    if prior is None:
        return {'ok': False, 'error': '%s 缺少前收' % name, 'symbol': name}

    closes_all = [b.c for b in warmup] + [b.c for b in day_bars] + ([forming.c] if forming else [])
    emas = R.compute_ema(closes_all)
    off = len(warmup)
    for i, b in enumerate(day_bars):
        b.n = i + 1
        b.ema = emas[off + i]
    if forming is not None:
        forming.n = len(day_bars) + 1
        forming.ema = emas[-1]

    # Same indicator code as the daily recap image (Wilder RSI, SMA-seeded MACD).
    rsi = R._rsi_wilder(closes_all, 14)
    dif, dea, hist = R._macd(closes_all)
    rsi = [None if v != v else v for v in rsi]
    dif = [None if v != v else v for v in dif]
    dea = [None if v != v else v for v in dea]
    hist = [None if v != v else v for v in hist]

    sess = R.SessionData(symbol=name, session=sess_d, prior_close=prior, bars=day_bars,
                         warmup=warmup, source='长桥 Longbridge' + (' .SPX' if name == 'SPX' else ''),
                         early_close=sess_d in R.NYSE_EARLY_CLOSES)
    setups, box, drive, ext_n = [], None, '', 0
    detect_err = None
    if len(day_bars) >= 1:
        try:
            setups, box, drive, ext_n = R.detect_all(sess)
        except Exception as e:
            detect_err = '%s: %s' % (type(e).__name__, e)

    bars_out = []
    chart_bars = day_bars + ([forming] if forming else [])
    for i, b in enumerate(chart_bars):
        j = off + i
        bars_out.append({
            'n': b.n, 'hm': b.hm, 'o': b.o, 'h': b.h, 'l': b.l, 'c': b.c,
            'ema': round(b.ema, 4),
            'rsi': None if rsi[j] is None else round(rsi[j], 3),
            'dif': None if dif[j] is None else round(dif[j], 4),
            'dea': None if dea[j] is None else round(dea[j], 4),
            'hist': None if hist[j] is None else round(hist[j], 4),
            'forming': b is forming,
        })

    last_closed_n = len(day_bars)
    out_setups = []
    for k, s in enumerate(setups, 1):
        d = {
            'num': k, 'kind': s.kind, 'title': s.title, 'direction': s.direction,
            'signal_n': s.signal_n, 'signal_hm': day_bars[s.signal_n - 1].hm,
            'confirm_n': s.confirm_n, 'fill_n': s.fill_n,
            'entry': round(s.entry, 4), 'stop': round(s.stop, 4),
            'fill': None if s.fill is None else round(s.fill, 4),
            'r': s.r, 'triggered': bool(s.triggered), 'starred': bool(s.starred),
            'reason': list(s.reason or []), 'status': 'untriggered',
        }
        tt = R.trade_times(sess, s) if s.triggered else None
        if tt is not None:
            stopped = tt['exit_reason'] == '止损'
            d.update(
                entry_n=tt['entry_n'], entry_px=round(tt['entry_px'], 4),
                entry_et=tt['entry_dt'].astimezone(ET).strftime('%H:%M'),
                entry_bj=_bj_txt(tt['entry_dt']),
            )
            if stopped or not in_progress:
                d.update(
                    status='closed', exit_n=tt['exit_n'], exit_px=round(tt['exit_px'], 4),
                    exit_et=tt['exit_dt'].astimezone(ET).strftime('%H:%M'),
                    exit_bj=_bj_txt(tt['exit_dt']), exit_reason=tt['exit_reason'],
                    exit_at_close=bool(tt['exit_at_close']),
                )
            else:
                # still open intraday: running R = best favourable move so far / risk
                fill = s.fill if s.fill is not None else s.entry
                risk = (fill - s.stop) if s.direction == 'long' else (s.stop - fill)
                cur = day_bars[-1].c if day_bars else fill
                run = ((cur - fill) if s.direction == 'long' else (fill - cur)) / risk if risk > 0 else None
                d.update(status='open', exit_n=None, running_r=s.r,
                         current_r=None if run is None else round(run, 2), last_px=cur)
        out_setups.append(d)

    first_open = chart_bars[0].o
    gap_pct, gap_txt, prior_lab = R._gap_parts(first_open, prior)
    try:
        subtitle = R.build_subtitle(sess, setups, box, drive, ext_n) if day_bars else ''
    except Exception:
        subtitle = ''
    last_bar = chart_bars[-1]
    asof_dt = min(last_bar.ts + timedelta(minutes=5), close_dt)
    if in_progress:
        asof_dt = min(asof_dt, now)
    hi = max(b.h for b in chart_bars); lo = min(b.l for b in chart_bars)
    return {
        'ok': True, 'symbol': name, 'session': sess_d.isoformat(),
        'in_progress': bool(in_progress), 'forming': forming is not None,
        'early_close': sess.early_close,
        'close_et': close_t.strftime('%H:%M'),
        'prior_close': prior, 'prior_label': prior_lab,
        'open': first_open, 'high': hi, 'low': lo, 'last': last_bar.c,
        'chg_pct': round((last_bar.c / prior - 1.0) * 100.0, 2),
        'gap_pct': round(gap_pct, 3), 'gap_txt': gap_txt,
        'drive': drive, 'ext_n': ext_n, 'subtitle': subtitle,
        'box': None if box is None else {
            'start_n': box.start_n, 'end_n': box.end_n, 'high': box.high, 'low': box.low,
            'minutes': box.minutes, 'breakout_n': box.breakout_n, 'breakout_dir': box.breakout_dir,
        },
        'bars': bars_out, 'n_closed': last_closed_n,
        'setups': out_setups, 'detect_error': detect_err,
        'warmup_bars': len(warmup),
        'asof_et': asof_dt.strftime('%H:%M'), 'asof_bj': _bj_txt(asof_dt),
        'server_time_bj': datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S'),
        'source': sess.source,
    }
