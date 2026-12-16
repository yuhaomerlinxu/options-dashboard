"""Live QQQ/SPY/SPX 5-minute signal board data (/live5, API /live5data;
also served at /spx/recap5 and /spx/recap5data).

Setup detection is the daily close-recap v1 logic, vendored as a byte-identical
copy of /workspace/daily_close_recap/make_recap.py in recap_v1_lib.py. Signals
are detected on closed 5-minute bars only; entry fills and stop hits are also
checked on the forming bar (a touch cannot un-happen, so nothing repaints).
Market data is read-only Longbridge via ../lbsafe (QQQ.US, SPY.US, .SPX.US).
Long = 买Call, short = 买Put. RSI(14) and MACD(12,26,9) on 5-minute closes,
warmed up on prior sessions. Never places orders.
"""
from __future__ import annotations

import copy
import shutil
import json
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
SYMS = {'QQQ': 'QQQ.US', 'SPY': 'SPY.US', 'SPX': '.SPX.US'}
LOOKBACK_DAYS = 12
TTL_TODAY_LIVE = 10
TTL_QUOTE = 5
TTL_CLOSED = 600

_lk = threading.Lock()
_cache = {}
_inflight = {}


def _run(args, timeout=45):
    r = subprocess.run([LB] + list(args) + ['--format', 'json'], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(R._scrub(r.stderr or r.stdout or 'lbsafe failed'))
    return json.loads(r.stdout or '[]')


def _cached(key, ttl, fn, stale_ok=False):
    """TTL cache; concurrent callers for the same key share one fetch."""
    now = time.time()
    with _lk:
        e = _cache.get(key)
        if e and now - e[0] < ttl:
            return e[1]
        ev = _inflight.get(key)
        owner = ev is None
        if owner:
            ev = threading.Event()
            _inflight[key] = ev
    if not owner:
        ev.wait(60)
        with _lk:
            e = _cache.get(key)
        if e:
            return e[1]
        return fn()
    try:
        v = fn()
        with _lk:
            _cache[key] = (time.time(), v)
            if len(_cache) > 300:
                for k in sorted(_cache, key=lambda k: _cache[k][0])[:80]:
                    _cache.pop(k, None)
        return v
    except Exception:
        if stale_ok and e:
            return e[1]
        raise
    finally:
        with _lk:
            _inflight.pop(key, None)
        ev.set()


def _norm(s):
    s = (s or 'QQQ').strip().upper()
    s = {'QQQ.US': 'QQQ', 'SPY.US': 'SPY', '.SPX.US': 'SPX', 'SPX.US': 'SPX'}.get(s, s)
    return s if s in SYMS else None


def _hist(lb, start, end, period='5m'):
    raw = _run(['kline', 'history', lb, '--period', period, '--start', start.isoformat(),
                '--end', end.isoformat(), '--session', 'intraday'], 60)
    return raw or []


def _warmup_raw(lb, start, prev):
    return _cached(('w', lb, start.isoformat(), prev.isoformat()), 6 * 3600,
                   lambda: _hist(lb, start, prev), stale_ok=True)


def _day_raw(lb, d, live):
    return _cached(('t', lb, d.isoformat()), TTL_TODAY_LIVE if live else TTL_CLOSED,
                   lambda: _hist(lb, d, d), stale_ok=True)


def _warmup_raw_1m(lb, prev):
    """1-minute warm-up: the last few sessions up to prev, fetched day by day
    (a multi-day 1m history pull is capped at 1000 bars)."""
    def fn():
        days, d = [], prev
        for _ in range(4):
            days.append(d)
            d = R.prev_trading_day(d)
        out = []
        for dd in sorted(days):
            out.extend(_hist(lb, dd, dd, '1m'))
        return out
    return _cached(('w1', lb, prev.isoformat()), 6 * 3600, fn, stale_ok=True)


def _day_raw_1m(lb, d, live):
    return _cached(('t1', lb, d.isoformat()), TTL_TODAY_LIVE if live else TTL_CLOSED,
                   lambda: _hist(lb, d, d, '1m'), stale_ok=True)


def _daily(lb):
    return _cached(('d', lb), 600, lambda: _run(['kline', lb, '--period', 'day', '--count', '30'], 30) or [],
                   stale_ok=True)


def _quote(lb):
    def fn():
        d = _run(['quote', lb], 12)
        q = d[0] if isinstance(d, list) and d else d
        return q if isinstance(q, dict) else None
    try:
        return _cached(('q', lb), TTL_QUOTE, fn)
    except Exception:
        return None


def _quote_ts(q):
    t = (q or {}).get('timestamp') or (q or {}).get('time')
    if not t:
        return None
    try:
        return datetime.fromisoformat(str(t).replace('Z', '+00:00')).astimezone(ET)
    except Exception:
        return None


def _bj_txt(dt):
    e = dt.astimezone(ET); b = dt.astimezone(BJ)
    return ('次日' if b.date() > e.date() else '') + b.strftime('%H:%M')


def _default_session(now):
    d = now.date()
    if R.is_trading_day(d) and now.time() >= dtime(9, 30):
        return d
    return R.prev_trading_day(d)


def _opt(direction):
    return 'Call' if direction == 'long' else 'Put'


CLI_BIN = os.environ.get('LONGBRIDGE_BIN') or shutil.which('longbridge') or '/usr/local/bin/longbridge'


def _cli_json(args, timeout=40):
    """Run a read-only Longbridge market-data command; returns parsed JSON list."""
    if not args or args[0] not in ('kline', 'quote'):
        raise PermissionError('market data only')
    out = None
    if os.path.isfile(CLI_BIN) and os.access(CLI_BIN, os.X_OK):
        try:
            r = subprocess.run([CLI_BIN] + list(args) + ['--format', 'json'], capture_output=True, text=True, timeout=timeout)
            if r.returncode == 0 and (r.stdout or '').strip():
                out = r.stdout
        except (subprocess.TimeoutExpired, OSError):
            out = None
    if out is None:
        return _run(args, timeout)
    dec = json.JSONDecoder()
    t = out.strip()
    docs, i = [], 0
    while i < len(t):
        while i < len(t) and t[i].isspace():
            i += 1
        if i >= len(t):
            break
        o, j = dec.raw_decode(t, i)
        docs.append(o)
        i = j
    rows = []
    for d in docs:
        if isinstance(d, list):
            rows.extend(d)
    return rows


def _ext_bars(lb, d):
    """5m (or 1m) bars for date d including overnight/pre/post sessions (CLI --session all)."""
    return _ext_bars_tf(lb, d, 5)


def _ext_bars_tf(lb, d, tf=5):
    def fn():
        raw = _cli_json(['kline', 'history', lb, '--period', ('1m' if tf == 1 else '5m'), '--start', d.isoformat(),
                         '--end', d.isoformat(), '--session', 'all'], 40)
        out = []
        for b in raw or []:
            try:
                ts = datetime.fromisoformat(str(b.get('time') or b.get('timestamp')).replace('Z', '+00:00')).astimezone(ET)
                out.append({'ts': ts, 'o': float(b['open']), 'h': float(b['high']), 'l': float(b['low']),
                            'c': float(b['close']), 'v': float(b.get('volume') or 0),
                            'session': str(b.get('session') or 'Intraday')})
            except Exception:
                continue
        out.sort(key=lambda x: x['ts'])
        return out
    return _cached(('x', tf, lb, d.isoformat()), 15, fn, stale_ok=True)


def _quote_full(lb):
    def fn():
        d = _cli_json(['quote', lb], 12)
        q = d[0] if isinstance(d, list) and d else d
        return q if isinstance(q, dict) else None
    try:
        return _cached(('qf', lb), TTL_QUOTE, fn, stale_ok=True)
    except Exception:
        return None


def _phase(now):
    """premarket | regular | post | overnight | closed_day (ET)."""
    d = now.date()
    t = now.time()
    if not R.is_trading_day(d):
        # weekend / holiday: overnight runs Sun 20:00 -> Mon 04:00 etc.
        return 'closed_day'
    if t < dtime(4, 0):
        return 'overnight'
    if t < dtime(9, 30):
        return 'premarket'
    if t < R.session_close_time(d):
        return 'regular'
    if t < dtime(20, 0):
        return 'post'
    return 'overnight'


def _ext_px(q, key):
    x = (q or {}).get(key)
    if not isinstance(x, dict):
        return None
    try:
        px = float(x.get('last'))
    except (TypeError, ValueError):
        return None
    ts = None
    if x.get('timestamp'):
        try:
            ts = datetime.fromisoformat(str(x['timestamp']).replace('Z', '+00:00')).astimezone(ET)
        except Exception:
            ts = None
    return {'px': px, 'ts': ts}


def _prev_close_for(name, d):
    """Regular-session close of the trading day before d."""
    lb = SYMS[name]
    prev = R.prev_trading_day(d)
    try:
        v = R.daily_close_on(_daily(lb), prev)
        if v is not None:
            return v
    except Exception:
        pass
    return None



def _slowkd(highs, lows, closes, n=14, slowing=3, dper=3):
    """Slow stochastic (14,3,3): raw %K over n bars, slow %K = SMA(raw, slowing), %D = SMA(slow %K, dper).
    Returns (k, d) lists aligned with closes; None where not yet defined."""
    m = len(closes)
    raw = [None] * m
    for i in range(n - 1, m):
        hh = max(highs[i - n + 1:i + 1])
        ll = min(lows[i - n + 1:i + 1])
        raw[i] = 50.0 if hh <= ll else (closes[i] - ll) / (hh - ll) * 100.0

    def sma(a, p):
        out = [None] * len(a)
        for i in range(p - 1, len(a)):
            w = a[i - p + 1:i + 1]
            if all(v is not None for v in w):
                out[i] = sum(w) / p
        return out
    k = sma(raw, slowing)
    return k, sma(k, dper)


def _kd_round(v):
    return None if v is None else round(v, 2)


def premarket_payload(name, now, tf=5):
    today = now.date()
    src_name = 'SPY' if name == 'SPX' else name
    lb = SYMS[src_name]
    t0 = time.time()
    try:
        bars = [b for b in _ext_bars_tf(lb, today, tf) if b['session'] == 'Pre' and b['ts'].date() == today
                and dtime(4, 0) <= b['ts'].time() < dtime(9, 30)]
    except Exception as e:
        bars = []
        err = str(e)[:160]
    q_src = _quote_full(lb)
    pm = _ext_px(q_src, 'pre_market')
    prev_src = _prev_close_for(src_name, today)
    ratio = 1.0
    proxy = name == 'SPX'
    prev = prev_src
    if proxy:
        spx_prev = _prev_close_for('SPX', today)
        if spx_prev and prev_src:
            ratio = spx_prev / prev_src
            prev = spx_prev
        else:
            ratio = None
    if ratio is None:
        bars = []
    bars_out = []
    base = datetime.combine(today, dtime(4, 0), tzinfo=ET)
    for b in bars:
        n = int((b['ts'] - base).total_seconds() // (60 * tf)) + 1
        bars_out.append({'n': n, 'hm': b['ts'].strftime('%H:%M'),
                         'o': round(b['o'] * ratio, 4), 'h': round(b['h'] * ratio, 4),
                         'l': round(b['l'] * ratio, 4), 'c': round(b['c'] * ratio, 4),
                         'ema': None, 'rsi': None, 'dif': None, 'dea': None, 'hist': None, 'forming': False})
    # indicators on premarket closes, warmed with prior regular-session closes
    if bars_out:
        try:
            if tf == 1:
                warm_raw = _warmup_raw_1m(SYMS[src_name], R.prev_trading_day(today))
            else:
                warm_raw = _warmup_raw(SYMS[src_name], today - timedelta(days=LOOKBACK_DAYS), R.prev_trading_day(today))
            warm = [x.c * ratio for x in R.all_rth_bars(warm_raw, R.session_close_time)]
        except Exception:
            warm = []
        warm_bars = []
        try:
            warm_bars = [x for x in R.all_rth_bars(warm_raw, R.session_close_time)]
        except Exception:
            warm_bars = []
        kd_h = [x.h for x in warm_bars] + [b['h'] for b in bars_out]
        kd_l = [x.l for x in warm_bars] + [b['l'] for b in bars_out]
        kd_c = [x.c for x in warm_bars] + [b['c'] for b in bars_out]
        closes = warm + [b['c'] for b in bars_out]
        emas = R.compute_ema(closes)
        rsi = [None if v != v else v for v in R._rsi_wilder(closes, 14)]
        dif, dea, hist = R._macd(closes)
        off = len(warm)
        for i, b in enumerate(bars_out):
            j = off + i
            b['ema'] = round(emas[j], 4)
            b['rsi'] = None if rsi[j] is None else round(rsi[j], 3)
            b['dif'] = None if dif[j] != dif[j] else round(dif[j], 4)
            b['dea'] = None if dea[j] != dea[j] else round(dea[j], 4)
            b['hist'] = None if hist[j] != hist[j] else round(hist[j], 4)
        try:
            if len(warm_bars) == len(warm):
                sk, sd = _slowkd(kd_h, kd_l, kd_c)
                koff = len(warm_bars)
                for i, b in enumerate(bars_out):
                    b['sk'] = _kd_round(sk[koff + i]); b['sd'] = _kd_round(sd[koff + i])
        except Exception:
            pass
    last = None
    last_ts = None
    if pm and pm['px'] is not None and ratio is not None:
        last = pm['px'] * ratio
        last_ts = pm['ts']
    elif bars_out:
        last = bars_out[-1]['c']
    if bars_out:
        # mark the last bar forming if its interval is not over
        lb_ts = base + timedelta(minutes=tf * (bars_out[-1]['n'] - 1))
        if now < lb_ts + timedelta(minutes=tf):
            bars_out[-1]['forming'] = True
        if last is not None:
            bars_out[-1]['c'] = round(last, 4)
            bars_out[-1]['h'] = max(bars_out[-1]['h'], round(last, 4))
            bars_out[-1]['l'] = min(bars_out[-1]['l'], round(last, 4))
    hi = max([b['h'] for b in bars_out] + ([last] if last is not None else [])) if (bars_out or last is not None) else None
    lo = min([b['l'] for b in bars_out] + ([last] if last is not None else [])) if (bars_out or last is not None) else None
    asof = last_ts or now
    note = ''
    if proxy:
        note = 'SPX 指数盘前无报价，下图为 SPY 盘前 %d 分钟线按昨收比例换算（SPY×%.4f），仅供参考；22:30 开盘后显示 SPX 实时信号' % (tf, ratio) if ratio else 'SPX 指数盘前无报价，22:30 开盘后更新'
    elif not bars_out:
        note = '暂无今日盘前 %d 分钟线' % tf
    return {
        'ok': True, 'mode': 'premarket', 'phase': 'premarket', 'symbol': name, 'tf': tf,
        'session': today.isoformat(), 'data_date': today.isoformat(),
        'in_progress': False, 'premarket': True, 'proxy': proxy, 'proxy_ratio': round(ratio, 6) if (proxy and ratio) else None,
        'proxy_note': note,
        'prior_close': prev, 'prior_label': ('昨收 %.2f' % prev) if prev else '',
        'open': bars_out[0]['o'] if bars_out else None, 'high': hi, 'low': lo, 'last': last,
        'chg_pct': round((last / prev - 1.0) * 100.0, 2) if (last is not None and prev) else None,
        'gap_txt': '', 'subtitle': '',
        'box': None, 'bars': bars_out, 'n_closed': len(bars_out), 'setups': [], 'visible': [], 'open_nums': [],
        'hidden_closed': 0, 'early_close': False,
        'asof_et': asof.astimezone(ET).strftime('%H:%M:%S'), 'asof_bj': _bj_txt(asof),
        'price_time_et': last_ts.strftime('%H:%M:%S') if last_ts else None,
        'price_time_bj': _bj_txt(last_ts) if last_ts else None,
        'server_time_bj': datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S'),
        'prev_session': R.prev_trading_day(today).isoformat(),
        'build_ms': int((time.time() - t0) * 1000),
        'source': '长桥 Longbridge ' + lb + (' (SPY 换算)' if proxy else ''),
    }


def _overnight_info(name):
    lb = SYMS['SPY'] if name == 'SPX' else SYMS[name]
    q = _quote_full(lb)
    ov = _ext_px(q, 'overnight')
    if not ov:
        return None
    px = ov['px']
    if name == 'SPX':
        today = datetime.now(ET).date()
        a, b = _prev_close_for('SPX', today + timedelta(days=1)), _prev_close_for('SPY', today + timedelta(days=1))
        return None
    return {'px': px, 'et': ov['ts'].strftime('%H:%M') if ov['ts'] else None,
            'bj': _bj_txt(ov['ts']) if ov['ts'] else None}

RANGE_KINDS = ('first_long', 'second_long', 'first_short', 'second_short')
TREND_MINUTES = 30      # EMA20 slope lookback, in clock minutes (same on 5m and 1m)
OPENING_RANGE_MIN = 30  # opening range = 09:30-10:00 ET


def _trend_ctx(bars, i, tf, box):
    """Trend context at closed bar index i (0-based), using only bars up to i."""
    b = bars[i]
    k = max(1, TREND_MINUTES // tf)
    j = max(0, i - k)
    slope = (b.ema - bars[j].ema) if i > 0 else 0.0
    op = datetime.combine(b.ts.date(), dtime(9, 30), tzinfo=ET)
    orb = [x for x in bars[:i + 1] if x.ts < op + timedelta(minutes=OPENING_RANGE_MIN)]
    or_done = b.ts >= op + timedelta(minutes=OPENING_RANGE_MIN)
    orh = max(x.h for x in orb) if orb else None
    orl = min(x.l for x in orb) if orb else None
    seg = bars[:i + 1]
    hi_i = max(range(len(seg)), key=lambda q: seg[q].h)
    lo_i = min(range(len(seg)), key=lambda q: seg[q].l)
    box_hi_i = box_lo_i = None
    if box is not None and box.start_n <= b.n:
        bs = box.start_n - 1
        be = min(i, box.end_n - 1)
        if be >= bs:
            box_hi_i = max(range(bs, be + 1), key=lambda q: bars[q].h)
            box_lo_i = min(range(bs, be + 1), key=lambda q: bars[q].l)
    return {'slope': slope, 'or_done': or_done, 'orh': orh, 'orl': orl,
            'hi_i': hi_i, 'lo_i': lo_i, 'box_hi_i': box_hi_i, 'box_lo_i': box_lo_i}


def trend_block_reason(s, bars, tf, box):
    """Counter-trend filter for 区间第一次/第二次入场. Returns a reason or None.
    Long blocked in a downtrend: (a) close below the opening-range high with EMA20
    sloping down, or (b) lower high and lower low since the session high.
    (c) the move from the open into the box is a drop (the high before the box
    comes before the low before the box) and the signal closes below the open.
    Short blocked in an uptrend: mirror image."""
    if s.kind not in RANGE_KINDS:
        return None
    i = s.signal_n - 1
    if i < 0 or i >= len(bars):
        return None
    c = _trend_ctx(bars, i, tf, box)
    b = bars[i]
    if s.direction == 'long':
        if c['or_done'] and c['orh'] is not None and b.c < c['orh'] and c['slope'] < 0:
            return '逆势：收盘低于开盘区间高点且 EMA20 向下'
        bs = box.start_n - 1 if box is not None else 0
        pre = bars[:bs + 1]
        if len(pre) >= 2 and b.c < bars[0].o:
            hp = max(range(len(pre)), key=lambda q: pre[q].h)
            lp = min(range(len(pre)), key=lambda q: pre[q].l)
            if hp < lp and lp < i and bars[lp].l < pre[hp].l:
                return '逆势：开盘后先见高点、后见低点的下跌，且收盘低于开盘价'
        return None
    if c['or_done'] and c['orl'] is not None and b.c > c['orl'] and c['slope'] > 0:
        return '逆势：收盘高于开盘区间低点且 EMA20 向上'
    bs = box.start_n - 1 if box is not None else 0
    pre = bars[:bs + 1]
    if len(pre) >= 2 and b.c > bars[0].o:
        hp = max(range(len(pre)), key=lambda q: pre[q].h)
        lp = min(range(len(pre)), key=lambda q: pre[q].l)
        if lp < hp and hp < i and bars[hp].h > pre[lp].h:
            return '逆势：开盘后先见低点、后见高点的上涨，且收盘高于开盘价'
    return None


def payload(symbol='QQQ', day=None, cut=None, view=None, tf=None):
    """cut='HH:MM' replays a past session as if it were that ET time (testing).
    tf=1 -> 1-minute bars (same rule logic on 1m bars); default 5-minute."""
    tf = 1 if str(tf or '').strip().lower() in ('1', '1m') else 5
    name = _norm(symbol)
    if not name:
        return {'ok': False, 'error': '只支持 QQQ、SPY 或 SPX'}
    now = datetime.now(ET)
    phase = _phase(now)
    if not day and not cut and (view or '') != 'prev' and phase == 'premarket':
        return _cached(('pm', tf, name, int(time.time() // 5)), 5, lambda: premarket_payload(name, datetime.now(ET), tf))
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
    replay = False
    if cut:
        try:
            hh, mm = [int(x) for x in str(cut).strip()[:5].split(':')]
            now = datetime.combine(sess_d, dtime(hh, mm), tzinfo=ET) + timedelta(seconds=30)
            replay = True
        except Exception:
            return {'ok': False, 'error': 'cut 格式应为 HH:MM'}
    in_progress = now < close_dt and sess_d == now.date() and now.time() >= dtime(9, 30)
    key = ('p', tf, name, sess_d.isoformat(), str(cut or ''),
           int(time.time() // 5) if (in_progress and not replay) else 0)
    return _cached(key, 5 if in_progress else 120,
                   lambda: _build(name, sess_d, in_progress, close_t, close_dt, now, replay, tf))


def _apply_quote(forming, day_bars, q, now, sess_d, tf=5):
    """Fold the real-time quote into the forming bar (or start a new forming bar)."""
    if not q:
        return forming, None
    try:
        last = float(q.get('last'))
    except (TypeError, ValueError):
        return forming, None
    qts = _quote_ts(q)
    if qts is None or qts.date() != sess_d:
        return forming, last
    if forming is not None:
        if qts >= forming.ts:
            forming.c = last
            forming.h = max(forming.h, last)
            forming.l = min(forming.l, last)
        return forming, last
    ref = day_bars[-1] if day_bars else None
    if ref is not None and qts >= ref.ts + timedelta(minutes=tf) and now < close_dt_of(sess_d):
        start = qts.replace(second=0, microsecond=0)
        start = start.replace(minute=start.minute - start.minute % tf)
        if start > ref.ts and start.time() >= dtime(9, 30):
            nb = R.Bar(n=len(day_bars) + 1, ts=start, o=last, h=last, l=last, c=last, v=0.0)
            return nb, last
    return forming, last


def close_dt_of(d):
    return datetime.combine(d, R.session_close_time(d), tzinfo=ET)


def _build(name, sess_d, in_progress, close_t, close_dt, now, replay, tf=5):
    t0 = time.time()
    lb = SYMS[name]
    start = sess_d - timedelta(days=LOOKBACK_DAYS)
    prev = R.prev_trading_day(sess_d)
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(3) as ex:
            if tf == 1:
                fw = ex.submit(_warmup_raw_1m, lb, prev)
                fd = ex.submit(_day_raw_1m, lb, sess_d, in_progress and not replay)
            else:
                fw = ex.submit(_warmup_raw, lb, start, prev)
                fd = ex.submit(_day_raw, lb, sess_d, in_progress and not replay)
            fq = ex.submit(_daily, lb)
            raw_w = fw.result(); raw_d = fd.result()
            try:
                fq.result()
            except Exception:
                pass
    except Exception as e:
        return {'ok': False, 'error': 'K线获取失败：%s' % str(e)[:200], 'symbol': name}
    raw = list(raw_w) + list(raw_d)
    quote_last = None
    if replay:
        # keep bars that had started by the cut; the bar in progress at the cut is "forming"
        kept = []
        for b in raw:
            ts = R._parse_ts(b.get('time') or b.get('timestamp'))
            if ts <= now:
                kept.append(b)
        raw = kept
    all_bars = R.all_rth_bars(raw, R.session_close_time)
    day_bars = [b for b in all_bars if b.ts.date() == sess_d]
    warmup = [b for b in all_bars if b.ts.date() < sess_d]

    forming = None
    if in_progress and day_bars:
        last = day_bars[-1]
        if now < last.ts + timedelta(minutes=tf):
            forming = copy.copy(day_bars[-1])
            day_bars = day_bars[:-1]
    if in_progress and not replay:
        forming, quote_last = _apply_quote(forming, day_bars, _quote(lb), now, sess_d, tf)

    if not day_bars and forming is None:
        return {'ok': False, 'error': '%s %s 暂无常规时段 %d 分钟线' % (name, sess_d, tf), 'symbol': name,
                'session': sess_d.isoformat()}

    prior_day = prev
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

    try:
        _kdb = list(warmup) + list(day_bars) + ([forming] if forming else [])
        sk, sd = _slowkd([b.h for b in _kdb], [b.l for b in _kdb], [b.c for b in _kdb])
    except Exception:
        sk = sd = [None] * len(closes_all)

    rsi = [None if v != v else v for v in R._rsi_wilder(closes_all, 14)]
    dif, dea, hist = R._macd(closes_all)
    dif = [None if v != v else v for v in dif]
    dea = [None if v != v else v for v in dea]
    hist = [None if v != v else v for v in hist]

    sess = R.SessionData(symbol=name, session=sess_d, prior_close=prior, bars=day_bars,
                         warmup=warmup, source='长桥 Longbridge ' + lb,
                         early_close=sess_d in R.NYSE_EARLY_CLOSES)
    setups, box, drive, ext_n = [], None, '', 0
    detect_err = None
    trend_filtered = []
    if day_bars:
        try:
            setups, box, drive, ext_n = R.detect_all(sess)
            kept = []
            for s0 in setups:
                why = trend_block_reason(s0, day_bars, tf, box)
                if why:
                    trend_filtered.append({'kind': s0.kind, 'direction': s0.direction, 'signal_n': s0.signal_n,
                                           'signal_hm': day_bars[s0.signal_n - 1].hm, 'why': why})
                else:
                    kept.append(s0)
            if trend_filtered:
                setups = kept
                if not any(getattr(s0, 'starred', False) for s0 in setups):
                    for s0 in setups:
                        s0.starred = False
                    R.star_best(setups)
        except Exception as e:
            detect_err = '%s: %s' % (type(e).__name__, e)

    chart_bars = day_bars + ([forming] if forming else [])
    bars_out = []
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
            'sk': _kd_round(sk[j]), 'sd': _kd_round(sd[j]),
        })

    cur_px = forming.c if forming is not None else (day_bars[-1].c if day_bars else None)
    if quote_last is not None and in_progress:
        cur_px = quote_last
    n_closed = len(day_bars)

    def stop_hit(b, s):
        return (b.l <= s.stop) if s.direction == 'long' else (b.h >= s.stop)

    out_setups = []
    for k, s in enumerate(setups, 1):
        trig, fill_n, fill = bool(s.triggered), s.fill_n, s.fill
        if not trig and forming is not None and in_progress:
            # entry order resting from the closed signal bar; filled if the forming bar touches it
            fn, fp = R.find_fill(day_bars + [forming], s.signal_n, s.direction, s.entry)
            if fn is not None and fn == forming.n:
                trig, fill_n, fill = True, fn, fp
        d = {
            'num': k, 'kind': s.kind, 'title': s.title, 'direction': s.direction,
            'opt': _opt(s.direction), 'action': '买Call' if s.direction == 'long' else '买Put',
            'signal_n': s.signal_n, 'signal_hm': day_bars[s.signal_n - 1].hm,
            'entry': round(s.entry, 4), 'stop': round(s.stop, 4),
            'fill': None if fill is None else round(fill, 4),
            'triggered': trig, 'starred': bool(s.starred),
            'reason': list(s.reason or []), 'status': 'untriggered',
        }
        if trig and fill_n is not None:
            fb = chart_bars[fill_n - 1]
            risk = (fill - s.stop) if s.direction == 'long' else (s.stop - fill)
            t1 = fill + risk if s.direction == 'long' else fill - risk
            t2 = fill + 2 * risk if s.direction == 'long' else fill - 2 * risk
            d.update(entry_n=fill_n, entry_px=round(fill, 4),
                     entry_et=fb.ts.astimezone(ET).strftime('%H:%M'), entry_bj=_bj_txt(fb.ts),
                     entry_forming=(forming is not None and fill_n == forming.n),
                     risk=round(risk, 4), t1=round(t1, 4), t2=round(t2, 4))
            exit_bar = None
            for b in chart_bars[fill_n - 1:]:
                if stop_hit(b, s):
                    exit_bar = b
                    break
            if exit_bar is not None:
                d.update(status='closed', exit_n=exit_bar.n, exit_px=round(s.stop, 4),
                         exit_et=exit_bar.ts.astimezone(ET).strftime('%H:%M'), exit_bj=_bj_txt(exit_bar.ts),
                         exit_reason='止损', exit_at_close=False, r=-1.0,
                         exit_forming=(forming is not None and exit_bar is forming))
            elif not in_progress:
                rr = R.measure_r(day_bars, fill_n, fill, s.stop, s.direction)
                d.update(status='closed', exit_n=n_closed, exit_px=round(day_bars[-1].c, 4),
                         exit_et=close_t.strftime('%H:%M'), exit_bj=_bj_txt(close_dt),
                         exit_reason='收盘', exit_at_close=True, r=rr)
            else:
                mfe = 0.0
                for b in chart_bars[fill_n - 1:]:
                    mfe = max(mfe, (b.h - fill) if s.direction == 'long' else (fill - b.l))
                run_cur = ((cur_px - fill) if s.direction == 'long' else (fill - cur_px)) / risk if (risk > 0 and cur_px is not None) else None
                d.update(status='open', exit_n=None, r=None,
                         running_r=round(mfe / risk, 2) if risk > 0 else None,
                         current_r=None if run_cur is None else round(run_cur, 2),
                         last_px=cur_px)
        out_setups.append(d)

    def shown(x):
        if x['status'] == 'open':
            return True
        return x['status'] == 'closed' and x['r'] is not None and x['r'] > 0
    vis = [x for x in out_setups if shown(x)]
    for i, x in enumerate(vis, 1):
        x['vnum'] = i
    open_list = [x for x in vis if x['status'] == 'open']

    first_open = chart_bars[0].o
    gap_pct, gap_txt, prior_lab = R._gap_parts(first_open, prior)
    try:
        subtitle = R.build_subtitle(sess, setups, box, drive, ext_n) if day_bars else ''
    except Exception:
        subtitle = ''
    if tf != 5 and box is not None and subtitle:
        subtitle = subtitle.replace('磨了 %d 分钟' % box.minutes, '磨了 %d 分钟' % (tf * box.n_bars))
    last_bar = chart_bars[-1]
    asof_dt = min(last_bar.ts + timedelta(minutes=tf), close_dt)
    if in_progress:
        asof_dt = min(asof_dt, now)
    hi = max(b.h for b in chart_bars); lo = min(b.l for b in chart_bars)
    last_px = cur_px if cur_px is not None else last_bar.c
    return {
        'ok': True, 'symbol': name, 'session': sess_d.isoformat(), 'tf': tf,
        'trend_filtered': trend_filtered,
        'mode': 'session', 'phase': _phase(datetime.now(ET)), 'data_date': sess_d.isoformat(),
        'overnight': (_overnight_info(name) if _phase(datetime.now(ET)) in ('overnight', 'closed_day') else None),
        'in_progress': bool(in_progress), 'replay': replay, 'forming': forming is not None,
        'early_close': sess.early_close,
        'close_et': close_t.strftime('%H:%M'),
        'prior_close': prior, 'prior_label': prior_lab,
        'open': first_open, 'high': hi, 'low': lo, 'last': last_px,
        'quote_last': quote_last,
        'chg_pct': round((last_px / prior - 1.0) * 100.0, 2),
        'gap_pct': round(gap_pct, 3), 'gap_txt': gap_txt,
        'drive': drive, 'ext_n': ext_n, 'subtitle': subtitle,
        'box': None if box is None else {
            'start_n': box.start_n, 'end_n': box.end_n, 'high': box.high, 'low': box.low,
            'minutes': box.minutes if tf == 5 else tf * box.n_bars, 'breakout_n': box.breakout_n, 'breakout_dir': box.breakout_dir,
        },
        'bars': bars_out, 'n_closed': n_closed,
        'setups': out_setups, 'visible': [x['num'] for x in vis],
        'open_nums': [x['num'] for x in open_list],
        'hidden_closed': sum(1 for x in out_setups if x['status'] == 'closed' and not shown(x)),
        'detect_error': detect_err,
        'warmup_bars': len(warmup),
        'asof_et': asof_dt.strftime('%H:%M'), 'asof_bj': _bj_txt(asof_dt),
        'now_et': now.strftime('%H:%M'), 'now_bj': _bj_txt(now),
        'server_time_bj': datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S'),
        'build_ms': int((time.time() - t0) * 1000),
        'source': sess.source,
    }


_bg_started = False


def _bg_loop():
    while True:
        for sym in ('QQQ', 'SPY', 'SPX'):
            try:
                payload(sym)
            except Exception as e:
                print('live5 refresh failed:', sym, repr(e)[:200], flush=True)
            time.sleep(1)
        now = datetime.now(ET)
        live = (R.is_trading_day(now.date()) and dtime(9, 25) <= now.time() <= R.session_close_time(now.date()))
        time.sleep(12 if live else 240)


def start_background():
    global _bg_started
    with _lk:
        if _bg_started:
            return
        _bg_started = True
    threading.Thread(target=_bg_loop, daemon=True, name='live5-refresh').start()


start_background()
