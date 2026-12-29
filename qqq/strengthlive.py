"""Shared, read-only intraday data for /strength live mode."""
from __future__ import annotations

import json
import math
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta, timezone

import recap5api as R5
import strengthapi as D
import us_market_calendar as CAL

ET, BJ = CAL.ET, timezone(timedelta(hours=8))
SYMS = ("SPX", "SPY", "QQQ")
QUOTE_TTL = 10
BAR_TTL = 60
CLOSED_QUOTE_TTL = 60
CLOSED_BAR_TTL = 300

_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="strength-live")
_QLOCK = threading.Lock()
_BLOCK = threading.Lock()
_Q = {"data": {}, "at": 0.0, "phase": None, "failed": False}
_B = {"data": {}, "at": 0.0, "phase": None, "ratio": None}


def num(v):
    try:
        x = float(v)
        return x if math.isfinite(x) and x > 0 else None
    except (TypeError, ValueError):
        return None


def parse_ts(v):
    if v is None or v == "":
        return None
    try:
        if isinstance(v, (int, float)):
            return float(v)
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return dt.timestamp() if dt.tzinfo else None
    except (TypeError, ValueError):
        return None


def at(d: date, t: dtime) -> datetime:
    return datetime.combine(d, t, tzinfo=ET)


def phase_of(now: datetime) -> str:
    now = now.astimezone(ET)
    d = now.date()
    if not CAL.is_trading_day(d):
        return "closed"
    t = now.time().replace(tzinfo=None)
    if dtime(4, 0) <= t < dtime(9, 30):
        return "pre"
    if dtime(9, 30) <= t < CAL.session_close_time(d):
        return "regular"
    end = dtime(17, 0) if CAL.is_early_close(d) else dtime(20, 0)
    if CAL.session_close_time(d) <= t < end:
        return "post"
    return "closed"


def previous(d: date) -> date:
    d -= timedelta(days=1)
    while not D.is_trading_day(d):
        d -= timedelta(days=1)
    return d


def target_day(now: datetime) -> date:
    now = now.astimezone(ET)
    d = now.date()
    if CAL.is_trading_day(d) and now.time().replace(tzinfo=None) >= dtime(4, 0):
        return d
    return previous(d)


def bar_session(sym: str, ts: float) -> str | None:
    dt = datetime.fromtimestamp(ts, ET)
    d = dt.date()
    if not D.is_trading_day(d):
        return None
    t = dt.time().replace(tzinfo=None)
    close = CAL.session_close_time(d) or CAL.REGULAR_CLOSE
    if dtime(9, 30) <= t < close:
        return "regular"
    if sym == "SPX":
        return None
    if dtime(4, 0) <= t < dtime(9, 30):
        return "pre"
    # NYSE early-close days: extended ETF trading ends at 17:00 ET.
    end = dtime(17, 0) if CAL.is_early_close(d) else dtime(20, 0)
    if close <= t < end:
        return "post"
    return None


def bj(ts):
    return datetime.fromtimestamp(ts, BJ).strftime("%Y-%m-%d %H:%M:%S") if ts is not None else None


def normalize_bars(sym, rows, now_ts):
    out = {}
    irregular = []
    for b in rows or []:
        try:
            ts = parse_ts(b.get("time") or b.get("timestamp")) if "t" not in b else parse_ts(b.get("t"))
            c = num(b.get("close", b.get("c")))
            if ts is None or c is None or ts > now_ts:
                continue
            ts = int(ts)
            sess = bar_session(sym, ts)
            if not sess:
                continue
            declared = str(b.get("session") or b.get("sess") or "").lower()
            if declared == "overnight":
                continue
            item = {"t": ts, "c": c, "sess": sess}
            if ts % 300:
                irregular.append(item)
            else:
                out[ts] = item
        except (AttributeError, TypeError, ValueError):
            continue
    return [out[t] for t in sorted(out)], sorted(irregular, key=lambda x: x["t"])


def fetch_yahoo(sym):
    ys = D.SYMBOLS[sym][1]
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(ys)
           + "?interval=5m&range=5d&includePrePost=true")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=7) as resp:
        res = ((json.loads(resp.read().decode("utf-8")).get("chart") or {}).get("result") or [None])[0]
    if not res:
        raise RuntimeError("Yahoo unavailable")
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    rows = [{"t": t, "c": c} for t, c in zip(res.get("timestamp") or [], q.get("close") or []) if c is not None]
    return rows, res.get("meta") or {}


