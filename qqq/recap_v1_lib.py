#!/usr/bin/env python3
"""After the US regular close, render one 5-minute price-action recap image
per symbol (QQQ, SPY, SPX). Read-only market data. Never prints secrets.

Rules: /workspace/daily_close_recap/RULES.md
Output: /workspace/daily_close_recap/out/YYYY-MM-DD_<SYM>.png
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import subprocess
import sys
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
FONT_PATH = '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc'
OUT_DIR_DEFAULT = Path('/workspace/daily_close_recap/out')
LB_BIN = os.environ.get('LONGBRIDGE_BIN', '/usr/local/bin/longbridge')
LBSAFE = os.environ.get('LBSAFE', '/workspace/options-dashboard-render/lbsafe')
FUTU_SITE = os.environ.get(
    'FUTU_SITE', '/workspace/futu-venv/lib/python3.13/site-packages'
)
FUTU_HOST = os.environ.get('FUTU_OPEND_HOST', '127.0.0.1')
FUTU_PORT = int(os.environ.get('FUTU_OPEND_PORT', '11111'))

NYSE_HOLIDAYS = frozenset({
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
    date(2028, 1, 17), date(2028, 2, 21), date(2028, 4, 14), date(2028, 5, 29),
    date(2028, 6, 19), date(2028, 7, 4), date(2028, 9, 4), date(2028, 11, 23),
    date(2028, 12, 25),
})
NYSE_EARLY_CLOSES = frozenset({
    date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
    date(2028, 7, 3), date(2028, 11, 24),
})

GAP_MIN = 0.0015          # 0.15%
WICK_BODY_FRAC = 0.25
WICK_PX_FRAC = 0.0005     # 0.05% of price
HOLD_ZONE = 0.25
MIN_BOX_BARS = 8
MIN_BOX_BARS_FOR_FIRST = 4
BREAK_PAD_FRAC = 0.0005   # 0.05%
COOLDOWN_BARS = 12
OPENING_WINDOW = 12
BOUNCE_LOOKAHEAD = 3
BOUNCE_MIN_BARS = 3
BOUNCE_MIN_RETRACE = 0.40
CLUSTER_GAP = 3           # max index delta between adjacent holds (<= 3 => at most 2 bars between)
CLUSTER_SPAN = 4          # i3 - i1 <= 4 => cluster covers at most 5 bars
PULLBACK_MIN_BARS = 1
EMA_N = 20
EMA_ALPHA = 2.0 / (EMA_N + 1)

# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------

def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in NYSE_HOLIDAYS


def session_close_time(d: date) -> time:
    return time(13, 0) if d in NYSE_EARLY_CLOSES else time(16, 0)


def prev_trading_day(d: date) -> date:
    x = d - timedelta(days=1)
    while not is_trading_day(x):
        x -= timedelta(days=1)
    return x


def as_et(now=None) -> datetime:
    if now is None:
        return datetime.now(ET)
    if now.tzinfo is None:
        return now.replace(tzinfo=ET)
    return now.astimezone(ET)


def latest_completed_session(now=None) -> date:
    now = as_et(now)
    d = now.date()
    if is_trading_day(d) and now.time() >= session_close_time(d):
        return d
    return prev_trading_day(d)


# ---------------------------------------------------------------------------
# Data fetch (read-only; never print credentials)
# ---------------------------------------------------------------------------

def _scrub(text: str) -> str:
    if not text:
        return ''
    for k in ('LONGPORT_ACCESS_TOKEN', 'LONGPORT_APP_SECRET', 'LONGPORT_APP_KEY',
              'FUTU_LOGIN_PWD', 'FUTU_UNLOCK_PWD'):
        v = os.environ.get(k) or ''
        if v:
            text = text.replace(v, '***')
    return text[:300]


def _run_lb(args, timeout=60):
    """Market-data only. Try official CLI, then lbsafe, then the Python SDK."""
    allowed_heads = (('quote',), ('kline',), ('kline', 'history'))
    if not any(tuple(args[:len(h)]) == h or (args and args[0] == h[0]) for h in allowed_heads):
        raise PermissionError('only quote/kline are allowed')

    def _parse(proc):
        if proc.returncode != 0:
            raise RuntimeError('longbridge %s rc=%s: %s' % (
                ' '.join(args[:3]), proc.returncode, _scrub(proc.stderr or proc.stdout or '')))
        return json.loads(proc.stdout or '[]')

    if os.path.isfile(LB_BIN) and os.access(LB_BIN, os.X_OK):
        try:
            r = subprocess.run(
                [LB_BIN] + list(args) + ['--format', 'json'],
                capture_output=True, text=True, timeout=timeout,
            )
            if r.returncode == 0 and (r.stdout or '').strip():
                return json.loads(r.stdout)
        except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
            pass

    if os.path.isfile(LBSAFE) and os.access(LBSAFE, os.X_OK):
        r = subprocess.run(
            [LBSAFE] + list(args) + ['--format', 'json'],
            capture_output=True, text=True, timeout=timeout,
        )
        return _parse(r)

    # SDK fallback (Config.from_apikey_env). Quiet stderr to avoid token leaks.
    from longport.openapi import Config, QuoteContext, Period, AdjustType
    period_map = {
        '1m': Period.Min_1, '5m': Period.Min_5, '15m': Period.Min_15,
        'day': Period.Day, '1d': Period.Day,
    }
    # Parse flags from args
    symbol = None
    period = 'day'
    start = end = None
    count = 100
    i = 0
    cmd = args[0]
    while i < len(args):
        a = args[i]
        if a in ('kline', 'history', 'quote'):
            i += 1
            continue
        if a == '--period' and i + 1 < len(args):
            period = args[i + 1]; i += 2; continue
        if a == '--start' and i + 1 < len(args):
            start = args[i + 1]; i += 2; continue
        if a == '--end' and i + 1 < len(args):
            end = args[i + 1]; i += 2; continue
        if a == '--count' and i + 1 < len(args):
            count = int(args[i + 1]); i += 2; continue
        if a in ('--session', '--adjust', '--format') and i + 1 < len(args):
            i += 2; continue
        if not a.startswith('-'):
            symbol = a
        i += 1
    devnull = open(os.devnull, 'w')
    try:
        ctx = QuoteContext(Config.from_apikey_env())
        if cmd == 'quote':
            rows = ctx.quote([symbol]) or []
            out = []
            for q in rows:
                out.append({
                    'symbol': q.symbol,
                    'last': float(q.last_done),
                    'prev_close': float(q.prev_close) if q.prev_close is not None else None,
                    'open': float(q.open) if q.open is not None else None,
                    'high': float(q.high) if q.high is not None else None,
                    'low': float(q.low) if q.low is not None else None,
                })
            return out
        p = period_map.get(period, Period.Day)
        if start and end:
            d0 = datetime.fromisoformat(str(start)[:10]).date()
            d1 = datetime.fromisoformat(str(end)[:10]).date()
            raw = ctx.history_candlesticks_by_date(symbol, p, AdjustType.NoAdjust, start=d0, end=d1) or []
        else:
            raw = ctx.candlesticks(symbol, p, int(count), AdjustType.NoAdjust) or []
        out = []
        for b in raw:
            ts = b.timestamp
            if hasattr(ts, 'timestamp'):
                iso = datetime.fromtimestamp(ts.timestamp(), ET).astimezone(
                    __import__('datetime').timezone.utc
                ).strftime('%Y-%m-%dT%H:%M:%SZ')
            else:
                iso = str(ts)
            out.append({
                'time': iso,
                'open': float(b.open), 'high': float(b.high),
                'low': float(b.low), 'close': float(b.close),
                'volume': float(getattr(b, 'volume', 0) or 0),
            })
        return out
    finally:
        devnull.close()


def _parse_ts(t) -> datetime:
    s = str(t).replace('Z', '+00:00')
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return dt.astimezone(ET)


@dataclass
class Bar:
    n: int
    ts: datetime
    o: float
    h: float
    l: float
    c: float
    v: float
    ema: float = 0.0

    @property
    def hm(self) -> str:
        return self.ts.strftime('%H:%M')

    @property
    def bull(self) -> bool:
        return self.c > self.o

    @property
    def bear(self) -> bool:
        return self.c < self.o

    @property
    def body(self) -> float:
        return abs(self.c - self.o)

    @property
    def lower_wick(self) -> float:
        return min(self.o, self.c) - self.l

    @property
    def upper_wick(self) -> float:
        return self.h - max(self.o, self.c)

    @property
    def mid(self) -> float:
        return (self.h + self.l) / 2.0

    def upper_half(self) -> bool:
        return self.c >= self.mid

    def lower_half(self) -> bool:
        return self.c <= self.mid


def tick(px: float) -> float:
    return max(0.01, px * 0.00005)


def valid_wick(wick: float, body: float, px: float) -> bool:
    return wick >= WICK_BODY_FRAC * max(body, tick(px)) and wick >= WICK_PX_FRAC * px


def compute_ema(closes: list[float]) -> list[float]:
    if not closes:
        return []
    e = closes[0]
    out = [e]
    for x in closes[1:]:
        e = EMA_ALPHA * x + (1.0 - EMA_ALPHA) * e
        out.append(e)
    return out


def rth_filter(raw: list, session_date: date, close_t: time) -> list[Bar]:
    bars = []
    for b in raw:
        ts = _parse_ts(b.get('time') or b.get('timestamp'))
        if ts.date() != session_date:
            continue
        hm = ts.time()
        if hm < time(9, 30) or hm >= close_t:
            continue
        # Longbridge stamps the bar start. If a feed stamps the close (09:35..16:00),
        # shift back 5 minutes so bar 1 is always 09:30.
        if hm.minute % 5 == 0 and not (hm.hour == 9 and hm.minute == 30) and hm >= time(9, 35):
            # both conventions have minutes divisible by 5. Disambiguate: if the
            # first raw bar of the day is 09:30, it is start-stamped; if 09:35, end-stamped.
            pass
        bars.append(Bar(
            n=0, ts=ts,
            o=float(b['open']), h=float(b['high']), l=float(b['low']),
            c=float(b['close']), v=float(b.get('volume') or 0),
        ))
    bars.sort(key=lambda x: x.ts)
    if bars and bars[0].ts.time() == time(9, 35):
        for x in bars:
            x.ts = x.ts - timedelta(minutes=5)
        bars = [x for x in bars if x.ts.time() >= time(9, 30) and x.ts.time() < close_t]
    for i, x in enumerate(bars, 1):
        x.n = i
    return bars


def all_rth_bars(raw: list, close_lookup) -> list[Bar]:
    """Parse all regular-session bars in a multi-day pull, start-stamped, n=0."""
    from collections import defaultdict
    by = defaultdict(list)
    for b in raw:
        ts = _parse_ts(b.get('time') or b.get('timestamp'))
        by[ts.date()].append(b)
    out = []
    for d, rows in sorted(by.items()):
        if not is_trading_day(d):
            continue
        close_t = close_lookup(d)
        # Detect stamp convention per day from the earliest bar in 09:00-10:00.
        parsed = []
        for b in rows:
            ts = _parse_ts(b.get('time') or b.get('timestamp'))
            parsed.append((ts, b))
        parsed.sort(key=lambda x: x[0])
        morning = [p for p in parsed if time(9, 0) <= p[0].time() <= time(10, 0)]
        shift = False
        if morning:
            first = morning[0][0].time()
            if first == time(9, 35) or (first > time(9, 30) and first != time(9, 30)):
                # only shift if there is no 09:30 bar and there is a 09:35 bar
                times = {p[0].time() for p in morning}
                if time(9, 30) not in times and time(9, 35) in times:
                    shift = True
        for ts, b in parsed:
            if shift:
                ts = ts - timedelta(minutes=5)
            if ts.time() < time(9, 30) or ts.time() >= close_t:
                continue
            out.append(Bar(
                n=0, ts=ts,
                o=float(b['open']), h=float(b['high']), l=float(b['low']),
                c=float(b['close']), v=float(b.get('volume') or 0),
            ))
    out.sort(key=lambda x: x.ts)
    return out


def fetch_lb_5m(symbol: str, start: date, end: date) -> list[dict]:
    return _run_lb([
        'kline', 'history', symbol, '--period', '5m',
        '--start', start.isoformat(), '--end', end.isoformat(),
        '--session', 'intraday',
    ], timeout=90) or []


def fetch_lb_daily(symbol: str, count: int = 20) -> list[dict]:
    return _run_lb(['kline', symbol, '--period', 'day', '--count', str(count)], timeout=40) or []


def daily_close_on(rows: list[dict], d: date) -> float | None:
    for b in rows:
        ts = _parse_ts(b.get('time') or b.get('timestamp'))
        # daily bars may be stamped 00:00 UTC or 05:00 UTC (= midnight ET in winter)
        bd = ts.astimezone(ET).date()
        # If stamped at 05:00 UTC, ET date is previous calendar date in winter? 
        # 2026-11-25T05:00:00Z = 2026-11-25 00:00 ET. Good.
        if bd == d:
            return float(b['close'])
    return None


def try_futu_spx_5m(start: date, end: date) -> tuple[list[dict] | None, str | None]:
    """Return (rows, None) on success, or (None, reason) if unavailable. Read-only."""
    if FUTU_SITE and os.path.isdir(FUTU_SITE) and FUTU_SITE not in sys.path:
        sys.path.insert(0, FUTU_SITE)
    try:
        from futu import OpenQuoteContext, RET_OK, KLType, AuType
    except Exception as e:
        return None, '富途 SDK 不可用：%s' % type(e).__name__
    q = None
    try:
        q = OpenQuoteContext(host=FUTU_HOST, port=FUTU_PORT)
        ret, data, _page = q.request_history_kline(
            'US..SPX', start=start.isoformat(), end=end.isoformat(),
            ktype=KLType.K_5M, autype=AuType.NONE, max_count=1000,
            extended_time=False,
        )
        if ret != RET_OK:
            return None, str(data)[:200]
        rows = []
        for rec in data.to_dict('records'):
            rows.append({
                'time': str(rec.get('time_key')),
                'open': float(rec['open']), 'high': float(rec['high']),
                'low': float(rec['low']), 'close': float(rec['close']),
                'volume': float(rec.get('volume') or 0),
            })
        return rows, None
    except Exception as e:
        return None, '%s: %s' % (type(e).__name__, str(e)[:160])
    finally:
        if q is not None:
            try:
                q.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Session pack
# ---------------------------------------------------------------------------

@dataclass
class SessionData:
    symbol: str
    session: date
    prior_close: float
    bars: list          # session bars, n=1..N, with ema filled
    warmup: list
    source: str
    vix_close: float | None = None
    early_close: bool = False
    note: str = ''


def load_session(symbol_key: str, session: date) -> SessionData:
    """symbol_key is QQQ / SPY / SPX."""
    start = session - timedelta(days=10)
    early = session in NYSE_EARLY_CLOSES
    close_t = session_close_time(session)
    vix_close = None

    if symbol_key in ('QQQ', 'SPY'):
        lb_sym = f'{symbol_key}.US'
        raw = fetch_lb_5m(lb_sym, start, session)
        daily = fetch_lb_daily(lb_sym)
        source = '长桥 Longbridge'
        all_bars = all_rth_bars(raw, session_close_time)
    elif symbol_key == 'SPX':
        futu_raw, futu_err = try_futu_spx_5m(start, session)
        daily = fetch_lb_daily('.SPX.US')
        if futu_raw:
            all_bars = all_rth_bars(futu_raw, session_close_time)
            source = '富途 Futu OpenD US..SPX'
        else:
            raw = fetch_lb_5m('.SPX.US', start, session)
            if not raw:
                raise RuntimeError(
                    'SPX 5 分钟线不可用：富途 %s；长桥 .SPX 也没有数据' % (futu_err or '失败')
                )
            all_bars = all_rth_bars(raw, session_close_time)
            reason = futu_err or '不可用'
            source = '长桥 Longbridge .SPX（富途 US..SPX 5 分钟线不可用：%s）' % reason
        try:
            vix_daily = fetch_lb_daily('.VIX.US')
            vix_close = daily_close_on(vix_daily, session)
            if vix_close is None:
                vix_raw = fetch_lb_5m('.VIX.US', session, session)
                vix_bars = all_rth_bars(vix_raw, session_close_time)
                if vix_bars:
                    vix_close = vix_bars[-1].c
        except Exception:
            vix_close = None
    else:
        raise ValueError(symbol_key)

    day_bars = [b for b in all_bars if b.ts.date() == session]
    warmup = [b for b in all_bars if b.ts.date() < session]
    if len(day_bars) < 8:
        raise RuntimeError('%s %s 常规时段 5 分钟线不足（%d 根），拒绝编造' % (
            symbol_key, session.isoformat(), len(day_bars)))

    prior_day = prev_trading_day(session)
    prior_from_5m = None
    prior_warmup = [b for b in warmup if b.ts.date() == prior_day]
    if prior_warmup:
        prior_from_5m = prior_warmup[-1].c
    prior_from_daily = daily_close_on(daily, prior_day)
    note = ''
    if prior_from_daily is not None and prior_from_5m is not None:
        prior_close = prior_from_daily
        if abs(prior_from_daily - prior_from_5m) > 0.02:
            note = '前收以日线 %.2f 为准（5 分钟最后一根 %.2f）' % (prior_from_daily, prior_from_5m)
    elif prior_from_daily is not None:
        prior_close = prior_from_daily
    elif prior_from_5m is not None:
        prior_close = prior_from_5m
    else:
        raise RuntimeError('%s 缺少前收' % symbol_key)

    closes = [b.c for b in warmup] + [b.c for b in day_bars]
    emas = compute_ema(closes)
    offset = len(warmup)
    for i, b in enumerate(day_bars):
        b.n = i + 1
        b.ema = emas[offset + i]
    for i, b in enumerate(warmup):
        b.ema = emas[i]

    return SessionData(
        symbol=symbol_key, session=session, prior_close=prior_close,
        bars=day_bars, warmup=warmup, source=source, vix_close=vix_close,
        early_close=early, note=note,
    )


# ---------------------------------------------------------------------------
# Setup detection
# ---------------------------------------------------------------------------

@dataclass
class Setup:
    kind: str            # or_long, or_short, first_long, first_short, second_long, second_short, pb_long, pb_short
    direction: str       # long / short
    title: str
    signal_n: int
    confirm_n: int | None
    fill_n: int | None
    entry: float
    stop: float
    fill: float | None
    r: float | None
    triggered: bool
    reason: list         # exactly two short lines
    key: bool = False
    starred: bool = False

    @property
    def label_side(self) -> str:
        return '买' if self.direction == 'long' else '卖'


KIND_TITLE = {
    'or_long': '开盘反转',
    'or_short': '开盘反转（空）',
    'first_long': '区间第一次入场',
    'first_short': '区间第一次入场（空）',
    'second_long': '区间第二次入场',
    'second_short': '区间第二次入场（空）',
    'pb_long': '突破后第一次回踩',
    'pb_short': '突破后第一次回踩（空）',
    'gap1_long': '高开首阳',
    'gap1_short': '低开首阴',
    'pc_long': '跌回昨收',
    'pc_short': '反弹昨收',
    'fb_long': '假跌破收回',
    'fb_short': '假突破回落',
    'fp_long': '第一次回调',
    'fp_short': '第一次反弹',
    'rb_long': '区间突破',
    'rb_short': '区间向下突破',
    'er_long': '回踩均线再起',
    'er_short': '反抽均线再跌',
}


@dataclass
class Box:
    start_n: int
    end_n: int
    high: float
    low: float
    breakout_n: int | None
    breakout_dir: str | None   # up / down / None
    bounce_n: int

    @property
    def n_bars(self) -> int:
        return self.end_n - self.start_n + 1

    @property
    def minutes(self) -> int:
        return 5 * self.n_bars

    @property
    def height(self) -> float:
        return self.high - self.low


def _consec_run(bars, i, bear=True):
    """Return the list of indices (0-based) of the consecutive bear/bull bars immediately before i."""
    run = []
    j = i - 1
    while j >= 0:
        b = bars[j]
        if bear and b.bear:
            run.append(j)
            j -= 1
            continue
        if (not bear) and b.bull:
            run.append(j)
            j -= 1
            continue
        break
    run.reverse()
    return run


def detect_drive(bars: list[Bar]) -> tuple[str, int]:
    """Return (direction 'down'/'up', extreme 1-based n) from the first hour.

    Direction is the larger move away from the *open* in the first hour, so a
    gap-up that immediately sells off is a down drive (the high is just the open),
    not an up drive.
    """
    w = bars[:min(OPENING_WINDOW, len(bars))]
    imin = min(range(len(w)), key=lambda i: w[i].l)
    imax = max(range(len(w)), key=lambda i: w[i].h)
    open_px = bars[0].o
    up_ext = max(b.h for b in w) - open_px
    dn_ext = open_px - min(b.l for b in w)
    if dn_ext > up_ext * 1.2:
        return 'down', w[imin].n
    if up_ext > dn_ext * 1.2:
        return 'up', w[imax].n
    if imin < imax:
        return 'down', w[imin].n
    if imax < imin:
        return 'up', w[imax].n
    if bars[0].c < bars[0].o:
        return 'down', w[imin].n
    return 'up', w[imax].n


def detect_bounce(bars: list[Bar], drive: str, ext_n: int, prior: float) -> int | None:
    ext_i = ext_n - 1
    ext = bars[ext_i]
    if drive == 'down':
        drive_h = max(bars[0].o - ext.l, max(b.h for b in bars[:OPENING_WINDOW]) - min(b.l for b in bars[:OPENING_WINDOW]))
        last = min(len(bars) - 1, ext_i + 24)
        for i in range(ext_i + 1, last + 1):
            window_end = min(len(bars) - 1, i + BOUNCE_LOOKAHEAD)
            if bars[i].h != max(b.h for b in bars[i:window_end + 1]):
                continue
            if i - ext_i < BOUNCE_MIN_BARS:
                continue
            retrace = bars[i].h - ext.l
            if drive_h > 0 and retrace / drive_h < BOUNCE_MIN_RETRACE:
                continue
            return bars[i].n
        # fallback: highest after extreme through bar 24
        if ext_i + 1 <= last:
            j = max(range(ext_i + 1, last + 1), key=lambda k: bars[k].h)
            return bars[j].n
        return None
    else:
        drive_h = max(ext.h - bars[0].o, max(b.h for b in bars[:OPENING_WINDOW]) - min(b.l for b in bars[:OPENING_WINDOW]))
        last = min(len(bars) - 1, ext_i + 24)
        for i in range(ext_i + 1, last + 1):
            window_end = min(len(bars) - 1, i + BOUNCE_LOOKAHEAD)
            if bars[i].l != min(b.l for b in bars[i:window_end + 1]):
                continue
            if i - ext_i < BOUNCE_MIN_BARS:
                continue
            retrace = ext.h - bars[i].l
            if drive_h > 0 and retrace / drive_h < BOUNCE_MIN_RETRACE:
                continue
            return bars[i].n
        if ext_i + 1 <= last:
            j = min(range(ext_i + 1, last + 1), key=lambda k: bars[k].l)
            return bars[j].n
        return None


def break_pad(px: float) -> float:
    return max(0.01, BREAK_PAD_FRAC * px)


def detect_box(bars: list[Bar], bounce_n: int) -> Box | None:
    if bounce_n is None:
        return None
    s = bounce_n - 1
    high = bars[s].h
    low = bars[s].l
    end_i = s
    breakout_n = None
    breakout_dir = None
    for i in range(s + 1, len(bars)):
        b = bars[i]
        up_break = b.c > high + break_pad(high)
        dn_break = b.c < low - break_pad(low)
        if up_break or dn_break:
            if (i - s) < MIN_BOX_BARS:
                # too short to be a box yet; absorb the bar and expand
                high = max(high, b.h)
                low = min(low, b.l)
                end_i = i
                continue
            breakout_n = b.n
            breakout_dir = 'up' if up_break else 'down'
            break
        high = max(high, b.h)
        low = min(low, b.l)
        end_i = i
    n_bars = end_i - s + 1
    if n_bars < MIN_BOX_BARS:
        return None
    return Box(
        start_n=bars[s].n, end_n=bars[end_i].n,
        high=high, low=low,
        breakout_n=breakout_n, breakout_dir=breakout_dir,
        bounce_n=bounce_n,
    )


def running_box(bars, start_n, upto_n):
    slc = bars[start_n - 1:upto_n]
    return max(b.h for b in slc), min(b.l for b in slc)


def in_lower_zone(bar: Bar, box_low: float, box_high: float) -> bool:
    h = box_high - box_low
    if h <= 0:
        return False
    return bar.l <= box_low + HOLD_ZONE * h and bar.c >= box_low


def in_upper_zone(bar: Bar, box_low: float, box_high: float) -> bool:
    h = box_high - box_low
    if h <= 0:
        return False
    return bar.h >= box_high - HOLD_ZONE * h and bar.c <= box_high


def find_fill(bars, signal_n, direction, trigger) -> tuple[int | None, float | None]:
    for b in bars[signal_n:]:  # after the signal bar (0-based: signal_n is 1-based, so start at index signal_n)
        if direction == 'long':
            if b.h >= trigger:
                fill = b.o if b.o >= trigger else trigger
                return b.n, fill
        else:
            if b.l <= trigger:
                fill = b.o if b.o <= trigger else trigger
                return b.n, fill
    return None, None


def measure_r(bars, fill_n, fill, stop, direction) -> float:
    risk = (fill - stop) if direction == 'long' else (stop - fill)
    if risk <= 0:
        return None
    mfe_px = 0.0
    for b in bars[fill_n - 1:]:
        if direction == 'long':
            if b.l <= stop:
                return -1.0
            mfe_px = max(mfe_px, b.h - fill)
        else:
            if b.h >= stop:
                return -1.0
            mfe_px = max(mfe_px, fill - b.l)
    return round(mfe_px / risk, 1)


# ---------------------------------------------------------------------------
# Entry / exit times (annotation only; does not affect rules or R)
# ---------------------------------------------------------------------------

BJ = ZoneInfo('Asia/Shanghai')

# ---------------------------------------------------------------------------
# RSI(14) / MACD(12,26,9) for the indicator sub-panels (display only)
# Same conventions as rsimacd_lib: Wilder RSI; MACD = EMA12 - EMA26 (SMA-seeded),
# DEA = EMA9 of DIF, histogram = DIF - DEA. Computed on 5-minute closes across
# prior sessions (warmup) plus the session, so bar 1 is already valid.
# ---------------------------------------------------------------------------

def _ema_sma_seed(values: list[float], n: int) -> list[float]:
    out = [float('nan')] * len(values)
    if len(values) < n:
        return out
    e = sum(values[:n]) / float(n)
    out[n - 1] = e
    a = 2.0 / (n + 1)
    for i in range(n, len(values)):
        e = a * values[i] + (1.0 - a) * e
        out[i] = e
    return out


def _rsi_wilder(closes: list[float], n: int = 14) -> list[float]:
    out = [float('nan')] * len(closes)
    if len(closes) < n + 1:
        return out
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag = sum(gains[:n]) / float(n)
    al = sum(losses[:n]) / float(n)

    def _r(g, l):
        if l == 0:
            return 50.0 if g == 0 else 100.0
        return 100.0 - 100.0 / (1.0 + g / l)

    out[n] = _r(ag, al)
    for i in range(n, len(gains)):
        ag = (ag * (n - 1) + gains[i]) / float(n)
        al = (al * (n - 1) + losses[i]) / float(n)
        out[i + 1] = _r(ag, al)
    return out


def _macd(closes: list[float], fast: int = 12, slow: int = 26, sig: int = 9):
    ef = _ema_sma_seed(closes, fast)
    es = _ema_sma_seed(closes, slow)
    dif = [float('nan') if (a != a or b != b) else a - b for a, b in zip(ef, es)]
    dea = [float('nan')] * len(dif)
    start = next((i for i, x in enumerate(dif) if x == x), None)
    if start is not None:
        sg = _ema_sma_seed(dif[start:], sig)
        for i, v in enumerate(sg):
            dea[start + i] = v
    hist = [float('nan') if (m != m or s != s) else m - s for m, s in zip(dif, dea)]
    return dif, dea, hist


def session_indicators(sess: SessionData) -> dict:
    closes = [b.c for b in sess.warmup] + [b.c for b in sess.bars]
    off = len(sess.warmup)
    rsi = _rsi_wilder(closes, 14)
    dif, dea, hist = _macd(closes)
    return {
        'rsi': rsi[off:], 'dif': dif[off:], 'dea': dea[off:], 'hist': hist[off:],
        'warmup_bars': off,
    }


def _circled(k: int) -> str:
    return chr(0x2460 + k - 1) if 1 <= k <= 20 else '(%d)' % k


def _hm_pair(dt_et: datetime) -> str:
    """'HH:MM ET（北京 HH:MM）'; adds 次日 when Beijing date is the next day."""
    e = dt_et.astimezone(ET)
    b = dt_et.astimezone(BJ)
    nxt = '次日' if b.date() > e.date() else ''
    return '%s ET（北京 %s%s）' % (e.strftime('%H:%M'), nxt, b.strftime('%H:%M'))


def trade_times(sess: SessionData, s: Setup) -> dict | None:
    """Entry = start of the fill bar. Exit follows RULES.md section 7: the trade is
    held until the stop is touched (first bar from the fill bar whose low <= stop for
    longs / high >= stop for shorts, same conservative test as measure_r) or the close.
    Returns None when the setup never filled."""
    if not s.triggered or s.fill_n is None:
        return None
    bars = sess.bars
    fb = bars[s.fill_n - 1]
    exit_bar = None
    for b in bars[s.fill_n - 1:]:
        hit = (b.l <= s.stop) if s.direction == 'long' else (b.h >= s.stop)
        if hit:
            exit_bar = b
            break
    close_t = session_close_time(sess.session)
    close_dt = datetime.combine(sess.session, close_t, tzinfo=ET)
    out = {
        'entry_n': fb.n,
        'entry_dt': fb.ts,
        'entry_px': s.fill if s.fill is not None else s.entry,
    }
    if exit_bar is not None:
        out.update(exit_n=exit_bar.n, exit_dt=exit_bar.ts, exit_px=s.stop,
                   exit_reason='止损', exit_at_close=False)
    else:
        out.update(exit_n=bars[-1].n, exit_dt=close_dt, exit_px=bars[-1].c,
                   exit_reason='收盘', exit_at_close=True)
    out['entry_txt'] = _hm_pair(out['entry_dt'])
    out['exit_txt'] = _hm_pair(out['exit_dt'])
    return out


def make_setup(kind, direction, signal_n, confirm_n, entry, stop, bars, reason, key=False) -> Setup:
    trigger = entry  # already includes the tick beyond the signal extreme
    fill_n, fill = find_fill(bars, signal_n, direction, trigger)
    triggered = fill_n is not None
    r = measure_r(bars, fill_n, fill, stop, direction) if triggered else None
    return Setup(
        kind=kind, direction=direction, title=KIND_TITLE[kind],
        signal_n=signal_n, confirm_n=confirm_n, fill_n=fill_n,
        entry=trigger, stop=stop, fill=fill, r=r, triggered=triggered,
        reason=reason, key=key,
    )


def detect_opening_reversal(bars: list[Bar], prior: float) -> list[Setup]:
    out = []
    last = min(len(bars), OPENING_WINDOW)
    # long: consecutive down, probe, bullish close, lower wick, upper half
    for i in range(2, last):
        b = bars[i]
        run = _consec_run(bars, i, bear=True)
        if len(run) < 2:
            continue
        run_low = min(bars[j].l for j in run)
        if not (b.l < run_low and b.bull and valid_wick(b.lower_wick, b.body, b.c) and b.upper_half()):
            continue
        day_low = min(x.l for x in bars[:i + 1])
        entry = b.h + tick(b.h)
        stop = day_low - tick(day_low)
        reason = [
            '开盘后连续阴线，第 %d 根探出新低并收阳，下影线明确。' % b.n,
            '买在该根高点上方，止损放在当时日低下方。',
        ]
        out.append(make_setup('or_long', 'long', b.n, None, entry, stop, bars, reason))
        break
    for i in range(2, last):
        b = bars[i]
        run = _consec_run(bars, i, bear=False)
        if len(run) < 2:
            continue
        run_high = max(bars[j].h for j in run)
        if not (b.h > run_high and b.bear and valid_wick(b.upper_wick, b.body, b.c) and b.lower_half()):
            continue
        day_high = max(x.h for x in bars[:i + 1])
        entry = b.l - tick(b.l)
        stop = day_high + tick(day_high)
        reason = [
            '开盘后连续阳线，第 %d 根探出新高并收阴，上影线明确。' % b.n,
            '卖在该根低点下方，止损放在当时日高上方。',
        ]
        out.append(make_setup('or_short', 'short', b.n, None, entry, stop, bars, reason))
        break
    return out


def detect_first_entry(bars: list[Bar], box: Box) -> list[Setup]:
    if box is None:
        return []
    out = []
    # long at lower edge, after bounce, once the box has at least 4 bars
    for i in range(box.start_n - 1, box.end_n):
        b = bars[i]
        if b.n < box.start_n + MIN_BOX_BARS_FOR_FIRST - 1:
            continue
        hi, lo = running_box(bars, box.start_n, b.n)
        if not in_lower_zone(b, lo, hi):
            continue
        if not (b.bull or (valid_wick(b.lower_wick, b.body, b.c) and b.upper_half())):
            continue
        entry = b.h + tick(b.h)
        stop = min(b.l, lo) - tick(min(b.l, lo))
        reason = [
            '整理箱下沿的第一次尝试，信号在第 %d 根。' % b.n,
            '买破该根高点，止损放箱沿下方。第一次入场事后常是陷阱。',
        ]
        out.append(make_setup('first_long', 'long', b.n, None, entry, stop, bars, reason))
        break
    for i in range(box.start_n - 1, box.end_n):
        b = bars[i]
        if b.n < box.start_n + MIN_BOX_BARS_FOR_FIRST - 1:
            continue
        hi, lo = running_box(bars, box.start_n, b.n)
        if not in_upper_zone(b, lo, hi):
            continue
        if not (b.bear or (valid_wick(b.upper_wick, b.body, b.c) and b.lower_half())):
            continue
        entry = b.l - tick(b.l)
        stop = max(b.h, hi) + tick(max(b.h, hi))
        reason = [
            '整理箱上沿的第一次尝试，信号在第 %d 根。' % b.n,
            '卖破该根低点，止损放箱沿上方。第一次入场事后常是陷阱。',
        ]
        out.append(make_setup('first_short', 'short', b.n, None, entry, stop, bars, reason))
        break
    return out


def _hold_clusters(indices, third_ok, next_ok, bars):
    """Yield (i1, i2, i3) 0-based hold indices forming a valid 3-bar cluster."""
    # indices are 0-based bar positions that qualify as holds, sorted
    n = len(indices)
    for a in range(n):
        for b in range(a + 1, n):
            if indices[b] - indices[a] > CLUSTER_GAP:
                break
            for c in range(b + 1, n):
                if indices[c] - indices[b] > CLUSTER_GAP:
                    break
                if indices[c] - indices[a] > CLUSTER_SPAN:
                    break
                i3 = indices[c]
                if not third_ok(i3):
                    continue
                if i3 + 1 >= len(bars):
                    continue
                if next_ok(i3, i3 + 1):
                    yield indices[a], indices[b], i3


def detect_second_entry(bars: list[Bar], box: Box, firsts: list[Setup]) -> list[Setup]:
    if box is None:
        return []
    out = []
    had_first_long = any(s.kind == 'first_long' for s in firsts)
    had_first_short = any(s.kind == 'first_short' for s in firsts)
    # Also treat a prior lower-zone test as satisfying "at least one test"
    def any_lower_test_before(n):
        if had_first_long and any(s.signal_n < n for s in firsts if s.kind == 'first_long'):
            return True
        for i in range(box.start_n - 1, n - 1):
            hi, lo = running_box(bars, box.start_n, bars[i].n)
            if in_lower_zone(bars[i], lo, hi):
                return True
        return False

    def any_upper_test_before(n):
        if had_first_short and any(s.signal_n < n for s in firsts if s.kind == 'first_short'):
            return True
        for i in range(box.start_n - 1, n - 1):
            hi, lo = running_box(bars, box.start_n, bars[i].n)
            if in_upper_zone(bars[i], lo, hi):
                return True
        return False

    # long clusters
    holds = []
    for i in range(box.start_n - 1, box.end_n):
        hi, lo = running_box(bars, box.start_n, bars[i].n)
        if in_lower_zone(bars[i], lo, hi):
            holds.append(i)

    def third_long(i3):
        b = bars[i3]
        return b.bull and b.upper_half()

    def next_long(i3, i4):
        sig, nxt = bars[i3], bars[i4]
        ema = sig.ema
        hi, lo = running_box(bars, box.start_n, sig.n)
        if nxt.c < lo - break_pad(lo):
            return False
        if nxt.h < ema:
            return False
        return nxt.upper_half() or nxt.c >= sig.c

    for i1, i2, i3 in _hold_clusters(holds, third_long, next_long, bars):
        sig = bars[i3]
        if not any_lower_test_before(sig.n):
            continue
        hi, lo = running_box(bars, box.start_n, sig.n)
        cluster_low = min(bars[i1].l, bars[i2].l, sig.l, lo)
        entry = sig.h + tick(sig.h)
        stop = cluster_low - tick(cluster_low)
        reason = [
            '区间下沿三根守住，第 %d 根收阳；下一根收回 EMA20。' % sig.n,
            '关键第二次入场：买破信号根高点，止损放守住簇下方。',
        ]
        out.append(make_setup('second_long', 'long', sig.n, sig.n + 1, entry, stop, bars, reason, key=True))
        break

    holds_s = []
    for i in range(box.start_n - 1, box.end_n):
        hi, lo = running_box(bars, box.start_n, bars[i].n)
        if in_upper_zone(bars[i], lo, hi):
            holds_s.append(i)

    def third_short(i3):
        b = bars[i3]
        return b.bear and b.lower_half()

    def next_short(i3, i4):
        sig, nxt = bars[i3], bars[i4]
        ema = sig.ema
        hi, lo = running_box(bars, box.start_n, sig.n)
        if nxt.c > hi + break_pad(hi):
            return False
        if nxt.l > ema:
            return False
        return nxt.lower_half() or nxt.c <= sig.c

    for i1, i2, i3 in _hold_clusters(holds_s, third_short, next_short, bars):
        sig = bars[i3]
        if not any_upper_test_before(sig.n):
            continue
        hi, lo = running_box(bars, box.start_n, sig.n)
        cluster_high = max(bars[i1].h, bars[i2].h, sig.h, hi)
        entry = sig.l - tick(sig.l)
        stop = cluster_high + tick(cluster_high)
        reason = [
            '区间上沿三根守住，第 %d 根收阴；下一根跌破 EMA20。' % sig.n,
            '关键第二次入场：卖破信号根低点，止损放守住簇上方。',
        ]
        out.append(make_setup('second_short', 'short', sig.n, sig.n + 1, entry, stop, bars, reason, key=True))
        break
    return out


def detect_pullback(bars: list[Bar], box: Box) -> list[Setup]:
    if box is None or box.breakout_n is None or box.breakout_dir is None:
        return []
    out = []
    bo = box.breakout_n - 1
    if box.breakout_dir == 'up':
        # first shallow pullback that never breaks EMA20
        start = bo + 1
        if start >= len(bars):
            return []
        # walk until a bar makes a low below the breakout close — that's the start of a pullback
        i = start
        # allow the pullback to begin immediately
        pb_end_limit = len(bars)
        # find first wave: from first bar with l < breakout close, extend while l >= ema
        # A pullback needs at least one bar that does not make a new high and is
        # bearish (or closes in the lower half). A continuation bar with a small
        # lower wick is not a pullback.
        wave = []
        began = False
        bo_high = max(b.h for b in bars[max(0, bo - 1):bo + 1])
        for j in range(start, len(bars)):
            b = bars[j]
            if not began:
                is_pb_bar = b.bear or (b.h < bo_high and b.lower_half())
                if is_pb_bar and b.l < bars[bo].c:
                    began = True
                    if b.l < b.ema:
                        return []
                    wave.append(j)
                elif b.l < b.ema:
                    return []
                else:
                    bo_high = max(bo_high, b.h)
                continue
            if b.l < b.ema:
                return []  # deep pullback, cancel
            wave.append(j)
            if len(wave) >= 1 and b.bull and any(bars[k].bear for k in wave):
                break
        if not began or not wave:
            return []
        # end bar: last bar of the wave that is either the trough or the first bullish after the trough
        trough_j = min(wave, key=lambda k: bars[k].l)
        end_j = None
        for j in wave:
            if j >= trough_j and (bars[j].bull or (valid_wick(bars[j].lower_wick, bars[j].body, bars[j].c) and bars[j].upper_half())):
                if bars[j].l >= bars[j].ema:
                    end_j = j
                    break
        if end_j is None:
            return []
        end = bars[end_j]
        pb_low = min(bars[k].l for k in wave if k <= end_j)
        if end.l < end.ema:
            return []
        entry = end.h + tick(end.h)
        stop = pb_low - tick(pb_low)
        reason = [
            '向上突破后第一次回踩，第 %d 根结束，低点始终站在 EMA20 之上。' % end.n,
            '买在结束根高点上方，止损放在回踩最低价下方。',
        ]
        out.append(make_setup('pb_long', 'long', end.n, None, entry, stop, bars, reason))
    else:
        start = bo + 1
        if start >= len(bars):
            return []
        wave = []
        began = False
        for j in range(start, len(bars)):
            b = bars[j]
            if not began:
                if b.h > bars[bo].c:
                    began = True
                    if b.h > b.ema:
                        return []
                    wave.append(j)
                continue
            if b.h > b.ema:
                return []
            wave.append(j)
            if len(wave) >= 1 and b.bear:
                break
        if not began or not wave:
            return []
        peak_j = max(wave, key=lambda k: bars[k].h)
        end_j = None
        for j in wave:
            if j >= peak_j and (bars[j].bear or (valid_wick(bars[j].upper_wick, bars[j].body, bars[j].c) and bars[j].lower_half())):
                if bars[j].h <= bars[j].ema:
                    end_j = j
                    break
        if end_j is None:
            return []
        end = bars[end_j]
        pb_high = max(bars[k].h for k in wave if k <= end_j)
        entry = end.l - tick(end.l)
        stop = pb_high + tick(pb_high)
        reason = [
            '向下突破后第一次反弹，第 %d 根结束，高点始终压在 EMA20 之下。' % end.n,
            '卖在结束根低点下方，止损放在反弹最高价上方。',
        ]
        out.append(make_setup('pb_short', 'short', end.n, None, entry, stop, bars, reason))
    return out


def apply_cooldown(setups: list[Setup]) -> list[Setup]:
    kept = []
    last_signal = {}
    for s in sorted(setups, key=lambda x: (x.signal_n, x.kind)):
        key = (s.kind, s.direction)
        prev = last_signal.get(key)
        if prev is not None and s.signal_n < prev + COOLDOWN_BARS:
            continue
        kept.append(s)
        last_signal[key] = s.signal_n
    return kept


def star_best(setups: list[Setup]) -> list[Setup]:
    scored = [s for s in setups if s.triggered and s.r is not None]
    if not scored:
        return setups
    # highest R, tie-break key second entry, then earlier
    def keyfn(s):
        return (s.r, 1 if s.key else 0, -s.signal_n)
    best = max(scored, key=keyfn)
    best.starred = True
    return setups


# ---------------------------------------------------------------------------
# Price-action setups added 2026-12-18 from the 12/16 & 12/17 SPY 5-minute
# price-action recaps (long/short symmetric). Entry = signal bar extreme +/- 0.01,
# stop = signal bar opposite extreme -/+ 0.01, fills/R exactly as the v1 rules.
# ---------------------------------------------------------------------------

PA_TICK = 0.01
PA_GAP_MIN = 0.003          # 高开首阳 / 低开首阴: gap >= 0.3%
PA_PC_GAP_MIN = 0.002       # 跌回昨收 / 反弹昨收: gap >= 0.2%
PA_KINDS = (
    'gap1_long', 'gap1_short', 'pc_long', 'pc_short', 'fb_long', 'fb_short',
    'fp_long', 'fp_short', 'rb_long', 'rb_short', 'er_long', 'er_short',
)


def _pa_px(x: float) -> float:
    return round(x + 1e-9, 2)


def _pa_atr(bars, i, n=14) -> float:
    seg = bars[max(0, i - n):i]
    if not seg:
        return 0.0
    return sum(y.h - y.l for y in seg) / len(seg)


def _pa_long(kind, b, bars, reason):
    return make_setup(kind, 'long', b.n, None, _pa_px(b.h + PA_TICK), _pa_px(b.l - PA_TICK), bars, reason)


def _pa_short(kind, b, bars, reason):
    return make_setup(kind, 'short', b.n, None, _pa_px(b.l - PA_TICK), _pa_px(b.h + PA_TICK), bars, reason)


def detect_pa_gap_first(bars, prior) -> list[Setup]:
    """高开第一根收阳: gap up, bar 1 opens near its low and closes strong bullish;
    buy above bar 1 high, stop below bar 1 low. Mirror 低开第一根收阴."""
    if not bars or not prior:
        return []
    x = bars[0]
    g = x.o / prior - 1.0
    rg = x.h - x.l
    if rg <= 0:
        return []
    out = []
    if g >= PA_GAP_MIN and x.bull and (x.o - x.l) <= 0.30 * rg and (x.c - x.l) >= 0.65 * rg:
        out.append(_pa_long('gap1_long', x, bars, [
            '高开 %.1f%%，第 1 根开在最低附近并强势收阳。' % (g * 100),
            '突破第 1 根高点做多，止损放在第 1 根低下方。',
        ]))
    if g <= -PA_GAP_MIN and x.bear and (x.h - x.o) <= 0.30 * rg and (x.h - x.c) >= 0.65 * rg:
        out.append(_pa_short('gap1_short', x, bars, [
            '低开 %.1f%%，第 1 根开在最高附近并弱势收阴。' % (abs(g) * 100),
            '跌破第 1 根低点做空，止损放在第 1 根高上方。',
        ]))
    return out


def detect_pa_prior_close(bars, prior) -> list[Setup]:
    """高开后跌回昨收企稳: gap up, price falls back to the prior close within the
    first 30 minutes, a bullish bar probes the prior close and closes back above it.
    Mirror 低开反弹昨收受阻."""
    if len(bars) < 2 or not prior:
        return []
    g = bars[0].o / prior - 1.0
    out = []
    if g >= PA_PC_GAP_MIN:
        for i in range(1, min(6, len(bars))):
            x = bars[i]
            lo = min(y.l for y in bars[:i + 1])
            if lo <= prior * 1.0010 and x.bull and x.c > prior and x.l <= prior * 1.0012 and x.upper_half():
                out.append(_pa_long('pc_long', x, bars, [
                    '高开后前 30 分钟跌回昨收 %.2f 附近，第 %d 根下探 %.2f 后收阳。' % (prior, x.n, x.l),
                    '突破该根高点做多，止损放在该根低下方。',
                ]))
                break
            if x.c < prior * (1 - 0.0015):
                break
    if g <= -PA_PC_GAP_MIN:
        for i in range(1, min(6, len(bars))):
            x = bars[i]
            hi = max(y.h for y in bars[:i + 1])
            if hi >= prior * 0.9990 and x.bear and x.c < prior and x.h >= prior * 0.9988 and x.lower_half():
                out.append(_pa_short('pc_short', x, bars, [
                    '低开后前 30 分钟反弹到昨收 %.2f 附近，第 %d 根上探 %.2f 后收阴。' % (prior, x.n, x.h),
                    '跌破该根低点做空，止损放在该根高上方。',
                ]))
                break
            if x.c > prior * (1 + 0.0015):
                break
    return out


def detect_pa_failed_break(bars) -> list[Setup]:
    """跌破低点失败 / 假跌破收回: after >= 3 bearish bars, a bar makes a new session
    low but closes bullish in its upper part (MTR B). Mirror for new session highs."""
    out = []
    nb = 3
    for i in range(6, len(bars)):
        x = bars[i]
        rg = x.h - x.l
        if rg <= 0:
            continue
        prev = bars[i - nb:i]
        pl = min(y.l for y in bars[:i])
        ph = max(y.h for y in bars[:i])
        if x.l < pl and all(y.bear for y in prev) and x.bull and (x.c - x.l) / rg >= 0.6:
            out.append(_pa_long('fb_long', x, bars, [
                '连续阴线后第 %d 根跌破前低 %.2f，当根收回并收阳。' % (x.n, pl),
                '突破该根高点做多，止损放在该根低下方。',
            ]))
        if x.h > ph and all(y.bull for y in prev) and x.bear and (x.h - x.c) / rg >= 0.6:
            out.append(_pa_short('fb_short', x, bars, [
                '连续阳线后第 %d 根突破前高 %.2f，当根回落并收阴。' % (x.n, ph),
                '跌破该根低点做空，止损放在该根高上方。',
            ]))
    return out


def detect_pa_first_pullback(bars) -> list[Setup]:
    """强趋势第一次浅回调: in an uptrend (bars above a rising EMA20) the first
    pause of >= 3 bars that stays above EMA20, then a bullish bar closing above the
    previous bar high. Mirror 弱趋势第一次反弹. Only the first of each side."""
    out = []
    done_l = done_s = False
    for i in range(4, min(len(bars), 48)):
        x = bars[i]
        if not done_l and x.bull and x.c > bars[i - 1].h:
            j, cnt = i - 1, 0
            while j > 0 and bars[j].h <= max(y.h for y in bars[max(0, j - 3):j]):
                cnt += 1
                j -= 1
            if cnt >= 3:
                seg = bars[i - cnt:i + 1]
                if (all(y.l > y.ema for y in seg) and x.c > x.ema
                        and bars[i - cnt].ema > bars[max(0, i - cnt - 6)].ema):
                    plo = min(y.l for y in seg)
                    out.append(_pa_long('fp_long', x, bars, [
                        '强势上涨后横盘回调 %d 根，最低 %.2f 仍在 EMA20 上方，第 %d 根收阳。' % (cnt, plo, x.n),
                        '突破该根高点做多，止损放在该根低下方。',
                    ]))
                    done_l = True
        if not done_s and x.bear and x.c < bars[i - 1].l:
            j, cnt = i - 1, 0
            while j > 0 and bars[j].l >= min(y.l for y in bars[max(0, j - 3):j]):
                cnt += 1
                j -= 1
            if cnt >= 3:
                seg = bars[i - cnt:i + 1]
                if (all(y.h < y.ema for y in seg) and x.c < x.ema
                        and bars[i - cnt].ema < bars[max(0, i - cnt - 6)].ema):
                    phi = max(y.h for y in seg)
                    out.append(_pa_short('fp_short', x, bars, [
                        '弱势下跌后横盘反弹 %d 根，最高 %.2f 仍在 EMA20 下方，第 %d 根收阴。' % (cnt, phi, x.n),
                        '跌破该根低点做空，止损放在该根高上方。',
                    ]))
                    done_s = True
    return out


def detect_pa_range_breakout(bars) -> list[Setup]:
    """午盘震荡区间突破: a tight consolidation of 12-30 bars (range <= 3.2x ATR)
    after the first ~90 minutes, then a bullish bar breaks and closes at/above the
    range top. Mirror downward. Stop at the breakout bar's opposite extreme."""
    out = []
    last = -99
    for i in range(18, len(bars)):
        x = bars[i]
        best = None
        for L in range(30, 11, -1):
            a = i - L
            if a < 6:
                continue
            win = bars[a:i]
            hi = max(y.h for y in win)
            lo = min(y.l for y in win)
            A = _pa_atr(bars, i)
            if A > 0 and hi - lo <= 3.2 * A:
                best = (hi, lo, L)
                break
        if best is None or i - last <= 6:
            continue
        hi, lo, L = best
        if x.bull and x.h > hi and x.c >= hi - 0.05 * (hi - lo) and bars[i - 1].c < hi:
            out.append(_pa_long('rb_long', x, bars, [
                '此前 %d 根在 %.2f–%.2f 横盘，第 %d 根向上突破并收在区间上沿。' % (L, lo, hi, x.n),
                '突破该根高点做多，止损放在该根低下方。',
            ]))
            last = i
        elif x.bear and x.l < lo and x.c <= lo + 0.05 * (hi - lo) and bars[i - 1].c > lo:
            out.append(_pa_short('rb_short', x, bars, [
                '此前 %d 根在 %.2f–%.2f 横盘，第 %d 根向下跌破并收在区间下沿。' % (L, lo, hi, x.n),
                '跌破该根低点做空，止损放在该根高上方。',
            ]))
            last = i
    return out


