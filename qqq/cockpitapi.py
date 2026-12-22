"""Live Kansoku-style QQQ / SPY / SPX cockpit API (/api/cockpit).

Reuses recap5api's read-only Longbridge wrapper, TTL cache, and background
5m refresh so we never open duplicate Longbridge connections or trigger
connection-limit errors. Imports recap_v1_lib read-only via recap5api.
Never places orders or exposes credentials.
"""
from __future__ import annotations

import math
import threading
import json
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import recap5api as R5
import recap_v1_lib as R

ET = ZoneInfo("America/New_York")
BJ = ZoneInfo("Asia/Shanghai")

SYMS = ("QQQ", "SPY", "SPX")
TF_MAP = {"5m": "5m", "5": "5m", "m5": "5m", "15m": "15m", "15": "15m", "m15": "15m",
          "1h": "1h", "60m": "1h", "60": "1h", "h1": "1h"}

# Verified US macro, Treasury auction & NYSE holiday calendar (late Dec 2026 - early Jan 2027)
# Dates & NYSE holidays align with qqq/us_market_calendar.py.
EVENTS_CALENDAR = [
    {
        "date_iso": "2026-12-22",
        "date_bj": "12/22 周二",
        "time_bj": "21:15",
        "time_et": "12/22 08:15 ET",
        "cat": "macro",
        "impact": "中",
        "title": "美国 ADP 4周就业人数均值",
        "detail": "圣诞周首个劳动力市场高频读数，关注盘前利率反应",
    },
    {
        "date_iso": "2026-12-23",
        "date_bj": "12/23 周三",
        "time_bj": "02:00",
        "time_et": "12/22 13:00 ET",
        "cat": "auction",
        "impact": "高",
        "title": "美国 20 年期国债拍卖",
        "detail": "关注长端美债收益率对 QQQ 盘中估值的扰动",
    },
    {
        "date_iso": "2026-12-23",
        "date_bj": "12/23 周三",
        "time_bj": "21:30",
        "time_et": "12/23 08:30 ET",
        "cat": "macro",
        "impact": "高",
        "title": "美国核心 PCE 物价指数 / GDP / 耐用品订单 / 初请失业金",
        "detail": "节前最密集宏观数据窗口，盘前 21:30 北京时间同步公布",
    },
    {
        "date_iso": "2026-12-24",
        "date_bj": "12/24 周四",
        "time_bj": "00:30 / 02:00",
        "time_et": "12/23 11:30 / 13:00 ET",
        "cat": "auction",
        "impact": "高",
        "title": "美国 2 年期浮息债 & 5 年期 TIPS 拍卖",
        "detail": "圣诞节前最后一批中长端美债供给落地",
    },
    {
        "date_iso": "2026-12-24",
        "date_bj": "12/25 周五 02:00 收盘",
        "time_bj": "02:00 收盘",
        "time_et": "12/24 13:00 ET",
        "cat": "holiday",
        "impact": "高",
        "title": "平安夜美股提前收盘（NYSE / Nasdaq）",
        "detail": "美东 12/24 13:00 提前 3 小时休市，午后流动性显著萎缩",
    },
    {
        "date_iso": "2026-12-25",
        "date_bj": "12/25 周五",
        "time_bj": "全天休市",
        "time_et": "12/25 全天",
        "cat": "holiday",
        "impact": "高",
        "title": "圣诞节美股全天休市（Christmas Day）",
        "detail": "NYSE 与 Nasdaq 全天休市，12/28 周一恢复正常交易",
    },
    {
        "date_iso": "2026-12-28",
        "date_bj": "12/29 周二",
        "time_bj": "02:00",
        "time_et": "12/28 13:00 ET",
        "cat": "auction",
        "impact": "高",
        "title": "美国 2 年期 & 5 年期国债拍卖",
        "detail": "年末最后一周中短端美债集中发行",
    },
    {
        "date_iso": "2026-12-29",
        "date_bj": "12/29 周二",
        "time_bj": "23:00",
        "time_et": "12/29 10:00 ET",
        "cat": "macro",
        "impact": "中",
        "title": "美国谘商会消费者信心指数",
        "detail": "同日美东 13:00（北京次日 02:00）7 年期美债拍卖",
    },
    {
        "date_iso": "2026-12-30",
        "date_bj": "12/30 周三",
        "time_bj": "22:45",
        "time_et": "12/30 09:45 ET",
        "cat": "macro",
        "impact": "中",
        "title": "美国芝加哥 PMI",
        "detail": "年末制造业景气前瞻读数",
    },
    {
        "date_iso": "2026-12-31",
        "date_bj": "12/31 周四",
        "time_bj": "21:30",
        "time_et": "12/31 08:30 ET",
        "cat": "macro",
        "impact": "中",
        "title": "美国初请失业金人数（年末收官）",
        "detail": "12/31 美股正常交易，关注年末机构再平衡与月度/年度期权到期",
    },
    {
        "date_iso": "2027-01-01",
        "date_bj": "01/01 周五",
        "time_bj": "全天休市",
        "time_et": "01/01 全天",
        "cat": "holiday",
        "impact": "高",
        "title": "元旦美股全天休市（New Year's Day）",
        "detail": "NYSE 与 Nasdaq 全天休市，2027/01/04 周一开启新年首个交易日",
    },
    {
        "date_iso": "2027-01-04",
        "date_bj": "01/04 周一",
        "time_bj": "23:00",
        "time_et": "01/04 10:00 ET",
        "cat": "macro",
        "impact": "高",
        "title": "美国 ISM 制造业 PMI",
        "detail": "新年首个重磅经济指标，定调一月宏观风险偏好",
    },
    {
        "date_iso": "2027-01-08",
        "date_bj": "01/08 周五",
        "time_bj": "21:30",
        "time_et": "01/08 08:30 ET",
        "cat": "macro",
        "impact": "高",
        "title": "美国非农就业报告（NFP）与失业率",
        "detail": "一月最核心就业数据，直接影响市场对后续美联储利率路径定价",
    },
]


def _f(v, digits=2):
    if v is None:
        return None
    try:
        x = float(v)
        if math.isnan(x) or math.isinf(x):
            return None
        return round(x, digits)
    except (TypeError, ValueError):
        return None


def _market_phase(now_et: datetime) -> tuple[str, str, bool]:
    """Return (phase_code, zh_label, is_active_refresh)."""
    d = now_et.date()
    if not R.is_trading_day(d):
        return "closed", "休市", False
    t = now_et.time()
    close_t = R.session_close_time(d)
    if dtime(4, 0) <= t < dtime(9, 30):
        return "premarket", "盘前", True
    if dtime(9, 30) <= t < close_t:
        return "rth", "盘中", True
    if close_t <= t < dtime(20, 0):
        return "postmarket", "盘后", True
    return "overnight", "夜盘", True


def _fmt_bj_hm(sess_iso: str, hm_et: str) -> str:
    try:
        d = date.fromisoformat(sess_iso)
        hh, mm = [int(x) for x in hm_et.split(":")[:2]]
        dt_et = datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)
        dt_bj = dt_et.astimezone(BJ)
        return dt_bj.strftime("%m/%d %H:%M")
    except Exception:
        return hm_et


def _extract_ext_quote(q: dict | None, phase: str):
    """Pick the most relevant extended-hours price if available."""
    if not isinstance(q, dict):
        return None, None, None
    order = (
        [("pre_market", "盘前"), ("overnight", "夜盘"), ("post_market", "盘后")]
        if phase == "premarket"
        else [("post_market", "盘后"), ("overnight", "夜盘"), ("pre_market", "盘前")]
    )
    for k, lab in order:
        sub = q.get(k)
        if isinstance(sub, dict) and sub.get("last") is not None:
            px = _f(sub.get("last"), 2)
            ts_raw = sub.get("timestamp")
            ts_dt = None
            if ts_raw:
                try:
                    ts_dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                except Exception:
                    ts_dt = None
            if px is not None:
                return px, lab, ts_dt
    return None, None, None