def fetch_lb_bars(sym):
    lb = D.SYMBOLS[sym][0]
    # Reuse a recent /quant result when another viewer or the dashboard already fetched it.
    import sys
    Q = sys.modules.get("quantapi")
    if Q is not None:
        with Q._CACHE_LK:
            ent = Q._CACHE.get(("quant_kline", sym, "5m"))
        if ent:
            v = ent[1]
            hist = v.get("_squeeze_history") or []
            if v.get("source") == "Longbridge" and hist and time.time() - v.get("_fetched_at", 0) < 15:
                return hist
    args = ["kline", lb, "--period", "5m", "--count", "300" if sym == "SPX" else "600", "--session", "all"]
    return R5._cli_json(args, 10) or []


def download_bars(sym, now):
    now_ts = now.timestamp()
    target = target_day(now)
    best = None
    for source in ("Longbridge", "Yahoo Finance"):
        try:
            if source == "Longbridge":
                rows, meta = fetch_lb_bars(sym), {}
            else:
                rows, meta = fetch_yahoo(sym)
            bars, extra = normalize_bars(sym, rows, now_ts)
            if not bars:
                continue
            item = {"bars": bars, "extra": extra, "meta": {
                "price": num(meta.get("regularMarketPrice")),
                "ts": parse_ts(meta.get("regularMarketTime"))
            }, "source": source, "fetched": time.time(), "failed": False}
            if best is None or bars[-1]["t"] > best["bars"][-1]["t"]:
                best = item
            last_day = datetime.fromtimestamp(bars[-1]["t"], ET).date()
            ph = phase_of(now)
            expected_today = not (sym == "SPX" and ph == "pre")
            active_stale = (
                expected_today and ph in ("pre", "regular")
                and (last_day < target or now_ts - bars[-1]["t"] > 900)
            )
            if active_stale and now_ts - phase_start(now).timestamp() < 900:
                active_stale = False
            if not active_stale:
                return item
        except Exception:
            continue
    return best


def phase_start(now):
    now = now.astimezone(ET)
    ph = phase_of(now)
    t = {"pre": dtime(4), "regular": dtime(9, 30),
         "post": CAL.session_close_time(now.date()) or CAL.REGULAR_CLOSE}.get(ph, dtime(0))
    return at(now.date(), t)


def phase_key(now):
    return (now.astimezone(ET).date().isoformat(), phase_of(now))


def fetch_quotes():
    rows = R5._cli_json(["quote", ".SPX.US", "SPY.US", "QQQ.US"], 10) or []
    by = {r.get("symbol"): r for r in rows if isinstance(r, dict)}
    out = {s: dict(by[D.SYMBOLS[s][0]], source="Longbridge") for s in SYMS if D.SYMBOLS[s][0] in by}
    if not out:
        raise RuntimeError("Longbridge quotes unavailable")
    return out


def refresh_quotes(now):
    ph = phase_of(now)
    ttl = CLOSED_QUOTE_TTL if ph == "closed" else QUOTE_TTL
    key = phase_key(now)

    def needed():
        return not _Q["at"] or _Q["phase"] != key or time.time() - _Q["at"] >= ttl

    if not needed():
        return
    # Existing viewers get the shared snapshot while one refresh is in progress.
    if not _QLOCK.acquire(blocking=not bool(_Q["at"])):
        return
    try:
        if not needed():
            return
        try:
            data = fetch_quotes()
            fetched = time.time()
            old = _Q["data"]
            merged = {}
            for s in SYMS:
                if s in data:
                    q = data[s]
                    q["_fetched"] = fetched
                    q["_failed"] = False
                    merged[s] = q
                elif s in old:
                    merged[s] = dict(old[s], _failed=True)
            _Q.update(data=merged, at=fetched, phase=key, failed=False)
        except Exception:
            _Q.update(data={s: dict(q, _failed=True) for s, q in _Q["data"].items()},
                      at=time.time(), phase=key, failed=True)
    finally:
        _QLOCK.release()