def detect_pa_ema_reclaim(bars) -> list[Setup]:
    """强趋势回踩 EMA20 后收回: on a strong uptrend day (>= 80% of closes above
    EMA20 before the first dip under it), a bullish bar closes back above EMA20
    after a pullback below it. The first reclaim counts only if price stayed below
    EMA20 for >= 3 bars and the signal closes above the previous bar high; later
    reclaims (after a bounce and a second dip) count directly. Mirror for shorts."""
    out = []
    n = len(bars)
    for i in range(12, n):
        x = bars[i]
        p = bars[i - 1]
        for d in ('long', 'short'):
            if d == 'long':
                ok = x.bull and x.c > x.ema and p.c <= p.ema
            else:
                ok = x.bear and x.c < x.ema and p.c >= p.ema
            if not ok:
                continue
            j = i - 1
            first = None
            if d == 'long':
                while j > 0 and bars[j].c <= bars[j].ema:
                    j -= 1
                for q in range(1, i):
                    if bars[q].c < bars[q].ema and bars[q - 1].c >= bars[q - 1].ema:
                        first = q
                        break
                pre = bars[:first] if first is not None else bars[:i]
                frac = sum(1 for y in pre if y.c > y.ema) / max(1, len(pre))
            else:
                while j > 0 and bars[j].c >= bars[j].ema:
                    j -= 1
                for q in range(1, i):
                    if bars[q].c > bars[q].ema and bars[q - 1].c <= bars[q - 1].ema:
                        first = q
                        break
                pre = bars[:first] if first is not None else bars[:i]
                frac = sum(1 for y in pre if y.c < y.ema) / max(1, len(pre))
            if not (frac >= 0.8 and len(pre) >= 12):
                continue
            later = first is not None and first < j + 1
            if not later:
                spell = i - 1 - j
                beyond = (x.c > p.h) if d == 'long' else (x.c < p.l)
                if spell < 3 or not beyond:
                    continue
            if d == 'long':
                dlo = min(y.l for y in bars[j + 1:i + 1])
                out.append(_pa_long('er_long', x, bars, [
                    '强趋势中回踩 EMA20 至 %.2f，第 %d 根收阳重新站上均线。' % (dlo, x.n),
                    '突破该根高点做多，止损放在该根低下方。',
                ]))
            else:
                dhi = max(y.h for y in bars[j + 1:i + 1])
                out.append(_pa_short('er_short', x, bars, [
                    '弱趋势中反抽 EMA20 至 %.2f，第 %d 根收阴重新跌回均线下。' % (dhi, x.n),
                    '跌破该根低点做空，止损放在该根高上方。',
                ]))
    return out