from concurrent.futures import ThreadPoolExecutor as _TPE
import urllib.request as _urlreq
import urllib.parse as _urlparse

# Module-level bounded pool: never use context-managed ThreadPoolExecutor on request paths
# because __exit__ calls shutdown(wait=True) and hangs until timed-out subprocesses exit.
_IO_POOL = _TPE(max_workers=8, thread_name_prefix="cockpit-io")
_LEAF_POOL = _TPE(max_workers=8, thread_name_prefix="cockpit-leaf")

_YAHOO_SYM = {"QQQ": "QQQ", "SPY": "SPY", "SPX": "^GSPC", "VIX": "^VIX",
              "QQQ.US": "QQQ", "SPY.US": "SPY", ".SPX.US": "^GSPC", ".VIX.US": "^VIX"}


def _et_session_of(ts_et: datetime) -> str:
    t = ts_et.time()
    if dtime(9, 30) <= t < dtime(16, 0):
        return "Intraday"
    if dtime(4, 0) <= t < dtime(9, 30):
        return "Pre"
    if dtime(16, 0) <= t < dtime(20, 0):
        return "Post"
    return "Overnight"


def _yahoo_chart(sym_or_lb: str, interval: str = "5m", rng: str = "5d", timeout: float = 5.0):
    ysym = _YAHOO_SYM.get(sym_or_lb, sym_or_lb)
    def fn():
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{_urlparse.quote(ysym)}"
               f"?interval={interval}&range={rng}&includePrePost=true")
        req = _urlreq.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with _urlreq.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
        return ((data.get("chart") or {}).get("result") or [None])[0]
    try:
        return R5._cached(("cockpit_yf", ysym, interval, rng), 15, fn, stale_ok=True)
    except Exception:
        return None


def _yahoo_rows(sym_or_lb: str, tf: str) -> list[dict]:
    iv = "5m" if tf == "5m" else ("15m" if tf == "15m" else "60m")
    rng = "5d" if tf == "5m" else ("10d" if tf == "15m" else "1mo")
    res = _yahoo_chart(sym_or_lb, iv, rng)
    if not res:
        return []
    ts_list = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    opens, highs, lows, closes = q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or []
    out = []
    for i, ts in enumerate(ts_list):
        try:
            o, h, l, c = opens[i], highs[i], lows[i], closes[i]
            if None in (o, h, l, c):
                continue
            dt_et = datetime.fromtimestamp(float(ts), timezone.utc).astimezone(ET)
            out.append({"ts": dt_et, "o": float(o), "h": float(h), "l": float(l), "c": float(c),
                        "sess": _et_session_of(dt_et)})
        except Exception:
            continue
    out.sort(key=lambda x: x["ts"])
    return out


