"""Fast mocked regression test for /cockpit across market phases.

Covers overnight / premarket (2 bars) / rth (2 bars) / postmarket / closed(weekend)
x QQQ/SPY/SPX x 5m/15m/1h, using synthetic klines only (no network).
Run:  COCKPIT_NO_BG=1 python3 qqq/test_cockpit_phases.py
"""
import os
os.environ["COCKPIT_NO_BG"] = "1"
os.environ["COCKPIT_SNAP_DIR"] = "/tmp/cockpit_snap_test"
import sys, math, time, threading, json
from datetime import datetime, date, time as dtime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
_orig_start = threading.Thread.start
threading.Thread.start = lambda self: None   # no background refresh threads in tests
import cockpitapi as C
import recap5api as R5
import recap_v1_lib as R
threading.Thread.start = _orig_start

ET = ZoneInfo("America/New_York")
UTC = ZoneInfo("UTC")


class FakeDT(datetime):
    NOW = datetime(2026, 12, 21, 4, 8, tzinfo=ET)

    @classmethod
    def now(cls, tz=None):
        return cls.NOW.astimezone(tz) if tz else cls.NOW.replace(tzinfo=None)


C.datetime = FakeDT

PX = {"QQQ.US": 680.0, "SPY.US": 729.0, ".SPX.US": 7320.0}


def _trading_days(upto, n):
    out, d = [], upto
    while len(out) < n:
        if R.is_trading_day(d):
            out.append(d)
        d -= timedelta(days=1)
    return out


def _mk_day(lb, d, period):
    """Synthetic rows for trading day d (sessions stored under that date)."""
    base = PX[lb]
    step = {"5m": 5, "15m": 15, "60m": 60}[period]
    rows = []
    seed = d.toordinal()

    def add(ts, sess, k):
        px = base * (1 + 0.002 * math.sin((seed + k) / 7.0))
        o = px; c = px * (1 + 0.0006 * math.cos((seed + k) / 3.0))
        rows.append({"ts": ts, "o": o, "h": max(o, c) * 1.0005, "l": min(o, c) * 0.9995, "c": c, "sess": sess})

    k = 0
    # overnight: previous evening 20:00 -> 03:55 (Sunday 20:00 for Monday)
    ov_start = datetime.combine(d - timedelta(days=1), dtime(20, 0), tzinfo=ET)
    t = ov_start
    while t < datetime.combine(d, dtime(4, 0), tzinfo=ET):
        if period != "60m" and lb != ".SPX.US":
            add(t, "Overnight", k)
        t += timedelta(minutes=step); k += 1
    t = datetime.combine(d, dtime(4, 0), tzinfo=ET)
    while t < datetime.combine(d, dtime(9, 30), tzinfo=ET):
        if period != "60m" and lb != ".SPX.US":
            add(t, "Pre", k)
        t += timedelta(minutes=step); k += 1
    t = datetime.combine(d, dtime(9, 30), tzinfo=ET)
    while t < datetime.combine(d, R.session_close_time(d), tzinfo=ET):
        add(t, "Intraday", k)
        t += timedelta(minutes=step); k += 1
    t = datetime.combine(d, R.session_close_time(d), tzinfo=ET)
    while t < datetime.combine(d, dtime(20, 0), tzinfo=ET):
        if period != "60m" and lb != ".SPX.US":
            add(t, "Post", k)
        t += timedelta(minutes=step); k += 1
    return rows


_DAYCACHE = {}


def fake_rows(lb, day, period):
    key = (lb, day, period)
    if key not in _DAYCACHE:
        _DAYCACHE[key] = _mk_day(lb, day, period) if R.is_trading_day(day) or day.weekday() == 6 else []
    return _DAYCACHE[key]


def _sess_day(now):
    """Session date the base payload refers to."""
    d = now.date()
    if R.is_trading_day(d) and now.time() >= dtime(4, 0):
        return d
    d = d - timedelta(days=1)
    while not R.is_trading_day(d):
        d -= timedelta(days=1)
    return d