def pa_trap_reason(s: Setup, bars) -> str | None:
    """Trap filters from the recap '不该追 / 不该做' notes.
    1) 不追均线下方弱反弹做多: long (other than the support / failed-break setups)
       whose signal bar closes below EMA20 after >= 3 consecutive bearish bars.
       Mirror: short above EMA20 after >= 3 consecutive bullish bars.
    2) 强趋势日全天第一次跌破 EMA20 不直接做空: short on the day's first close below
       EMA20 when >= 80% of earlier closes were above EMA20. Mirror for longs."""
    i = s.signal_n - 1
    if i < 0 or i >= len(bars):
        return None
    x = bars[i]
    if s.direction == 'long':
        if s.kind not in ('pc_long', 'fb_long', 'gap1_long', 'er_long') and x.c < x.ema:
            k = i - 1
            run = 0
            while k >= 0 and bars[k].bear:
                run += 1
                k -= 1
            if run >= 3:
                return '均线下方弱反弹：信号收在 EMA20 下方，之前连续 %d 根阴线' % run
        if i >= 1 and x.c > x.ema and bars[i - 1].c <= bars[i - 1].ema:
            first = None
            for q in range(1, i + 1):
                if bars[q].c > bars[q].ema and bars[q - 1].c <= bars[q - 1].ema:
                    first = q
                    break
            if first == i and i >= 6:
                pre = bars[:i]
                frac = sum(1 for y in pre if y.c < y.ema) / len(pre)
                if frac >= 0.8:
                    return '强下跌趋势日第一次站上 EMA20，不直接做多'
        return None
    if s.kind not in ('pc_short', 'fb_short', 'gap1_short', 'er_short') and x.c > x.ema:
        k = i - 1
        run = 0
        while k >= 0 and bars[k].bull:
            run += 1
            k -= 1
        if run >= 3:
            return '均线上方弱回落：信号收在 EMA20 上方，之前连续 %d 根阳线' % run
    if i >= 1 and x.c < x.ema and bars[i - 1].c >= bars[i - 1].ema:
        first = None
        for q in range(1, i + 1):
            if bars[q].c < bars[q].ema and bars[q - 1].c >= bars[q - 1].ema:
                first = q
                break
        if first == i and i >= 6:
            pre = bars[:i]
            frac = sum(1 for y in pre if y.c > y.ema) / len(pre)
            if frac >= 0.8:
                return '强上涨趋势日第一次跌破 EMA20，不直接做空'
    return None