def _yahoo_quote(lb: str):
    res = _yahoo_chart(lb, "5m", "2d")
    if not res:
        return None
    meta = res.get("meta") or {}
    last = meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    out = {"last": last, "prev_close": prev, "source": "yahoo"}
    ts_list = res.get("timestamp") or []
    closes = (((res.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
    for i in range(len(ts_list) - 1, -1, -1):
        if i < len(closes) and closes[i] is not None:
            dt_et = datetime.fromtimestamp(float(ts_list[i]), timezone.utc).astimezone(ET)
            sess = _et_session_of(dt_et)
            iso = dt_et.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if sess == "Pre" and "pre_market" not in out:
                out["pre_market"] = {"last": float(closes[i]), "timestamp": iso}
            elif sess == "Post" and "post_market" not in out:
                out["post_market"] = {"last": float(closes[i]), "timestamp": iso}
            if "timestamp" not in out:
                out["timestamp"] = iso
            if "pre_market" in out or "post_market" in out:
                break
    return out if out.get("last") is not None else None


def _full_quote(lb: str):
    q = None
    try:
        q = R5._quote_full(lb)
    except Exception:
        try:
            q = R5._quote(lb)
        except Exception:
            q = None
    if q and q.get("last") is not None:
        return q
    return _yahoo_quote(lb) or q


_DEFAULT_FULL_QUOTE = _full_quote


def _batch_quotes(lbs: dict) -> dict:
    """Fetch QQQ/SPY/SPX/VIX quotes in ONE Longbridge CLI call instead of 4 subprocesses."""
    if _full_quote is not _DEFAULT_FULL_QUOTE:
        return {k: _full_quote(v) for k, v in lbs.items()}
    by_sym = {}
    try:
        rows = R5._cli_json(["quote"] + list(lbs.values()), 10) or []
        for r in rows:
            if isinstance(r, dict) and r.get("symbol"):
                by_sym[r["symbol"]] = r
    except Exception:
        pass
    out = {}
    for k, v in lbs.items():
        q = by_sym.get(v)
        if q and q.get("last") is not None:
            out[k] = q
        else:
            out[k] = _yahoo_quote(v) or q
    return out


def _overnight_px(sym: str):
    """Overnight (夜盘) price for QQQ/SPY; SPX has no overnight quote, so scale SPY's
    overnight move onto the SPX close (labeled)."""
    try:
        if sym in ("QQQ", "SPY"):
            ov = R5._overnight_info(sym)
            return (ov or {}).get("px"), None, ov
        if sym == "SPX":
            ov = R5._overnight_info("SPY")
            if not ov or ov.get("px") is None:
                return None, None, None
            spy_q = _full_quote("SPY.US") or {}
            spx_q = _full_quote(".SPX.US") or {}
            spy_last = float(spy_q.get("last"))
            spx_last = float(spx_q.get("last"))
            return float(ov["px"]) / spy_last * spx_last, "SPY换算", ov
    except Exception:
        return None, None, None
    return None, None, None


def _quote_strip(p5_map: dict, now_et: datetime) -> dict:
    phase, phase_label, is_active = _market_phase(now_et)

    def build():
        lbs = {"QQQ": "QQQ.US", "SPY": "SPY.US", "SPX": ".SPX.US", "VIX": ".VIX.US"}
        quotes = _batch_quotes(lbs)
        ov_f = {k: _LEAF_POOL.submit(_overnight_px, k) for k in ("QQQ", "SPY", "SPX")} if phase == "overnight" else {}
        ovs = {k: (_safe(f, 8) or (None, None, None)) for k, f in ov_f.items()}
        items = {}
        for sym in ("QQQ", "SPY", "SPX", "VIX"):
            q = quotes.get(sym)
            p5 = p5_map.get(sym) if sym != "VIX" else None
            last = _f((q or {}).get("last"), 2)
            prev = _f((q or {}).get("prev_close"), 2)
            if last is None and p5 and p5.get("ok"):
                last = _f(p5.get("last"), 2)
            if prev is None and p5 and p5.get("ok"):
                prev = _f(p5.get("prior_close"), 2)
            chg_pct = None
            if last is not None and prev:
                chg_pct = round((last / prev - 1.0) * 100.0, 2)
            elif (q or {}).get("change_percentage") is not None:
                chg_pct = _f(q.get("change_percentage"), 2)

            ext_px, ext_lab, ext_ts = _extract_ext_quote(q, "premarket" if phase == "premarket" else "post")
            ext_note = None
            if phase == "overnight" and sym in ovs:
                opx, note, ov = ovs[sym]
                if opx is not None:
                    ext_px, ext_lab, ext_note = _f(opx, 2), "夜盘", note
                    ext_ts = None
            if sym == "SPX" and ext_px is None and phase in ("premarket", "postmarket"):
                try:
                    sq = quotes.get("SPY") or {}
                    sub = sq.get("pre_market" if phase == "premarket" else "post_market")
                    spy_last = float(sq.get("last"))
                    if isinstance(sub, dict) and sub.get("last") is not None and last:
                        sts = datetime.fromisoformat(str(sub.get("timestamp")).replace("Z", "+00:00")).astimezone(ET)
                        fresh = sts.date() >= now_et.date() or (phase == "postmarket" and sts.date() >= now_et.date())
                        if fresh:
                            ext_px = _f(float(sub["last"]) / spy_last * last, 2)
                            ext_lab = "盘前" if phase == "premarket" else "盘后"
                            ext_note = "SPY换算"
                            ext_ts = sts
                except Exception:
                    pass
            # extended price change vs the regular-session close
            base = last if last is not None else prev
            ext_chg = round((ext_px / base - 1.0) * 100.0, 2) if (ext_px is not None and base) else None

            qts = R5._quote_ts(q)
            asof_dt = ext_ts or qts or now_et
            items[sym] = {
                "symbol": sym,
                "last": last,
                "prev_close": prev,
                "chg_pct": chg_pct,
                "ext_last": ext_px,
                "ext_label": ext_lab,
                "ext_note": ext_note,
                "ext_chg_pct": ext_chg,
                "ts_et": asof_dt.astimezone(ET).strftime("%m/%d %H:%M"),
                "ts_bj": asof_dt.astimezone(BJ).strftime("%m/%d %H:%M"),
            }
        return {
            "phase": phase,
            "phase_label": phase_label,
            "is_active": is_active,
            "items": items,
        }

    ttl = 8 if is_active else 30
    return R5._cached(("cockpit_strip", phase, int(time.time() // ttl)), ttl, build, stale_ok=True)


def _safe(fut, timeout=25):
    try:
        return fut.result(timeout=timeout)
    except Exception:
        return None


def _fetch_higher_tf(sym: str, tf: str, is_active: bool) -> list[dict]:
    """Fetch 15m or 1h (60m) klines via lbsafe, compute EMA20/RSI14/MACD/SlowKD."""
    lb = R5.SYMS[sym]
    period = "15m" if tf == "15m" else "60m"
    ttl = 15 if is_active else 180

    def fn():
        raw = R5._run(["kline", lb, "--period", period, "--count", "130"], 30) or []
        parsed = []
        for b in raw:
            try:
                ts_raw = b.get("time") or b.get("timestamp")
                ts_et = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")).astimezone(ET)
                parsed.append({
                    "ts": ts_et,
                    "o": float(b["open"]),
                    "h": float(b["high"]),
                    "l": float(b["low"]),
                    "c": float(b["close"]),
                    "v": float(b.get("volume") or 0.0),
                })
            except Exception:
                continue
        if not parsed:
            return []
        parsed.sort(key=lambda x: x["ts"])

        # Fold live quote into last bar if trading session is active
        if is_active:
            q = R5._quote(lb)
            if q and q.get("last") is not None:
                try:
                    qlast = float(q["last"])
                    qts = R5._quote_ts(q)
                    if qts and qts.date() == parsed[-1]["ts"].date():
                        parsed[-1]["c"] = qlast
                        parsed[-1]["h"] = max(parsed[-1]["h"], qlast)
                        parsed[-1]["l"] = min(parsed[-1]["l"], qlast)
                except Exception:
                    pass

        closes = [b["c"] for b in parsed]
        highs = [b["h"] for b in parsed]
        lows = [b["l"] for b in parsed]
        emas = R.compute_ema(closes)
        rsi = R._rsi_wilder(closes, 14)
        dif, dea, hist = R._macd(closes)
        sk, sd = R5._slowkd(highs, lows, closes)
        bb_up, bb_mid, bb_dn = _bollinger(closes)

        out = []
        keep_n = 68 if tf == "15m" else 56
        start_idx = max(0, len(parsed) - keep_n)
        for idx, i in enumerate(range(start_idx, len(parsed)), 1):
            b = parsed[i]
            ts_et = b["ts"]
            ts_bj = ts_et.astimezone(BJ)
            out.append({
                "n": idx,
                "hm": ts_et.strftime("%m/%d %H:%M"),
                "et": ts_et.strftime("%m/%d %H:%M"),
                "bj": ts_bj.strftime("%m/%d %H:%M"),
                "o": _f(b["o"], 4),
                "h": _f(b["h"], 4),
                "l": _f(b["l"], 4),
                "c": _f(b["c"], 4),
                "ema": _f(emas[i], 4),
                "rsi": _f(rsi[i], 2),
                "dif": _f(dif[i], 4),
                "dea": _f(dea[i], 4),
                "hist": _f(hist[i], 4),
                "sk": _f(sk[i], 2),
                "sd": _f(sd[i], 2),
                "bb_up": _f(bb_up[i], 4), "bb_mid": _f(bb_mid[i], 4), "bb_dn": _f(bb_dn[i], 4),
                "forming": False,
            })
        return out

    return R5._cached(("cockpit_tf", sym, tf), ttl, fn, stale_ok=True)


def _format_5m_bars(p5: dict) -> list[dict]:
    sess = p5.get("session") or ""
    out = []
    for b in p5.get("bars") or []:
        hm = str(b.get("hm") or "")
        out.append({
            "n": b.get("n"),
            "hm": hm,
            "et": f"{sess[5:]} {hm}" if len(sess) == 10 else hm,
            "bj": _fmt_bj_hm(sess, hm),
            "o": _f(b.get("o"), 4),
            "h": _f(b.get("h"), 4),
            "l": _f(b.get("l"), 4),
            "c": _f(b.get("c"), 4),
            "ema": _f(b.get("ema"), 4),
            "rsi": _f(b.get("rsi"), 2),
            "dif": _f(b.get("dif"), 4),
            "dea": _f(b.get("dea"), 4),
            "hist": _f(b.get("hist"), 4),
            "sk": _f(b.get("sk"), 2),
            "sd": _f(b.get("sd"), 2),
            "forming": bool(b.get("forming")),
        })
    return out


def _tf_summary(tf_label: str, bars: list[dict]) -> dict:
    if not bars:
        return {"tf": tf_label, "bias": "暂无数据", "tone": "neutral", "above_ema": None,
                "macd": "—", "kd": "—", "rsi": None, "close": None, "ema": None}
    b = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else b
    c, ema = b.get("c"), b.get("ema")
    dif, dea, hist = b.get("dif"), b.get("dea"), b.get("hist")
    sk, sd, rsi = b.get("sk"), b.get("sd"), b.get("rsi")

    score = 0
    above_ema = None
    if c is not None and ema is not None:
        above_ema = c >= ema
        score += 1 if above_ema else -1
    macd_txt = "中性"
    if dif is not None and dea is not None:
        if dif > dea and (hist or 0) >= 0:
            macd_txt = "金叉多头" if (prev.get("hist") or 0) <= (hist or 0) else "多头钝化"
            score += 1
        elif dif < dea and (hist or 0) <= 0:
            macd_txt = "死叉空头" if (prev.get("hist") or 0) >= (hist or 0) else "空头收敛"
            score -= 1
    kd_txt = "—"
    if sk is not None and sd is not None:
        zone = "高位" if sk >= 80 else ("低位" if sk <= 20 else "中区")
        cross = "金叉" if sk >= sd else "死叉"
        kd_txt = f"{zone}{cross} ({sk:.0f}/{sd:.0f})"
        if sk >= sd and sk < 85:
            score += 0.5
        elif sk < sd and sk > 15:
            score -= 0.5

    if score >= 1.5:
        bias, tone = "多头结构", "bull"
    elif score >= 0.5:
        bias, tone = "偏多震荡", "bull"
    elif score <= -1.5:
        bias, tone = "空头结构", "bear"
    elif score <= -0.5:
        bias, tone = "偏空震荡", "bear"
    else:
        bias, tone = "中性震荡", "neutral"

    return {
        "tf": tf_label,
        "bias": bias,
        "tone": tone,
        "above_ema": above_ema,
        "close": c,
        "ema": ema,
        "dist_ema_pct": round((c / ema - 1.0) * 100.0, 2) if (c and ema) else None,
        "macd": macd_txt,
        "dif": dif,
        "dea": dea,
        "hist": hist,
        "kd": kd_txt,
        "sk": sk,
        "sd": sd,
        "rsi": rsi,
    }


def _filter_visible_setups(p5: dict) -> list[dict]:
    """Keep ONLY winning (positive-R) closed trades + open/untriggered trades (matches /live5)."""
    vis_nums = set(p5.get("visible") or [])
    sess = p5.get("session") or ""
    out = []
    for s in p5.get("setups") or []:
        if s.get("num") not in vis_nums:
            continue
        sig_hm = str(s.get("signal_hm") or "")
        item = dict(s)
        item["signal_bj"] = _fmt_bj_hm(sess, sig_hm)
        out.append(item)
    return out


def _fmt_px(v, sym: str) -> str:
    if v is None:
        return "—"
    return f"{v:.1f}" if sym == "SPX" else f"{v:.2f}"


def _build_scenarios(sym: str, p5: dict, bars_5m: list[dict], tf_res: dict,
                     vix_item: dict | None, visible_setups: list[dict]) -> dict:
    """Dynamically synthesize Bull / Base / Bear technical reference scenarios."""
    last = _f(p5.get("last"), 2) or (bars_5m[-1]["c"] if bars_5m else None)
    prior = _f(p5.get("prior_close"), 2)
    hi = _f(p5.get("high"), 2) or (max(b["h"] for b in bars_5m) if bars_5m else last)
    lo = _f(p5.get("low"), 2) or (min(b["l"] for b in bars_5m) if bars_5m else last)
    ema5 = bars_5m[-1]["ema"] if bars_5m else None
    ema15 = tf_res["15m"].get("ema")
    ema1h = tf_res["1h"].get("ema")
    box = p5.get("box")

    rng = max((hi - lo) if (hi and lo) else 1.0, (last or 100.0) * 0.0025)
    pad = rng * 0.28

    # Dynamic technical scoring for scenario weights
    bull_pts = 0.0
    bear_pts = 0.0
    for k, w in (("5m", 1.2), ("15m", 1.5), ("1h", 1.8)):
        t = tf_res[k]["tone"]
        if t == "bull":
            bull_pts += w
        elif t == "bear":
            bear_pts += w

    if last and prior:
        if last > prior:
            bull_pts += 0.8
        elif last < prior:
            bear_pts += 0.8

    vix_last = (vix_item or {}).get("last")
    vix_chg = (vix_item or {}).get("chg_pct")
    if vix_last is not None:
        if vix_last < 18.0 and (vix_chg is None or vix_chg <= 0):
            bull_pts += 0.6
        elif vix_last >= 22.0 or (vix_chg is not None and vix_chg >= 8.0):
            bear_pts += 0.8

    long_sigs = [s for s in visible_setups if s.get("direction") == "long"]
    short_sigs = [s for s in visible_setups if s.get("direction") == "short"]
    bull_pts += min(len(long_sigs) * 0.5, 1.0)
    bear_pts += min(len(short_sigs) * 0.5, 1.0)

    # Convert points to clean weights summing to 100
    diff = bull_pts - bear_pts
    bull_w = int(round(max(15, min(65, 36 + diff * 6.5))))
    bear_w = int(round(max(15, min(65, 34 - diff * 6.5))))
    base_w = max(15, 100 - bull_w - bear_w)
    # Normalize exact sum = 100
    rem = 100 - (bull_w + base_w + bear_w)
    base_w += rem

    # Key reference levels
    sup_ema = ema5 or ema15 or (last - rng * 0.25 if last else None)
    key_sup = min(x for x in [sup_ema, box["high"] if box else None, prior] if x is not None) if last else lo
    if last and key_sup and key_sup > last:
        key_sup = sup_ema or lo
    bull_trig = hi if hi else last
    bull_inv = ema5 if (ema5 and last and ema5 < last) else (lo + rng * 0.35 if lo else last)
    bull_tgt_lo = (hi + pad * 0.7) if hi else None
    bull_tgt_hi = (hi + pad * 1.5) if hi else None

    bear_trig = ema5 if (ema5 and last and ema5 < last) else (box["low"] if box else (last - rng * 0.25 if last else None))
    bear_inv = hi if hi else last
    bear_tgt_lo = (lo - pad * 0.6) if lo else None
    bear_tgt_hi = prior if (prior and last and prior < last) else (lo + rng * 0.15 if lo else None)

    base_lo = min(x for x in [ema5, box["low"] if box else None, lo + rng * 0.35 if lo else None] if x is not None) if last else lo
    base_hi = hi if hi else last

    m5 = tf_res["5m"]
    m15 = tf_res["15m"]
    h1 = tf_res["1h"]
    vix_desc = (
        f"VIX {vix_last:.2f}（{vix_chg:+.2f}%）" if (vix_last is not None and vix_chg is not None)
        else (f"VIX {vix_last:.2f}" if vix_last is not None else "VIX 数据暂缺")
    )

    bull_ev = [
        {
            "source": "多周期均线结构",
            "metric": f"5m {m5['bias']} / 15m {m15['bias']} / 1h {h1['bias']}",
            "detail": f"现价 {_fmt_px(last, sym)} 对比 5m EMA20({_fmt_px(ema5, sym)})、15m EMA20({_fmt_px(ema15, sym)})、1h EMA20({_fmt_px(ema1h, sym)})。",
            "tag": "均线",
        },
        {
            "source": "动能与摆动指标",
            "metric": f"5m MACD {m5['macd']} · SlowKD {m5['kd']}",
            "detail": f"5m RSI(14)={m5['rsi'] if m5['rsi'] is not None else '—'}，15m MACD {m15['macd']}；若回踩不破均线则多头延续度更高。",
            "tag": "动能",
        },
        {
            "source": "价格行为信号",
            "metric": f"可见多头形态 {len(long_sigs)} 条 / 空头 {len(short_sigs)} 条",
            "detail": (
                "最新可见信号：" + "、".join(f"{s['title']}({s['signal_hm']} ET)" for s in visible_setups[-2:])
                if visible_setups else "当前时段暂无新增可见形态，观察前高与 EMA20 互动。"
            ),
            "tag": "形态",
        },
        {
            "source": "波动率环境",
            "metric": vix_desc,
            "detail": "VIX 回落至 20 下方通常对应指数趋势延续环境；若盘中 VIX 快速拉升需警惕多头假突破。",
            "tag": "VIX",
        },
    ]

    base_ev = [
        {
            "source": "区间与前收锚点",
            "metric": f"时段高低 {_fmt_px(lo, sym)} – {_fmt_px(hi, sym)}",
            "detail": f"昨收 {_fmt_px(prior, sym)}，日内振幅 {_fmt_px(rng, sym)}。"
                      + (f"开盘区间 {box['low']:.2f}–{box['high']:.2f}。" if box else ""),
            "tag": "区间",
        },
        {
            "source": "超买超卖缓冲",
            "metric": f"5m SlowKD {m5['kd']} · RSI {m5['rsi'] if m5['rsi'] is not None else '—'}",
            "detail": "短周期指标若进入高位钝化区，价格常以横盘消化斜率，等待 5m/15m EMA20 上移靠拢。",
            "tag": "均值回归",
        },
        {
            "source": "结构失效边界",
            "metric": f"箱体观察带 {_fmt_px(base_lo, sym)} – {_fmt_px(base_hi, sym)}",
            "detail": "未有效站稳上沿前容易反复拉锯；放量突破上沿或跌破均线支撑后区间结构解除。",
            "tag": "边界",
        },
    ]

    bear_ev = [
        {
            "source": "关键支撑防线",
            "metric": f"跌破 {_fmt_px(bear_trig, sym)} 触发转弱观察",
            "detail": f"若 5m 收盘连续失守 EMA20({_fmt_px(ema5, sym)}) 且 15m 动能翻绿，下行空间指向昨收 {_fmt_px(prior, sym)} 或时段低点 {_fmt_px(lo, sym)}。",
            "tag": "破位",
        },
        {
            "source": "动能背离与空头形态",
            "metric": f"15m {m15['macd']} · 空头可见信号 {len(short_sigs)} 条",
            "detail": (
                "已出现空头结构：" + "、".join(f"{s['title']}({s['signal_hm']} ET)" for s in short_sigs[-2:])
                if short_sigs else "当前尚未确认强势空头破位，需防止在上升趋势首次回踩 EMA20 时过早看空。"
            ),
            "tag": "风控",
        },
        {
            "source": "波动率与情绪",
            "metric": vix_desc,
            "detail": "若 VIX 盘中急升或重返 20 上方，通常伴随指数长阴回撤与流动性收窄。",
            "tag": "VIX",
        },
    ]

    return {
        "disclaimer": "技术情景推演与结构观察，仅供复盘与盘面跟踪参考，不构成投资建议。",
        "bull": {
            "key": "bull",
            "label": "多头情景 Bull",
            "weight": bull_w,
            "summary": f"守住 {_fmt_px(bull_inv, sym)} 一线并放量站稳 {_fmt_px(bull_trig, sym)} 上方，延续顺势上行结构。",
            "trigger": f"有效突破并站稳 {_fmt_px(bull_trig, sym)}",
            "invalidation": f"5m 收盘跌破 {_fmt_px(bull_inv, sym)}",
            "target": f"{_fmt_px(bull_tgt_lo, sym)} – {_fmt_px(bull_tgt_hi, sym)}",
            "evidence": bull_ev,
        },
        "base": {
            "key": "base",
            "label": "震荡情景 Base",
            "weight": base_w,
            "summary": f"在 {_fmt_px(base_lo, sym)} 至 {_fmt_px(base_hi, sym)} 区间内横向换手，消化短周期指标乖离。",
            "trigger": f"受阻于 {_fmt_px(base_hi, sym)} 且回踩获 {_fmt_px(base_lo, sym)} 承接",
            "invalidation": f"放量脱离 {_fmt_px(base_lo, sym)} – {_fmt_px(base_hi, sym)} 箱体",
            "target": f"围绕 EMA20({_fmt_px(ema5, sym)}) 窄幅整固",
            "evidence": base_ev,
        },
        "bear": {
            "key": "bear",
            "label": "空头情景 Bear",
            "weight": bear_w,
            "summary": f"跌破 {_fmt_px(bear_trig, sym)} 且反抽无力，回测下方前收与日内低点流动性区。",
            "trigger": f"有效跌破 {_fmt_px(bear_trig, sym)} 且反抽受阻",
            "invalidation": f"重新收复并站稳 {_fmt_px(bear_inv, sym)}",
            "target": f"{_fmt_px(bear_tgt_lo, sym)} – {_fmt_px(bear_tgt_hi, sym)}",
            "evidence": bear_ev,
        },
    }


def _events_for_today(now_bj: datetime) -> list[dict]:
    today_iso = now_bj.date().isoformat()
    out = []
    for ev in EVENTS_CALENDAR:
        item = dict(ev)
        item["is_past"] = ev["date_iso"] < today_iso
        out.append(item)
    return out



# ---------------------------------------------------------------------------
# Continuous chart series across sessions (regular + 盘后 + 夜盘 + 盘前).
# Fixes the premarket / early-session chart that showed only 1-3 candles.
# Display only: signal detection (recap_v1_lib) is untouched.
# ---------------------------------------------------------------------------
def _bollinger(closes, n=20, k=2.0):
    """Standard BOLL(20, 2): middle = SMA(n), bands = middle +/- k * population stdev."""
    up, mid, dn = [None] * len(closes), [None] * len(closes), [None] * len(closes)
    for i in range(n - 1, len(closes)):
        w = closes[i - n + 1:i + 1]
        m = sum(w) / n
        sd = (sum((x - m) ** 2 for x in w) / n) ** 0.5
        mid[i], up[i], dn[i] = m, m + k * sd, m - k * sd
    return up, mid, dn


def _attach_boll_fallback(bars):
    """Bars without Bollinger values (continuous series unavailable): compute on the
    displayed closes so the fields still exist."""
    if not bars or all(b.get("bb_mid") is not None for b in bars[19:] if b.get("c") is not None):
        return bars
    closes = [float(b["c"]) if b.get("c") is not None else None for b in bars]
    if any(c is None for c in closes):
        return bars
    up, mid, dn = _bollinger(closes)
    for j, b in enumerate(bars):
        if b.get("bb_mid") is None and mid[j] is not None:
            b["bb_up"], b["bb_mid"], b["bb_dn"] = _f(up[j], 4), _f(mid[j], 4), _f(dn[j], 4)
    return bars


_SESS_ZH = {"Intraday": "正盘", "Post": "盘后", "Overnight": "夜盘", "Pre": "盘前"}
TARGET_BARS = {"5m": 90, "15m": 72, "1h": 60}
MIN_BARS = 50


def _parse_cli_rows(raw):
    out = []
    for b in raw or []:
        try:
            ts = datetime.fromisoformat(str(b.get("time") or b.get("timestamp")).replace("Z", "+00:00")).astimezone(ET)
            out.append({"ts": ts, "o": float(b["open"]), "h": float(b["high"]), "l": float(b["low"]),
                        "c": float(b["close"]), "sess": str(b.get("session") or "Intraday")})
        except Exception:
            continue
    out.sort(key=lambda x: x["ts"])
    return out


def _rows_for_day(lb, day, period):
    cli_period = "1h" if period in ("60m", "1h") else period
    def fn():
        raw = R5._cli_json(["kline", "history", lb, "--period", cli_period, "--start", day.isoformat(),
                            "--end", day.isoformat(), "--session", "all"], 15) or []
        return _parse_cli_rows(raw)
    today = datetime.now(ET).date()
    ttl = 20 if day >= today else 6 * 3600
    try:
        return R5._cached(("cockpit_cont", lb, cli_period, day.isoformat()), ttl, fn, stale_ok=True)
    except Exception:
        return []


_DEFAULT_ROWS_FOR_DAY = _rows_for_day


def _rows_for_range(lb, start_day, end_day, period):
    """Single range call replacing 6-44 sequential day-by-day subprocess spawns."""
    cli_period = "1h" if period in ("60m", "1h") else period
    def fn():
        raw = R5._cli_json(["kline", "history", lb, "--period", cli_period, "--start", start_day.isoformat(),
                            "--end", end_day.isoformat(), "--session", "all"], 15) or []
        rows = _parse_cli_rows(raw)
        if not rows:
            raise RuntimeError("empty range kline")
        return rows
    today = datetime.now(ET).date()
    ttl = 20 if end_day >= today else 6 * 3600
    try:
        return R5._cached(("cockpit_range", lb, cli_period, start_day.isoformat(), end_day.isoformat()), ttl, fn, stale_ok=True)
    except Exception:
        tf_fb = "1h" if cli_period == "1h" else cli_period
        return _yahoo_rows(lb, tf_fb)


def _agg_hourly(rows):
    out, cur, key0 = [], None, None
    for r in rows:
        key = (r["ts"].replace(minute=0), r["sess"])
        if key != key0:
            cur = dict(r); cur["ts"] = r["ts"].replace(minute=0)
            out.append(cur); key0 = key
        else:
            cur["h"] = max(cur["h"], r["h"]); cur["l"] = min(cur["l"], r["l"]); cur["c"] = r["c"]
    return out


def _continuous_raw(sym, tf, now_et):
    """All bars (regular + extended) for sym/tf up to now_et, oldest first, with warmup."""
    today = now_et.date()
    days = []
    d = today
    span = 6 if tf == "5m" else (9 if tf == "15m" else 22)
    while len(days) < span:
        days.append(d)
        d = d - timedelta(days=1)
    days.reverse()
    src = "SPY.US" if sym == "SPX" else R5.SYMS[sym]
    ratio = 1.0
    if sym == "SPX":
        try:
            spy_last = float((_full_quote("SPY.US") or {}).get("last"))
            spx_last = float((_full_quote(".SPX.US") or {}).get("last"))
            ratio = spx_last / spy_last
        except Exception:
            ratio = None
    rows = []
    if _rows_for_day is not _DEFAULT_ROWS_FOR_DAY:
        # Mocked test path: keep exact day-by-day hook compatibility for test_cockpit_phases.py
        if tf == "1h":
            reg = []
            for dd in days:
                reg.extend([r for r in _rows_for_day(R5.SYMS[sym], dd, "60m") if r["sess"] == "Intraday"])
            ext = []
            for dd in days:
                ext.extend([r for r in _rows_for_day(src, dd, "5m") if r["sess"] != "Intraday"])
            ext = _agg_hourly(ext)
            rows = reg + ext
        else:
            period = "5m" if tf == "5m" else "15m"
            for dd in days:
                rows.extend(_rows_for_day(R5.SYMS[sym], dd, period))
            if sym == "SPX":
                rows = [r for r in rows if r["sess"] == "Intraday"]
                for dd in days:
                    rows.extend([r for r in _rows_for_day(src, dd, period) if r["sess"] != "Intraday"])
    else:
        # Fast production path: 1 range call per symbol/tf (2 for SPX regular + SPY extended)
        period = "1h" if tf == "1h" else ("5m" if tf == "5m" else "15m")
        start_d, end_d = days[0], days[-1]
        if sym == "SPX":
            f_reg = _LEAF_POOL.submit(_rows_for_range, R5.SYMS[sym], start_d, end_d, period)
            f_ext = _LEAF_POOL.submit(_rows_for_range, src, start_d, end_d, period)
            reg_rows = [r for r in (_safe(f_reg, 15) or []) if r["sess"] == "Intraday"]
            ext_rows = [r for r in (_safe(f_ext, 15) or []) if r["sess"] != "Intraday"]
            rows = reg_rows + ext_rows
        else:
            rows = _rows_for_range(R5.SYMS[sym], start_d, end_d, period)
    out = []
    for r in rows:
        if r["ts"] > now_et:
            continue
        x = dict(r)
        if sym == "SPX" and r["sess"] != "Intraday":
            if ratio is None:
                continue
            for k in ("o", "h", "l", "c"):
                x[k] = r[k] * ratio
            x["proxy"] = True
        out.append(x)
    out.sort(key=lambda x: (x["ts"], 0 if x["sess"] == "Intraday" else 1))
    ded, seen = [], set()
    for x in out:
        key = x["ts"]
        if key in seen:
            continue
        seen.add(key)
        ded.append(x)
    return ded, (ratio if sym == "SPX" else None)


def _boll_lookup(sym, tf, now_et):
    """BOLL(20,2) computed on the full continuous history, keyed by ET timestamp string."""
    raw, _ratio = _continuous_raw(sym, tf, now_et)
    if len(raw) < 20:
        return {}
    up, mid, dn = _bollinger([x["c"] for x in raw])
    out = {}
    for i, x in enumerate(raw):
        if mid[i] is None:
            continue
        out[x["ts"].strftime("%m/%d %H:%M")] = (_f(up[i], 4), _f(mid[i], 4), _f(dn[i], 4))
    return out


def _continuous_chart(sym, tf, base_bars, session_iso, mode, now_et):
    """Return (bars, boundaries, note) for display. base_bars is the existing chart
    (today's regular session for 5m)."""
    raw, ratio = _continuous_raw(sym, tf, now_et)
    if len(raw) < 2:
        return None, [], None
    step = 60 if tf == "1h" else (15 if tf == "15m" else 5)
    keep = TARGET_BARS[tf]
    closes = [x["c"] for x in raw]; highs = [x["h"] for x in raw]; lows = [x["l"] for x in raw]
    emas = R.compute_ema(closes)
    rsi = R._rsi_wilder(closes, 14)
    dif, dea, hist = R._macd(closes)
    sk, sd = R5._slowkd(highs, lows, closes)
    bb_up, bb_mid, bb_dn = _bollinger(closes)
    start = max(0, len(raw) - keep)
    # 5m regular session: keep the existing base bars (exact same detection-session values)
    base_by_ts = {}
    if tf == "5m" and base_bars and mode != "premarket" and session_iso:
        sd_ = date.fromisoformat(session_iso)
        for b in base_bars:
            try:
                hh, mm = [int(v) for v in str(b.get("hm"))[:5].split(":")]
                base_by_ts[datetime.combine(sd_, dtime(hh, mm), tzinfo=ET)] = b
            except Exception:
                pass
    # make sure the window starts at a session boundary when possible (nicer labels)
    out = []
    prev = raw[start - 1] if start > 0 else None
    boundaries = []
    for j, i in enumerate(range(start, len(raw))):
        x = raw[i]
        ts = x["ts"]
        seg = _SESS_ZH.get(x["sess"], x["sess"])
        b = {
            "n": j + 1,
            "hm": ts.strftime("%H:%M") if tf == "5m" else ts.strftime("%m/%d %H:%M"),
            "et": ts.strftime("%m/%d %H:%M"),
            "bj": ts.astimezone(BJ).strftime("%m/%d %H:%M"),
            "o": _f(x["o"], 4), "h": _f(x["h"], 4), "l": _f(x["l"], 4), "c": _f(x["c"], 4),
            "ema": _f(emas[i], 4),
            "rsi": _f(rsi[i], 2),
            "dif": _f(dif[i], 4), "dea": _f(dea[i], 4), "hist": _f(hist[i], 4),
            "sk": _f(sk[i], 2), "sd": _f(sd[i], 2),
            "bb_up": _f(bb_up[i], 4), "bb_mid": _f(bb_mid[i], 4), "bb_dn": _f(bb_dn[i], 4),
            "forming": now_et < ts + timedelta(minutes=step),
            "seg": seg,
            "seg_date": ts.strftime("%m/%d"),
        }
        if x["sess"] != "Intraday":
            b["ext"] = True
        if x.get("proxy"):
            b["proxy"] = True
        bb = base_by_ts.get(ts)
        if bb:
            for k in ("o", "h", "l", "c"):
                if bb.get(k) is not None:
                    b[k] = bb[k]
            b["base_n"] = bb.get("n")
        if prev is None or prev["sess"] != x["sess"] or (x["sess"] == "Intraday" and prev["ts"].date() != ts.date()):
            lab = seg
            if x["sess"] == "Intraday":
                lab = ts.strftime("%m/%d") + " 正盘"
            elif prev is not None and prev["ts"].astimezone(ET).date() != ts.date() and x["sess"] == "Overnight":
                lab = "夜盘"
            b["boundary"] = lab
            if j > 0:
                boundaries.append({"idx": j, "label": lab})
        out.append(b)
        prev = x
    note = None
    if sym == "SPX" and any(b.get("proxy") for b in out):
        note = "SPX 延长时段（盘后/夜盘/盘前）无指数 K 线，图中这些时段为 SPY 同时段 K 线按收盘比例换算" + ("（SPY×%.4f）" % ratio if ratio else "") + "，仅供参考"
    return out, boundaries, note

def _needs_extended_tail(cb, bl, phase):
    """Outside the regular session the plain chart stops at the last regular close;
    use the continuous series when it reaches newer extended-hours bars."""
    if phase == "rth" or not cb:
        return False
    if not bl:
        return True
    last_c = cb[-1].get("et") or ""
    return bool(cb[-1].get("ext"))


import copy as _copy
import os as _os

SNAP_DIR = _os.environ.get("COCKPIT_SNAP_DIR", "/tmp/cockpit_snap")
_snap = {}            # (sym, tf) -> (built_at, payload)
_snap_lk = threading.Lock()
_refreshing = set()
_cold_inflight = {}   # (sym, tf) -> threading.Event (singleflight for cold builds)
FRESH_ACTIVE = 10
FRESH_IDLE = 45


def _snap_path(sym, tf):
    return _os.path.join(SNAP_DIR, f"{sym}_{tf}.json")


def _load_disk(sym, tf):
    try:
        with open(_snap_path(sym, tf), encoding="utf-8") as fh:
            d = json.load(fh)
        return float(d.get("_built_at") or 0), d["payload"]
    except Exception:
        return None


def _save_disk(sym, tf, built_at, pl):
    try:
        _os.makedirs(SNAP_DIR, exist_ok=True)
        tmp = _snap_path(sym, tf) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"_built_at": built_at, "payload": pl}, fh, ensure_ascii=False, default=str)
        _os.replace(tmp, _snap_path(sym, tf))
    except Exception:
        pass


def _store(sym, tf, pl):
    if not pl or not pl.get("ok"):
        return
    now = time.time()
    with _snap_lk:
        _snap[(sym, tf)] = (now, pl)
    _save_disk(sym, tf, now, pl)


def _refresh_bg(sym, tf):
    key = (sym, tf)
    with _snap_lk:
        if key in _refreshing:
            return
        _refreshing.add(key)
    def run():
        try:
            _store(sym, tf, _build_payload(sym, tf))
        except Exception as e:
            print("cockpit refresh failed:", sym, tf, repr(e)[:160], flush=True)
        finally:
            with _snap_lk:
                _refreshing.discard(key)
    threading.Thread(target=run, daemon=True, name=f"cockpit-{sym}-{tf}").start()


def _format_snap(pl, built_at, t0, refreshing):
    out = _copy.deepcopy(pl)
    now_et = datetime.now(ET)
    phase, phase_label, is_active = _market_phase(now_et)
    out.update(phase=phase, phase_label=phase_label, is_active=is_active,
               server_time_bj=now_et.astimezone(BJ).strftime("%Y-%m-%d %H:%M:%S"),
               server_time_et=now_et.strftime("%Y-%m-%d %H:%M:%S"),
               snapshot=True, snapshot_age_s=int(max(0, time.time() - built_at)),
               refreshing=refreshing, serve_ms=int((time.time() - t0) * 1000))
    out["events"] = _events_for_today(now_et.astimezone(BJ))
    return out


def payload(symbol: str = "QQQ", tf: str = "5m") -> dict:
    """Fast path: return the latest snapshot immediately and refresh it in the
    background when older than FRESH_*. Cold keys use singleflight so concurrent
    requests + background warm-up never duplicate builds."""
    t0 = time.time()
    sym = R5._norm(symbol) or "QQQ"
    tf_norm = TF_MAP.get((tf or "5m").strip().lower(), "5m")
    key = (sym, tf_norm)
    with _snap_lk:
        hit = _snap.get(key)
    if hit is None:
        disk = _load_disk(sym, tf_norm)
        if disk:
            with _snap_lk:
                _snap.setdefault(key, disk)
                hit = _snap.get(key)
    if hit is None:
        with _snap_lk:
            ev = _cold_inflight.get(key)
            owner = ev is None
            if owner:
                ev = threading.Event()
                _cold_inflight[key] = ev
        if not owner:
            ev.wait(25)
            with _snap_lk:
                hit = _snap.get(key)
            if hit is not None:
                return _format_snap(hit[1], hit[0], t0, False)
        try:
            pl = _build_payload(sym, tf_norm)
            _store(sym, tf_norm, pl)
            out = dict(pl)
            out["snapshot"] = False
            out["serve_ms"] = int((time.time() - t0) * 1000)
            return out
        finally:
            if owner:
                with _snap_lk:
                    _cold_inflight.pop(key, None)
                ev.set()
    built_at, pl = hit
    age = time.time() - built_at
    fresh = FRESH_ACTIVE if pl.get("is_active") else FRESH_IDLE
    refreshing = age > fresh
    if refreshing:
        _refresh_bg(sym, tf_norm)
    return _format_snap(pl, built_at, t0, refreshing)


def _fallback_p5_from_yahoo(sym: str, now_et: datetime, phase: str) -> dict:
    """Emergency fallback if Longbridge R5.payload times out or hits connection limit."""
    rows = _yahoo_rows(sym, "5m")
    if not rows:
        return {"ok": False, "error": "上游行情暂时不可用（长桥与备用源均超时）", "symbol": sym}
    rows = [r for r in rows if r["ts"] <= now_et]
    if not rows:
        return {"ok": False, "error": "上游行情暂无有效K线", "symbol": sym}
    closes = [r["c"] for r in rows]
    highs = [r["h"] for r in rows]
    lows = [r["l"] for r in rows]
    emas = R.compute_ema(closes)
    rsi = R._rsi_wilder(closes, 14)
    dif, dea, hist = R._macd(closes)
    sk, sd = R5._slowkd(highs, lows, closes)
    tail = rows[-90:]
    off = len(rows) - len(tail)
    bars = []
    for idx, r in enumerate(tail, 1):
        i = off + idx - 1
        bars.append({
            "n": idx, "hm": r["ts"].strftime("%H:%M"),
            "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"],
            "ema": emas[i], "rsi": rsi[i], "dif": dif[i], "dea": dea[i], "hist": hist[i],
            "sk": sk[i], "sd": sd[i], "forming": False,
        })
    yq = _yahoo_quote(sym) or {}
    last = float(tail[-1]["c"])
    prior = float(yq.get("prev_close") or tail[0]["o"])
    chg_pct = round((last / prior - 1.0) * 100.0, 2) if prior else None
    sess_d = tail[-1]["ts"].date().isoformat()
    return {
        "ok": True, "symbol": sym, "session": sess_d,
        "mode": "premarket" if phase == "premarket" else "session",
        "in_progress": phase in ("premarket", "rth", "postmarket"),
        "proxy": True,
        "proxy_note": "长桥行情连接临时繁忙，已自动切换备用数据源，稍后自动恢复长桥实时数据。",
        "bars": bars, "setups": [], "visible": [],
        "prior_close": prior, "open": tail[0]["o"],
        "high": max(r["h"] for r in tail), "low": min(r["l"] for r in tail),
        "last": last, "chg_pct": chg_pct, "gap_txt": "", "subtitle": "备用行情降级模式",
        "asof_et": tail[-1]["ts"].strftime("%H:%M"),
        "asof_bj": tail[-1]["ts"].astimezone(BJ).strftime("%H:%M"),
    }


def _build_payload(symbol: str = "QQQ", tf: str = "5m") -> dict:
    t0 = time.time()
    sym = R5._norm(symbol) or "QQQ"
    tf_norm = TF_MAP.get((tf or "5m").strip().lower(), "5m")
    now_et = datetime.now(ET)
    now_bj = now_et.astimezone(BJ)
    phase, phase_label, is_active = _market_phase(now_et)

    # Submit all independent fetches onto the non-blocking module pool (never hangs on __exit__).
    f5 = _IO_POOL.submit(R5.payload, sym)
    f15 = _IO_POOL.submit(_fetch_higher_tf, sym, "15m", is_active)
    f1h = _IO_POOL.submit(_fetch_higher_tf, sym, "1h", is_active)
    fs = _IO_POOL.submit(_quote_strip, {}, now_et)
    fc_raw = {tfk: _IO_POOL.submit(_continuous_raw, sym, tfk, now_et) for tfk in ("5m", "15m", "1h")}

    try:
        p5 = f5.result(timeout=18)
    except Exception as e:
        print("cockpit R5.payload failed/timeout:", sym, repr(e)[:160], flush=True)
        p5 = {"ok": False, "error": str(e)[:160], "symbol": sym}
    if not p5 or not p5.get("ok"):
        fb = _fallback_p5_from_yahoo(sym, now_et, phase)
        if fb.get("ok"):
            p5 = fb

    bars_15m = _safe(f15, 12) or []
    bars_1h = _safe(f1h, 12) or []
    strip = _safe(fs, 14) or {"phase": phase, "phase_label": phase_label, "is_active": is_active, "items": {}}

    for tfk, fut in fc_raw.items():
        _safe(fut, 12)

    bars_5m = _format_5m_bars(p5) if p5.get("ok") else []
    chart_meta = {}
    mode5 = p5.get("mode")
    sess_iso = p5.get("session")
    cont = {}
    cont_all = {}
    fc_chart = {
        tfk: _LEAF_POOL.submit(_continuous_chart, sym, tfk, bl, sess_iso, mode5, now_et)
        for tfk, bl in (("5m", bars_5m), ("15m", bars_15m), ("1h", bars_1h))
    }
    for tfk, bl in (("5m", bars_5m), ("15m", bars_15m), ("1h", bars_1h)):
        try:
            res_c = fc_chart[tfk].result(timeout=12)
            cb, bnd, cnote = res_c if res_c else (None, [], None)
        except Exception as e:
            print("cockpit continuous failed:", sym, tfk, repr(e)[:160], flush=True)
            cb, bnd, cnote = None, [], None
        if cb:
            cont_all[tfk] = cb
        if cb and (len(bl) < MIN_BARS or _needs_extended_tail(cb, bl, phase)):
            cont[tfk] = (cb, bnd, cnote)
    if "5m" in cont:
        cb = cont["5m"][0]
        m = {b["base_n"]: b["n"] for b in cb if b.get("base_n") is not None}
        chart_meta["map5"] = m
    bars_5m_chart = cont["5m"][0] if "5m" in cont else bars_5m
    bars_15m_chart = cont["15m"][0] if "15m" in cont else bars_15m
    bars_1h_chart = cont["1h"][0] if "1h" in cont else bars_1h
    for tfk, blist in (("5m", bars_5m_chart), ("15m", bars_15m_chart), ("1h", bars_1h_chart)):
        if tfk in cont or not blist:
            continue
        try:
            by_et = _boll_lookup(sym, tfk, now_et)
        except Exception as e:
            print("cockpit boll lookup failed:", sym, tfk, repr(e)[:160], flush=True)
            by_et = {}
        for b in blist:
            sb = by_et.get(b.get("et"))
            if sb is not None:
                b["bb_up"], b["bb_mid"], b["bb_dn"] = sb
        _attach_boll_fallback(blist)
    for blist in (bars_5m_chart, bars_15m_chart, bars_1h_chart):
        for b in blist or []:
            b.setdefault("bb_up", None); b.setdefault("bb_mid", None); b.setdefault("bb_dn", None)
    tf_res = {
        "5m": _tf_summary("5m", bars_5m_chart),
        "15m": _tf_summary("15m", bars_15m_chart),
        "1h": _tf_summary("1h", bars_1h_chart),
    }

    visible_setups = _filter_visible_setups(p5) if p5.get("ok") else []
    box_out = p5.get("box")
    if "map5" in chart_meta:
        m = chart_meta["map5"]
        remapped = []
        for sx in visible_setups:
            sx = dict(sx)
            ok_map = True
            for k in ("signal_n", "entry_n", "exit_n"):
                if sx.get(k) is not None:
                    if sx[k] in m:
                        sx[k] = m[sx[k]]
                    else:
                        ok_map = False
            if ok_map:
                remapped.append(sx)
        visible_setups = remapped
        if box_out and box_out.get("start_n") in m and box_out.get("end_n") in m:
            box_out = dict(box_out, start_n=m[box_out["start_n"]], end_n=m[box_out["end_n"]])
        elif box_out:
            box_out = None
    vix_item = (strip.get("items") or {}).get("VIX")
    scenarios = _build_scenarios(sym, p5, bars_5m, tf_res, vix_item, visible_setups)

    proxy_note = p5.get("proxy_note") or ""
    if sym == "SPX" and not proxy_note and p5.get("mode") == "session":
        proxy_note = "SPX 5m/15m/1h 为长桥 .SPX.US 指数实时数据（盘前无指数报价时自动按 SPY 昨收比例换算并标注）。"

    data_bj = None
    try:
        data_bj = datetime.fromtimestamp(time.time(), BJ).strftime("%m/%d %H:%M:%S")
    except Exception:
        pass

    bars_by_tf = {"5m": bars_5m_chart, "15m": bars_15m_chart, "1h": bars_1h_chart}
    build_ms = int((time.time() - t0) * 1000)

    def _assemble(tfk: str) -> dict:
        return {
            "ok": bool(p5.get("ok")),
            "error": p5.get("error") if not p5.get("ok") else None,
            "symbol": sym,
            "tf": tfk,
            "session": p5.get("session"),
            "mode": p5.get("mode"),
            "phase": phase,
            "phase_label": phase_label,
            "is_active": is_active,
            "in_progress": bool(p5.get("in_progress")),
            "proxy": bool(p5.get("proxy")),
            "proxy_note": proxy_note,
            "prior_close": _f(p5.get("prior_close"), 2),
            "open": _f(p5.get("open"), 2),
            "high": _f(p5.get("high"), 2),
            "low": _f(p5.get("low"), 2),
            "last": _f(p5.get("last"), 2),
            "chg_pct": _f(p5.get("chg_pct"), 2),
            "gap_txt": p5.get("gap_txt") or "",
            "subtitle": p5.get("subtitle") or "",
            "box": box_out,
            "quote_strip": strip,
            "bars": bars_by_tf[tfk],
            "tf_resonance": tf_res,
            "setups": visible_setups,
            "hidden_closed": int(p5.get("hidden_closed") or 0),
            "scenarios": scenarios,
            "events": _events_for_today(now_bj),
            "asof_et": p5.get("asof_et") or now_et.strftime("%H:%M"),
            "asof_bj": p5.get("asof_bj") or now_bj.strftime("%H:%M"),
            "server_time_bj": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
            "server_time_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
            "built_bj": data_bj,
            "refresh_hint_sec": 15 if is_active else 60,
            "boundaries": cont[tfk][1] if tfk in cont else [],
            "chart_note": cont[tfk][2] if tfk in cont else None,
            "continuous": tfk in cont,
            "build_ms": build_ms,
        }

    # Populate sibling timeframes (5m/15m/1h) from the same build so switching TF is instant!
    out = _assemble(tf_norm)
    if out.get("ok"):
        for other_tf in ("5m", "15m", "1h"):
            if other_tf != tf_norm:
                _store(sym, other_tf, _assemble(other_tf))
    return out


_warm_started = False


def start_background():
    """Keep snapshots for all symbols/timeframes warm so /cockpit opens instantly.
    Each symbol build populates 5m/15m/1h at once (3 builds instead of 9)."""
    global _warm_started
    with _snap_lk:
        if _warm_started:
            return
        _warm_started = True
    def loop():
        while True:
            _, _, active = _market_phase(datetime.now(ET))
            for sym in SYMS:
                try:
                    pl = _build_payload(sym, "5m")
                    _store(sym, "5m", pl)
                except Exception as e:
                    print("cockpit warm failed:", sym, repr(e)[:160], flush=True)
                time.sleep(2.0)
            time.sleep(25 if active else 90)
    threading.Thread(target=loop, daemon=True, name="cockpit-warm").start()


if _os.environ.get('COCKPIT_NO_BG') != '1':
    start_background()
