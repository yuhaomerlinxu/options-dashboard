"""Deterministic 5-minute price-action rules for /qqq/m5.

Pure functions, no I/O, no orders. Long setups and short-side mirrors.
See M5_PRICE_ACTION_RULES.md for the full specification.
"""
from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')

EMA_FAST = 20
EMA_SLOW = 120
ATR_N = 14
COOLDOWN_BARS = 12  # 60 minutes of 5m bars
MIN_SCORE = 60
TIER_A = 80
TIER_B = 65
OPEN_OR_LOOKBACK = 16  # first 80 minutes
MIN_RANGE_BARS = 16    # 80 minutes
BREAKOUT_CLOSES = 3
TICK = 0.01


def ema(vals, n):
    k = 2 / (n + 1)
    out, e = [], None
    for x in vals:
        e = x if e is None else x * k + e * (1 - k)
        out.append(e)
    return out


def atr(bars, n=ATR_N):
    out = [None] * len(bars)
    acc = None
    for i, b in enumerate(bars):
        if i == 0:
            tr = b['h'] - b['l']
        else:
            pc = bars[i - 1]['c']
            tr = max(b['h'] - b['l'], abs(b['h'] - pc), abs(b['l'] - pc))
        if acc is None:
            acc = tr
        elif i < n:
            acc += tr
            if i == n - 1:
                acc /= n
                out[i] = acc
        else:
            acc = (acc * (n - 1) + tr) / n
            out[i] = acc
    return out