def detect_price_action(sess: SessionData) -> list[Setup]:
    bars = sess.bars
    out = []
    out += detect_pa_gap_first(bars, sess.prior_close)
    out += detect_pa_prior_close(bars, sess.prior_close)
    out += detect_pa_failed_break(bars)
    out += detect_pa_first_pullback(bars)
    out += detect_pa_range_breakout(bars)
    out += detect_pa_ema_reclaim(bars)
    return out


def detect_all(sess: SessionData) -> tuple[list[Setup], Box | None, str, int]:
    bars = sess.bars
    drive, ext_n = detect_drive(bars)
    bounce_n = detect_bounce(bars, drive, ext_n, sess.prior_close)
    box = detect_box(bars, bounce_n) if bounce_n else None
    setups = []
    setups += detect_opening_reversal(bars, sess.prior_close)
    firsts = detect_first_entry(bars, box) if box else []
    setups += firsts
    setups += detect_second_entry(bars, box, firsts) if box else []
    setups += detect_pullback(bars, box) if box else []
    setups = apply_cooldown(setups)
    # price-action setups (12/16 & 12/17 recaps). When a price-action setup lands on
    # the same signal bar and direction as an older setup, keep the price-action one
    # (same idea, named after the recap pattern). No cooldown across price-action
    # setups: e.g. 12/16 SPY 区间突破 bar 50 comes 11 bars after bar 39.
    pa = []
    seen = set()
    for s in sorted(detect_price_action(sess), key=lambda x: (x.signal_n, x.kind)):
        if (s.direction, s.signal_n) in seen:
            continue
        seen.add((s.direction, s.signal_n))
        pa.append(s)
    setups = [s for s in setups if (s.direction, s.signal_n) not in seen]
    setups += pa
    setups = [s for s in setups if pa_trap_reason(s, bars) is None]
    setups = sorted(setups, key=lambda s: s.signal_n)
    setups = star_best(setups)
    return setups, box, drive, ext_n


