"""SPX trend + stylized pension-rebalance estimate for /trend.

Read-only market data only (Longbridge quote/kline via recap5api, Yahoo chart as backup).
No option-chain requests are made here.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse as _urlparse
import urllib.request as _urlreq
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import recap5api as R5
import us_market_calendar as CAL

ET = ZoneInfo("America/New_York")
BJ = ZoneInfo("Asia/Shanghai")

DEFAULT_POOL_T = 2.0      # $ trillion, stylized assumption (image worked example)
DEFAULT_TARGET = 0.60     # equity target weight, stylized assumption

_CACHE: dict = {}
_LK = threading.Lock()


def _cached(key, ttl, fn):
    now = time.time()
    with _LK:
        ent = _CACHE.get(key)
        if ent and now - ent[0] < ttl:
            return ent[1]
    try:
        val = fn()
    except Exception:
        with _LK:
            ent = _CACHE.get(key)
        if ent:
            v = dict(ent[1]) if isinstance(ent[1], dict) else ent[1]
            if isinstance(v, dict):
                v["_refresh_failed"] = True
            return v
        raise
    with _LK:
        _CACHE[key] = (time.time(), val)
    return val


# ── daily history ──────────────────────────────────────────────────────────

def _lb_daily(code: str, count: int = 160) -> dict:
    raw = R5._cli_json(["kline", code, "--period", "day", "--count", str(count)], 12) or []
    out = {}
    for b in raw:
        try:
            ts = str(b.get("time") or b.get("timestamp") or "")
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(ET).date()
            out[dt] = float(b["close"])
        except Exception:
            continue
    return out


def _yahoo_daily(ysym: str, range_: str = "1y") -> tuple[dict, list]:
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + _urlparse.quote(ysym)
           + "?interval=1d&range=" + _urlparse.quote(range_) + "&events=div")
    req = _urlreq.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with _urlreq.urlopen(req, timeout=8.0) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    res = ((data.get("chart") or {}).get("result") or [None])[0]
    if not res:
        return {}, []
    closes = {}
    ts_list = res.get("timestamp") or []
    cl = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    for ts, c in zip(ts_list, cl):
        if c is None:
            continue
        closes[datetime.fromtimestamp(float(ts), timezone.utc).astimezone(ET).date()] = float(c)
    divs = []
    for v in ((res.get("events") or {}).get("dividends") or {}).values():
        try:
            divs.append((datetime.fromtimestamp(float(v["date"]), timezone.utc).astimezone(ET).date(), float(v["amount"])))
        except Exception:
            continue
    divs.sort()
    return closes, divs


def _series(lb_code: str, ysym: str) -> dict:
    def run():
        lb, yh, divs, errs = {}, {}, [], []
        try:
            lb = _lb_daily(lb_code)
        except Exception as e:
            errs.append("Longbridge: " + str(e)[:100])
        try:
            yh, divs = _yahoo_daily(ysym)
        except Exception as e:
            errs.append("Yahoo: " + str(e)[:100])
        if len(lb) >= 20:
            closes, src = lb, "Longbridge 日线 " + lb_code
        elif len(yh) >= 20:
            closes, src = yh, "Yahoo Finance 日线 " + ysym
        else:
            closes, src = {}, "unavailable"
        # cross-check overlapping closes
        diffs = []
        for d in sorted(set(lb) & set(yh))[-70:]:
            if yh[d]:
                diffs.append(abs(lb[d] / yh[d] - 1))
        return {
            "closes": closes, "source": src, "divs": divs,
            "div_source": "Yahoo Finance 分红事件 " + ysym if divs else None,
            "yahoo_closes": yh, "lb_closes": lb,
            "cross_max_rel_diff": max(diffs) if diffs else None,
            "cross_n": len(diffs),
            "errors": errs,
        }
    return _cached(("daily", lb_code), 900, run)


def _quotes() -> dict:
    def run():
        raw = R5._cli_json(["quote", "AGG.US", "SPY.US", ".SPX.US"], 10) or []
        return {q.get("symbol"): q for q in raw if isinstance(q, dict)}
    try:
        return _cached(("quotes",), 20, run)
    except Exception:
        return {}


def _kline5m() -> list:
    def run():
        raw = R5._cli_json(["kline", ".SPX.US", "--period", "5m", "--count", "400", "--session", "all"], 10) or []
        out = []
        for b in raw:
            try:
                dt = datetime.fromisoformat(str(b.get("time") or b.get("timestamp")).replace("Z", "+00:00")).astimezone(ET)
                out.append({"dt": dt, "o": float(b["open"]), "h": float(b["high"]), "l": float(b["low"]),
                            "c": float(b["close"]), "v": float(b.get("volume") or 0)})
            except Exception:
                continue
        out.sort(key=lambda x: x["dt"])
        return out
    try:
        return _cached(("k5",), 30, run)
    except Exception:
        return []


# ── calendar helpers ───────────────────────────────────────────────────────

def _prev_trading_day(d: date) -> date:
    d = d - timedelta(days=1)
    while not CAL.is_trading_day(d):
        d -= timedelta(days=1)
    return d


def last_completed_session(now_et: datetime) -> date:
    d = now_et.date()
    if CAL.is_trading_day(d):
        close_t = CAL.session_close_time(d)
        # daily bar is final shortly after the close; allow 20 minutes
        close_dt = datetime(d.year, d.month, d.day, close_t.hour, close_t.minute, tzinfo=ET) + timedelta(minutes=20)
        if now_et >= close_dt:
            return d
    return _prev_trading_day(d)


def _last_trading_on_or_before(d: date) -> date:
    while not CAL.is_trading_day(d):
        d -= timedelta(days=1)
    return d


def period_ends(today: date) -> dict:
    # month end
    nm = date(today.year + (today.month == 12), today.month % 12 + 1, 1)
    m_end = _last_trading_on_or_before(nm - timedelta(days=1))
    q_last_month = ((today.month - 1) // 3 + 1) * 3
    nq = date(today.year + (q_last_month == 12), q_last_month % 12 + 1, 1)
    q_end = _last_trading_on_or_before(nq - timedelta(days=1))
    y_end = _last_trading_on_or_before(date(today.year, 12, 31))
    # bases: last trading day of previous month / quarter
    m_base = _last_trading_on_or_before(date(today.year, today.month, 1) - timedelta(days=1))
    q_first_month = ((today.month - 1) // 3) * 3 + 1
    q_base = _last_trading_on_or_before(date(today.year, q_first_month, 1) - timedelta(days=1))
    return {"month_end": m_end, "quarter_end": q_end, "year_end": y_end, "month_base": m_base, "quarter_base": q_base}


def _trading_days_inclusive(a: date, b: date) -> int:
    n, x = 0, a
    while x <= b:
        if CAL.is_trading_day(x):
            n += 1
        x += timedelta(days=1)
    return n


# ── pension math ───────────────────────────────────────────────────────────

def pension(re: float, rb: float, pool_t: float = DEFAULT_POOL_T, target: float = DEFAULT_TARGET) -> dict:
    e0 = pool_t * target
    b0 = pool_t * (1 - target)
    e1 = e0 * (1 + re)
    b1 = b0 * (1 + rb)
    tot = e1 + b1
    w = e1 / tot if tot else None
    flow = target * tot - e1  # >0 equities underweight -> pension rebalance buys equities
    return {"equity_after_t": e1, "bond_after_t": b1, "total_t": tot, "equity_weight": w,
            "flow_b": flow * 1000.0,
            "direction": "需买入股票" if flow > 1e-9 else ("需卖出股票" if flow < -1e-9 else "无需调整")}


def zero_flow_equity_return(rb: float, target: float = DEFAULT_TARGET) -> float:
    """Equity return (from base) at which the drifted weight equals target, bonds unchanged."""
    # target*e0*(1+re) = ... solve: e1 = target/(1-target) * b1
    b1 = (1 - target) * (1 + rb)  # per unit pool
    e1 = target / (1 - target) * b1
    return e1 / target - 1


def _div_sum(divs, base: date, upto: date) -> float:
    return sum(a for d, a in divs if base < d <= upto)


def _ret(closes: dict, base: date, d: date, divs=None):
    if base not in closes or d not in closes or not closes[base]:
        return None
    add = _div_sum(divs, base, d) if divs else 0.0
    return (closes[d] + add) / closes[base] - 1


def _pct(x, n=2):
    return None if x is None else round(x * 100, n)


def _r(x, n=2):
    return None if x is None else round(x, n)


# ── payload ────────────────────────────────────────────────────────────────

def payload(pool_t: float | None = None, target: float | None = None, now_et: datetime | None = None) -> dict:
    now_et = now_et or datetime.now(ET)
    now_bj = now_et.astimezone(BJ)
    pool_t = DEFAULT_POOL_T if pool_t is None else pool_t
    target = DEFAULT_TARGET if target is None else target
    today = now_et.date()
    last_done = last_completed_session(now_et)
    pe = period_ends(today)
    in_rth = CAL.in_rth(now_et)

    spx = _series(".SPX.US", "^GSPC")
    agg = _series("AGG.US", "AGG")
    spy = _series("SPY.US", "SPY")
    quotes = _quotes()

    def closes_done(s):
        return {d: c for d, c in s["closes"].items() if d <= last_done}

    spx_c, agg_c, spy_c = closes_done(spx), closes_done(agg), closes_done(spy)
    asof = max(spx_c) if spx_c else None
    stale = bool(asof and asof < last_done)

    def stale_of(c):
        return (not c) or max(c) < last_done

    qb, mb = pe["quarter_base"], pe["month_base"]

    def block(c, s, divs_total):
        px_q = _ret(c, qb, max(c)) if c else None
        px_m = _ret(c, mb, max(c)) if c else None
        out = {"price_qtd": _pct(px_q), "price_mtd": _pct(px_m),
               "base_q_close": _r(c.get(qb), 4), "base_m_close": _r(c.get(mb), 4),
               "last_close": _r(c.get(max(c)), 4) if c else None,
               "last_date": max(c).isoformat() if c else None,
               "source": s["source"], "stale": stale_of(c),
               "cross_check": {"yahoo_vs_longbridge_max_rel_diff": s["cross_max_rel_diff"], "n": s["cross_n"]}}
        if divs_total:
            dv = s["divs"]
            if dv and c:
                ld = max(c)
                out["tr_qtd"] = _pct(_ret(c, qb, ld, dv))
                out["tr_mtd"] = _pct(_ret(c, mb, ld, dv))
                out["div_qtd"] = _r(_div_sum(dv, qb, ld), 4)
                out["div_mtd"] = _r(_div_sum(dv, mb, ld), 4)
                out["div_source"] = s["div_source"]
            else:
                out["tr_qtd"] = out["tr_mtd"] = None
                out["div_source"] = None
        return out

    spx_b = block(spx_c, spx, False)
    agg_b = block(agg_c, agg, True)
    spy_b = block(spy_c, spy, True)

    # live prices
    def q_live(sym):
        q = quotes.get(sym) or {}
        try:
            return float(q.get("last")), q.get("timestamp")
        except Exception:
            return None, None

    spx_live, spx_ts = q_live(".SPX.US")
    agg_live, agg_ts = q_live("AGG.US")
    spy_q = quotes.get("SPY.US") or {}

    spx_last_close = spx_c.get(asof) if asof else None
    prev_close = spx_last_close
    # price used for the pension estimate
    use_live = bool(in_rth and spx_live and agg_live and asof)
    eq_px = spx_live if use_live else spx_last_close
    bd_px = agg_live if use_live else (agg_c.get(max(agg_c)) if agg_c else None)
    px_basis = ("盘中实时价（SPX 与 AGG 长桥报价）" if use_live
                else ("最近收盘价 " + asof.isoformat() if asof else "—"))

    # today's change vs prior close
    if in_rth and spx_live and spx_last_close:
        today_chg = spx_live / spx_last_close - 1
        today_basis = "盘中实时价 / 上一交易日收盘 − 1"
    elif asof and spx_c:
        p = _prev_trading_day(asof)
        today_chg = spx_c[asof] / spx_c[p] - 1 if p in spx_c else None
        today_basis = f"{asof.isoformat()} 收盘 / 上一交易日收盘 − 1"
    else:
        today_chg, today_basis = None, ""

    # pension on closing prices (official) and on price used
    def eq_ret(px, base):
        b = spx_c.get(base)
        return px / b - 1 if (px and b) else None

    def bd_ret(px, base, d_upto):
        b = agg_c.get(base)
        if not (px and b):
            return None
        return (px + _div_sum(agg["divs"], base, d_upto)) / b - 1

    div_upto = today if use_live else (max(agg_c) if agg_c else today)
    re_q = eq_ret(eq_px, qb)
    rb_q = bd_ret(bd_px, qb, div_upto)
    re_m = eq_ret(eq_px, mb)
    rb_m = bd_ret(bd_px, mb, div_upto)

    def pen_block(re, rb, base_label):
        if re is None or rb is None:
            return {"ok": False, "base": base_label}
        p = pension(re, rb, pool_t, target)
        zr = zero_flow_equity_return(rb, target)
        z_spx = spx_c[qb if base_label == "quarter" else mb] * (1 + zr) if (qb if base_label == "quarter" else mb) in spx_c else None
        sens = []
        for mv in (-5, -3, -2, -1, -0.5, 0, 0.5, 1, 2, 3, 5):
            re2 = (1 + re) * (1 + mv / 100) - 1
            p2 = pension(re2, rb, pool_t, target)
            sens.append({"move_pct": mv, "spx": _r(eq_px * (1 + mv / 100), 2) if eq_px else None,
                         "equity_ret": _pct(re2), "weight": _pct(p2["equity_weight"]),
                         "flow_b": _r(p2["flow_b"], 1), "direction": p2["direction"]})
        return {"ok": True, "base": base_label, "equity_ret": _pct(re), "bond_ret": _pct(rb),
                "equity_after_t": _r(p["equity_after_t"], 4), "bond_after_t": _r(p["bond_after_t"], 4),
                "total_t": _r(p["total_t"], 4), "equity_weight": _pct(p["equity_weight"]),
                "flow_b": _r(p["flow_b"], 1), "direction": p["direction"],
                "zero_equity_ret": _pct(zr), "zero_spx": _r(z_spx, 2),
                "zero_move_pct": _pct(z_spx / eq_px - 1) if (z_spx and eq_px) else None,
                "sensitivity": sens}

    quarter = pen_block(re_q, rb_q, "quarter")
    month = pen_block(re_m, rb_m, "month")

    # daily path this quarter (closing prices)
    path = []
    if spx_c and agg_c:
        for d in sorted(x for x in spx_c if x > qb):
            if d not in agg_c:
                continue
            re = _ret(spx_c, qb, d)
            rb = _ret(agg_c, qb, d, agg["divs"]) if agg["divs"] else _ret(agg_c, qb, d)
            if re is None or rb is None:
                continue
            p = pension(re, rb, pool_t, target)
            pm = None
            if d > mb:
                rem, rbm = _ret(spx_c, mb, d), (_ret(agg_c, mb, d, agg["divs"]) if agg["divs"] else _ret(agg_c, mb, d))
                if rem is not None and rbm is not None:
                    pm = pension(rem, rbm, pool_t, target)["flow_b"]
            path.append({"d": d.isoformat(), "spx": _r(spx_c[d], 2), "agg": _r(agg_c[d], 4),
                         "eq_mtd": _pct(_ret(spx_c, mb, d)) if d > mb else None,
                         "bd_mtd": _pct(_ret(agg_c, mb, d, agg["divs"]) if agg["divs"] else _ret(agg_c, mb, d)) if d > mb else None,
                         "eq_qtd": _pct(re), "bd_qtd": _pct(rb), "weight": _pct(p["equity_weight"]),
                         "flow_q_b": _r(p["flow_b"], 1), "flow_m_b": _r(pm, 1)})

    # countdown
    start = today if (CAL.is_trading_day(today) and today > last_done) else (today + timedelta(days=1))
    def left(end):
        return _trading_days_inclusive(start, end) if end >= start else 0
    countdown = {
        "count_from": start.isoformat(),
        "includes_today": start == today,
        "month_end": pe["month_end"].isoformat(), "month_left": left(pe["month_end"]),
        "quarter_end": pe["quarter_end"].isoformat(), "quarter_left": left(pe["quarter_end"]),
        "year_end": pe["year_end"].isoformat(), "year_left": left(pe["year_end"]),
        "note": "按 NYSE 交易日历，含起始日（若起始日为交易日且尚未收盘）至期末日（含）的交易日数",
    }

    # intraday trend readings from 5m bars (latest regular session in data)
    bars = _kline5m()
    intraday = {"ok": False}
    if bars:
        rth = [b for b in bars if (b["dt"].hour, b["dt"].minute) >= (9, 30) and (b["dt"].hour, b["dt"].minute) < (16, 0)]
        if rth:
            sess = rth[-1]["dt"].date()
            sb = [b for b in rth if b["dt"].date() == sess]
            vol = sum(b["v"] for b in sb)
            vwap = (sum((b["h"] + b["l"] + b["c"]) / 3 * b["v"] for b in sb) / vol) if vol > 0 else None
            closes = [b["c"] for b in rth]
            def ma(n):
                return sum(closes[-n:]) / n if len(closes) >= n else None
            last_bar = sb[-1]
            intraday = {"ok": True, "session": sess.isoformat(), "last_bar_et": last_bar["dt"].strftime("%H:%M"),
                        "last_close": _r(last_bar["c"], 2), "vwap": _r(vwap, 2),
                        "ma5": _r(ma(5), 2), "ma10": _r(ma(10), 2), "ma20": _r(ma(20), 2),
                        "session_open": _r(sb[0]["o"], 2), "session_high": _r(max(b["h"] for b in sb), 2),
                        "session_low": _r(min(b["l"] for b in sb), 2), "bars": len(sb),
                        "vwap_note": "VWAP = Σ(典型价×成交量)/Σ成交量，典型价=(高+低+收)/3，取该日常规时段 5 分钟 K 线（长桥 .SPX.US）",
                        "ma_note": "MA5/10/20 为最近 5/10/20 根常规时段 5 分钟收盘价的简单平均"}

    # premarket reference (not used in pension calc)
    pre = None
    try:
        pm = spy_q.get("pre_market") or {}
        if pm.get("last") and spy_q.get("last") and spx_last_close and not in_rth:
            pre = {"spy_pre": float(pm["last"]), "spy_prev_close": float(spy_q["last"]),
                   "spx_implied": round(spx_last_close * float(pm["last"]) / float(spy_q["last"]), 2),
                   "timestamp": pm.get("timestamp"),
                   "note": "盘前 SPX 无报价，此处为按 SPY 盘前涨跌换算的参考值，不用于养老金估算"}
    except Exception:
        pre = None

    ex = pension(-0.07, 0.03, 2.0, 0.60)
    formula_check = {
        "equity_after_t": round(ex["equity_after_t"], 3), "bond_after_t": round(ex["bond_after_t"], 3),
        "total_t": round(ex["total_t"], 3), "equity_weight": round(ex["equity_weight"] * 100, 1),
        "flow_b": round(ex["flow_b"], 1),
    }
    formula_check["pass"] = (abs(ex["equity_after_t"] - 1.116) < 1e-9 and abs(ex["bond_after_t"] - 0.824) < 1e-9
                             and abs(ex["total_t"] - 1.940) < 1e-9 and abs(ex["equity_weight"] - 0.5752577) < 1e-5
                             and abs(ex["flow_b"] - 48.0) < 0.05)

    return {
        "ok": True,
        "updated_bj": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "now_et": now_et.strftime("%Y-%m-%d %H:%M"),
        "in_rth": in_rth,
        "last_completed_session": last_done.isoformat(),
        "asof_close_date": asof.isoformat() if asof else None,
        "stale": stale or stale_of(agg_c),
        "assumptions": {"pool_t": pool_t, "target": target,
                        "note": "示意组合：规模与 60/40 目标取自 @OPTIONSMIR 图片的算例，不是真实养老金资产"},
        "bases": {"quarter_base": qb.isoformat(), "month_base": mb.isoformat()},
        "price_basis": px_basis,
        "prices_used": {"spx": _r(eq_px, 2), "agg": _r(bd_px, 4)},
        "spx": {**spx_b, "live": _r(spx_live, 2), "live_ts": spx_ts, "prev_close": _r(prev_close, 2),
                "today_chg": _pct(today_chg), "today_basis": today_basis,
                "qtd_live": _pct(eq_ret(eq_px, qb)), "mtd_live": _pct(eq_ret(eq_px, mb))},
        "agg": {**agg_b, "live": _r(agg_live, 4), "qtd_used": _pct(rb_q), "mtd_used": _pct(rb_m)},
        "spy": spy_b,
        "premarket_ref": pre,
        "pension_quarter": quarter,
        "pension_month": month,
        "path": path,
        "countdown": countdown,
        "intraday": intraday,
        "formula_check": formula_check,
        "definitions": {
            "qtd": "季度至今 = 所用价格 / 上一季度最后一个交易日收盘 − 1",
            "mtd": "月初至今 = 所用价格 / 上一月最后一个交易日收盘 − 1",
            "spx": "股票代理：标普500指数（SPX）价格指数，不含股息",
            "agg": "债券代理：iShares Core U.S. Aggregate Bond ETF（AGG），总回报 =（价格 + 期间除息分红）/ 基准收盘 − 1，分红按现金计入、不再投资",
            "flow": "漂移后股票市值 = 目标股票比例 × 规模 × (1+股票收益)；债券同理。养老金再平衡股票金额 = 目标比例 × 漂移后总市值 − 漂移后股票市值。正数表示股票低于目标（养老金再平衡需买入股票），负数表示需卖出股票。假设期初正好在目标比例。",
            "zero": "零流动价位：债券收益不变时，使漂移后股票比例回到目标比例的 SPX 点位 = 基准日 SPX 收盘 × (1 + 所需股票收益)",
        },
    }
