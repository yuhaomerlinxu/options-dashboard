"""蝶式机会雷达 data (/strategy/fly/data).

Display-only. Read-only market data (Longbridge quotes/depth, pushed Futu SPXW
chain). Never places orders.

- SPX: real SPXW chain (bid/ask) pushed by the box inside the Futu SPX snapshot
  (fly_chain). Falls back to the old SPY-scaled chain, clearly labelled.
- SPX close estimate: exactly what /strategy/data serves (snapshot payload's
  close_estimate), so the two pages agree.
- SPY/QQQ: Longbridge option quotes + top-of-book depth (bid/ask) per leg.
- Butterfly cost uses bid/ask mid when both sides exist; last trade otherwise
  (flagged). Natural (worst-side) cost and the whole-fly bid/ask width are shown.
"""
from __future__ import annotations
import math, threading, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

import strategyapi as S
import echoapi as E

ET = ZoneInfo('America/New_York')
BJ = ZoneInfo('Asia/Shanghai')

WIDE_REL = 0.25
WIDE_ABS = 0.10

_dlock = threading.Lock()
_dcache = {}
_pxlock = threading.Lock()


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if math.isnan(v) or math.isinf(v):
        return None
    return v


def _r(x, n=2):
    return None if x is None else round(float(x), n)


def _ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _depth_one(sym):
    """Top of book (bid, ask) for one option, read-only."""
    try:
        d = S._sdk_ctx().depth(sym)
        # Reading the SDK's Decimal prices from several threads at once can
        # deadlock, so convert them under a lock.
        with _pxlock:
            bid = _num(str(d.bids[0].price)) if d.bids else None
            ask = _num(str(d.asks[0].price)) if d.asks else None
        return bid, ask
    except Exception:
        pass
    try:
        d = E._run(['depth', sym], 12) or {}
        bids, asks = d.get('bids') or [], d.get('asks') or []
        bid = _num(bids[0].get('price')) if bids else None
        ask = _num(asks[0].get('price')) if asks else None
        return bid, ask
    except Exception:
        return None, None


def _depths(symbols):
    ttl = 20 if S._rth_now() else 900
    now = time.time()
    out, need = {}, []
    with _dlock:
        for s in symbols:
            c = _dcache.get(s)
            if c and now - c[0] <= ttl:
                out[s] = (c[1], c[2])
            else:
                need.append(s)
    if need:
        try:
            S._sdk_ctx()  # create the SDK context once, on this thread (concurrent import deadlocks)
        except Exception:
            pass
        with ThreadPoolExecutor(max_workers=16) as ex:
            res = list(ex.map(_depth_one, need))
        now = time.time()
        with _dlock:
            for s, (b, a) in zip(need, res):
                if b is not None or a is not None:
                    _dcache[s] = (now, b, a)
                out[s] = (b, a)
    return out


def _leg(q):
    if not q:
        return None
    bid, ask, last = _num(q.get('bid')), _num(q.get('ask')), _num(q.get('last'))
    if ask is not None and ask <= 0:
        ask = None
    if bid is not None and bid < 0:
        bid = None
    if bid is None and ask is not None:
        bid = None
    flags = []
    if bid is not None and ask is not None and ask >= bid and ask > 0:
        mid = (bid + ask) / 2.0
        basis = 'mid'
        spread = ask - bid
        if bid == 0:
            flags.append('无买价')
        elif mid > 0 and spread >= WIDE_ABS and spread / mid > WIDE_REL:
            flags.append('价差宽')
    else:
        spread = None
        if last is not None and last > 0:
            mid = last
            basis = 'last'
            flags.append('无买卖盘，用最新价')
        else:
            return {'bid': bid, 'ask': ask, 'last': last, 'mid': None, 'basis': None,
                    'spread': None, 'flags': ['无报价'], 'iv': _num(q.get('iv'))}
    return {'bid': bid, 'ask': ask, 'last': last, 'mid': mid, 'basis': basis,
            'spread': spread, 'flags': flags, 'iv': _num(q.get('iv'))}