def fake_r5_payload(sym, *a, **k):
    now = FakeDT.NOW
    phase = C._market_phase(now)[0]
    lb = R5.SYMS[sym]
    sd = _sess_day(now)
    if phase == "premarket":
        rows = [r for r in fake_rows("SPY.US" if sym == "SPX" else lb, sd, "5m") if r["sess"] == "Pre" and r["ts"] <= now]
        mode = "premarket"
    else:
        rows = [r for r in fake_rows(lb, sd, "5m") if r["sess"] == "Intraday" and r["ts"] <= now]
        mode = "session"
    bars = []
    for i, r in enumerate(rows, 1):
        bars.append({"n": i, "hm": r["ts"].strftime("%H:%M"), "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"],
                     "ema": r["c"], "rsi": 50, "dif": 0.1, "dea": 0.1, "hist": 0.0, "sk": 50, "sd": 50, "forming": False})
    return {"ok": True, "symbol": sym, "session": sd.isoformat(), "mode": mode, "bars": bars, "setups": [],
            "visible": [], "prior_close": PX[lb] * 0.99, "last": rows[-1]["c"] if rows else PX[lb],
            "open": None, "high": None, "low": None, "chg_pct": 0.5}


def fake_higher(sym, tf, is_active):
    now = FakeDT.NOW
    lb = R5.SYMS[sym]
    period = "15m" if tf == "15m" else "60m"
    days = _trading_days(_sess_day(now), 12)
    rows = []
    for d in sorted(days):
        rows += [r for r in fake_rows(lb, d, period) if r["sess"] == "Intraday" and r["ts"] <= now]
    keep = 68 if tf == "15m" else 56
    rows = rows[-keep:]
    out = []
    for i, r in enumerate(rows, 1):
        out.append({"n": i, "hm": r["ts"].strftime("%m/%d %H:%M"), "et": r["ts"].strftime("%m/%d %H:%M"),
                    "bj": r["ts"].strftime("%m/%d %H:%M"), "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"],
                    "ema": r["c"], "rsi": 50.0, "dif": 0.1, "dea": 0.1, "hist": 0.0, "sk": 50.0, "sd": 50.0, "forming": False})
    return out