def refresh_bars(now):
    ph = phase_of(now)
    ttl = CLOSED_BAR_TTL if ph == "closed" else BAR_TTL
    key = phase_key(now)

    def needed():
        return not _B["at"] or _B["phase"] != key or time.time() - _B["at"] >= ttl

    if not needed():
        return
    initial = not bool(_B["at"])
    if not _BLOCK.acquire(blocking=initial):
        return
    try:
        if not needed():
            return
        fs = {s: _POOL.submit(download_bars, s, now) for s in SYMS}
        data = {}
        for s, f in fs.items():
            try:
                item = f.result(timeout=30)
            except Exception:
                item = None
            old = _B["data"].get(s)
            if item:
                if old and old["bars"] and item["bars"][-1]["t"] < old["bars"][-1]["t"]:
                    data[s] = dict(old, failed=True)
                else:
                    data[s] = item
            elif old:
                data[s] = dict(old, failed=True)

        ratio = None
        q, s = data.get("QQQ"), data.get("SPY")
        if q and s and q["source"] == s["source"]:
            ratio = {"QQQ": q, "SPY": s}
        else:
            try:
                pair = {}
                for sym in ("QQQ", "SPY"):
                    rows, _ = fetch_yahoo(sym)
                    bars, extra = normalize_bars(sym, rows, now.timestamp())
                    if bars:
                        pair[sym] = {"bars": bars, "extra": extra, "source": "Yahoo Finance",
                                     "fetched": time.time(), "failed": False, "meta": {}}
                if len(pair) == 2:
                    ratio = pair
            except Exception:
                pass
            if ratio is None and _B.get("ratio"):
                ratio = {k: dict(v, failed=True) for k, v in _B["ratio"].items()}
        _B.update(data=data, ratio=ratio, at=time.time(), phase=key)
    finally:
        _BLOCK.release()


def day_of(ts):
    return datetime.fromtimestamp(ts, ET).date()


def regular_quote(sym, q, day, now, bars):
    if not q:
        return None
    px = num(q.get("last"))
    if px is None:
        return None
    opening = at(day, dtime(9, 30)).timestamp()
    closing = at(day, CAL.session_close_time(day) or CAL.REGULAR_CLOSE).timestamp()
    ts = parse_ts(q.get("timestamp") or q.get("time"))
    if ts is not None:
        if day_of(ts) == day and ts >= opening and ts <= now.timestamp() + 5:
            return {"price": px, "ts": min(ts, closing) if ts > closing else ts,
                    "time_kind": "quote" if ts <= closing else "close", "session": "regular",
                    "source": q.get("source", "Longbridge"), "fetched": q.get("_fetched"),
                    "failed": bool(q.get("_failed"))}
        return None
    # The Longbridge CLI omits regular-session quote timestamps.
    # Accept it only during today's regular session after a current regular bar exists.
    if (day == now.astimezone(ET).date() and phase_of(now) == "regular"
            and any(b["sess"] == "regular" and day_of(b["t"]) == day for b in bars)):
        fetched = q.get("_fetched")
        if fetched and fetched >= opening:
            latest = [b for b in bars if day_of(b["t"]) == day and b["sess"] == "regular"][-1]
            return {"price": px, "ts": latest["t"], "time_kind": "quote_untimed",
                    "session": "regular", "source": q.get("source", "Longbridge"),
                    "fetched": fetched, "failed": bool(q.get("_failed"))}
    return None


def extended_quote(sym, q, day, sess, now):
    if sym == "SPX" or not q:
        return None
    x = q.get("pre_market" if sess == "pre" else "post_market")
    if not isinstance(x, dict):
        return None
    px, ts = num(x.get("last")), parse_ts(x.get("timestamp"))
    if px is None or ts is None or ts > now.timestamp() + 5:
        return None
    if day_of(ts) != day or bar_session(sym, ts) != sess:
        return None
    return {"price": px, "ts": ts, "time_kind": "quote", "session": sess,
            "source": q.get("source", "Longbridge"), "fetched": q.get("_fetched"),
            "failed": bool(q.get("_failed"))}


def change(px, base):
    return (px / base - 1) * 100 if px is not None and base else None


