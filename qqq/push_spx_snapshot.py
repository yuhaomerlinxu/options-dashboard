#!/usr/bin/env python3
"""Compute the Futu SPX close estimate on this box and POST it to Render.

Read-only: opens a Futu quote context only, never a trade context, and
never places, modifies or cancels orders.

Intended to run as a long-lived process on the box (OpenD is local).
Refresh every few minutes during the US session, and more slowly
off-hours so a sleeping Render instance picks up the last close after
it wakes. The supervisor script restarts this process if it exits.
"""
from __future__ import annotations

import json
import os
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
BJ = ZoneInfo('Asia/Shanghai')
DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(DIR)
if DIR not in sys.path:
    sys.path.insert(0, DIR)

DEFAULT_URL = 'https://options-dashboard-pp77.onrender.com'
RTH_INTERVAL = int(os.environ.get('SPX_PUSH_RTH_SEC', '180'))
OFF_INTERVAL = int(os.environ.get('SPX_PUSH_OFF_SEC', '900'))
FAIL_BACKOFF_CAP = 300


def _log(msg):
    ts = datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S')
    print(f'{ts} BJ {msg}', flush=True)


def _load_env_files():
    for path in (
        os.environ.get('DASH_ENV_FILE'),
        '/workspace/options-dashboard/.env',
        os.path.join(ROOT, '.env'),
        '/workspace/.longport.env',
    ):
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith('#') or '=' not in line:
                        continue
                    k, _, v = line.partition('=')
                    k, v = k.strip(), v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except OSError as e:
            _log(f'env file skip {os.path.basename(path)}: {type(e).__name__}')


def _dash_token():
    return (os.environ.get('DASH_TOKEN') or '').strip()


def _dash_url():
    return (os.environ.get('RENDER_DASH_URL') or os.environ.get('DASH_URL') or DEFAULT_URL).rstrip('/')


def _interval():
    # Late import so tests can stub; strategyapi.in_rth uses echoapi.
    try:
        import spx_snapshot as S
        return RTH_INTERVAL if S.in_rth() else OFF_INTERVAL
    except Exception:
        return OFF_INTERVAL


def build_snapshot():
    """Return a Futu-sourced snapshot dict, or a dict with 'error'."""
    import strategyapi
    est = strategyapi.close_estimate('SPX')
    if not isinstance(est, dict) or est.get('error'):
        return {'error': 'close_estimate_failed: ' + str((est or {}).get('error') or 'empty')}
    if est.get('chain_source') != 'futu':
        return {
            'error': 'not_futu',
            'chain_source': est.get('chain_source'),
            'source': est.get('source'),
        }
    payload = None
    payload_err = None
    try:
        payload = strategyapi.payload('SPX')
        if not isinstance(payload, dict) or payload.get('error'):
            payload_err = (payload or {}).get('error') or 'empty'
            payload = None
        elif payload.get('chain_source') and payload.get('chain_source') != 'futu':
            payload_err = 'payload_chain_source=' + str(payload.get('chain_source'))
            payload = None
    except Exception as e:
        payload_err = type(e).__name__ + ': ' + str(e)[:200]
        payload = None
    doc = {
        'schema': 1,
        'chain_source': 'futu',
        'spot_source': 'longbridge',
        'close_estimate': est,
        'payload': payload,
        'computed_bj': est.get('computed_bj') or datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S'),
        'computed_ts': time.time(),
        'asof_bj': est.get('asof_bj'),
        'asof_et': est.get('asof_et'),
        'session_date': (payload or {}).get('session_date'),
        'expiry': est.get('expiry') or (payload or {}).get('expiry'),
        'call_wall': est.get('call_wall'),
        'put_wall': est.get('put_wall'),
        'zero_gamma': est.get('zero_gamma'),
        'atm_iv': est.get('atm_iv'),
        'straddle_move': est.get('straddle_move'),
        'em_close': est.get('em_close'),
        'spot': est.get('spot'),
        'n_quotes': est.get('n_quotes'),
        'em_note': est.get('em_note'),
    }
    if payload_err:
        doc['payload_error'] = payload_err
    fc = None
    try:
        fc = build_fly_chain(est.get('spot'))
    except Exception as e:
        _log('fly_chain skipped: ' + type(e).__name__ + ': ' + str(e)[:160])
    qb = None
    try:
        qb = build_quant_block(est.get('spot'), payload)
        if not qb:
            _log('quant block skipped: futu chain unavailable')
    except Exception as e:
        _log('quant block skipped: ' + type(e).__name__ + ': ' + str(e)[:160])
    fc, qb = carry_last_good(fc, qb, doc.get('expiry'))
    if fc:
        doc['fly_chain'] = fc
    if qb:
        doc['quant'] = qb
    return doc