# ---------------------------------------------------------------------------
# Narrative
# ---------------------------------------------------------------------------

def _gap_parts(open_px: float, prior: float) -> tuple[float, str, str]:
    gap = (open_px / prior - 1.0) * 100.0
    if gap <= -GAP_MIN * 100:
        return gap, '跳空低开 %.1f%%' % abs(gap), '昨收 %.2f（缺口上沿）' % prior
    if gap >= GAP_MIN * 100:
        return gap, '跳空高开 %.1f%%' % gap, '昨收 %.2f（缺口下沿）' % prior
    return gap, '平开', '昨收 %.2f' % prior


def opening_phrase(bars, drive, ext_n, setups) -> str:
    has_or_long = any(s.kind == 'or_long' for s in setups)
    has_or_short = any(s.kind == 'or_short' for s in setups)
    first = bars[0]
    hour = bars[:min(OPENING_WINDOW, len(bars))]
    hh, ll = max(b.h for b in hour), min(b.l for b in hour)
    rng = max(hh - ll, tick(first.o))
    open_is_high = (hh - first.o) <= max(0.15 * rng, 0.0015 * first.o)
    open_is_low = (first.o - ll) <= max(0.15 * rng, 0.0015 * first.o)
    if drive == 'down':
        if has_or_long:
            if open_is_high:
                return '高开低走探底反转'
            if first.bear and (first.o - first.c) / first.o > 0.004:
                return '急跌反转'
            return '低走后反转'
        if open_is_high:
            return '高开低走探底'
        if first.o > first.c:
            return '低开低走'
        return '开盘回落'
    else:
        if has_or_short:
            if open_is_low:
                return '低开高走冲高回落'
            return '急涨回落'
        if first.bull:
            return '高开上冲'
        return '高开低走'


def after_break_phrase(sess: SessionData, box: Box | None, drive: str) -> str | None:
    if box is None:
        return None
    bars = sess.bars
    prior = sess.prior_close
    close = bars[-1].c
    high = max(b.h for b in bars)
    low = min(b.l for b in bars)
    open_px = bars[0].o
    if box.breakout_n is None:
        return '收在区间内'
    # gap fill: toward prior close
    if open_px < prior:
        # gap down, fill is rally toward prior
        if high >= prior - tick(prior):
            return '完全回补缺口'
        # entered the gap (traded above the open, toward prior)
        if high > open_px + (prior - open_px) * 0.5:
            return '突破后一路回补缺口'
        return '突破后继续上冲' if close >= bars[box.breakout_n - 1].c else '突破后冲高回落'
    if open_px > prior:
        if low <= prior + tick(prior):
            return '完全回补缺口'
        if close >= high - 0.15 * (high - low) and box.breakout_dir == 'up':
            return '突破后收于日高'
        if box.breakout_dir == 'up':
            return '突破后继续上冲' if close >= bars[box.breakout_n - 1].c else '突破后冲高回落'
        return '突破后向下回补缺口' if low < open_px else '向下突破'
    if box.breakout_dir == 'up':
        return '突破后继续上冲' if close >= bars[box.breakout_n - 1].c else '突破后冲高回落'
    return '向下突破'


def build_subtitle(sess: SessionData, setups: list[Setup], box: Box | None, drive: str, ext_n: int) -> str:
    parts = []
    gap, gap_txt, _ = _gap_parts(sess.bars[0].o, sess.prior_close)
    parts.append(gap_txt)
    parts.append(opening_phrase(sess.bars, drive, ext_n, setups))
    if box is not None:
        parts.append('磨了 %d 分钟' % box.minutes)
        aft = after_break_phrase(sess, box, drive)
        if aft:
            parts.append(aft)
    else:
        # still describe the close
        close, prior = sess.bars[-1].c, sess.prior_close
        if close > prior:
            parts.append('收涨')
        elif close < prior:
            parts.append('收跌')
    # drop accidental duplicates
    cleaned = []
    for p in parts:
        if not cleaned or cleaned[-1] != p:
            cleaned.append(p)
    return ' → '.join(cleaned)


def prior_label(sess: SessionData) -> str:
    _, _, lab = _gap_parts(sess.bars[0].o, sess.prior_close)
    return lab


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _setup_font():
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib import font_manager as fm
    fm.fontManager.addfont(FONT_PATH)
    name = fm.FontProperties(fname=FONT_PATH).get_name()
    plt.rcParams['font.family'] = name
    plt.rcParams['axes.unicode_minus'] = False
    return plt, fm.FontProperties(fname=FONT_PATH)


# palette
BG = '#F6F1E8'
INK = '#1C1916'
MUTED = '#5C564C'
RULE = '#D9D0C3'
GRID = '#E8E0D4'
UP = '#C44536'
DN = '#2C7A5A'
EMA_C = '#C9A227'
PRIOR_C = '#5A6E8C'
BOX_F = '#E8D48A'
BOX_E = '#C9A24A'
CARD_BG = '#FFFdf8'
STAR = '#C9A227'
PILL = '#EFE8DC'
RED_SOFT = '#C44536'
GRN_SOFT = '#2C7A5A'


def _fmt_px(x: float, sym: str) -> str:
    if sym == 'SPX':
        return '%.2f' % x
    return '%.2f' % x


def _fmt_r(r: float | None, triggered: bool) -> str:
    if not triggered or r is None:
        return '未触发'
    if r < 0:
        return '%.1fR' % r
    return '+%.1fR' % r


def _draw_indicator_panels(sess: SessionData, ax_rsi, ax_macd, ticks, fp) -> None:
    """RSI(14) and MACD(12,26,9) sub-panels under the price chart. Lines only."""
    from matplotlib.patches import Rectangle  # noqa: F401
    ind = session_indicators(sess)
    bars = sess.bars
    xs = [b.n for b in bars]
    RSI_C = '#6A4C93'
    DIF_C = '#1F3A5F'
    DEA_C = '#D9822B'

    def _style(a):
        a.set_facecolor(BG)
        a.yaxis.tick_right()
        a.tick_params(axis='both', colors=MUTED, labelsize=6.2, length=3, width=0.5)
        for sp in a.spines.values():
            sp.set_color(RULE)
            sp.set_linewidth(0.6)
        a.spines['top'].set_visible(False)
        a.spines['left'].set_visible(False)
        a.grid(axis='y', color=GRID, lw=0.5, zorder=0)
        a.set_axisbelow(True)

    # ---- RSI ----
    _style(ax_rsi)
    rsi = ind['rsi']
    ax_rsi.plot(xs, rsi, color=RSI_C, lw=1.2, zorder=4)
    for lvl in (70, 30):
        ax_rsi.axhline(lvl, color=MUTED, ls='--', lw=0.7, zorder=2)
    ax_rsi.axhline(50, color=GRID, lw=0.6, zorder=1)
    vals = [v for v in rsi if v == v]
    lo = min([25.0] + vals) - 3
    hi = max([75.0] + vals) + 3
    ax_rsi.set_ylim(max(0, lo), min(100, hi))
    ax_rsi.set_yticks([30, 50, 70])
    ax_rsi.tick_params(axis='x', labelbottom=False)
    ax_rsi.text(0.012, 1.04, 'RSI(14)', transform=ax_rsi.transAxes, ha='left', va='bottom',
                fontsize=6.8, color=RSI_C, fontproperties=fp, zorder=5, clip_on=False)
    if rsi and rsi[-1] == rsi[-1]:
        ax_rsi.text(0.075, 1.04, '%.1f' % rsi[-1], transform=ax_rsi.transAxes, ha='left', va='bottom',
                    fontsize=6.4, color=MUTED, fontproperties=fp, zorder=5, clip_on=False)

    # ---- MACD ----
    _style(ax_macd)
    dif, dea, hist = ind['dif'], ind['dea'], ind['hist']
    for x, hv in zip(xs, hist):
        if hv != hv:
            continue
        ax_macd.bar(x, hv, width=0.62, color=UP if hv >= 0 else DN, alpha=0.75, lw=0, zorder=3)
    ax_macd.plot(xs, dif, color=DIF_C, lw=1.1, zorder=4)
    ax_macd.plot(xs, dea, color=DEA_C, lw=1.1, zorder=4)
    ax_macd.axhline(0, color=MUTED, lw=0.6, zorder=2)
    allv = [v for v in list(dif) + list(dea) + list(hist) if v == v]
    if allv:
        m_lo, m_hi = min(allv + [0.0]), max(allv + [0.0])
        pad = (m_hi - m_lo) * 0.18 or 1.0
        ax_macd.set_ylim(m_lo - pad * 0.5, m_hi + pad * 0.6)
    ax_macd.set_xticks(ticks)
    ax_macd.set_xticklabels([str(t) for t in ticks])
    fmt = '%.2f' if sess.symbol != 'SPX' else '%.1f'
    ax_macd.yaxis.set_major_formatter(plt_formatter(fmt))
    x0 = 0.012
    t1 = ax_macd.text(x0, 1.04, 'MACD(12,26,9)', transform=ax_macd.transAxes, ha='left', va='bottom',
                      fontsize=6.8, color=INK, fontproperties=fp, zorder=5)
    fig = ax_macd.figure
    fig.canvas.draw()
    rend = fig.canvas.get_renderer()
    inv = ax_macd.transAxes.inverted()
    x0 = inv.transform((t1.get_window_extent(rend).x1, 0))[0] + 0.02
    t2 = ax_macd.text(x0, 1.04, 'DIF ' + (fmt % dif[-1] if dif[-1] == dif[-1] else '—'),
                      transform=ax_macd.transAxes, ha='left', va='bottom', fontsize=6.4, color=DIF_C,
                      fontproperties=fp, zorder=5)
    x0 = inv.transform((t2.get_window_extent(rend).x1, 0))[0] + 0.02
    t3 = ax_macd.text(x0, 1.04, 'DEA ' + (fmt % dea[-1] if dea[-1] == dea[-1] else '—'),
                      transform=ax_macd.transAxes, ha='left', va='bottom', fontsize=6.4, color=DEA_C,
                      fontproperties=fp, zorder=5)
    x0 = inv.transform((t3.get_window_extent(rend).x1, 0))[0] + 0.02
    if hist[-1] == hist[-1]:
        ax_macd.text(x0, 1.04, '柱 ' + fmt % hist[-1], transform=ax_macd.transAxes, ha='left', va='bottom',
                     fontsize=6.4, color=UP if hist[-1] >= 0 else DN, fontproperties=fp, zorder=5)