def daily_reference():
    try:
        p = D.payload()
    except Exception:
        p = {"cards": []}
    cards = {c["id"]: c for c in p.get("cards", [])}
    closes = {}
    with D._LOCK:
        for s in SYMS:
            item = D._STATE.get("series", {}).get(s)
            closes[s] = dict(item["closes"]) if item else {}
        pair = D._STATE.get("pair")
        if pair:
            q, s = pair[0]["closes"], pair[1]["closes"]
            closes["QQQ/SPY"] = {d: q[d] / s[d] for d in set(q) & set(s) if q[d] and s[d]}
        else:
            closes["QQQ/SPY"] = {}
    return cards, closes


def status_for(card, now, desired):
    ts = card.get("ts")
    if ts is None:
        return "数据延迟", "无数据时间"
    ph = phase_of(now)
    age = max(0, now.timestamp() - ts)
    sym = card["id"]
    day = date.fromisoformat(card["session_date"])
    active = ph in ("pre", "regular", "post")
    if sym == "SPX" and ph in ("pre", "post"):
        active = False

    if not active:
        if card.get("bars_failed") and not card.get("available"):
            return "数据延迟", "数据刷新失败"
        return "已收盘", ""

    if day != desired:
        return "数据延迟", "当前交易日尚无数据"
    if card.get("failed"):
        return "数据延迟", "报价刷新失败"
    if card.get("time_kind") == "quote":
        # Extended-hours ETF trades can occasionally be farther apart than regular trades.
        limit = 120 if ph == "regular" else 180
        if age > limit:
            return "数据延迟", "报价时间较早"
        if ph != card.get("price_session"):
            # Right after a transition, allow a short grace period only with an honest label.
            elapsed = now.timestamp() - phase_start(now).timestamp()
            if elapsed > 120:
                return "数据延迟", "当前时段尚无新报价"
    elif card.get("time_kind") == "quote_untimed":
        fetched = card.get("fetched")
        if not fetched or now.timestamp() - fetched > 60 or age > 660 or card.get("bars_failed"):
            return "数据延迟", "报价或5分钟数据未及时更新"
    else:
        if age > 660:
            return "数据延迟", "5分钟数据未及时更新"
        if ph != card.get("price_session") and now.timestamp() - phase_start(now).timestamp() > 300:
            return "数据延迟", "当前时段尚无新数据"
    labels = {"pre": "盘前", "regular": "实时", "post": "盘后"}
    if card.get("price_session") != ph and card.get("price_session") in labels:
        return labels[card["price_session"]], "等待当前时段数据"
    return labels[ph], ""