LAST_GOOD_FILE = os.environ.get('SPX_DETAIL_LAST_GOOD') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'data', 'spx_detail_last_good.json')
CARRIED_STALE_SEC = 6 * 3600  # carried data older than this is labelled 过期


def _expiry_passed(expiry, now_et=None):
    """True when an SPXW expiry has settled (after 16:15 ET on its expiry date)."""
    if not expiry:
        return True
    now_et = now_et or datetime.now(ET)
    try:
        d = datetime.strptime(str(expiry)[:10], '%Y-%m-%d').date()
    except ValueError:
        return True
    if d < now_et.date():
        return True
    return d == now_et.date() and (now_et.hour > 16 or (now_et.hour == 16 and now_et.minute >= 15))


def _bj_age_sec(bj_str):
    try:
        t = datetime.strptime(str(bj_str)[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=BJ)
        return time.time() - t.timestamp()
    except Exception:
        return None


def carry_last_good(fc, qb, expiry):
    """Remember good Futu fly/quant blocks on the box. When a later cycle cannot
    fetch them, push the last good Futu block instead, marked as carried
    (上一次数据, or 过期 when old). Never carries across expiries and never
    carries expired contracts. Never substitutes a SPY proxy."""
    try:
        saved = json.load(open(LAST_GOOD_FILE)) if os.path.exists(LAST_GOOD_FILE) else {}
    except Exception:
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    changed = False
    out = []
    for name, cur in (('fly_chain', fc), ('quant', qb)):
        if cur:
            saved[name] = cur
            saved[name + '_expiry'] = cur.get('expiry') or cur.get('nearest_expiry') or expiry
            changed = True
            out.append(cur)
            continue
        prev = saved.get(name)
        prev_exp = saved.get(name + '_expiry')
        if not isinstance(prev, dict):
            out.append(None)
            continue
        if _expiry_passed(prev_exp) or (expiry and prev_exp and str(prev_exp)[:10] != str(expiry)[:10]):
            _log('%s not carried: last good expiry %s is expired or differs from %s' % (name, prev_exp, expiry))
            out.append(None)
            continue
        prev = json.loads(json.dumps(prev))
        data_bj = prev.get('data_bj') or prev.get('fetched_bj')
        age = _bj_age_sec(data_bj)
        prev['carried_forward'] = True
        prev['data_bj'] = data_bj
        prev['carried_label'] = '过期' if (age is None or age > CARRIED_STALE_SEC) else '上一次数据'
        _log('%s fetch failed: carrying last good Futu data from %s (%s)' % (name, data_bj, prev['carried_label']))
        out.append(prev)
    if changed:
        try:
            os.makedirs(os.path.dirname(LAST_GOOD_FILE), exist_ok=True)
            tmp = LAST_GOOD_FILE + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(saved, f, ensure_ascii=False, default=str)
            os.replace(tmp, LAST_GOOD_FILE)
        except Exception as e:
            _log('last-good save failed: ' + type(e).__name__)
    return out[0], out[1]


def build_fly_chain(spot):
    """Compact SPXW bid/ask chain for the butterfly radar. Read-only quotes.

    Rows: [expiry, strike, cp, bid, ask, last, iv]. Only SPXW contracts.
    """
    import futu_spx as F
    if not spot:
        return None
    data = F.load_spx_chain(spot=float(spot))
    if not data or data.get('error') or not data.get('quotes'):
        return None
    rows = []
    for q in data['quotes']:
        if q.get('product') != 'SPXW' or q.get('strike') is None or not q.get('expiry'):
            continue
        iv = q.get('iv')
        rows.append([
            q['expiry'], q['strike'], q['cp'], q.get('bid'), q.get('ask'), q.get('last'),
            None if iv is None else round(float(iv), 4),
        ])
    if not rows:
        return None
    return {
        'source': 'futu-spxw',
        'spot': float(spot),
        'fetched_bj': data.get('fetched_at_bj') or datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S'),
        'expiries': sorted({r[0] for r in rows}),
        'quotes': rows,
    }



def build_quant_block(spot, payload=None):
    """Per-strike Futu SPX/SPXW data for the /quant page. Read-only quotes.

    Levels come from the strategy payload computed in the same push cycle, so
    /quant and /strategy show the same Futu levels. ``by`` keeps the call/put
    OI and volume split; ``quotes`` keeps per-contract rows for the flow panel.
    Returns None when the Futu chain is unavailable (never a SPY proxy).
    """
    import futu_spx as F
    if not spot:
        return None
    data = F.load_spx_chain(spot=float(spot))
    if not data or data.get('error') or not data.get('by'):
        return None
    by = data['by']
    strikes = []
    for k in sorted(by):
        r = by[k]
        strikes.append({
            'k': round(float(k), 2),
            'gex_oi': round(float(r.get('gex_oi') or 0.0), 2),
            'gex_vol': round(float(r.get('gex_vol') or 0.0), 2),
            'dex': round(float(r.get('dex') or 0.0), 2),
            'oi_c': int(r.get('oi_c') or 0),
            'oi_p': int(r.get('oi_p') or 0),
            'vol_c': int(r.get('vol_c') or 0),
            'vol_p': int(r.get('vol_p') or 0),
            'iv_c': None if r.get('iv_c') is None else round(float(r['iv_c']), 4),
            'iv_p': None if r.get('iv_p') is None else round(float(r['iv_p']), 4),
        })
    quotes = []
    for q in data.get('quotes') or []:
        if q.get('strike') is None or not q.get('expiry'):
            continue
        quotes.append({
            'expiry': q['expiry'], 'strike': q['strike'], 'cp': q.get('cp'),
            'product': q.get('product'),
            'oi': int(q.get('oi') or 0), 'volume': int(float(q.get('volume') or 0)),
            'iv': None if q.get('iv') is None else round(float(q['iv']), 4),
            'last': q.get('last'), 'bid': q.get('bid'), 'ask': q.get('ask'),
        })
    pl = payload if isinstance(payload, dict) and payload.get('chain_source') == 'futu' else None
    levels = dict((pl or {}).get('levels') or {})
    if not levels:
        import strategyapi as ST
        _, _, _, _, levels, _, _ = ST._futu_levels_and_by(float(spot), [], data)
        levels = {k: (round(v, 2) if isinstance(v, float) and k not in ('gex_oi_total', 'gex_vol_total', 'dex_total') else v)
                  for k, v in levels.items()}
    levels['call_wall'] = data.get('call_wall') if data.get('call_wall') is not None else levels.get('call_wall')
    levels['put_wall'] = data.get('put_wall') if data.get('put_wall') is not None else levels.get('put_wall')
    if data.get('zero_gamma') is not None:
        levels['zero_gamma'] = data.get('zero_gamma')

    def _oi_at(strike, field):
        if strike is None:
            return None
        for r in strikes:
            if abs(r['k'] - float(strike)) < 0.01:
                return r[field]
        return None

    return {
        'chain_source': 'futu',
        'spot': float(spot),
        'fetched_bj': data.get('fetched_at_bj'),
        'expiry': (pl or {}).get('expiry') or data.get('nearest_expiry'),
        'nearest_expiry': data.get('nearest_expiry'),
        'expiries_used': data.get('expiries_used') or [],
        'n_contracts': data.get('n_used') or len(quotes),
        'levels': levels,
        'levels_from': 'strategy_payload' if pl else 'futu_chain',
        'call_wall_oi': _oi_at(levels.get('call_wall'), 'oi_c'),
        'put_wall_oi': _oi_at(levels.get('put_wall'), 'oi_p'),
        'atm_iv': (pl or {}).get('atm_iv') if (pl or {}).get('atm_iv') is not None else data.get('atm_iv'),
        'smile': (pl or {}).get('smile') or [{'k': r['k'], 'call': r['iv_c'], 'put': r['iv_p']} for r in strikes if r['iv_c'] or r['iv_p']],
        'strikes': strikes,
        'quotes': quotes,
    }


def post_snapshot(doc, url=None, token=None, timeout=45):
    url = (url or _dash_url()) + '/api/strategy/spx_snapshot'
    token = token or _dash_token()
    if not token or len(token) < 16:
        return {'ok': False, 'error': 'DASH_TOKEN missing or too short'}
    body = json.dumps(doc, ensure_ascii=False, default=str).encode()
    req = urllib.request.Request(
        url, data=body, method='POST',
        headers={
            'Content-Type': 'application/json; charset=utf-8',
            'Authorization': 'Bearer ' + token,
            'Accept': 'application/json',
        },
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = r.read().decode('utf-8', 'replace')
            try:
                return json.loads(raw)
            except ValueError:
                return {'ok': False, 'error': 'non-json response', 'status': r.status}
    except urllib.error.HTTPError as e:
        raw = e.read().decode('utf-8', 'replace')[:400]
        return {'ok': False, 'error': f'HTTP {e.code}', 'body': raw}
    except Exception as e:
        return {'ok': False, 'error': type(e).__name__ + ': ' + str(e)[:200]}


def once():
    doc = build_snapshot()
    if doc.get('error'):
        return doc
    est = doc.get('close_estimate') or {}
    _log(
        'built futu snapshot estimate=%s range50=%s expiry=%s zg=%s quotes=%s payload=%s'
        % (est.get('estimate'), est.get('range_50'), doc.get('expiry'),
           est.get('zero_gamma'), est.get('n_quotes'),
           'yes' if doc.get('payload') else doc.get('payload_error') or 'no')
    )
    res = post_snapshot(doc)
    if res.get('ok'):
        _log('pushed ok pushed_bj=%s estimate=%s' % (res.get('pushed_bj'), res.get('estimate')))
    else:
        _log('push failed: ' + str(res.get('error')) + ((' ' + str(res.get('body'))) if res.get('body') else ''))
    def _run_capped(label, fn, timeout):
        """Run a side push with a hard cap so a hung Futu/Longbridge call cannot stall the loop overnight."""
        import threading
        box = {}
        def _run():
            try:
                box['r'] = fn()
            except Exception as e:
                box['e'] = e
        th = threading.Thread(target=_run, name=label, daemon=True)
        th.start()
        th.join(timeout)
        if th.is_alive():
            _log(label + ' timed out after %ss' % timeout)
            return {'ok': False, 'error': 'timeout_%s' % timeout}
        if 'e' in box:
            _log(label + ' skipped: ' + type(box['e']).__name__ + ': ' + str(box['e'])[:200])
            return {'ok': False, 'error': str(box['e'])[:200]}
        return box.get('r') or {'ok': False, 'error': 'empty'}

    res = dict(res)
    try:
        import push_spx_levels
        lv = _run_capped('levels push', push_spx_levels.once, 120)
        res['levels_ok'] = bool(lv.get('ok'))
        if not lv.get('ok'):
            res['levels_error'] = lv.get('error')
    except Exception as e:
        _log('levels push skipped: ' + type(e).__name__ + ': ' + str(e)[:200])
    # Board push runs in its own process (push_spx_board.py --loop) so a hung
    # Futu/levels call cannot delay it.
    return res if res.get('ok') else {**res, 'build_ok': True}


def loop():
    _load_env_files()
    if not os.environ.get('LBSAFE') and os.path.isfile(os.path.join(ROOT, 'lbsafe')):
        os.environ['LBSAFE'] = os.path.join(ROOT, 'lbsafe')
    token = _dash_token()
    if not token or len(token) < 16:
        _log('refusing to start: DASH_TOKEN missing or too short')
        return 2
    _log('pusher starting url=%s rth_sec=%s off_sec=%s' % (_dash_url(), RTH_INTERVAL, OFF_INTERVAL))
    fail = 0
    while True:
        t0 = time.time()
        try:
            res = once()
            if res.get('ok'):
                fail = 0
                sleep = _interval()
            elif res.get('error') == 'not_futu':
                fail += 1
                sleep = min(FAIL_BACKOFF_CAP, 60 * fail)
                _log('OpenD/Futu unavailable (source=%s), retry in %ss' % (res.get('chain_source'), sleep))
            else:
                fail += 1
                sleep = min(FAIL_BACKOFF_CAP, 30 * fail)
        except Exception:
            fail += 1
            sleep = min(FAIL_BACKOFF_CAP, 30 * fail)
            _log('pusher cycle error:\n' + traceback.format_exc())
        # Don't drift too far if a cycle was slow.
        spent = time.time() - t0
        time.sleep(max(5, sleep - spent))


if __name__ == '__main__':
    if '--once' in sys.argv:
        _load_env_files()
        if not os.environ.get('LBSAFE') and os.path.isfile(os.path.join(ROOT, 'lbsafe')):
            os.environ['LBSAFE'] = os.path.join(ROOT, 'lbsafe')
        res = once()
        # Never print secrets; this result has no token.
        print(json.dumps({k: res.get(k) for k in ('ok', 'error', 'pushed_bj', 'estimate', 'chain_source', 'source', 'fresh', 'expiry', 'build_ok') if k in res or res.get(k) is not None}, ensure_ascii=False))
        sys.exit(0 if res.get('ok') else 1)
    sys.exit(loop() or 0)
