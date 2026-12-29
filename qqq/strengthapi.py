"""Daily SPX, SPY, QQQ and QQQ/SPY strength charts. Read-only market data."""
from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import trendapi as T
import us_market_calendar as CAL

SYMBOLS = {"SPX": (".SPX.US", "^GSPC"), "SPY": ("SPY.US", "SPY"), "QQQ": ("QQQ.US", "QQQ")}
TITLES = {"SPX": "标普500指数", "SPY": "标普500 ETF", "QQQ": "纳斯达克100 ETF", "QQQ/SPY": "纳斯达克100 ETF / 标普500 ETF"}
HISTORY = 700
VISIBLE = 252
SWING = 5
CLUSTER = 0.01
TTL = 900
RETRY = 120
MIN_HISTORY = 450

_LOCK = threading.RLock()
_STATE: dict = {"series": {}, "attempt": 0.0, "expected": None, "checked": None}
_THREAD = None
_THREAD_LOCK = threading.Lock()


from functools import lru_cache


@lru_cache(maxsize=32)
def _historical_holidays(year: int) -> frozenset:
    """NYSE holidays for warm-up years preceding the shared 2026–2028 calendar."""
    def nth(month, weekday, n):
        d = date(year, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)

    def observed(d):
        if d.weekday() == 5:
            return d - timedelta(days=1)
        if d.weekday() == 6:
            return d + timedelta(days=1)
        return d

    # Gregorian Easter for Good Friday.
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    easter = date(year, month, day + 1)

    may31 = date(year, 5, 31)
    memorial = may31 - timedelta(days=may31.weekday())
    out = {nth(1, 0, 3), nth(2, 0, 3), easter - timedelta(days=2), memorial,
           nth(9, 0, 1), nth(11, 3, 4)}
    newyear = date(year, 1, 1)
    if newyear.weekday() != 5:  # NYSE does not close the preceding Friday for New Year.
        out.add(observed(newyear))
    fixed = [(7, 4), (12, 25)]
    if year >= 2022:
        fixed.append((6, 19))
    out.update(observed(date(year, mo, da)) for mo, da in fixed)
    out.update({date(2018, 12, 5), date(2025, 1, 9)})
    return frozenset(out)


def is_trading_day(d: date) -> bool:
    if 2026 <= d.year <= 2028:
        return CAL.is_trading_day(d)
    return d.weekday() < 5 and d not in _historical_holidays(d.year)


def _bj(ts):
    return datetime.fromtimestamp(ts, T.BJ).strftime("%Y-%m-%d %H:%M:%S") if ts else None


def _clean(raw, cutoff: date) -> dict:
    out = {}
    for d, v in (raw or {}).items():
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue
        if d <= cutoff and is_trading_day(d) and math.isfinite(x) and x > 0:
            out[d] = x
    return out


