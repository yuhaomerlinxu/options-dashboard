"""Descriptive multi-level volatility squeeze, calculated only from /quant candles.

All calculations are backward-looking. The latest available bar, including an
in-progress bar, is included. No orders, alerts, or trade signals.
"""
from __future__ import annotations

import math
import threading
import time
from concurrent.futures import wait
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import us_market_calendar as cal

ET = ZoneInfo("America/New_York")
N = 20
BB = 2.0
LEVELS = ((3, 1.0), (2, 1.5), (1, 2.0))
SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "1D": 86400}
TABLE_TFS = ("5m", "15m", "1h", "1D")
SYMBOLS = ("SPX", "QQQ", "SPY")

_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="squeeze")
_TABLE_LK = threading.Lock()
_TABLE: dict = {}


def _num(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _open(d):
    return datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET)


def is_regular(b):
    dt = datetime.fromtimestamp(b["t"], ET)
    close = cal.session_close_dt(dt.date(), ET)
    if close is None:
        return False
    sess = str(b.get("sess") or "Intraday")
    if sess.lower() not in ("intraday", "regular", "normal"):
        return False
    return _open(dt.date()) <= dt < close


def _valid(b):
    # The indicator uses high, low and close; index opens can occasionally lie
    # outside the reported high/low range.
    vals = [_num(b.get(k)) for k in ("h", "l", "c")]
    if any(v is None for v in vals):
        return False
    h, l, c = vals
    return h >= l and l <= c <= h


# Weights of least-squares fitted endpoint, oldest to newest.
_XM = (N - 1) / 2
_SXX = sum((j - _XM) ** 2 for j in range(N))
_WEIGHTS = [1 / N + (j - _XM) * _XM / _SXX for j in range(N)]


def calculate(bars):
    """Return one result per input bar; input must be chronological."""
    out = []
    win = []       # valid contiguous bars
    delta = []
    prev = None
    for b in bars:
        if not _valid(b):
            win, delta = [], []
            prev = None
            out.append({"t": b.get("t"), "level": None, "mom": None, "color": None,
                        "dir": None, "count": 0, "level_count": 0,
                        "released_bars": None, "count_partial": False})
            continue
        win.append(b)
        if len(win) > 2 * N:
            win = win[-N:]
        i = len(win) - 1
        c = float(b["c"])
        h = float(b["h"])
        l = float(b["l"])
        cur = {"t": b["t"], "level": None, "mom": None, "color": None, "dir": None,
               "count": 0, "level_count": 0, "released_bars": None, "count_partial": False}
        if len(win) >= N:
            w = win[-N:]
            closes = [float(x["c"]) for x in w]
            mean = sum(closes) / N
            sd = math.sqrt(sum((x - mean) ** 2 for x in closes) / N)
            trs = [float(x["_tr"]) for x in w]
            avg_tr = sum(trs) / N
            level = 0
            for lv, mult in LEVELS:
                if BB * sd <= mult * avg_tr + 1e-10:
                    level = lv
                    break
            hh = max(float(x["h"]) for x in w)
            ll = min(float(x["l"]) for x in w)
            delta.append(c - ((hh + ll) / 2 + mean) / 2)
            delta = delta[-N:]
            cur.update(level=level, bb_upper=mean + BB * sd, bb_lower=mean - BB * sd,
                       basis=mean, avg_tr=avg_tr)
            if len(delta) == N:
                mom = sum(a * v for a, v in zip(_WEIGHTS, delta))
                cur["mom"] = mom
                pm = prev.get("mom") if prev else None
                if pm is None:
                    direction = None
                elif abs(mom - pm) <= 1e-10:
                    direction = 0
                else:
                    direction = 1 if mom > pm else -1
                rising = direction == 1
                cur["dir"] = direction
                if pm is not None:
                    cur["color"] = ("pos_up" if rising else "pos_down") if mom >= 0 else (
                        "neg_up" if rising else "neg_down")

            if level > 0:
                if prev and prev.get("level"):
                    cur["count"] = prev["count"] + 1
                    cur["count_partial"] = prev["count_partial"]
                else:
                    cur["count"] = 1
                    cur["count_partial"] = not prev or prev.get("level") is None
                cur["level_count"] = prev["level_count"] + 1 if prev and prev.get("level") == level else 1
            elif prev and prev.get("level") is not None:
                if prev["level"] > 0:
                    cur["released_bars"] = 1
                    cur["previous_count"] = prev["count"]
                    cur["previous_partial"] = prev["count_partial"]
                elif prev.get("released_bars") is not None:
                    cur["released_bars"] = prev["released_bars"] + 1
                    cur["previous_count"] = prev.get("previous_count")
                    cur["previous_partial"] = prev.get("previous_partial", False)
        out.append(cur)
        prev = cur
    return out