def build(now=None, include_series=True, daily=None):
    now = (now or datetime.now(ET)).astimezone(ET)
    now_ts = now.timestamp()
    ph = phase_of(now)
    desired = target_day(now)
    bars_data = dict(_B["data"])
    quotes = dict(_Q["data"])
    ratio_data = _B.get("ratio")
    refs, daily_closes = daily if daily is not None else daily_reference()
    cards = []

    def ref(key):
        c = refs.get(key) or {}
        return {"date": c.get("asof"), "ma50": c.get("ma50"), "ma200": c.get("ma200"),
                "stale": bool(c.get("stale"))}

    def finish(key, day, history, item, head, prev):
        if not day:
            return {"id": key, "title": D.TITLES[key], "available": False, "status": "数据延迟",
                    "status_reason": "暂无数据", "daily": ref(key)}
        values = [b["c"] for b in history]
        rsi = D.wilder_rsi(values)
        ma = D.sma(values, 20)
        indices = [i for i, b in enumerate(history) if day_of(b["t"]) == day]
        start_t = dtime(9, 30) if key == "SPX" else dtime(4, 0)
        close_t = CAL.session_close_time(day) or CAL.REGULAR_CLOSE
        sessions = {history[i]["sess"] for i in indices}
        end_t = close_t
        if "post" in sessions or (key != "SPX" and day == now.date() and ph == "post"):
            end_t = dtime(17) if CAL.is_early_close(day) else dtime(20)
        if not head and indices:
            b = history[indices[-1]]
            head = {"price": b["c"], "ts": b["t"], "time_kind": "bar", "session": b["sess"],
                    "source": item["source"], "fetched": item["fetched"], "failed": bool(item.get("failed"))}
        head = head or {}
        px = head.get("price")
        last_bar = history[indices[-1]] if indices else None
        card = {
            "id": key, "title": D.TITLES[key], "available": px is not None,
            "session_date": day.isoformat(), "previous_session": day != now.date(),
            "price": px, "prev_close": prev, "prev_date": previous(day).isoformat(),
            "change": px - prev if px is not None and prev else None,
            "change_pct": change(px, prev),
            "ts": head.get("ts"), "time_bj": bj(head.get("ts")),
            "time_kind": head.get("time_kind"), "price_session": head.get("session"),
            "source": head.get("source") or (item or {}).get("source"),
            "bar_source": (item or {}).get("source"),
            "fetched": head.get("fetched"), "fetched_bj": bj(head.get("fetched")),
            "bars_fetched": (item or {}).get("fetched"),
            "bars_fetched_bj": bj((item or {}).get("fetched")),
            "bars_failed": bool((item or {}).get("failed")),
            "failed": bool(head.get("failed")),
            "rsi": rsi[indices[-1]] if indices else None,
            "ma20": ma[indices[-1]] if indices else None,
            "last_bar": last_bar["t"] if last_bar else None,
            "bar_unfinished": bool(last_bar and now_ts < last_bar["t"] + 300),
            "early_close": CAL.is_early_close(day),
            "daily": ref(key),
            "axis": {
                "start": int(at(day, start_t).timestamp()),
                "open": int(at(day, dtime(9, 30)).timestamp()),
                "close": int(at(day, close_t).timestamp()),
                "end": int(at(day, end_t).timestamp()),
            },
        }
        st, reason = status_for(card, now, desired)
        card.update(status=st, status_reason=reason,
                    age=max(0, int(now_ts - card["ts"])) if card.get("ts") is not None else None)
        notes = []
        if day != now.date():
            if key == "SPX" and ph == "pre":
                notes.append(f"SPX 无盘前指数行情；显示上一交易日 {day.isoformat()} 的常规时段，今日开盘后更新。")
            else:
                notes.append(f"当前没有今天的数据；显示 {day.isoformat()} 交易日。")
        elif key == "SPX":
            notes.append("SPX 仅显示常规时段指数行情。")
        if card["bars_failed"]:
            notes.append("5分钟数据刷新失败，保留上一次数据。")
        card["note"] = " ".join(notes)
        if include_series:
            by_t = {history[i]["t"]: i for i in indices}
            series = {"t": [], "close": [], "rsi": [], "ma20": [], "sess": []}
            if indices:
                for t in range(history[indices[0]]["t"], history[indices[-1]]["t"] + 1, 300):
                    i = by_t.get(t)
                    series["t"].append(t)
                    series["close"].append(history[i]["c"] if i is not None else None)
                    series["rsi"].append(rsi[i] if i is not None else None)
                    series["ma20"].append(ma[i] if i is not None else None)
                    series["sess"].append(bar_session("SPY" if key != "SPX" else "SPX", t))
            card["series"] = series
        card["_bars"] = [history[i] for i in indices]
        return card

    for sym in SYMS:
        item = bars_data.get(sym)
        history = [b for b in (item or {}).get("bars", []) if b["t"] <= now_ts and day_of(b["t"]) <= desired]
        q = quotes.get(sym) or {}
        days = {day_of(b["t"]) for b in history}
        if ph == "pre":
            eq = extended_quote(sym, q, desired, "pre", now)
            if eq:
                days.add(desired)
        elif ph == "regular":
            rq = regular_quote(sym, q, desired, now, history)
            if rq:
                days.add(desired)
        day = max(days) if days else None
        if day is None:
            cards.append(finish(sym, None, [], item, None, None))
            continue

        dbars = [b for b in history if day_of(b["t"]) == day]
        prevday = previous(day)
        prev = daily_closes.get(sym, {}).get(prevday)
        if prev is None and day == now.date():
            if ph == "pre" and extended_quote(sym, q, day, "pre", now):
                prev = num((q.get("pre_market") or {}).get("prev_close"))
            elif ph == "post" and extended_quote(sym, q, day, "post", now):
                prev = num(q.get("prev_close"))
            elif ph == "regular" and regular_quote(sym, q, day, now, history):
                prev = num(q.get("prev_close"))

        head = None
        if day == now.date():
            if ph == "pre":
                head = extended_quote(sym, q, day, "pre", now)
            elif ph == "regular":
                head = regular_quote(sym, q, day, now, history)
                if head is None and item:
                    meta = item.get("meta") or {}
                    mt, mp = meta.get("ts"), meta.get("price")
                    if mt and mp and day_of(mt) == day and bar_session(sym, mt) == "regular":
                        head = {"price": mp, "ts": mt, "time_kind": "quote", "session": "regular",
                                "source": "Yahoo Finance", "fetched": item["fetched"], "failed": item.get("failed", False)}
            elif ph == "post":
                if sym == "SPX":
                    head = closed_price(sym, day, daily_closes, dbars, item, q, now)
                else:
                    head = extended_quote(sym, q, day, "post", now)
        if head is None and (ph == "closed" or day != now.date()):
            head = closed_price(sym, day, daily_closes, dbars, item, q, now)

        # If the selected quote is older than a newer bar, prefer the newer bar.
        if head and dbars and head.get("time_kind") != "close":
            lb = dbars[-1]
            if lb["t"] > head["ts"] + (299 if head.get("time_kind") == "bar" else 0):
                head = {"price": lb["c"], "ts": lb["t"], "time_kind": "bar", "session": lb["sess"],
                        "source": item["source"], "fetched": item["fetched"], "failed": bool(item.get("failed"))}
        cards.append(finish(sym, day, history, item, head, prev))

    if ratio_data:
        qi = {b["t"]: b for b in ratio_data["QQQ"]["bars"] if day_of(b["t"]) <= desired and b["t"] <= now_ts}
        si = {b["t"]: b for b in ratio_data["SPY"]["bars"] if day_of(b["t"]) <= desired and b["t"] <= now_ts}
        matched = [{"t": t, "c": qi[t]["c"] / si[t]["c"], "sess": qi[t]["sess"]}
                   for t in sorted(set(qi) & set(si))]
        qitem, sitem = ratio_data["QQQ"], ratio_data["SPY"]
        item = {"source": qitem["source"], "fetched": min(qitem["fetched"], sitem["fetched"]),
                "failed": bool(qitem.get("failed") or sitem.get("failed"))}
        day = day_of(matched[-1]["t"]) if matched else None
        prev = daily_closes.get("QQQ/SPY", {}).get(previous(day)) if day else None
        rc = finish("QQQ/SPY", day, matched, item, None, prev)
        if day:
            t = matched[-1]["t"]
            rc["legs"] = {"QQQ": qi[t]["c"], "SPY": si[t]["c"], "t": t}
        cards.append(rc)
    else:
        cards.append(finish("QQQ/SPY", None, [], None, None, None))

    comparison_days = [date.fromisoformat(c["session_date"]) for c in cards[:3] if c.get("session_date")]
    comp_day = max(comparison_days) if comparison_days else desired
    close_t = CAL.session_close_time(comp_day) or CAL.REGULAR_CLOSE
    maps = {}
    for c in cards[:3]:
        if c.get("session_date") == comp_day.isoformat() and c.get("prev_close"):
            maps[c["id"]] = {b["t"]: change(b["c"], c["prev_close"]) for b in c.get("_bars", [])}
        else:
            maps[c["id"]] = {}
    times = sorted(set().union(*(set(m) for m in maps.values())))
    comparison = {
        "session_date": comp_day.isoformat(),
        "previous_session": comp_day != now.date(),
        "axis": {
            "start": int(at(comp_day, dtime(4)).timestamp()),
            "open": int(at(comp_day, dtime(9, 30)).timestamp()),
            "close": int(at(comp_day, close_t).timestamp()),
            "end": int(max([at(comp_day, close_t).timestamp()] + [t + 300 for t in times])),
        },
        "latest": {},
    }
    for c in cards[:3]:
        same = c.get("session_date") == comp_day.isoformat()
        comparison["latest"][c["id"]] = {
            "pct": c.get("change_pct") if same else None,
            "ts": c.get("ts") if same else None,
            "time_kind": c.get("time_kind") if same else None,
            "time_bj": c.get("time_bj") if same else None,
            "status": c.get("status"),
        }
    gap_t = None
    common = sorted(set(maps["QQQ"]) & set(maps["SPY"]))
    if common:
        gap_t = common[-1]
    comparison["gap"] = (maps["QQQ"][gap_t] - maps["SPY"][gap_t]) if gap_t is not None else None
    comparison["gap_ts"] = gap_t
    if include_series and times:
        grid = list(range(times[0], times[-1] + 1, 300))
        comparison["t"] = grid
        comparison["lines"] = {s: [maps[s].get(t) for t in grid] for s in SYMS}
        comparison["gap_line"] = [
            maps["QQQ"][t] - maps["SPY"][t] if t in maps["QQQ"] and t in maps["SPY"] else None
            for t in grid
        ]
    elif include_series:
        comparison.update(t=[], lines={s: [] for s in SYMS}, gap_line=[])

    for c in cards:
        c.pop("_bars", None)

    active_cards = [c for c in cards if c.get("available") and not (c["id"] == "SPX" and ph != "regular")]
    if ph == "closed":
        overall = "已收盘"
    elif not active_cards or any(c["status"] == "数据延迟" for c in active_cards):
        overall = "数据延迟"
    else:
        overall = {"pre": "盘前", "regular": "实时", "post": "盘后"}[ph]

    return {
        "ok": True, "mode": "live", "partial": not include_series,
        "server_time": now_ts, "server_time_bj": bj(now_ts),
        "phase": ph, "desired_session": desired.isoformat(), "status": overall,
        "market_day": CAL.is_trading_day(now.date()),
        "early_close": CAL.is_early_close(now.date()),
        "cards": cards, "comparison": comparison,
        "quote_ttl": CLOSED_QUOTE_TTL if ph == "closed" else QUOTE_TTL,
        "bar_ttl": CLOSED_BAR_TTL if ph == "closed" else BAR_TTL,
    }