def _price_fly(legs):
    lo, mi, hi = legs
    if any(l is None or l.get('mid') is None for l in legs):
        return None
    mid = lo['mid'] + hi['mid'] - 2 * mi['mid']
    basis = 'mid' if all(l['basis'] == 'mid' for l in legs) else 'last'
    nat = fly_bid = None
    if all(l['bid'] is not None and l['ask'] is not None for l in legs):
        nat = lo['ask'] + hi['ask'] - 2 * mi['bid']
        fly_bid = lo['bid'] + hi['bid'] - 2 * mi['ask']
    flags = []
    if mid <= 0:
        flags.append('中间价≤0（各腿报价时间不一致或报价异常）')
    for nm, l in zip(['低腿', '中腿', '高腿'], legs):
        for f in l['flags']:
            flags.append(nm + f)
    return {'mid': mid, 'basis': basis, 'natural': nat, 'fly_bid': fly_bid,
            'width': None if nat is None or fly_bid is None else nat - fly_bid,
            'flags': flags}


def _lb_chain(spec, expiry, spot_opt, window):
    rows, ks = S._cli_or_sdk(
        lambda: E._cached(('fly-opt', spec['id'], expiry), S._ttl(60, 900),
                          lambda: S._option_quotes(spec['opt'], expiry, spot_opt, window)),
        lambda: S._sdk_option_quotes(spec['opt'], expiry, spot_opt, window))
    base = {}
    for x in rows or []:
        try:
            k = float(x['strike_price'])
            cp = (x.get('direction') or 'C')[0].upper()
        except (TypeError, ValueError, KeyError):
            continue
        iv = _num(x.get('implied_volatility'))
        if iv is not None and iv > 2:
            iv /= 100.0
        base[(k, cp)] = {'last': _num(x.get('last')), 'iv': iv,
                         'sym': x.get('symbol') or E._occ(spec['opt'], expiry, cp, k)}
    # Depth only for strikes the grid can use: centers within ±10 (±8 SPY) of
    # spot plus the widest wing (10).
    reach = (10 if spec['id'] == 'QQQ' else 8) + 10 + 1
    deps = _depths(sorted({v['sym'] for (k, cp), v in base.items() if abs(k - spot_opt) <= reach}))
    n_ba = 0
    for v in base.values():
        b, a = deps.get(v['sym'], (None, None))
        v['bid'], v['ask'] = b, a
        if b is not None and a is not None and a > 0:
            n_ba += 1
    return base, rows, n_ba


def _pushed_snapshot():
    try:
        import spx_snapshot as SS
        snap = SS.get_snap()
        if snap and SS.is_fresh(snap):
            return snap
    except Exception:
        pass
    return None


def _spxw_chain(snap, expiry):
    fc = (snap or {}).get('fly_chain')
    if not isinstance(fc, dict):
        return None, None
    qs = fc.get('quotes') or []
    exps = sorted({str(q[0])[:10] for q in qs if isinstance(q, (list, tuple)) and len(q) >= 6})
    if not exps:
        return None, None
    use = expiry if expiry in exps else exps[0]
    book = {}
    for q in qs:
        try:
            if str(q[0])[:10] != use:
                continue
            k = float(q[1])
            cp = str(q[2]).upper()[0]
        except (TypeError, ValueError, IndexError):
            continue
        book[(k, cp)] = {'bid': _num(q[3]), 'ask': _num(q[4]), 'last': _num(q[5]),
                         'iv': _num(q[6]) if len(q) > 6 else None}
    return (book, {'expiry': use, 'exps': exps, 'meta': fc}) if book else (None, None)


def _spx_estimate_and_levels(expiry):
    snap = _pushed_snapshot()
    est, levels, src = None, {}, None
    if snap:
        import spx_snapshot as SS
        pay = snap.get('payload') or {}
        if pay.get('close_estimate'):
            est = SS.annotate_estimate(pay['close_estimate'], snap)
            src = '与策略雷达相同（富途快照 payload.close_estimate）'
        elif snap.get('close_estimate'):
            est = SS.annotate_estimate(snap['close_estimate'], snap)
            src = 'snapshot.close_estimate'
        levels = dict(pay.get('levels') or {})
        for k in ('zero_gamma', 'call_wall', 'put_wall'):
            if levels.get(k) is None and snap.get(k) is not None:
                levels[k] = snap.get(k)
    if est is None:
        try:
            est = S.close_estimate('SPX', expiry)
            src = 'close_estimate()（无新鲜富途快照）'
            if not levels:
                levels = dict((est or {}).get('levels') or {})
        except Exception as e:
            est = {'error': str(e)[:200]}
    return est, levels, src, snap