def _prepare(bars, tf, now, session="rth"):
    dedup = {}
    for b in bars or []:
        t = _num(b.get("t"))
        if t is None or t > now:
            continue
        dedup[int(t)] = b
    out = []
    prev_close = None
    for t in sorted(dedup):
        b = dedup[t]
        if tf != "1D" and session == "rth" and not is_regular(b):
            continue
        x = dict(b)
        if _valid(x):
            h, l, c = float(x["h"]), float(x["l"]), float(x["c"])
            x["_tr"] = h - l if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))
            prev_close = c
        else:
            prev_close = None
        out.append(x)
    return out


def _trading_date(t, tf):
    return datetime.fromtimestamp(t, ET).date()


def bar_end(t, tf):
    dt = datetime.fromtimestamp(t, ET)
    close = cal.session_close_dt(dt.date(), ET)
    if tf == "1D":
        if close is not None:
            return close.timestamp()
        return (dt + timedelta(days=1)).timestamp()
    end = t + SECONDS.get(tf, 300)
    if close is not None and _open(dt.date()) <= dt < close:
        end = min(end, close.timestamp())
    return end


def stale_after(b, tf, session="rth"):
    """Time after which this bar should have been superseded during regular trading."""
    t = int(b["t"])
    dt = datetime.fromtimestamp(t, ET)
    d = dt.date()
    grace = 180 if tf == "1m" else 300
    end = bar_end(t, tf)
    close = cal.session_close_dt(d, ET)

    def next_open(day):
        return cal.next_trading_day(day)

    if tf == "1D":
        # A daily bar stays valid through the close and until the next session opens.
        if tf == "1D":
            nd = next_open(d)
            return _open(nd).timestamp() + 900

    if close is not None and dt < _open(d):
        return _open(d).timestamp() + grace
    if close is not None and _open(d) <= dt < close:
        if end >= close.timestamp():
            return _open(next_open(d)).timestamp() + grace
        return end + grace
    # Outside regular hours (only retained in all-session mode).
    if close is not None and dt >= close:
        return _open(next_open(d)).timestamp() + grace
    nd = d
    while not cal.is_trading_day(nd):
        nd += timedelta(days=1)
    return _open(nd).timestamp() + grace


def _extended_week_active(dt):
    # ETF extended and overnight trading: Sunday 20:00 ET through Friday 20:00 ET.
    wd = dt.weekday()
    minute = dt.hour * 60 + dt.minute
    if wd == 5:
        return False
    if wd == 6:
        return minute >= 20 * 60
    if wd == 4 and minute >= 20 * 60:
        return False
    return True


def extended_stale_after(b, tf, regular_limit):
    """Deadline for extended-hours ETF data, allowing a longer tolerance for thin trading."""
    tolerance = max(900, SECONDS.get(tf, 300) + 300)
    cursor = int(b["t"]) + SECONDS.get(tf, 300)
    remaining = tolerance
    # Walk through time in one-minute steps; DST changes do not affect elapsed seconds.
    for _ in range(60 * 24 * 5):
        dt = datetime.fromtimestamp(cursor, ET)
        if _extended_week_active(dt):
            remaining -= 60
            if remaining <= 0:
                return min(regular_limit, cursor + 60)
        cursor += 60
        if cursor >= regular_limit:
            break
    return regular_limit