def closed_price(sym, day, daily_closes, dbars, item, q, now):
    closing = at(day, CAL.session_close_time(day) or CAL.REGULAR_CLOSE).timestamp()
    close = daily_closes.get(sym, {}).get(day)
    source = None
    if close is not None:
        with D._LOCK:
            ds = D._STATE.get("series", {}).get(sym)
            source = ds.get("source") if ds else None
        # Use the quote when regular daily history has not yet been refreshed.
    if close is None:
        rq = None
        ts = parse_ts((q or {}).get("timestamp") or (q or {}).get("time"))
        if ts is not None and day_of(ts) == day and ts >= closing:
            rq = num(q.get("last"))
        if rq is not None:
            close, source = rq, q.get("source", "Longbridge")

    # After a completed extended session, retain the final post-market price only during post-market.
    if close is not None:
        return {"price": close, "ts": closing, "time_kind": "close", "session": "regular",
                "source": source or (item or {}).get("source"), "fetched": (item or {}).get("fetched"),
                "failed": False}
    regular = [b for b in dbars if b["sess"] == "regular"]
    if regular:
        b = regular[-1]
        return {"price": b["c"], "ts": b["t"], "time_kind": "bar", "session": "regular",
                "source": item["source"], "fetched": item["fetched"], "failed": bool(item.get("failed"))}
    return None


_BTHREAD = None

def payload(include_series=True):
    now = datetime.now(ET)
    daily = daily_reference()

    # Bars and quotes refresh independently; cached quotes remain available while bars load.
    global _BTHREAD
    if include_series or not _B["at"]:
        if not _B["at"]:
            with ThreadPoolExecutor(max_workers=1) as ex:
                f = ex.submit(refresh_bars, now)
                refresh_quotes(now)
                f.result()
        else:
            refresh_quotes(now)
            refresh_bars(now)
    else:
        refresh_quotes(now)
        # Quote-only requests still trigger a bar refresh if the bar cache expired,
        # but never wait for an existing refresh.
        if time.time() - _B["at"] >= (CLOSED_BAR_TTL if phase_of(now) == "closed" else BAR_TTL) or _B["phase"] != phase_key(now):
            if not _BLOCK.locked() and (_BTHREAD is None or not _BTHREAD.is_alive()):
                _BTHREAD = threading.Thread(target=refresh_bars, args=(now,), daemon=True)
                _BTHREAD.start()
    return build(datetime.now(ET), include_series=include_series, daily=daily)