def px(x):
    """Half-up to 2 decimals (avoid banker's rounding: 706.315 → 706.31)."""
    return float(Decimal(str(x)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def buy_above(high):
    return px(high + TICK)


def sell_below(low):
    return px(low - TICK)


def _pct(xs, p):
    ys = sorted(xs)
    if not ys:
        return None
    i = (len(ys) - 1) * p / 100.0
    lo, hi = math.floor(i), math.ceil(i)
    if lo == hi:
        return ys[lo]
    return ys[lo] * (hi - i) + ys[hi] * (i - lo)


def _et(ts):
    return datetime.fromtimestamp(int(ts), ET)


def _bar_no(ts, session_open_ts):
    return int((int(ts) - int(session_open_ts)) // 300) + 1


def _tier(score):
    if score >= TIER_A:
        return 'A'
    if score >= TIER_B:
        return 'B'
    return 'C'


def _clip(n, a, b):
    return max(a, min(b, n))


def _enrich(bars):
    """Attach ema/atr/shape fields in place; bars already have o/h/l/c/t."""
    closes = [b['c'] for b in bars]
    e20 = ema(closes, EMA_FAST)
    e120 = ema(closes, EMA_SLOW)
    a14 = atr(bars, ATR_N)
    for i, b in enumerate(bars):
        b['e20'] = e20[i]
        b['e120'] = e120[i]
        b['atr'] = a14[i]
        rng = b['h'] - b['l']
        if rng <= 0:
            rng = 1e-9
        b['bull'] = b['c'] > b['o']
        b['bear'] = b['c'] < b['o']
        b['wick_l'] = (min(b['o'], b['c']) - b['l']) / rng
        b['wick_u'] = (b['h'] - max(b['o'], b['c'])) / rng
        b['close_pos'] = (b['c'] - b['l']) / rng
    return e20, e120, a14


def _tight(window):
    atrs = [b['atr'] for b in window if b.get('atr')]
    atrv = sorted(atrs)[len(atrs) // 2] if atrs else 1.0
    lows = [b['l'] for b in window]
    highs = [b['h'] for b in window]
    lo, hi = _pct(lows, 15), _pct(highs, 85)
    width = hi - lo
    if width <= 0 or width > 2.8 * atrv:
        return None
    pad = 0.25 * width
    contained = sum(1 for b in window if lo - pad <= b['c'] <= hi + pad) / len(window)
    if contained < 0.80:
        return None
    return {'lo': lo, 'hi': hi, 'width': width, 'atr': atrv, 'contained': contained,
            'min_l': min(lows), 'max_h': max(highs)}


def detect_range(sess, open_drive_end):
    """First accepted balance after the opening drive, extended until breakout."""
    n = len(sess)
    start = min(max(open_drive_end, 7), max(0, n - MIN_RANGE_BARS))
    for i in range(start, n - MIN_RANGE_BARS + 1):
        seed = _tight(sess[i:i + MIN_RANGE_BARS])
        if not seed:
            continue
        info = dict(seed)
        j = i + MIN_RANGE_BARS - 1
        while j + 1 < n:
            nxt = sess[j + 1]
            width, lo, hi, atrv = info['width'], info['lo'], info['hi'], info['atr']
            if nxt['c'] > hi + 0.15 * width or nxt['c'] < lo - 0.15 * width:
                ahead = sess[j + 1:j + 1 + BREAKOUT_CLOSES]
                outside = sum(1 for b in ahead if b['c'] > hi + 0.10 * width or b['c'] < lo - 0.10 * width)
                if outside >= 2:
                    break
            j += 1
            rec = _tight(sess[i:j + 1])
            if rec:
                info = rec
            elif (max(b['h'] for b in sess[i:j + 1]) - min(b['l'] for b in sess[i:j + 1])) > 3.0 * atrv:
                j -= 1
                break
        minutes = (j - i + 1) * 5
        # Support = true low of the box; resistance = 85th pct high (ignore spikes).
        low = min(b['l'] for b in sess[i:j + 1])
        high = info['hi']
        return {
            'i': i, 'j': j,
            'bar_start': i + 1, 'bar_end': j + 1,
            'low': px(low), 'high': px(high),
            'low_raw': low, 'high_raw': high,
            'minutes': minutes, 'atr': info['atr'],
            'width': high - low,
        }
    return None


def _opening_drive_end(sess):
    """Index after the first impulse, when price has retraced ~40% of it."""
    if len(sess) < 6:
        return 7
    # Impulse from session extreme in the first 12 bars to the opposite extreme.
    first = sess[:min(12, len(sess))]
    lo_i = min(range(len(first)), key=lambda k: first[k]['l'])
    hi_i = max(range(len(first)), key=lambda k: first[k]['h'])
    lo, hi = first[lo_i]['l'], first[hi_i]['h']
    span = hi - lo
    if span <= 0:
        return 7
    if lo_i < hi_i:
        # down then up: wait for a 40% retrace from the high
        level = hi - 0.40 * span
        for k in range(hi_i + 1, len(sess)):
            if sess[k]['l'] <= level:
                return k
        return max(hi_i + 1, 7)
    else:
        level = lo + 0.40 * span
        for k in range(lo_i + 1, len(sess)):
            if sess[k]['h'] >= level:
                return k
        return max(lo_i + 1, 7)


def _day_ext(sess, end_inclusive, side):
    window = sess[:end_inclusive + 1]
    if side == 'low':
        return min(b['l'] for b in window)
    return max(b['h'] for b in window)


def _open_reversal(sess):
    out = []
    limit = min(OPEN_OR_LOOKBACK, len(sess))
    for k in range(3, limit):
        b = sess[k]
        prev = sess[k - 3:k]
        if all(x['bear'] for x in prev) and b['bull']:
            day_low = _day_ext(sess, k, 'low')
            if b['l'] <= day_low + 1e-9 and b['close_pos'] >= 0.35:
                out.append(_signal(
                    kind='open_reversal', side='long', bar=k + 1, sess=sess, idx=k,
                    entry=buy_above(b['h']), stop=px(day_low),
                    title='开盘反转',
                ))
        if all(x['bull'] for x in prev) and b['bear']:
            day_high = _day_ext(sess, k, 'high')
            if b['h'] >= day_high - 1e-9 and (1 - b['close_pos']) >= 0.35:
                out.append(_signal(
                    kind='open_reversal', side='short', bar=k + 1, sess=sess, idx=k,
                    entry=sell_below(b['l']), stop=px(day_high),
                    title='开盘反转',
                ))
    return out


def _edge_band(box, side):
    atrv = box.get('atr') or 1.0
    width = box['width'] or 1.0
    band = max(0.50 * atrv, 0.35 * width)
    if side == 'low':
        return box['low_raw'], box['low_raw'] + band
    return box['high_raw'] - band, box['high_raw']


def _range_traversed_up(sess, box, k):
    """True once a close has reached the upper 40% after the box started.

    The first drop from the opening drive into the box is not a support test.
    """
    mid_hi = box['low_raw'] + 0.60 * box['width']
    return any(b['c'] >= mid_hi for b in sess[box['i']:k + 1])


def _range_traversed_down(sess, box, k):
    mid_lo = box['low_raw'] + 0.40 * box['width']
    return any(b['c'] <= mid_lo for b in sess[box['i']:k + 1])


def _lower_tests(sess, box):
    lo, hi = _edge_band(box, 'low')
    # Count tests only after the range has been traversed up from the inside.
    tagged = False
    tests, cur = [], None
    start = box['i']
    end = box['j']
    close_lim = box['low_raw'] + 0.65 * box['width']
    for k in range(start, end + 1):
        b = sess[k]
        if _range_traversed_up(sess, box, k):
            tagged = True
        if not tagged:
            continue
        # Must be a lower-half bar, not a full-range bar that also tags the high.
        near = b['l'] <= hi and b['c'] <= close_lim + 1e-9
        if near:
            if cur is None:
                cur = {'start': k, 'end': k, 'low': b['l'], 'low_i': k}
            else:
                cur['end'] = k
                if b['l'] < cur['low']:
                    cur['low'] = b['l']
                    cur['low_i'] = k
        elif cur is not None:
            tests.append(cur)
            cur = None
    if cur is not None:
        tests.append(cur)
    return tests


def _upper_tests(sess, box):
    lo, hi = _edge_band(box, 'high')
    tagged = False
    tests, cur = [], None
    start = box['i']
    end = box['j']
    close_lim = box['low_raw'] + 0.35 * box['width']
    for k in range(start, end + 1):
        b = sess[k]
        if _range_traversed_down(sess, box, k):
            tagged = True
        if not tagged:
            continue
        near = b['h'] >= lo and b['c'] >= close_lim - 1e-9
        if near:
            if cur is None:
                cur = {'start': k, 'end': k, 'high': b['h'], 'high_i': k}
            else:
                cur['end'] = k
                if b['h'] > cur['high']:
                    cur['high'] = b['h']
                    cur['high_i'] = k
        elif cur is not None:
            tests.append(cur)
            cur = None
    if cur is not None:
        tests.append(cur)
    return tests


def _first_bullish_in_zone(sess, start, end, zone_hi):
    for k in range(start, end + 1):
        if sess[k]['bull'] and sess[k]['l'] <= zone_hi:
            return k
    return None


def _first_bearish_in_zone(sess, start, end, zone_lo):
    for k in range(start, end + 1):
        if sess[k]['bear'] and sess[k]['h'] >= zone_lo:
            return k
    return None


def _ema_reclaim_close(sess, k, side):
    if k + 1 >= len(sess):
        return False
    nxt = sess[k + 1]
    e = nxt.get('e20')
    if e is None:
        return False
    if side == 'long':
        return nxt['c'] >= e
    return nxt['c'] <= e


def _range_signals(sess, box):
    out = []
    if not box:
        return out
    _, zone_hi = _edge_band(box, 'low')
    zone_lo, _ = _edge_band(box, 'high')
    tests_lo = _lower_tests(sess, box)
    tests_hi = _upper_tests(sess, box)

    # One probe per lower-edge cluster; upgrade to confirm if a later bar in
    # the same cluster gets a next-bar EMA20 close reclaim.
    for n, t in enumerate(tests_lo, 1):
        probe = _first_bullish_in_zone(sess, t['start'], t['end'], zone_hi)
        confirm = None
        for k in range(t['start'], t['end'] + 1):
            b = sess[k]
            if b['bull'] and b['l'] <= zone_hi and _ema_reclaim_close(sess, k, 'long'):
                confirm = k
        pick = confirm if confirm is not None else probe
        if pick is None:
            continue
        b = sess[pick]
        kind = 'range_confirm' if confirm is not None and n >= 2 else 'range_probe'
        title = '二次入场' if kind == 'range_confirm' else '区间试多'
        out.append(_signal(
            kind=kind, side='long', bar=pick + 1, sess=sess, idx=pick,
            entry=buy_above(b['h']), stop=px(b['l']),
            title=title, meta={'test_n': n, 'box': box},
        ))

    for n, t in enumerate(tests_hi, 1):
        probe = _first_bearish_in_zone(sess, t['start'], t['end'], zone_lo)
        confirm = None
        for k in range(t['start'], t['end'] + 1):
            b = sess[k]
            if b['bear'] and b['h'] >= zone_lo and _ema_reclaim_close(sess, k, 'short'):
                confirm = k
        pick = confirm if confirm is not None else probe
        if pick is None:
            continue
        b = sess[pick]
        kind = 'range_confirm' if confirm is not None and n >= 2 else 'range_probe'
        title = '二次入场' if kind == 'range_confirm' else '区间试空'
        out.append(_signal(
            kind=kind, side='short', bar=pick + 1, sess=sess, idx=pick,
            entry=sell_below(b['l']), stop=px(b['h']),
            title=title, meta={'test_n': n, 'box': box},
        ))
    return out


def _breakout_idx(sess, box, side):
    """Index of the 3rd consecutive close beyond the box (breakout complete)."""
    if not box:
        return None
    start = box['j']
    run = 0
    for k in range(box['i'], len(sess)):
        b = sess[k]
        beyond = (b['c'] > box['high_raw'] if side == 'long' else b['c'] < box['low_raw'])
        run = run + 1 if beyond else 0
        if run >= BREAKOUT_CLOSES and k >= start:
            return k
    return None


def _pullback_signals(sess, box):
    out = []
    if not box:
        return out
    for side in ('long', 'short'):
        bo = _breakout_idx(sess, box, side)
        if bo is None:
            continue
        # First 2-bar pullback after the breakout that holds the EMA.
        k = bo + 1
        found = None
        while k + 1 < len(sess):
            a, b = sess[k], sess[k + 1]
            if side == 'long':
                if a['bear'] and b['bear']:
                    e1, e2 = a.get('e20'), b.get('e20')
                    if e1 is not None and e2 is not None and a['l'] > e1 and b['l'] > e2:
                        # confirmation: first later bullish bar
                        conf = None
                        for m in range(k + 2, min(len(sess), k + 8)):
                            if sess[m]['bull']:
                                conf = m
                                break
                        if conf is not None:
                            found = (k, k + 1, conf)
                            break
            else:
                if a['bull'] and b['bull']:
                    e1, e2 = a.get('e20'), b.get('e20')
                    if e1 is not None and e2 is not None and a['h'] < e1 and b['h'] < e2:
                        conf = None
                        for m in range(k + 2, min(len(sess), k + 8)):
                            if sess[m]['bear']:
                                conf = m
                                break
                        if conf is not None:
                            found = (k, k + 1, conf)
                            break
            k += 1
        if not found:
            continue
        _, pb1, conf = found[0], found[1], found[2]
        pb0 = found[0]
        if side == 'long':
            stop = px(min(sess[pb0]['l'], sess[pb1]['l']))
            entry = buy_above(sess[conf]['h'])
            title = '突破后回踩'
        else:
            stop = px(max(sess[pb0]['h'], sess[pb1]['h']))
            entry = sell_below(sess[conf]['l'])
            title = '跌破后反抽'
        out.append(_signal(
            kind='breakout_pullback', side=side, bar=conf + 1, sess=sess, idx=conf,
            entry=entry, stop=stop, title=title,
            meta={'pullback_bars': (pb0 + 1, pb1 + 1), 'breakout_bar': bo + 1, 'box': box},
        ))
    return out


def _signal(kind, side, bar, sess, idx, entry, stop, title, meta=None):
    risk = abs(entry - stop)
    return {
        'kind': kind,
        'side': side,
        'bar': bar,
        'idx': idx,
        't': sess[idx]['t'],
        'entry': entry,
        'stop': stop,
        'risk': px(risk) if risk else None,
        'title': title,
        'meta': meta or {},
    }


def _score(sig, sess, box, prior_close):
    b = sess[sig['idx']]
    s = 50
    side = sig['side']
    kind = sig['kind']
    e20 = b.get('e20')
    if kind == 'open_reversal':
        s += 10
        if side == 'long' and b['close_pos'] >= 0.5:
            s += 8
        if side == 'short' and b['close_pos'] <= 0.5:
            s += 8
        if side == 'long' and b['wick_l'] >= 0.20:
            s += 6
        if side == 'short' and b['wick_u'] >= 0.20:
            s += 6
        # gap context (mean reversion)
        if prior_close:
            gap = (sess[0]['o'] / prior_close) - 1
            if side == 'long' and gap <= -0.008:
                s += 8
            if side == 'short' and gap >= 0.008:
                s += 8
        # confirmation traded through entry on a later bar is applied after fill
    elif kind in ('range_probe', 'range_confirm'):
        # Base 75 so a first lower-edge probe that closes bullish but still
        # under EMA20 lands near the reference mid-70s (tier B).
        s = 75
        n = sig['meta'].get('test_n') or 1
        if kind == 'range_confirm':
            s += 12
        if n >= 3:
            s += 12
        elif n == 2:
            s += 4
        if side == 'long' and b['close_pos'] >= 0.5:
            s += 6
        if side == 'short' and b['close_pos'] <= 0.5:
            s += 6
        if e20 is not None:
            if side == 'long' and b['c'] < e20:
                s -= 8
            if side == 'short' and b['c'] > e20:
                s -= 8
        if box:
            mid = (box['low_raw'] + box['high_raw']) / 2
            if side == 'long' and b['c'] > mid and kind != 'range_confirm':
                s -= 6
            if side == 'short' and b['c'] < mid and kind != 'range_confirm':
                s -= 6
    elif kind == 'breakout_pullback':
        s += 14
        if e20 is not None:
            s += 10
        pb = sig['meta'].get('pullback_bars') or ()
        s += 8  # 2-bar pullback that held EMA is already filtered
        if len(pb) == 2:
            s += 4
    s = int(_clip(round(s), 0, 99))
    return s


def _fill_and_r(sig, sess):
    """Fill, stop, realized R, max R, first-wave R. Only uses bars after the signal."""
    entry, stop, side = sig['entry'], sig['stop'], sig['side']
    risk = entry - stop if side == 'long' else stop - entry
    if risk <= 0:
        sig.update(fill_bar=None, fill_price=None, stopped=False,
                   realized_r=None, max_r=None, first_wave_r=None, status='invalid')
        return
    fill_i = fill_px = None
    for k in range(sig['idx'] + 1, len(sess)):
        b = sess[k]
        if side == 'long' and b['h'] >= entry:
            fill_i = k
            fill_px = b['o'] if b['o'] >= entry else entry
            break
        if side == 'short' and b['l'] <= entry:
            fill_i = k
            fill_px = b['o'] if b['o'] <= entry else entry
            break
    if fill_i is None:
        sig.update(fill_bar=None, fill_price=None, stopped=False,
                   realized_r=None, max_r=None, first_wave_r=None, status='unfilled')
        return
    stopped = False
    exit_px = sess[-1]['c']
    mfe = 0.0
    first_wave = None
    adverse_run = 0
    wave_done = False
    # Same-bar fill+stop: conservative — if the fill bar also trades through
    # the stop, treat as stopped (path is unknown on a 5m bar).
    for k in range(fill_i, len(sess)):
        b = sess[k]
        if side == 'long':
            mfe = max(mfe, b['h'] - fill_px)
            if b['l'] <= stop:
                stopped = True
                exit_px = stop
                break
            if b['bear']:
                adverse_run += 1
            else:
                adverse_run = 0
        else:
            mfe = max(mfe, fill_px - b['l'])
            if b['h'] >= stop:
                stopped = True
                exit_px = stop
                break
            if b['bull']:
                adverse_run += 1
            else:
                adverse_run = 0
        if not wave_done and adverse_run >= 2:
            first_wave = mfe / risk
            wave_done = True
    if not wave_done:
        first_wave = mfe / risk
    if side == 'long':
        realized = (exit_px - fill_px) / risk
    else:
        realized = (fill_px - exit_px) / risk
    if stopped:
        realized = min(realized, -1.0) if realized < 0 else -1.0
        # exact stop fill is -1R if filled at entry and stopped at stop;
        # if filled better/worse, use actual
        realized = (stop - fill_px) / risk if side == 'long' else (fill_px - stop) / risk
    sig.update(
        fill_bar=fill_i + 1,
        fill_price=px(fill_px),
        stopped=stopped,
        realized_r=round(realized, 2),
        max_r=round(mfe / risk, 2),
        first_wave_r=round(first_wave, 2) if first_wave is not None else None,
        status='stopped' if stopped else 'closed',
    )


def _explain(sig, sess, box, prior_close):
    b = sess[sig['idx']]
    side_cn = '多' if sig['side'] == 'long' else '空'
    t = _et(b['t']).strftime('%H:%M')
    lines = []
    if sig['kind'] == 'open_reversal':
        if sig['side'] == 'long':
            lines.append(f'前 3 根为阴线，第 {sig["bar"]} 根（{t}）探出当日低点后收阳，下影线保留。')
            lines.append(f'买入价为该根最高价上方 {sig["entry"]}，止损放在当日低点 {sig["stop"]}。')
        else:
            lines.append(f'前 3 根为阳线，第 {sig["bar"]} 根（{t}）探出当日高点后收阴，上影线保留。')
            lines.append(f'卖出价为该根最低价下方 {sig["entry"]}，止损放在当日高点 {sig["stop"]}。')
    elif sig['kind'] in ('range_probe', 'range_confirm'):
        n = sig['meta'].get('test_n') or 1
        if box:
            loc = f'震荡区间 {px(box["low"])}–{px(box["high"])}'
        else:
            loc = '震荡区间'
        if sig['kind'] == 'range_confirm':
            lines.append(f'{loc}下沿第 {n} 次守住，第 {sig["bar"]} 根（{t}）收阳，下一根收盘重新站上 EMA20。')
            lines.append(f'按规则在 {sig["entry"]} 做{side_cn}，止损 {sig["stop"]}。')
        else:
            e20 = b.get('e20')
            mid_note = ''
            if box and e20 is not None and sig['side'] == 'long' and b['c'] < e20:
                mid_note = '收盘仍在 EMA20 下方，属于区间内的试多，容易被扫止损。'
            elif box and e20 is not None and sig['side'] == 'short' and b['c'] > e20:
                mid_note = '收盘仍在 EMA20 上方，属于区间内的试空，容易被扫止损。'
            else:
                mid_note = f'这是区间下沿/上沿第 {n} 次试探。'
            lines.append(f'{loc}，第 {sig["bar"]} 根（{t}）收{"阳" if b["bull"] else "阴"}。{mid_note}')
            lines.append(f'入场 {sig["entry"]}，止损 {sig["stop"]}。')
    elif sig['kind'] == 'breakout_pullback':
        pb = sig['meta'].get('pullback_bars') or (None, None)
        if sig['side'] == 'long':
            lines.append(f'区间上沿被连续收盘突破后，第 {pb[0]}–{pb[1]} 根连续两根阴线回踩，低点没有跌破 EMA20。')
            lines.append(f'第 {sig["bar"]} 根（{t}）收阳确认，买入 {sig["entry"]}，止损放在回踩低点 {sig["stop"]}。')
        else:
            lines.append(f'区间下沿被连续收盘跌破后，第 {pb[0]}–{pb[1]} 根连续两根阳线反抽，高点没有升破 EMA20。')
            lines.append(f'第 {sig["bar"]} 根（{t}）收阴确认，卖出 {sig["entry"]}，止损放在反抽高点 {sig["stop"]}。')
    return lines


def _apply_cooldown(sigs):
    """Mark pushed vs held. 60-minute cooldown starts at a pushed signal's bar time."""
    # Sort by time (already roughly). Only score>=MIN_SCORE are signals.
    last_push_idx = None
    pushed = held = 0
    for s in sigs:
        if last_push_idx is None or s['idx'] - last_push_idx >= COOLDOWN_BARS:
            s['pushed'] = True
            s['held'] = False
            last_push_idx = s['idx']
            pushed += 1
        else:
            s['pushed'] = False
            s['held'] = True
            held += 1
    return pushed, held


def _narrative(sess, prior_close, box, sigs):
    parts = []
    o = sess[0]['o']
    last = sess[-1]['c']
    if prior_close:
        gap = (o / prior_close - 1) * 100
        if gap <= -0.15:
            parts.append(f'跳空低开 {abs(gap):.1f}%')
        elif gap >= 0.15:
            parts.append(f'跳空高开 {gap:.1f}%')
        else:
            parts.append('平开')
    # opening character from first 8 bars or first OR
    first = sess[:min(8, len(sess))]
    lo = min(b['l'] for b in first)
    hi = max(b['h'] for b in first)
    down = first[0]['o'] - lo
    up = hi - first[0]['o']
    has_or_long = any(s['kind'] == 'open_reversal' and s['side'] == 'long' for s in sigs)
    has_or_short = any(s['kind'] == 'open_reversal' and s['side'] == 'short' for s in sigs)
    if has_or_long and down >= up:
        parts.append('急跌反转')
    elif has_or_short and up >= down:
        parts.append('冲高回落')
    elif last > o * 1.004:
        parts.append('低开高走' if prior_close and o < prior_close else '开盘后走强')
    elif last < o * 0.996:
        parts.append('高开低走' if prior_close and o > prior_close else '开盘后走弱')
    if box:
        parts.append(f'磨了 {box["minutes"]} 分钟')
        # after the box, where did price go?
        after = sess[box['j']:]
        if after:
            end = after[-1]['c']
            if end > box['high_raw']:
                if prior_close:
                    peak = max(b['h'] for b in sess)
                    remain = prior_close - peak
                    if remain <= 0:
                        parts.append('突破后回补缺口')
                    elif remain / prior_close <= 0.002 or remain <= 0.5:
                        parts.append('突破后一路回补缺口')
                    else:
                        parts.append('突破后继续上攻')
                else:
                    parts.append('突破后继续上攻')
            elif end < box['low_raw']:
                parts.append('跌破后继续走弱')
            else:
                parts.append('收盘仍在区间附近')
    return ' → '.join(parts) if parts else '常规交易时段复盘'


def _gap_note(sess, prior_close):
    if not prior_close:
        return None
    last = sess[-1]
    remain = prior_close - last['c']
    peak = max(b['h'] for b in sess)
    trough = min(b['l'] for b in sess)
    if prior_close >= last['c']:
        best = prior_close - peak
    else:
        best = trough - prior_close
    if abs(remain) <= 0.5 or abs(remain / prior_close) <= 0.0015:
        side = '基本回补' if remain > 0 else '已回补并越过昨收'
        return f'离昨收只差 {abs(remain):.2f}，缺口{side}'
    if best <= 0.5 or (prior_close and abs(best / prior_close) <= 0.0015):
        return f'收盘还差 {abs(remain):.2f}，盘中高点离昨收只差 {abs(prior_close-peak):.2f}，缺口基本回补'
    if last['h'] >= prior_close and last['c'] < prior_close:
        return f'曾触及昨收 {px(prior_close)}，收盘未站上'
    if last['l'] <= prior_close and last['c'] > prior_close:
        return f'曾回补缺口至昨收 {px(prior_close)}'
    if remain > 0:
        return f'缺口还差 {remain:.2f} 未补'
    return f'已越过昨收 {px(prior_close)} {abs(remain):.2f}'


def analyze(session_bars, hist_bars=None, prior_close=None, symbol='QQQ',
            session_date=None, half_day=False):
    """Run the rule set on one RTH session.

    session_bars / hist_bars: [{t,o,h,l,c,v}, ...] oldest first.
    hist_bars should include earlier sessions so EMA20/EMA120 are warm.
    Only fully formed session bars should be passed (drop the in-progress bar
    from the rule input; the page may still chart it).
    """
    hist = list(hist_bars or [])
    sess_raw = list(session_bars or [])
    if not sess_raw:
        return {
            'ok': False,
            'error': '没有该交易日的 5 分钟K线',
            'symbol': symbol,
            'signals': [],
        }
    # Build a combined series for EMA, then slice the session back out.
    # If hist already contains the session, drop overlapping timestamps.
    sess_t0 = sess_raw[0]['t']
    hist = [b for b in hist if b['t'] < sess_t0]
    combined = []
    for b in hist + sess_raw:
        combined.append({'t': int(b['t']), 'o': float(b['o']), 'h': float(b['h']),
                         'l': float(b['l']), 'c': float(b['c']), 'v': float(b.get('v') or 0)})
    _enrich(combined)
    cut = len(hist)
    sess = combined[cut:]
    if prior_close is None and hist:
        # last RTH bar of the previous day in hist
        prev_day = _et(hist[-1]['t']).date()
        prev = [b for b in hist if _et(b['t']).date() == prev_day]
        if prev:
            prior_close = prev[-1]['c']
    prior_close = float(prior_close) if prior_close else None

    day = session_date or _et(sess[0]['t']).date().isoformat()
    open_px = sess[0]['o']
    gap_pct = ((open_px / prior_close) - 1) * 100 if prior_close else None
    drive_end = _opening_drive_end(sess)
    box = detect_range(sess, drive_end)

    raw = []
    ors = _open_reversal(sess)
    if ors:
        # Only the first opening-drive reversal counts; later pauses in the
        # first 80 minutes are not a second "open reversal".
        raw.append(ors[0])
    raw.extend(_range_signals(sess, box))
    raw.extend(_pullback_signals(sess, box))
    raw.sort(key=lambda s: (s['idx'], s['kind'] != 'range_confirm'))

    # Dedup: if two signals share the same bar and side, keep the higher-kind
    # (confirm > pullback > open > probe) — actually keep confirm over probe.
    rank = {'range_confirm': 3, 'breakout_pullback': 3, 'open_reversal': 2, 'range_probe': 1}
    uniq, seen = [], set()
    for s in raw:
        key = (s['idx'], s['side'])
        if key in seen:
            # replace if higher rank
            for i, u in enumerate(uniq):
                if u['idx'] == s['idx'] and u['side'] == s['side'] and rank.get(s['kind'], 0) > rank.get(u['kind'], 0):
                    uniq[i] = s
            continue
        seen.add(key)
        uniq.append(s)
    raw = uniq

    kept = []
    for s in raw:
        s['score'] = _score(s, sess, box, prior_close)
        s['tier'] = _tier(s['score'])
        if s['score'] < MIN_SCORE:
            continue
        _fill_and_r(s, sess)
        s['explain'] = _explain(s, sess, box, prior_close)
        s['time_et'] = _et(s['t']).strftime('%H:%M')
        kept.append(s)

    pushed_n, held_n = _apply_cooldown(kept)

    # Numbered markers: 复盘 view numbers all kept signals in time order.
    for i, s in enumerate(kept, 1):
        s['n'] = i
        # levels for 1R / 2R lines
        risk = abs(s['entry'] - s['stop'])
        if s['side'] == 'long':
            s['r1'] = px(s['entry'] + risk)
            s['r2'] = px(s['entry'] + 2 * risk)
        else:
            s['r1'] = px(s['entry'] - risk)
            s['r2'] = px(s['entry'] - 2 * risk)

    subtitle = _narrative(sess, prior_close, box, kept)
    gap_note = _gap_note(sess, prior_close)
    mmdd = f'{int(day[5:7])}/{int(day[8:10])}'
    title = f'{mmdd} {symbol} 5分钟 · 价格行为复盘'

    box_out = None
    if box:
        box_out = {
            'bar_start': box['bar_start'],
            'bar_end': box['bar_end'],
            't_start': sess[box['i']]['t'],
            't_end': sess[box['j']]['t'],
            'low': px(box['low']),
            'high': px(box['high']),
            'minutes': box['minutes'],
            'label': f'震荡区间 {px(box["low"])}–{px(box["high"])} 磨了 {box["minutes"]} 分钟',
        }

    def slim(s):
        keys = ('n', 'kind', 'side', 'bar', 't', 'time_et', 'entry', 'stop', 'risk',
                'r1', 'r2', 'score', 'tier', 'pushed', 'held', 'title', 'explain',
                'fill_bar', 'fill_price', 'stopped', 'realized_r', 'max_r',
                'first_wave_r', 'status')
        return {k: s[k] for k in keys if k in s}

    return {
        'ok': True,
        'symbol': symbol,
        'date': day,
        'half_day': bool(half_day),
        'title': title,
        'subtitle': subtitle,
        'gap_note': gap_note,
        'prior_close': px(prior_close) if prior_close else None,
        'open': px(open_px),
        'last': px(sess[-1]['c']),
        'high': px(max(b['h'] for b in sess)),
        'low': px(min(b['l'] for b in sess)),
        'gap_pct': round(gap_pct, 2) if gap_pct is not None else None,
        'n_bars': len(sess),
        'session_open_t': sess[0]['t'],
        'range': box_out,
        'signals': [slim(s) for s in kept],
        'pushed_n': pushed_n,
        'held_n': held_n,
        'bars': [{'t': b['t'], 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c'], 'v': b['v'],
                  'e20': None if b['e20'] is None else round(b['e20'], 4),
                  'e120': None if b['e120'] is None else round(b['e120'], 4)} for b in sess],
        'rules': 'm5-pa-v1',
        'cooldown_minutes': 60,
    }