def build(kline, tf, now=None, session="rth", include_series=True):
    now = time.time() if now is None else now
    kline = kline or {}
    source = kline.get("source") or "unavailable"
    history = kline.get("_squeeze_history")
    bars = history if history is not None else (kline.get("bars") or [])
    prepared = _prepare(bars, tf, now, session)
    series = calculate(prepared)
    base = {
        "tf": tf, "source": source, "session": "daily" if tf == "1D" else session,
        "status": "missing", "t": None, "stale_after": None, "in_progress": False,
        "latest": None, "fetched_at": kline.get("_fetched_at"),
    }
    if series:
        last = series[-1]
        b = prepared[-1]
        end = bar_end(b["t"], tf)
        limit = stale_after(b, tf, session)
        if session == "all" and tf != "1D" and any(not is_regular(z) for z in prepared):
            # Apply extended-hours freshness to ETF series that actually contain extended bars.
            limit = extended_stale_after(b, tf, limit) if not (cal.in_rth(datetime.fromtimestamp(b["t"], ET)) and bar_end(b["t"], tf) < cal.session_close_dt(datetime.fromtimestamp(b["t"], ET).date(), ET).timestamp()) else limit
        base.update(t=b["t"], end=end, stale_after=limit, in_progress=bool(b["t"] <= now < end))
        if last["level"] is None or last["mom"] is None:
            base["status"] = "missing"
            base["reason"] = "K线不足，无法计算"
        elif now > limit or kline.get("_refresh_failed"):
            base["status"] = "stale"
        else:
            base["status"] = "ok"
            base["latest"] = last
    else:
        base["reason"] = "暂无K线数据"
    if include_series:
        # Return all calculated bars so every main-chart candle can be matched by timestamp.
        visible_times = {b["t"] for b in (kline.get("bars") or [])}
        base["series"] = [
            {k: (round(v, 6) if isinstance(v, float) else v)
             for k, v in x.items() if k in (
                 "t", "level", "mom", "color", "dir", "count", "level_count",
                 "released_bars", "count_partial", "previous_count", "previous_partial",
                 "bb_upper", "bb_lower", "basis", "avg_tr")}
            for x in series if x["t"] in visible_times
        ]
    return base


def attach(kline, tf):
    """Public kline plus squeeze results; never mutate the shared cache."""
    k = dict(kline or {})
    result = {}
    for session in ("rth", "all"):
        try:
            result[session] = build(k, tf, session=session)
        except Exception:
            result[session] = {"tf": tf, "status": "missing", "series": [], "latest": None,
                               "t": None, "source": k.get("source") or "unavailable",
                               "reason": "挤压指标计算失败"}
        if tf == "1D":
            result["all"] = result["rth"]
            break
    k.pop("_squeeze_history", None)
    k.pop("_fetched_at", None)
    k.pop("_refresh_failed", None)
    return k, result


def _table_kline(Q, sym, tf):
    key = ("quant_kline", sym, tf)
    with Q._CACHE_LK:
        ent = Q._CACHE.get(key)
    # Reuse the main chart cache. Other timeframes refresh less often to limit
    # shared Longbridge connections.
    age_limit = (300 if tf == "1D" else 90) if Q._rth_now() else 300
    if ent and time.time() - ent[0] < age_limit:
        return ent[1]
    return Q._fetch_kline(sym, tf)


def table(session="rth"):
    import quantapi as Q
    session = "all" if session == "all" else "rth"
    with _TABLE_LK:
        cached = _TABLE.get(session)
        if cached and time.time() - cached[0] < 5:
            return cached[1]

        jobs = {(s, tf): _POOL.submit(_table_kline, Q, s, tf)
                for s in SYMBOLS for tf in TABLE_TFS}
        wait(list(jobs.values()), timeout=28)
        rows = {}
        now = time.time()
        for (s, tf), f in jobs.items():
            try:
                if not f.done():
                    f.cancel()
                    raise TimeoutError()
                k = f.result()
                r = build(k, tf, now=now, session=session, include_series=False)
            except Exception:
                r = {"tf": tf, "status": "missing", "t": None, "latest": None,
                     "source": "unavailable", "reason": "暂无K线数据"}
            rows.setdefault(s, {})[tf] = r
        result = {"ok": True, "session": session, "rows": rows, "generated_at": now}
        _TABLE[session] = (time.time(), result)
        return result