def plt_formatter(fmt):
    from matplotlib.ticker import FuncFormatter
    return FuncFormatter(lambda v, pos: fmt % v)


def render(sess: SessionData, setups: list[Setup], box: Box | None,
           drive: str, ext_n: int, out_path: Path, dpi: int = 200) -> Path:
    plt, fp = _setup_font()
    from matplotlib.patches import FancyBboxPatch, Rectangle, FancyArrowPatch
    from matplotlib.lines import Line2D
    import numpy as np

    bars = sess.bars
    # Subtitle describes the price action; keep it based on every detected setup.
    subtitle = build_subtitle(sess, setups, box, drive, ext_n)
    had_setups = bool(setups)
    # Winners only (default): a setup is drawn only if it triggered and ended
    # with a positive R. Stopped / negative / flat / untriggered setups get no
    # markers, labels, time tags or cards. Remaining setups are renumbered 1..n
    # in their original order.
    setups = [s for s in setups if s.triggered and s.r is not None and s.r > 0]
    title = '%s %s 5分钟 · 价格行为复盘' % (sess.session.strftime('%-m/%-d'), sess.symbol)
    # %-m may not work on all platforms; fallback
    title = '%d/%d %s 5分钟 · 价格行为复盘' % (sess.session.month, sess.session.day, sess.symbol)

    close = bars[-1].c
    prior = sess.prior_close
    chg = (close / prior - 1.0) * 100.0
    day_h = max(b.h for b in bars)
    day_l = min(b.l for b in bars)

    # Taller canvas: two indicator sub-panels (RSI, MACD) go under the price chart,
    # while the header, price chart and cards keep their previous absolute sizes.
    BASE_H = 10.24
    IND_H = 2.80
    FIG_H = BASE_H + IND_H
    fig = plt.figure(figsize=(7.68, FIG_H), dpi=dpi, facecolor=BG)
    ky = BASE_H / FIG_H  # old vertical fraction -> new vertical fraction
    # layout fractions from the top
    # title / subtitle / strip / chart / cards / footer
    n_cards = max(1, len(setups))
    card_cols = 2 if n_cards >= 2 else 1
    card_rows = int(math.ceil(n_cards / card_cols))
    footer_h = 0.035
    title_h = 0.105
    strip_h = 0.042
    gap = 0.012
    cards_h = {1: 0.155, 2: 0.275, 3: 0.365}[min(card_rows, 3)]
    # extra room for the entry/exit time line on each card (annotation only)
    cards_h += 0.016 * card_rows
    chart_bottom = footer_h + cards_h + gap + 0.01 + 0.014
    chart_top = 1.0 - title_h - strip_h - 0.02
    # positions in inches from the bottom
    cards_top_in = (footer_h + 0.008 + cards_h) * BASE_H
    label_zone_in = (chart_bottom - (footer_h + 0.008 + cards_h)) * BASE_H  # x labels + captions
    macd_bottom_in = cards_top_in + label_zone_in
    macd_h_in = 1.20
    panel_gap_in = 0.14
    rsi_h_in = 1.00
    rsi_bottom_in = macd_bottom_in + macd_h_in + panel_gap_in
    price_bottom_in = rsi_bottom_in + rsi_h_in + 0.16
    price_top_in = FIG_H - (1.0 - chart_top) * BASE_H
    ax = fig.add_axes([0.10, price_bottom_in / FIG_H, 0.86, (price_top_in - price_bottom_in) / FIG_H])
    ax_rsi = fig.add_axes([0.10, rsi_bottom_in / FIG_H, 0.86, rsi_h_in / FIG_H], sharex=ax)
    ax_macd = fig.add_axes([0.10, macd_bottom_in / FIG_H, 0.86, macd_h_in / FIG_H], sharex=ax)
    ax.set_facecolor(BG)

    xs = [b.n for b in bars]
    # candles
    width = 0.62
    for b in bars:
        color = UP if b.c >= b.o else DN
        ax.plot([b.n, b.n], [b.l, b.h], color=color, lw=0.9, solid_capstyle='butt', zorder=3)
        body_lo, body_hi = min(b.o, b.c), max(b.o, b.c)
        if abs(b.c - b.o) < tick(b.c) * 0.2:
            ax.plot([b.n - width / 2, b.n + width / 2], [b.c, b.c], color=color, lw=1.2, zorder=4)
        else:
            ax.add_patch(Rectangle(
                (b.n - width / 2, body_lo), width, max(body_hi - body_lo, 1e-6),
                facecolor=color, edgecolor=color, lw=0.4, zorder=4,
            ))

    # EMA20
    ax.plot(xs, [b.ema for b in bars], color=EMA_C, lw=1.5, zorder=5, label='EMA20', solid_capstyle='round')

    # prior close
    ax.axhline(prior, color=PRIOR_C, ls='--', lw=0.9, zorder=2)
    # y range
    ymin = min(day_l, prior)
    ymax = max(day_h, prior)
    pad = (ymax - ymin) * 0.10 or 1.0
    y0, y1 = ymin - pad * 0.6, ymax + pad * 1.15
    ax.set_ylim(y0, y1)
    ax.set_xlim(0.3, bars[-1].n + 0.7)

    # prior label on the right
    plab = prior_label(sess)
    ax.text(
        bars[-1].n + 0.35, prior, plab,
        ha='right', va='bottom', fontsize=7.2, color=PRIOR_C, fontproperties=fp,
        bbox=dict(boxstyle='round,pad=0.15', fc=BG, ec='none', alpha=0.85),
        zorder=6,
    )

    # consolidation box
    if box is not None:
        ax.add_patch(Rectangle(
            (box.start_n - 0.45, box.low),
            (box.end_n - box.start_n + 0.9),
            box.high - box.low,
            facecolor=BOX_F, edgecolor=BOX_E, lw=0.7, alpha=0.33, zorder=1,
        ))
        ax.text(
            box.start_n + 0.2,
            box.high - (box.high - box.low) * 0.06,
            '磨了 %d 分钟' % box.minutes,
            ha='left', va='top', fontsize=7.5, color='#7A6230', fontproperties=fp, zorder=6,
        )

    # short annotations
    def annot(n, text, va='bottom', dy=0.0, color=MUTED):
        b = bars[n - 1]
        y = b.h + (y1 - y0) * (0.018 + dy) if va == 'bottom' else b.l - (y1 - y0) * (0.018 + dy)
        ax.text(n, y, text, ha='center', va=va, fontsize=6.8, color=color, fontproperties=fp, zorder=7)

    gap, gap_txt, _ = _gap_parts(bars[0].o, prior)
    # put the gap tag just left of bar 1, at the open
    ax.text(
        0.55, bars[0].o, gap_txt.replace('跳空', '').strip(),
        ha='right', va='bottom', fontsize=6.8, color=MUTED, fontproperties=fp, zorder=7,
    )
    if drive == 'down' and ext_n > 1:
        mid_n = max(1, ext_n // 2)
        annot(mid_n, '急跌', va='top', color=DN, dy=0.008)
    elif drive == 'up' and ext_n > 1:
        mid_n = max(1, ext_n // 2)
        annot(mid_n, '急涨', va='bottom', color=UP, dy=0.008)
    if any(s.kind.startswith('or_') for s in setups):
        ors = next(s for s in setups if s.kind.startswith('or_'))
        annot(ors.signal_n, '反转', va='bottom' if ors.direction == 'long' else 'top', color=INK)
    if box is not None and box.breakout_n:
        phrase = '突破'
        ax.annotate(
            phrase, xy=(box.breakout_n, bars[box.breakout_n - 1].c),
            xytext=(box.breakout_n + 0.2, bars[box.breakout_n - 1].c + (y1 - y0) * 0.04),
            fontsize=7, color=INK, fontproperties=fp,
            arrowprops=dict(arrowstyle='-', color=MUTED, lw=0.5),
            zorder=7,
        )

    # numbered markers + 买/止损 labels (two-pass so close labels don't collide)
    label_jobs = []
    for k, s in enumerate(setups, 1):
        b = bars[s.signal_n - 1]
        if s.direction == 'long':
            my = b.l - (y1 - y0) * 0.028
            va = 'top'
        else:
            my = b.h + (y1 - y0) * 0.028
            va = 'bottom'
        ax.annotate(
            str(k), xy=(s.signal_n, b.l if s.direction == 'long' else b.h),
            xytext=(s.signal_n, my),
            ha='center', va='center', fontsize=7.5, color='white', fontproperties=fp, zorder=9,
            bbox=dict(boxstyle='circle,pad=0.17', fc='#1F3A5F', ec='white', lw=0.6),
            arrowprops=dict(arrowstyle='-', color='#1F3A5F', lw=0.6),
        )
        lab = '%s %s / 止损 %s' % (s.label_side, _fmt_px(s.entry, sess.symbol), _fmt_px(s.stop, sess.symbol))
        # Push labels *away* from other same-direction markers: earlier ones left, later ones right.
        same = [p for p in setups if p.direction == s.direction and p is not s]
        nearer_left = any(s.signal_n - p.signal_n <= 8 and p.signal_n < s.signal_n for p in same)
        nearer_right = any(p.signal_n - s.signal_n <= 8 and p.signal_n > s.signal_n for p in same)
        if nearer_left and not nearer_right:
            xoff = 3.0
        elif nearer_right and not nearer_left:
            xoff = -3.0
        elif nearer_left and nearer_right:
            xoff = 0.0
            # put it further below / above instead
        else:
            xoff = 2.6 if (k % 2 == 1) else -2.6
        lx = s.signal_n + xoff
        if lx < 1.3:
            lx, xoff = max(s.signal_n + 2.0, 2.0), abs(xoff) or 2.0
        if lx > bars[-1].n - 0.3:
            lx, xoff = s.signal_n - 2.0, -abs(xoff) or -2.0
        ha = 'left' if xoff > 0 else ('right' if xoff < 0 else 'center')
        ly = my - (y1 - y0) * 0.022 if s.direction == 'long' else my + (y1 - y0) * 0.022
        label_jobs.append((s, lab, lx, ly, ha, va))

    # If two labels still sit on a similar y and their x-anchors are < 14 bars apart, drop the later one further out.
    for i in range(len(label_jobs)):
        s, lab, lx, ly, ha, va = label_jobs[i]
        for j in range(i):
            s2, lab2, lx2, ly2, ha2, va2 = label_jobs[j]
            if s.direction != s2.direction:
                continue
            if abs(ly - ly2) < (y1 - y0) * 0.05 and abs(lx - lx2) < 14:
                if s.signal_n >= s2.signal_n:
                    ly = ly - (y1 - y0) * (0.035 if s.direction == 'long' else -0.035)
                    if ha == 'right':
                        ha, lx = 'left', s.signal_n + 3.0
                label_jobs[i] = (s, lab, lx, ly, ha, va)

    # 买/止损 labels are drawn later, after the entry/exit time tags, so they
    # can be moved away from every marker and label (see below).

    # entry / exit time labels (one tag per distinct entry or exit event)
    events = {}  # key -> dict(kind, n, px, dir, nums, tt)
    for k, s in enumerate(setups, 1):
        tt = trade_times(sess, s)
        if tt is None:
            continue
        ek = ('in', s.fill_n, round(tt['entry_px'], 4), s.direction)
        events.setdefault(ek, dict(kind='in', n=s.fill_n, px=tt['entry_px'], dir=s.direction, nums=[], tt=tt))
        events[ek]['nums'].append(k)
        xk = ('out', tt['exit_n'], round(tt['exit_px'], 4), s.direction, tt['exit_reason'])
        events.setdefault(xk, dict(kind='out', n=tt['exit_n'], px=tt['exit_px'], dir=s.direction, nums=[], tt=tt))
        events[xk]['nums'].append(k)
    if events:
        fig.canvas.draw()
        rend = fig.canvas.get_renderer()
        px_per_pt = fig.dpi / 72.0
        FS = 5.6

        def _bb(artist):
            try:
                bb = artist.get_window_extent(rend)
            except Exception:
                return None
            return bb

        obstacles = []
        for t in list(ax.texts):
            bb = _bb(t)
            if bb is not None:
                obstacles.append(bb)
        for ch in ax.get_children():
            if ch.__class__.__name__ == 'Annotation':
                bb = _bb(ch)
                if bb is not None:
                    obstacles.append(bb)
                if getattr(ch, 'arrow_patch', None) is not None:
                    bb = _bb(ch.arrow_patch)
                    if bb is not None:
                        obstacles.append(bb)
        ax_bb = ax.get_window_extent(rend)
        # candle segments in display coords
        candle_segs = []
        for b in bars:
            (x_d, y_lo), (_, y_hi) = ax.transData.transform([(b.n, b.l), (b.n, b.h)])
            half = abs(ax.transData.transform((b.n + width / 2, 0))[0] - ax.transData.transform((b.n, 0))[0])
            candle_segs.append((x_d - half, x_d + half, min(y_lo, y_hi), max(y_lo, y_hi)))
        (xa, ya), (xb_, yb_) = ax.transData.transform([(xs[0], bars[0].ema), (xs[-1], bars[-1].ema)])
        ema_pts = [tuple(ax.transData.transform((b.n, b.ema))) for b in bars]
        prior_y = ax.transData.transform((0, prior))[1]

        def _overlap(a, b, pad=1.5):
            return not (a.x1 + pad < b.x0 or b.x1 + pad < a.x0 or a.y1 + pad < b.y0 or b.y1 + pad < a.y0)

        def _hits_candles(bb):
            n = 0
            for x0, x1, y0_, y1_ in candle_segs:
                if x1 >= bb.x0 and x0 <= bb.x1 and y1_ >= bb.y0 and y0_ <= bb.y1:
                    n += 1
            return n

        def _hits_lines(bb):
            n = 0
            for (x0, y0_), (x1, y1_) in zip(ema_pts, ema_pts[1:]):
                if max(x0, x1) >= bb.x0 and min(x0, x1) <= bb.x1 and max(y0_, y1_) >= bb.y0 and min(y0_, y1_) <= bb.y1:
                    n += 1
            if bb.y0 <= prior_y <= bb.y1:
                n += 1
            return n

        from matplotlib.transforms import Bbox
        placed = []
        markers_drawn = []
        order = sorted(events.values(), key=lambda e: (e['n'], 0 if e['kind'] == 'in' else 1))
        for e in order:
            nums = ''.join(_circled(k) for k in e['nums'])
            tt = e['tt']
            if e['kind'] == 'in':
                txt = '%s入 %s ET' % (nums, tt['entry_dt'].astimezone(ET).strftime('%H:%M'))
                col = '#1F3A5F'
                mk = '^' if e['dir'] == 'long' else 'v'
            else:
                t_ = tt['exit_dt'].astimezone(ET).strftime('%H:%M')
                txt = '%s出 %s ET %s' % (nums, t_, tt['exit_reason'])
                col = '#8A4B08'
                mk = 'x'
            mx, my = ax.transData.transform((e['n'], e['px']))
            ax.plot([e['n']], [e['px']], marker=mk, ms=5.0 if mk != 'x' else 4.5,
                    mfc=col if mk != 'x' else 'none', mec=col if mk != 'x' else col,
                    mew=1.1, color=col, ls='none', zorder=10)
            probe = ax.text(0, 0, txt, fontsize=FS, fontproperties=fp, ha='left', va='bottom', alpha=0)
            tb = probe.get_window_extent(rend)
            tw, th = tb.width, tb.height
            probe.remove()
            gap_px = 5 * px_per_pt
            cands = []
            for dx_bars in (0, 1.5, -1.5, 3, -3, 5, -5, 7, -7, 9, -9):
                dxp = dx_bars * abs(ax.transData.transform((1, 0))[0] - ax.transData.transform((0, 0))[0])
                for side in ('above', 'below'):
                    for lvl in range(0, 7):
                        step = (th + 2.5 * px_per_pt) * lvl
                        if side == 'above':
                            cy = my + gap_px + step
                            y_anchor = cy
                            va = 'bottom'
                        else:
                            cy = my - gap_px - step
                            y_anchor = cy
                            va = 'top'
                        for ha in ('center', 'left', 'right'):
                            cx = mx + dxp
                            if ha == 'center':
                                x0 = cx - tw / 2
                            elif ha == 'left':
                                x0 = cx
                            else:
                                x0 = cx - tw
                            y0 = y_anchor if va == 'bottom' else y_anchor - th
                            bb = Bbox.from_extents(x0, y0, x0 + tw, y0 + th)
                            cost = abs(dx_bars) * 1.0 + lvl * 1.6 + (0 if ha == 'center' else 0.4)
                            cands.append((cost, bb, cx, y_anchor, ha, va))
            best = None
            for cost, bb, cx, ya_, ha, va in sorted(cands, key=lambda c: c[0]):
                if bb.x0 < ax_bb.x0 + 2 or bb.x1 > ax_bb.x1 - 2 or bb.y0 < ax_bb.y0 + 2 or bb.y1 > ax_bb.y1 - 2:
                    continue
                if any(_overlap(bb, o) for o in obstacles) or any(_overlap(bb, o) for o in placed):
                    continue
                # don't cover the marker itself
                mb = Bbox.from_extents(mx - 4, my - 4, mx + 4, my + 4)
                if _overlap(bb, mb, pad=0):
                    continue
                pen = 3.0 * _hits_candles(bb) + 0.8 * _hits_lines(bb)
                tot = cost + pen
                if best is None or tot < best[0]:
                    best = (tot, bb, cx, ya_, ha, va)
                if pen == 0 and cost <= cands[0][0] + 3:
                    break
            if best is None:
                best = sorted(cands, key=lambda c: c[0])[0]
            _, bb, cx, ya_, ha, va = best
            inv = ax.transData.inverted()
            tx, ty = inv.transform((cx, ya_))
            t = ax.text(
                tx, ty, txt, ha=ha, va=va, fontsize=FS, color=col, fontproperties=fp, zorder=11,
                bbox=dict(boxstyle='round,pad=0.18', fc=BG, ec=col, lw=0.45, alpha=0.92),
            )
            placed.append(bb)
            # thin leader from label edge to marker when the label is not right next to it
            lx = min(max(mx, bb.x0), bb.x1)
            ly = bb.y0 if my < bb.y0 else (bb.y1 if my > bb.y1 else my)
            if ((lx - mx) ** 2 + (ly - my) ** 2) ** 0.5 > 9 * px_per_pt:
                (dx0, dy0), (dx1, dy1) = inv.transform([(lx, ly), (mx, my)])
                ax.plot([dx0, dx1], [dy0, dy1], color=col, lw=0.45, alpha=0.8, zorder=10)

    # 买/止损 labels: keep the planned spot when it is clear; otherwise shift the
    # label to the nearest clear spot that avoids every marker (numbered circles
    # and their stems, entry/exit triangles and crosses), every text/time tag,
    # and labels already placed.
    if label_jobs:
        from matplotlib.transforms import Bbox as _Bbox
        fig.canvas.draw()
        _rend = fig.canvas.get_renderer()
        _ppt = fig.dpi / 72.0

        def _ov(a, b, pad=2.0):
            return not (a.x1 + pad < b.x0 or b.x1 + pad < a.x0 or a.y1 + pad < b.y0 or b.y1 + pad < a.y0)

        def _seg_hits(bb, p, q):
            # Liang-Barsky style clip of segment p-q against rectangle bb
            x0, y0_, x1, y1_ = bb.x0, bb.y0, bb.x1, bb.y1
            dx, dy = q[0] - p[0], q[1] - p[1]
            t0, t1 = 0.0, 1.0
            for pp, qq in ((-dx, p[0] - x0), (dx, x1 - p[0]), (-dy, p[1] - y0_), (dy, y1_ - p[1])):
                if pp == 0:
                    if qq < 0:
                        return False
                else:
                    r = qq / pp
                    if pp < 0:
                        if r > t1:
                            return False
                        t0 = max(t0, r)
                    else:
                        if r < t0:
                            return False
                        t1 = min(t1, r)
            return True

        _obs_boxes, _obs_segs = [], []
        for t in list(ax.texts):
            try:
                _obs_boxes.append(t.get_window_extent(_rend))
            except Exception:
                pass
        for ch in ax.get_children():
            if ch.__class__.__name__ == 'Annotation':
                try:
                    _obs_boxes.append(ch.get_window_extent(_rend))
                except Exception:
                    pass
                ap_ = getattr(ch, 'arrow_patch', None)
                bp_ = ch.get_bbox_patch() if hasattr(ch, 'get_bbox_patch') else None
                if bp_ is not None:
                    try:
                        _obs_boxes.append(bp_.get_window_extent(_rend))
                    except Exception:
                        pass
                if ap_ is not None:
                    try:
                        v = ap_.get_path().vertices
                        pts = ap_.get_transform().transform(v)
                        for a_, b_ in zip(pts, pts[1:]):
                            _obs_segs.append((tuple(a_), tuple(b_)))
                    except Exception:
                        pass
        for ln in ax.get_lines():
            mk = ln.get_marker()
            if mk not in (None, 'None', '', ' '):
                try:
                    xd, yd = ln.get_xdata(), ln.get_ydata()
                    if len(xd) <= 2:
                        for xx, yy in zip(xd, yd):
                            cx_, cy_ = ax.transData.transform((xx, yy))
                            rr = (ln.get_markersize() / 2.0 + 1.0) * _ppt
                            _obs_boxes.append(_Bbox.from_extents(cx_ - rr, cy_ - rr, cx_ + rr, cy_ + rr))
                    else:
                        pts = ax.transData.transform(list(zip(xd, yd)))
                        for a_, b_ in zip(pts, pts[1:]):
                            _obs_segs.append((tuple(a_), tuple(b_)))
                except Exception:
                    pass
        _axbb = ax.get_window_extent(_rend)
        _bx = abs(ax.transData.transform((1, 0))[0] - ax.transData.transform((0, 0))[0])
        _csegs = []
        for b in bars:
            (x_d, y_lo), (_, y_hi) = ax.transData.transform([(b.n, b.l), (b.n, b.h)])
            half = abs(ax.transData.transform((b.n + width / 2, 0))[0] - ax.transData.transform((b.n, 0))[0])
            _csegs.append((x_d - half, x_d + half, min(y_lo, y_hi), max(y_lo, y_hi)))
        _placed_lbl = []

        def _clear(bb):
            if bb.x0 < _axbb.x0 + 2 or bb.x1 > _axbb.x1 - 2 or bb.y0 < _axbb.y0 + 2 or bb.y1 > _axbb.y1 - 2:
                return False
            if any(_ov(bb, o) for o in _obs_boxes) or any(_ov(bb, o) for o in _placed_lbl):
                return False
            if any(_seg_hits(bb, p_, q_) for p_, q_ in _obs_segs):
                return False
            # keep the label off candle bodies and wicks so it stays readable
            return not any(x1 >= bb.x0 - 1.5 and x0 <= bb.x1 + 1.5 and y1_ >= bb.y0 - 1.5 and y0_ <= bb.y1 + 1.5
                           for x0, x1, y0_, y1_ in _csegs)

        for s, lab, lx, ly, ha, va in label_jobs:
            probe = ax.text(lx, ly, lab, ha=ha, va=va, fontsize=6.2, fontproperties=fp, alpha=0)
            tb = probe.get_window_extent(_rend)
            probe.remove()
            tw, th = tb.width, tb.height
            ax0, ay0 = ax.transData.transform((lx, ly))
            if ha == 'left':
                bx0 = ax0
            elif ha == 'right':
                bx0 = ax0 - tw
            else:
                bx0 = ax0 - tw / 2
            if va == 'bottom':
                by0 = ay0
            elif va == 'top':
                by0 = ay0 - th
            else:
                by0 = ay0 - th / 2
            base = _Bbox.from_extents(bx0, by0, bx0 + tw, by0 + th)
            chosen = (0.0, 0.0, base)
            if not _clear(base):
                step_y = th + 3.0 * _ppt
                cands = []
                for ix in range(-16, 17):
                    for iy in range(-8, 9):
                        if ix == 0 and iy == 0:
                            continue
                        ddx, ddy = ix * 0.5 * _bx, iy * 0.5 * step_y
                        bb = _Bbox.from_extents(base.x0 + ddx, base.y0 + ddy, base.x1 + ddx, base.y1 + ddy)
                        cost = abs(ix) * 0.5 * 1.0 + abs(iy) * 0.5 * 1.3
                        cands.append((cost, ddx, ddy, bb))
                cands.sort(key=lambda c: c[0])
                for cost, ddx, ddy, bb in cands:
                    if _clear(bb):
                        chosen = (ddx, ddy, bb)
                        break
            ddx, ddy, bb = chosen
            inv_ = ax.transData.inverted()
            nx, ny = inv_.transform((ax0 + ddx, ay0 + ddy))
            ax.text(
                nx, ny, lab,
                ha=ha, va=va, fontsize=6.2, color='#1F3A5F', fontproperties=fp, zorder=9,
            )
            _placed_lbl.append(bb)

    ax.yaxis.tick_right()
    ax.yaxis.set_label_position('right')
    ax.tick_params(axis='both', colors=MUTED, labelsize=7, length=3, width=0.5)
    for sp in ax.spines.values():
        sp.set_color(RULE)
        sp.set_linewidth(0.6)
    ax.spines['top'].set_visible(False)
    ax.spines['left'].set_visible(False)
    ax.grid(axis='y', color=GRID, lw=0.5, zorder=0)
    ax.set_axisbelow(True)
    # x ticks: 1, then every 10, last; plus 09:30 hint
    tmax = bars[-1].n
    ticks = [1] + [t for t in range(10, tmax, 10)]
    if tmax not in ticks:
        ticks.append(tmax)
    ax.set_xticks(ticks)
    ax.tick_params(axis='x', labelbottom=False)
    ax.set_xlabel('')
    _draw_indicator_panels(sess, ax_rsi, ax_macd, ticks, fp)
    ax_macd.text(
        1.0, -0.19,
        '▲/▼ 入场　× 出场　入场/止损时间 = 该 5 分钟 K 线起始（ET）；北京时间见下方卡片',
        transform=ax_macd.transAxes, ha='right', va='top', fontsize=6.2, color=MUTED,
        fontproperties=fp, clip_on=False,
    )
    ax_macd.text(
        0.0, -0.19, 'K 线编号（09:30 = 1）', transform=ax_macd.transAxes,
        ha='left', va='top', fontsize=6.5, color=MUTED, fontproperties=fp, clip_on=False,
    )
    # EMA legend (compact)
    ax.text(
        0.02, 0.98, 'EMA20', transform=ax.transAxes,
        ha='left', va='top', fontsize=7, color=EMA_C, fontproperties=fp, zorder=8,
    )

    # ----- title / subtitle / strip -----
    fig.text(0.06, 1.0 - 0.025 * ky, title, ha='left', va='top', fontsize=16, color=INK, fontproperties=fp)
    fig.text(0.06, 1.0 - 0.058 * ky, subtitle, ha='left', va='top', fontsize=8.6, color=MUTED, fontproperties=fp)

    # pills
    chg_txt = '%+.2f%%' % chg
    chg_color = UP if chg >= 0 else DN
    pills = [
        ('收', _fmt_px(close, sess.symbol), INK),
        ('涨跌', chg_txt, chg_color),
        ('高 / 低', '%s  /  %s' % (_fmt_px(day_h, sess.symbol), _fmt_px(day_l, sess.symbol)), INK),
    ]
    if sess.symbol == 'SPX' and sess.vix_close is not None:
        pills.append(('VIX', '%.2f' % sess.vix_close, INK))
    # draw pills with a tiny axes
    axp = fig.add_axes([0.06, (price_top_in + 0.006 * BASE_H) / FIG_H, 0.88, strip_h * ky], fc='none')
    axp.set_xlim(0, 1)
    axp.set_ylim(0, 1)
    axp.axis('off')
    xs0 = 0.0
    slot = 1.0 / len(pills)
    # Pill widths: equal slots unless a label and its value would not fit
    # (SPX has an extra VIX pill, so its pills are narrower). In that case the
    # pills are sized by content, and if they still do not fit the whole strip,
    # fonts are scaled down uniformly. Otherwise the layout is unchanged.
    rend = fig.canvas.get_renderer()
    inv_w = 1.0 / axp.get_window_extent(rend).width
    def _w(txt, size):
        t = axp.text(0, 0, txt, fontsize=size, fontproperties=fp, alpha=0)
        w = t.get_window_extent(rend).width * inv_w
        t.remove()
        return w
    inset, gap_in = 0.022, 0.012
    def _need(scale):
        return [_w(k, 6.5 * scale) + _w(v, 8.2 * scale) + 2 * inset + gap_in for k, v, _ in pills]
    need = _need(1.0)
    if all(n <= slot - 0.02 + 0.004 for n in need):
        bounds = [(i * slot + 0.01, slot - 0.02) for i in range(len(pills))]
        scale = 1.0
    else:
        avail = 1.0 - 0.02 * len(pills)
        scale = 1.0
        if sum(need) > avail:
            lo, hi = 0.5, 1.0
            for _ in range(20):
                mid = (lo + hi) / 2
                if sum(_need(mid)) <= avail:
                    lo = mid
                else:
                    hi = mid
            scale = lo
            need = _need(scale)
        extra = max(0.0, avail - sum(need)) / len(pills)
        bounds, x = [], 0.01
        for n in need:
            bounds.append((x, n + extra))
            x += n + extra + 0.02
    for (k, v, col), (bx, bw) in zip(pills, bounds):
        axp.add_patch(FancyBboxPatch(
            (bx, 0.12), bw, 0.76,
            boxstyle='round,pad=0.012,rounding_size=0.08',
            facecolor=PILL, edgecolor=RULE, lw=0.5, mutation_aspect=0.6,
        ))
        axp.text(bx + 0.03, 0.50, k, ha='left', va='center', fontsize=6.5 * scale, color=MUTED, fontproperties=fp)
        axp.text(bx + bw - 0.03, 0.50, v, ha='right', va='center', fontsize=8.2 * scale, color=col, fontproperties=fp)

    # ----- cards -----
    axc = fig.add_axes([0.05, (footer_h + 0.008) * ky, 0.90, cards_h * ky], fc='none')
    axc.set_xlim(0, 1)
    axc.set_ylim(0, 1)
    axc.axis('off')
    items = setups if setups else [None]
    cols = 2 if len(items) >= 2 else 1
    rows = int(math.ceil(len(items) / cols))
    # card grid
    gw, gh = 1.0 / cols, 1.0 / rows
    for idx, s in enumerate(items):
        r, c = divmod(idx, cols) if cols > 1 else (idx, 0)
        # top row is row 0
        x = c * gw + 0.018
        y = 1.0 - (r + 1) * gh + 0.028
        w, h = gw - 0.036, gh - 0.055
        face = '#FFF8E6' if (s and s.starred) else CARD_BG
        edge = STAR if (s and s.starred) else RULE
        axc.add_patch(FancyBboxPatch(
            (x, y), w, h, boxstyle='round,pad=0.008,rounding_size=0.03',
            facecolor=face, edgecolor=edge, lw=0.8, zorder=2,
        ))
        if s is None:
            axc.text(
                x + w / 2, y + h / 2, '当日没有盈利的信号' if had_setups else '当日没有触发规则内的入场',
                ha='center', va='center', fontsize=8.5, color=MUTED, fontproperties=fp, zorder=3,
            )
            continue
        num = idx + 1
        axc.annotate(
            str(num), xy=(x + 0.045, y + h - 0.20 * h),
            ha='center', va='center', fontsize=8, color='white', fontproperties=fp, zorder=4,
            bbox=dict(boxstyle='circle,pad=0.22', fc='#1F3A5F', ec='none'),
        )
        title_c = s.title
        if s.starred and not title_c.startswith('★'):
            title_c = '★ ' + title_c
        axc.text(
            x + 0.085, y + h - 0.20 * h, title_c,
            ha='left', va='center', fontsize=7.5, color=INK, fontproperties=fp, zorder=3,
            clip_on=True,
        )
        meta = '第 %d 根  %s' % (s.signal_n, bars[s.signal_n - 1].hm)
        tt = trade_times(sess, s)
        axc.text(
            x + 0.07, y + h - 0.44 * h, meta,
            ha='left', va='center', fontsize=6.4, color=MUTED, fontproperties=fp, zorder=3,
        )
        if tt is None:
            tline = '未触发，无入场 / 出场'
        else:
            tline = '入场 %s → 出场 %s %s' % (tt['entry_txt'], tt['exit_txt'], tt['exit_reason'])
        t_time = axc.text(
            x + 0.035, y + h - 0.60 * h, tline,
            ha='left', va='center', fontsize=6.2, color='#1F3A5F' if tt is not None else MUTED,
            fontproperties=fp, zorder=3,
        )
        # shrink the time line if it would run past the card's right edge
        fig.canvas.draw()
        _rend = fig.canvas.get_renderer()
        _tw = t_time.get_window_extent(_rend).width
        _avail = axc.transAxes.transform((x + w - 0.02, 0))[0] - axc.transAxes.transform((x + 0.035, 0))[0]
        if _tw > _avail:
            t_time.set_fontsize(6.2 * _avail / _tw)
        reason = s.reason[0] if s.reason else ''
        reason2 = s.reason[1] if len(s.reason) > 1 else ''
        axc.text(
            x + 0.035, y + 0.27 * h, reason,
            ha='left', va='center', fontsize=6.3, color=INK, fontproperties=fp, zorder=3,
        )
        axc.text(
            x + 0.035, y + 0.11 * h, reason2,
            ha='left', va='center', fontsize=6.3, color=INK, fontproperties=fp, zorder=3,
        )
        rtxt = _fmt_r(s.r, s.triggered)
        if not s.triggered:
            rcol = MUTED
        elif s.r is not None and s.r < 0:
            rcol = DN
        else:
            rcol = UP
        # Reserved right gutter so the title cannot run into the R figure.
        axc.add_patch(Rectangle(
            (x + w - 0.20, y + h - 0.40 * h), 0.18, 0.36 * h,
            facecolor=face, edgecolor='none', zorder=3.5,
        ))
        axc.text(
            x + w - 0.03, y + h - 0.20 * h, rtxt,
            ha='right', va='center', fontsize=11, color=rcol, fontproperties=fp, zorder=4,
        )

    footer = '事后复盘，仅供学习交流，不构成投资建议。数据：%s' % sess.source
    fig.text(0.50, 0.016 * ky, footer, ha='center', va='bottom', fontsize=6.4, color=MUTED, fontproperties=fp)
    if sess.note:
        fig.text(0.50, 0.002 * ky, sess.note, ha='center', va='bottom', fontsize=5.5, color=MUTED, fontproperties=fp)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=dpi, facecolor=fig.get_facecolor(), edgecolor='none')
    plt.close(fig)
    return out_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _times_json(sess: SessionData, s: Setup) -> dict | None:
    tt = trade_times(sess, s)
    if tt is None:
        return None
    return {
        'entry_n': tt['entry_n'],
        'entry_et': tt['entry_dt'].astimezone(ET).strftime('%H:%M'),
        'entry_bj': tt['entry_dt'].astimezone(BJ).strftime('%H:%M'),
        'exit_n': tt['exit_n'],
        'exit_et': tt['exit_dt'].astimezone(ET).strftime('%H:%M'),
        'exit_bj': tt['exit_dt'].astimezone(BJ).strftime('%H:%M'),
        'exit_reason': tt['exit_reason'],
    }


def recap_one(symbol: str, session: date, out_dir: Path, dpi: int = 200, dump: bool = False) -> dict:
    sess = load_session(symbol, session)
    setups, box, drive, ext_n = detect_all(sess)
    name = '%s_%s.png' % (session.isoformat(), symbol)
    path = render(sess, setups, box, drive, ext_n, out_dir / name, dpi=dpi)
    info = {
        'symbol': symbol,
        'session': session.isoformat(),
        'early_close': sess.early_close,
        'source': sess.source,
        'prior_close': sess.prior_close,
        'open': sess.bars[0].o,
        'high': max(b.h for b in sess.bars),
        'low': min(b.l for b in sess.bars),
        'close': sess.bars[-1].c,
        'n_bars': len(sess.bars),
        'vix_close': sess.vix_close,
        'drive': drive,
        'box': None if box is None else {
            'start_n': box.start_n, 'end_n': box.end_n,
            'high': box.high, 'low': box.low,
            'minutes': box.minutes,
            'breakout_n': box.breakout_n, 'breakout_dir': box.breakout_dir,
        },
        'subtitle': build_subtitle(sess, setups, box, drive, ext_n),
        'setups': [
            {
                'kind': s.kind, 'title': s.title, 'direction': s.direction,
                'signal_n': s.signal_n, 'confirm_n': s.confirm_n, 'fill_n': s.fill_n,
                'entry': s.entry, 'stop': s.stop, 'fill': s.fill,
                'r': s.r, 'triggered': s.triggered, 'starred': s.starred,
                'reason': s.reason,
                'times': _times_json(sess, s),
            } for s in setups
        ],
        'output': str(path),
        'note': sess.note,
    }
    if dump:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    return info


def _run_alt(name: str, argv):
    """Delegate to a saved rule-set implementation without altering v1 logic."""
    path = Path(__file__).resolve().parent / ('make_recap_%s.py' % name)
    spec = importlib.util.spec_from_file_location('make_recap_' + name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules['make_recap_' + name] = mod
    spec.loader.exec_module(mod)
    return mod.main(argv)


def _strip_rules_argv(argv):
    raw = list(sys.argv[1:] if argv is None else argv)
    rest = []
    i = 0
    while i < len(raw):
        if raw[i] == '--rules' and i + 1 < len(raw):
            i += 2
            continue
        if raw[i].startswith('--rules='):
            i += 1
            continue
        rest.append(raw[i])
        i += 1
    return rest


def main(argv=None):
    ap = argparse.ArgumentParser(description='US close 5-minute price-action recap (QQQ/SPY/SPX)')
    ap.add_argument('--date', help='session date YYYY-MM-DD (default: latest completed RTH session)')
    ap.add_argument('--symbols', default='QQQ,SPY,SPX', help='comma-separated, default QQQ,SPY,SPX')
    ap.add_argument('--out', default=str(OUT_DIR_DEFAULT), help='output directory')
    ap.add_argument('--dpi', type=int, default=200)
    ap.add_argument('--dump', action='store_true', help='print setup JSON to stdout')
    ap.add_argument('--rules', default='v1', choices=['v1', 'v2', 'v2r', 'vwap', 'rsimacd', 'rsimacd4h'],
                    help='signal rules (default v1; alternates: v2, v2r, vwap, rsimacd, rsimacd4h)')
    args = ap.parse_args(argv)
    if args.rules in ('v2', 'v2r', 'vwap', 'rsimacd', 'rsimacd4h'):
        # Re-parse without --rules so the alternate CLI stays unchanged.
        return _run_alt(args.rules, _strip_rules_argv(argv))

    if args.date:
        session = date.fromisoformat(args.date)
        if not is_trading_day(session):
            raise SystemExit('%s 不是交易日' % session)
    else:
        session = latest_completed_session()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    symbols = [s.strip().upper() for s in args.symbols.split(',') if s.strip()]
    results = []
    errors = []
    for sym in symbols:
        try:
            info = recap_one(sym, session, out_dir, dpi=args.dpi, dump=args.dump)
            results.append(info)
            print('%s %s  ->  %s  (%s)' % (session.isoformat(), sym, info['output'], info['source'][:40]))
        except Exception as e:
            errors.append((sym, '%s: %s' % (type(e).__name__, e)))
            print('%s %s  FAILED: %s' % (session.isoformat(), sym, errors[-1][1]), file=sys.stderr)
    if errors and not results:
        raise SystemExit(1)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