def _refs(est, levels, last):
    refs = []
    def add(key, label, v, color):
        v = _num(v)
        if v is not None:
            refs.append({'key': key, 'label': label, 'value': round(v, 2), 'color': color})
    add('estimate', '收盘预估', (est or {}).get('estimate'), '#f472b6')
    add('spot', '现价', last, '#fbbf24')
    add('max_pain', 'Max Pain', levels.get('max_pain'), '#f97316')
    add('gamma_peak', 'Gamma Peak', levels.get('gamma_peak') or levels.get('core_magnet'), '#22d3ee')
    add('zero_gamma', 'Zero Gamma', levels.get('zero_gamma'), '#eab308')
    r50 = (est or {}).get('range_50') or [None, None]
    r75 = (est or {}).get('range_75') or [None, None]
    add('r50_lo', '50%下沿', r50[0], '#5eead4')
    add('r50_hi', '50%上沿', r50[1], '#5eead4')
    add('r75_lo', '75%下沿', r75[0], '#0ea5e9')
    add('r75_hi', '75%上沿', r75[1], '#0ea5e9')
    return refs


def fly_payload(sym='SPX', expiry=None, center=None, wing=None, typ='auto'):
    spec = S.resolve(sym)
    rth = S._rth_now()
    q = S._cli_or_sdk(
        lambda: E._cached(('st-q', spec['bar']), S._ttl(5, 60), lambda: E._quote(spec['bar'])),
        lambda: S._sdk_quote(spec['bar']))
    bars = S._cli_or_sdk(
        lambda: E._cached(('st-1m', spec['bar']), S._ttl(8, 120), lambda: S._bars(spec['bar'], '1m', 500, 1)),
        lambda: S._sdk_bars(spec['bar']))
    last = bars[-1]['c'] if bars else q['last']
    if rth:
        last = q['last']

    chain_kind = None
    snap = None
    book = None
    n_ba = 0
    if spec['id'] == 'SPX':
        est, levels, est_src, snap = _spx_estimate_and_levels(expiry)
        book, info = _spxw_chain(snap, expiry)
        if book:
            chain_kind = 'spxw'
            expiry = info['expiry']
            exps = info['exps']
            scale = 1.0
            source_label = '富途 SPXW 期权链（含买卖盘），由本机推送'
    else:
        est, levels, est_src = None, {}, None

    if spec['id'] != 'SPX' or chain_kind is None:
        if spec['scale'] == 'spy':
            spy = S._cli_or_sdk(
                lambda: E._cached('st-q-spy', S._ttl(5, 60), lambda: E._quote('SPY.US')),
                lambda: S._sdk_quote('SPY.US'))
            scale = last / spy['last']
            spot_opt = spy['last']
        else:
            scale, spot_opt = 1.0, last
        exps = S._cli_or_sdk(
            lambda: E._cached(('st-exps', spec['opt']), S._ttl(60, 1800), lambda: S._exps(spec['opt'])),
            lambda: S._sdk_exps(spec['opt']))
        if not expiry or expiry not in exps:
            expiry = exps[0] if exps else None
        if not expiry:
            return {'error': '没有可用的未到期期权', 'symbol': spec['label']}
        window = 0.06 if spec['id'] == 'QQQ' else 0.05
        book, rows, n_ba = _lb_chain(spec, expiry, spot_opt, window)
        if spec['id'] == 'SPX':
            source_label = '回退：SPY 期权按 SPX/SPY=%.4f 换算（没有新鲜的富途 SPXW 链推送）' % scale
            chain_kind = 'spy-proxy'
        else:
            source_label = '长桥 %s 期权：最新成交价 + 买卖盘（depth）' % spec['label']
            chain_kind = 'longbridge'
            by, nused, T0 = S._greeks(rows, spot_opt, expiry, 1.0)
            mp = S._max_pain(rows, 1.0)
            profile = S._profile(bars, 0.25)
            levels = S._levels_from(by, last, profile, mp)
            # Same blend the strategy page uses for SPY/QQQ, from the rows already loaded.
            try:
                est = S.blend_close_estimate(last, levels, by, S._atm_iv(by, last),
                                             asof_ts=(bars[-1]['t'] if bars else None))
                est['symbol'] = spec['label']
                est['expiry'] = expiry
                est_src = 'blend_close_estimate()（与策略雷达同一函数）'
            except Exception as e:
                est = {'error': str(e)[:200]}
    n_quotes = len(book)
    if chain_kind == 'spxw':
        n_ba = sum(1 for v in book.values() if v.get('bid') is not None and v.get('ask') is not None and v['ask'] > 0)

    est = est or {}
    target = _num(est.get('estimate')) or last

    legs_cache = {}
    def leg(k, cp):
        key = (round(k, 4), cp)
        if key not in legs_cache:
            legs_cache[key] = _leg(book.get(key))
        return legs_cache[key]

    strikes = sorted({k for (k, cp) in book})
    kset = set(strikes)
    proxy = (spec['id'] == 'SPX' and chain_kind == 'spy-proxy')
    if chain_kind == 'spxw':
        wings = [5, 10, 15, 20, 25, 30, 40, 50]
        centers = [k for k in strikes if abs(k - last) <= 120 and ((k, 'C') in book or (k, 'P') in book)]
    elif proxy:
        wings = [5, 10, 15, 20, 25, 30, 40, 50]
        centers = [k for k in strikes if abs(k - last / scale) <= 12]
    else:
        wings = [1, 2, 3, 4, 5, 6, 8, 10]
        centers = [k for k in strikes if abs(k - last) <= (10 if spec['id'] == 'QQQ' else 8)]

    def fly_at(ck, w_disp, cp):
        raw_w = w_disp / scale if proxy else w_disp
        if proxy:
            if abs(raw_w - round(raw_w)) > 0.15:
                return None
            raw_w = round(raw_w)
        lo_k, hi_k = round(ck - raw_w, 4), round(ck + raw_w, 4)
        if lo_k not in kset or hi_k not in kset or ck not in kset:
            return None
        pr = _price_fly([leg(lo_k, cp), leg(ck, cp), leg(hi_k, cp)])
        if pr is None:
            return None
        dol = 100.0 * scale
        return {'wing': w_disp, 'cp': cp, 'raw_w': raw_w,
                'cost': round(pr['mid'] * dol, 2),
                'basis': pr['basis'],
                'natural': None if pr['natural'] is None else round(pr['natural'] * dol, 2),
                'fly_bid': None if pr['fly_bid'] is None else round(pr['fly_bid'] * dol, 2),
                'ba_width': None if pr['width'] is None else round(pr['width'] * dol, 2),
                'flags': pr['flags']}

    typ = typ if typ in ('C', 'P') else 'auto'
    grid = []
    for ck in centers:
        row = {'center_raw': ck, 'center': round(ck * scale, 2), 'cells': []}
        for w in wings:
            cands = []
            for cp in (('C', 'P') if typ == 'auto' else (typ,)):
                f = fly_at(ck, w, cp)
                if f is not None:
                    cands.append(f)
            cands.sort(key=lambda f: (f['basis'] != 'mid', f['cost']))
            row['cells'].append(cands[0] if cands else {'wing': w, 'cost': None, 'cp': None})
        if any(c.get('cost') is not None for c in row['cells']):
            grid.append(row)

    sel = None
    if center and wing and grid:
        try:
            c_req, w_req = float(center), int(float(wing))
        except (TypeError, ValueError):
            c_req = None
        if c_req is not None:
            row = min(grid, key=lambda r: abs(r['center'] - c_req))
            cell = next((c for c in row['cells'] if c['wing'] == w_req and c.get('cost') is not None), None)
            if cell:
                sel = dict(cell, center=row['center'], center_raw=row['center_raw'])
    if not sel and grid:
        row = min(grid, key=lambda r: abs(r['center'] - target))
        cells = [c for c in row['cells'] if c.get('cost') is not None]
        if cells:
            pos = [c for c in cells if c['cost'] is not None and c['cost'] > 0]
            c0 = sorted(pos or cells, key=lambda c: c['wing'])[0]
            sel = dict(c0, center=row['center'], center_raw=row['center_raw'])

    close_dt = datetime.fromisoformat(expiry + 'T16:00:00').replace(tzinfo=ET) if expiry else None
    T = E._tte(expiry) if expiry else None

    iv = _num(est.get('atm_iv'))
    sigma, sigma_note = None, None
    if close_dt:
        secs = (close_dt - datetime.now(ET)).total_seconds()
        em_close = _num(est.get('em_close'))
        same_day = est.get('expiry') in (None, expiry)
        if em_close and same_day:
            sigma = em_close
            sigma_note = '到期前预期波动 ±%s（收盘预估模型的 em_close）' % round(em_close, 2)
        elif iv:
            days = max(secs, 1800) / 86400.0
            sigma = last * iv * math.sqrt(days / 365.0)
            sigma_note = 'ATM IV %.1f%% × √(距到期日历时间)' % (iv * 100)
        elif em_close:
            sigma = em_close
            sigma_note = '收盘前预期波动'
    mu = target

    refs = _refs(est, levels, last)
    pnl = None
    if sel:
        cp = sel['cp']
        ck, rw = sel['center_raw'], sel['raw_w']
        width_value = rw * 100.0 * scale
        debit = sel['cost']
        max_profit = width_value - debit
        be_lo = sel['center'] - debit / 100.0
        be_hi = sel['center'] + debit / 100.0

        def payoff(Sd):
            Sr = Sd / scale
            call = cp == 'C'
            def intr(K):
                return max(Sr - K, 0) if call else max(K - Sr, 0)
            return (intr(ck - rw) + intr(ck + rw) - 2 * intr(ck)) * 100.0 * scale - debit

        def iv_leg(K):
            l = leg(K, cp)
            v = l.get('iv') if l else None
            return v if v and 0 < v < 3 else None
        ivs = [iv_leg(K) for K in (ck - rw, ck, ck + rw)]
        good = sorted(v for v in ivs if v)
        iv_fill = iv or (good[len(good) // 2] if good else None)

        def now_value(Sd):
            if not iv_fill or not T:
                return None
            Sr = Sd / scale
            call = cp == 'C'
            v = (S._bs_price(Sr, ck - rw, ivs[0] or iv_fill, T, call)
                 + S._bs_price(Sr, ck + rw, ivs[2] or iv_fill, T, call)
                 - 2 * S._bs_price(Sr, ck, ivs[1] or iv_fill, T, call))
            return v * 100.0 * scale - debit

        wpx = sel['wing']
        x0, x1 = sel['center'] - 2.5 * wpx, sel['center'] + 2.5 * wpx
        near = [r['value'] for r in refs if r['key'] in ('r75_lo', 'r75_hi')]
        for v in near:
            if abs(v - sel['center']) < 6 * wpx:
                x0, x1 = min(x0, v), max(x1, v)
        xs, ys, yn = [], [], []
        n = 120
        for i in range(n + 1):
            x = x0 + (x1 - x0) * i / n
            xs.append(round(x, 2))
            ys.append(round(payoff(x), 2))
            try:
                v = now_value(x)
                yn.append(None if v is None else round(v, 2))
            except Exception:
                yn.append(None)
        prob = None
        if sigma and sigma > 0:
            prob = _ncdf((be_hi - mu) / sigma) - _ncdf((be_lo - mu) / sigma)
        legs_out = []
        for nm, K, side, cnt in (('低腿', ck - rw, '买', 1), ('中腿', ck, '卖', 2), ('高腿', ck + rw, '买', 1)):
            l = leg(K, cp) or {}
            legs_out.append({'leg': nm, 'k': round(K * scale, 2), 'side': side, 'n': cnt, 'cp': cp,
                             'bid': _r(l.get('bid')), 'ask': _r(l.get('ask')), 'last': _r(l.get('last')),
                             'mid': _r(l.get('mid'), 3), 'basis': l.get('basis'),
                             'spread': _r(l.get('spread')),
                             'flags': l.get('flags') or (['无此合约'] if not l else []),
                             'iv': _r(l.get('iv'), 4)})
        pnl = {
            'debit': round(debit, 2),
            'basis': sel.get('basis'),
            'natural': sel.get('natural'),
            'fly_bid': sel.get('fly_bid'),
            'ba_width': sel.get('ba_width'),
            'flags': sel.get('flags') or [],
            'max_profit': round(max_profit, 2),
            'max_loss': round(-debit, 2),
            'rr': round(max_profit / debit, 2) if debit and debit > 0 else None,
            'be': [round(be_lo, 2), round(be_hi, 2)],
            'pct': round(max_profit / debit * 100, 1) if debit and debit > 0 else None,
            'prob_between_be': None if prob is None else round(prob, 4),
            'prob_sigma': _r(sigma),
            'prob_mu': _r(mu),
            'prob_note': sigma_note,
            'xs': xs, 'ys': ys, 'ynow': yn,
            'pnl_at_spot': round(payoff(last), 2),
            'inside': be_lo <= last <= be_hi,
            'edge': round(min(abs(last - be_lo), abs(last - be_hi)), 2),
            'width_value': round(width_value, 2),
            'legs': legs_out,
        }

    if sel:
        for r in refs:
            r['dist'] = round(sel['center'] - r['value'], 2)

    sig = _num(est.get('em_close')) or (S._em(last, iv, 1) if iv else None) or last * 0.008
    ranges = {
        '75': est.get('range_75') or [round(target - 1.150 * sig, 2), round(target + 1.150 * sig, 2)],
        '50': est.get('range_50') or [round(target - 0.674 * sig, 2), round(target + 0.674 * sig, 2)],
        'high': max(b['h'] for b in bars) if bars else None,
        'low': min(b['l'] for b in bars) if bars else None,
    }

    secs = (close_dt - datetime.now(ET)).total_seconds() if close_dt else 0
    if secs <= 0:
        tte_lbl = '已到期'
    elif secs < 3600:
        tte_lbl = '距到期不足 %d 分钟' % max(int(secs // 60), 1)
    elif secs < 86400:
        tte_lbl = '距到期约 %.1f 小时' % (secs / 3600)
    else:
        tte_lbl = '距到期约 %.1f 天' % (secs / 86400)

    fc_meta = ((snap or {}).get('fly_chain') or {}) if chain_kind == 'spxw' else {}
    return {
        'symbol': spec['label'],
        'chain_kind': chain_kind,
        'source_label': source_label,
        'expiry': expiry,
        'exps': exps,
        'last': round(last, 2),
        'asof_et': est.get('asof_et') or S._asof(bars[-1]['t'] if bars else None),
        'asof_bj': est.get('asof_bj'),
        'session': '盘中' if rth else '非盘中：显示上一交易时段收盘时的数据',
        'in_rth': rth,
        'pushed_bj': (snap or {}).get('pushed_bj') if spec['id'] == 'SPX' else None,
        'chain_fetched_bj': fc_meta.get('fetched_bj'),
        'tte': tte_lbl,
        'target': round(target, 2),
        'close_estimate': est,
        'estimate_source': est_src,
        'levels': {k: levels.get(k) for k in ('max_pain', 'gamma_peak', 'core_magnet', 'zero_gamma', 'call_wall', 'put_wall')},
        'refs': refs,
        'sel': sel,
        'pnl': pnl,
        'ranges': ranges,
        'grid': grid,
        'wings': wings,
        'typ': typ,
        'n_quotes': n_quotes,
        'n_bidask': n_ba,
        'atm_iv': _r(iv, 4),
    }