def _iso(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def fake_full_quote(lb):
    now = FakeDT.NOW
    phase = C._market_phase(now)[0]
    if lb == ".VIX.US":
        return {"last": 16.5, "prev_close": 16.2, "timestamp": _iso(now)}
    last = PX[lb]
    q = {"last": last, "prev_close": last * 0.99, "timestamp": _iso(now)}
    if lb != ".SPX.US":
        if phase == "premarket":
            q["pre_market"] = {"last": last * 1.004, "timestamp": _iso(now)}
        elif phase == "postmarket":
            q["post_market"] = {"last": last * 0.997, "timestamp": _iso(now)}
    return q


def fake_overnight(name):
    return {"px": PX[R5.SYMS[name]] * 1.003}


R5.payload = fake_r5_payload
C._fetch_higher_tf = fake_higher
C._rows_for_day = fake_rows
C._full_quote = fake_full_quote
R5._quote = lambda lb: fake_full_quote(lb)
R5._overnight_info = fake_overnight
R5._cached = lambda key, ttl, fn, stale_ok=False: fn()

PHASES = {
    "overnight": datetime(2026, 12, 21, 2, 0, tzinfo=ET),
    "premarket_2bars": datetime(2026, 12, 21, 4, 8, tzinfo=ET),
    "premarket_mid": datetime(2026, 12, 21, 7, 0, tzinfo=ET),
    "rth_2bars": datetime(2026, 12, 21, 9, 41, tzinfo=ET),
    "rth_mid": datetime(2026, 12, 21, 12, 30, tzinfo=ET),
    "postmarket": datetime(2026, 12, 21, 17, 30, tzinfo=ET),
    "closed_weekend": datetime(2026, 12, 19, 12, 0, tzinfo=ET),
}


def _bad_numbers(obj, path=""):
    bad = []
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        bad.append(path)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            bad += _bad_numbers(v, path + "." + str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            bad += _bad_numbers(v, path + "[%d]" % i)
    return bad


def main():
    t0 = time.time()
    fails = []
    n_cases = 0
    for pname, now in PHASES.items():
        FakeDT.NOW = now
        expect_phase = C._market_phase(now)[0]
        for sym in ("QQQ", "SPY", "SPX"):
            for tf in ("5m", "15m", "1h"):
                n_cases += 1
                tag = f"{pname} {sym} {tf}"
                try:
                    d = C._build_payload(sym, tf)
                except Exception as e:
                    fails.append(f"{tag}: exception {e!r}")
                    continue
                errs = []
                bars = d.get("bars") or []
                if not d.get("ok"):
                    errs.append("ok=False " + str(d.get("error")))
                if d.get("phase") != expect_phase:
                    errs.append(f"phase {d.get('phase')} != {expect_phase}")
                if len(bars) < 50:
                    errs.append(f"only {len(bars)} bars")
                for b in bars:
                    if any(b.get(k) is None for k in ("o", "h", "l", "c")):
                        errs.append("bar missing OHLC"); break
                last = bars[-1] if bars else {}
                for k in ("ema", "rsi", "dif", "dea", "hist", "sk", "sd"):
                    if last.get(k) is None:
                        errs.append(f"last bar {k} missing")
                # Bollinger Bands BOLL(20,2)
                nobb = [b for b in bars if b.get("bb_up") is None or b.get("bb_mid") is None or b.get("bb_dn") is None]
                if nobb:
                    errs.append(f"{len(nobb)} bars missing bb_up/bb_mid/bb_dn")
                for b in bars:
                    u, m_, l_ = b.get("bb_up"), b.get("bb_mid"), b.get("bb_dn")
                    if None in (u, m_, l_):
                        continue
                    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (u, m_, l_)):
                        errs.append("BOLL NaN/Inf"); break
                    if not (u >= m_ >= l_):
                        errs.append(f"BOLL order violated {u} {m_} {l_}"); break
                for bd in d.get("boundaries") or []:
                    if not (0 < bd.get("idx", 0) < len(bars)):
                        errs.append(f"boundary idx out of range {bd}")
                items = (d.get("quote_strip") or {}).get("items") or {}
                for s in ("QQQ", "SPY", "SPX"):
                    it = items.get(s) or {}
                    if it.get("last") is None:
                        errs.append(f"strip {s} no last")
                    if expect_phase in ("premarket", "overnight", "postmarket"):
                        if it.get("ext_last") is None or not it.get("ext_label"):
                            errs.append(f"strip {s} no extended price in {expect_phase}")
                        elif it.get("last"):
                            exp = round((it["ext_last"] / it["last"] - 1) * 100, 2)
                            if it.get("ext_chg_pct") is None or abs(it["ext_chg_pct"] - exp) > 0.011:
                                errs.append(f"strip {s} ext change inconsistent")
                        if s == "SPX" and expect_phase in ("premarket", "postmarket") and it.get("ext_note") != "SPY换算":
                            errs.append("SPX pre/post not labeled SPY换算")
                sc = d.get("scenarios")
                if not sc:
                    errs.append("no scenarios")
                if not d.get("events"):
                    errs.append("no events")
                res = d.get("tf_resonance") or {}
                for k in ("5m", "15m", "1h"):
                    if (res.get(k) or {}).get("close") is None:
                        errs.append(f"resonance {k} empty")
                bad = _bad_numbers(d)
                if bad:
                    errs.append("NaN/Inf at " + ",".join(bad[:3]))
                try:
                    json.dumps(d)
                except Exception as e:
                    errs.append(f"not json serializable {e!r}")
                status = "OK " if not errs else "FAIL"
                print(f"{status} {tag:32s} phase={d.get('phase'):10s} bars={len(bars):3d} cont={d.get('continuous')} "
                      f"first={bars[0]['et'] if bars else '-'} last={last.get('et', '-')} bnd={[b['label'] for b in d.get('boundaries') or []]}"
                      + ("  " + "; ".join(errs) if errs else ""), flush=True)
                if sym == "QQQ" or sym == "SPX":
                    pass
                fails += [f"{tag}: {e}" for e in errs]
        items = (d.get("quote_strip") or {}).get("items") or {}
        print("   strip:", {s: (v.get("ext_label"), v.get("ext_last"), v.get("ext_chg_pct"), v.get("last"), v.get("ext_note"))
                            for s, v in items.items()}, flush=True)
    dt = time.time() - t0
    print(f"\n{n_cases} cases, {len(fails)} failures, {dt:.2f}s")
    for f in fails:
        print("  -", f)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