def sessions(end: date, count: int) -> list[date]:
    out = []
    d = end
    while len(out) < count:
        if is_trading_day(d):
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def sessions_between(start: date, end: date) -> list[date]:
    out = []
    d = start
    while d <= end:
        if is_trading_day(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def sma(a: list, n: int) -> list:
    out = [None] * len(a)
    for i in range(n - 1, len(a)):
        w = a[i - n + 1:i + 1]
        if all(v is not None for v in w):
            out[i] = sum(w) / n
    return out


def wilder_rsi(a: list, n: int = 14) -> list:
    """SMA seed from the first n changes; restart after any missing session."""
    out = [None] * len(a)
    changes = []
    gain = loss = None

    def value(g, l):
        if l == 0:
            return 50.0 if g == 0 else 100.0
        return 100.0 - 100.0 / (1.0 + g / l)

    for i in range(1, len(a)):
        if a[i] is None or a[i - 1] is None:
            changes, gain, loss = [], None, None
            continue
        ch = a[i] - a[i - 1]
        g, l = max(ch, 0.0), max(-ch, 0.0)
        if gain is None:
            changes.append((g, l))
            if len(changes) == n:
                gain = sum(x[0] for x in changes) / n
                loss = sum(x[1] for x in changes) / n
                out[i] = value(gain, loss)
        else:
            gain = (gain * (n - 1) + g) / n
            loss = (loss * (n - 1) + l) / n
            out[i] = value(gain, loss)
    return out


def aligned_ratio(q: dict, s: dict) -> dict:
    return {d: q[d] / s[d] for d in sorted(set(q) & set(s)) if q[d] is not None and s[d] is not None and s[d] > 0}


def swing_zones(days: list, a: list, start: int = 0) -> dict:
    result = {"supply": [], "demand": []}
    if not a or a[-1] is None:
        return result
    current = a[-1]
    n = SWING
    highs, lows = [], []
    for i in range(max(start, n), len(a) - n):
        w = a[i - n:i + n + 1]
        if any(v is None for v in w):
            continue
        left, right, v = a[i - n:i], a[i + 1:i + n + 1], a[i]
        p = {"value": v, "date": days[i].isoformat(), "confirmed": days[i + n].isoformat()}
        if v > max(left) and v >= max(right) and v > current:
            highs.append(p)
        if v < min(left) and v <= min(right) and v < current:
            lows.append(p)

    def cluster(points):
        groups = []
        for p in sorted(points, key=lambda x: (x["value"], x["date"])):
            if groups and p["value"] <= groups[-1][0]["value"] * (1 + CLUSTER):
                groups[-1].append(p)
            else:
                groups.append([p])
        zones = []
        for g in groups:
            g = sorted(g, key=lambda x: x["date"])
            zones.append({"low": min(p["value"] for p in g), "high": max(p["value"] for p in g),
                          "dates": [p["date"] for p in g], "points": g})
        return zones

    result["supply"] = cluster(highs)[:2]
    result["demand"] = list(reversed(cluster(lows)[-2:]))
    return result


def state_label(c, m50, m200):
    if c is None or m50 is None or m200 is None:
        return "—"
    def rel(m):
        return "高于" if c > m else "低于" if c < m else "等于"
    a, b = rel(m50), rel(m200)
    return f"{a}50日和200日均线" if a == b else f"{a}50日均线，{b}200日均线"


def changes(days: list, a: list) -> dict:
    out = {}
    for key, lag in (("d1", 1), ("m1", 21), ("y1", 252)):
        v = None
        base = None
        if len(a) > lag:
            base = days[-1 - lag].isoformat()
            if a[-1] is not None and a[-1 - lag] is not None:
                v = (a[-1] / a[-1 - lag] - 1) * 100
        out[key] = v
        out[key + "_base"] = base
    return out


def calculate(days: list, a: list) -> dict:
    m50, m200, rsi = sma(a, 50), sma(a, 200), wilder_rsi(a)
    start = max(0, len(a) - VISIBLE)
    ch = changes(days, a)
    c = a[-1] if a else None
    def dist(m):
        return (c / m - 1) * 100 if c is not None and m else None
    return {
        "close": c,
        "asof": days[-1].isoformat() if days else None,
        "ma50": m50[-1] if a else None,
        "ma200": m200[-1] if a else None,
        "rsi": rsi[-1] if a else None,
        "dist50": dist(m50[-1]) if a else None,
        "dist200": dist(m200[-1]) if a else None,
        **ch,
        "state": state_label(c, m50[-1] if a else None, m200[-1] if a else None),
        **swing_zones(days, a, start),
        "missing_visible": sum(v is None for v in a[start:]),
        "series": {
            "dates": [d.isoformat() for d in days[start:]],
            "close": a[start:], "ma50": m50[start:], "ma200": m200[start:], "rsi": rsi[start:],
        },
    }


def _score(item: dict | None, expected: date) -> tuple:
    if not item or not item.get("closes"):
        return (0, 0, 0, 0)
    c = item["closes"]
    last = max(c)
    start = sessions(last, VISIBLE + 200)[0]
    needed = sessions_between(start, last)
    present = sum(d in c for d in needed)
    return (1 if last == expected else 0, 1 if len(c) >= MIN_HISTORY else 0, last.toordinal(), present)


def _good(item, expected):
    sc = _score(item, expected)
    return bool(sc[0] and sc[1] and sc[3] >= VISIBLE + 199)


def _download(symbol: str, source: str, expected: date):
    lb, yh = SYMBOLS[symbol]
    try:
        if source == "Longbridge":
            raw = T._lb_daily(lb, HISTORY)
        else:
            raw, _ = T._yahoo_daily(yh, "3y")
        c = _clean(raw, expected)
        if c:
            return {"closes": c, "source": source, "fetched": time.time()}, None
        return None, source + " 未返回有效日线"
    except Exception:
        return None, source + " 请求失败"


def refresh(now: datetime | None = None):
    now = now or datetime.now(T.ET)
    expected = T.last_completed_session(now)
    with _LOCK:
        errors = {s: [] for s in SYMBOLS}
        candidates = {s: {"Longbridge": None, "Yahoo Finance": None} for s in SYMBOLS}

        def fetch(source, symbols):
            with ThreadPoolExecutor(max_workers=3) as ex:
                fs = {s: ex.submit(_download, s, source, expected) for s in symbols}
                for s, f in fs.items():
                    item, err = f.result()
                    candidates[s][source] = item
                    if err:
                        errors[s].append(err)

        fetch("Longbridge", list(SYMBOLS))
        if not all(_good(candidates[s]["Longbridge"], expected) for s in SYMBOLS):
            fetch("Yahoo Finance", list(SYMBOLS))

        old = _STATE.get("series", {})
        chosen = {}

        def best(options):
            valid = [o for o in options if o and o.get("closes")]
            if not valid:
                return None
            # Stable order: Longbridge, Yahoo, previous successful data.
            return max(valid, key=lambda o: _score(o, expected))

        for s in SYMBOLS:
            opts = [candidates[s]["Longbridge"], candidates[s]["Yahoo Finance"], old.get(s)]
            b = best(opts)
            chosen[s] = dict(b) if b else None
            if chosen[s] is not None:
                fresh_download = any(b is o for o in opts[:2] if o is not None)
                chosen[s]["refresh_failed"] = not fresh_download

        # A ratio always uses one provider for both legs.
        pairs = []
        for source in ("Longbridge", "Yahoo Finance"):
            q, s = candidates["QQQ"][source], candidates["SPY"][source]
            if q and s:
                pairs.append((q, s))
        prev_pair = _STATE.get("pair")
        if prev_pair:
            pairs.append(prev_pair)

        pair = None
        if pairs:
            def pair_score(p):
                q, s = p
                ratio = aligned_ratio(q["closes"], s["closes"])
                return _score({"closes": ratio}, expected) if ratio else (0, 0, 0, 0)
            p = max(pairs, key=pair_score)
            pair = (dict(p[0]), dict(p[1]))
            fresh_pair = any(p[0] is candidates["QQQ"][src] and p[1] is candidates["SPY"][src]
                             for src in ("Longbridge", "Yahoo Finance"))
            for leg in pair:
                leg["refresh_failed"] = not fresh_pair

        _STATE.update(series=chosen, pair=pair, errors=errors, attempt=time.time(),
                      expected=expected, checked=time.time())


def _needs_refresh(expected):
    if not _STATE["attempt"] or _STATE["expected"] != expected:
        return True
    age = time.time() - _STATE["attempt"]
    series = _STATE["series"]
    healthy = all(_good(series.get(s), expected) and series[s]["source"] == "Longbridge"
                  and not series[s].get("refresh_failed") for s in SYMBOLS)
    pair = _STATE.get("pair")
    healthy = healthy and bool(pair) and not any(x.get("refresh_failed") for x in pair)
    return age >= (TTL if healthy else RETRY)


def build(now: datetime | None = None) -> dict:
    now = now or datetime.now(T.ET)
    expected = T.last_completed_session(now)
    with _LOCK:
        cards = []

        def aligned(item):
            c = {d: v for d, v in item["closes"].items() if d <= expected}
            if not c:
                return [], []
            days = sessions_between(min(c), max(c))
            return days, [c.get(d) for d in days]

        def attach(card, item, key):
            card.update(id=key, title=TITLES[key], available=True, source=item["source"],
                        fetched_bj=_bj(item["fetched"]),
                        stale=card["asof"] != expected.isoformat() or bool(item.get("refresh_failed")),
                        refresh_failed=bool(item.get("refresh_failed")))
            return card

        for key in ("SPX", "SPY", "QQQ", "QQQ/SPY"):
            if key != "QQQ/SPY":
                item = _STATE["series"].get(key)
                days, a = aligned(item) if item else ([], [])
            else:
                p = _STATE.get("pair")
                item = None
                days, a = [], []
                if p:
                    q = {d: v for d, v in p[0]["closes"].items() if d <= expected}
                    s = {d: v for d, v in p[1]["closes"].items() if d <= expected}
                    ratio = aligned_ratio(q, s)
                    if ratio:
                        days = sessions_between(min(ratio), max(ratio))
                        a = [ratio.get(d) for d in days]
                        item = {"source": p[0]["source"], "fetched": min(p[0]["fetched"], p[1]["fetched"]),
                                "refresh_failed": any(x.get("refresh_failed") for x in p)}
            if not days:
                cards.append({"id": key, "title": TITLES[key], "available": False, "stale": True,
                              "error": "—"})
                continue
            card = attach(calculate(days, a), item, key)
            if key == "QQQ/SPY":
                p = _STATE["pair"]
                card["legs"] = {
                    name: changes(days, [p[i]["closes"].get(d) for d in days])
                    for i, name in enumerate(("QQQ", "SPY"))
                }
            cards.append(card)

        return {
            "ok": True, "cards": cards, "expected_session": expected.isoformat(),
            "checked_bj": _bj(_STATE["checked"]), "checked_ts": _STATE["checked"],
            "market_open": CAL.in_rth(now),
            "errors": _STATE.get("errors", {}),
            "adjustment": "未做分红复权",
        }


def payload() -> dict:
    now = datetime.now(T.ET)
    expected = T.last_completed_session(now)
    if _needs_refresh(expected):
        with _LOCK:
            if _needs_refresh(expected):
                refresh(now)
    return build()


def start():
    global _THREAD
    with _THREAD_LOCK:
        if _THREAD and _THREAD.is_alive():
            return

        def loop():
            time.sleep(25)
            while True:
                try:
                    expected = T.last_completed_session(datetime.now(T.ET))
                    if _needs_refresh(expected):
                        with _LOCK:
                            if _needs_refresh(expected):
                                refresh()
                except Exception as e:
                    print("strength refresh failed:", type(e).__name__, flush=True)
                time.sleep(30)

        _THREAD = threading.Thread(target=loop, daemon=True, name="strength-refresh")
        _THREAD.start()
