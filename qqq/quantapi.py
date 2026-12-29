"""Real-time QQQ / SPY / SPX quantitative options dashboard API (/api/quant).

Reuses the repository's existing Longbridge / strategyapi / cockpitapi / vollive
helpers with singleflight TTL caching, bounded concurrency, and graceful
per-panel fallbacks so requests never time out or exceed Longbridge's
connection limit. Read-only market data only; no strategy hints or advice.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.parse as _urlparse
import urllib.request as _urlreq
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import cockpitapi as CK
import echoapi as E
import recap5api as R5
import strategyapi as ST
import us_market_calendar as _mcal

ET = ZoneInfo("America/New_York")
BJ = timezone(timedelta(hours=8))
D = os.path.dirname(os.path.abspath(__file__))

SYMS = ("QQQ", "SPY", "SPX")
LB_MAP = {"QQQ": "QQQ.US", "SPY": "SPY.US", "SPX": ".SPX.US", "VIX": ".VIX.US"}
YF_MAP = {"QQQ": "QQQ", "SPY": "SPY", "SPX": "^GSPC", "VIX": "^VIX",
          "QQQ.US": "QQQ", "SPY.US": "SPY", ".SPX.US": "^GSPC", ".VIX.US": "^VIX"}
VALID_TFS = ("1m", "5m", "15m", "30m", "1h", "1D")

RADAR_INDICES = ("QQQ", "SPY", "SPX", "VIX")
RADAR_STOCKS = ("NVDA", "AAPL", "TSLA", "MSFT", "AMZN", "META", "AMD", "MU", "SNDK", "COHR")

# Singleflight TTL cache (never stampedes Longbridge)
_CACHE: dict = {}
_INFLIGHT: dict = {}
_CACHE_LK = threading.Lock()
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="quant")


def _cached(key, ttl: float, fn, stale_ok: bool = True):
    now = time.time()
    with _CACHE_LK:
        ent = _CACHE.get(key)
        if ent and now - ent[0] < ttl:
            return ent[1]
        ev = _INFLIGHT.get(key)
        if ev is None:
            ev = threading.Event()
            _INFLIGHT[key] = ev
            owner = True
        else:
            owner = False
    if not owner:
        ev.wait(timeout=20)
        with _CACHE_LK:
            ent = _CACHE.get(key)
            if ent:
                return ent[1]
    try:
        val = fn()
        with _CACHE_LK:
            _CACHE[key] = (time.time(), val)
        return val
    except Exception:
        if stale_ok:
            with _CACHE_LK:
                ent = _CACHE.get(key)
                if ent is not None:
                    return ent[1]
        raise
    finally:
        if owner:
            with _CACHE_LK:
                _INFLIGHT.pop(key, None)
            ev.set()


def _rth_now(now_et: datetime | None = None) -> bool:
    return ST._rth_now()


def _ttl(fast: float, slow: float) -> float:
    return fast if _rth_now() else slow


def _f(v, digits: int | None = 2):
    if v is None:
        return None
    try:
        x = float(v)
        if math.isnan(x) or math.isinf(x):
            return None
        return round(x, digits) if digits is not None else x
    except (TypeError, ValueError):
        return None


def _norm_sym(sym: str | None) -> str:
    s = (sym or "QQQ").strip().upper().replace(".US", "").lstrip(".")
    return s if s in SYMS else "QQQ"


def _norm_tf(tf: str | None) -> str:
    raw = (tf or "5m").strip()
    if raw.upper() == "1D":
        return "1D"
    low = raw.lower()
    if low in ("1m", "5m", "15m", "30m", "1h"):
        return low
    if low in ("60m", "hour"):
        return "1h"
    if low in ("d", "day", "1day"):
        return "1D"
    return "5m"


# ── Quotes ──────────────────────────────────────────────────────────────────

def _format_quote(sym: str, raw: dict | None, phase: str, spy_ext_ratio: float | None = None) -> dict:
    if not raw or raw.get("last") is None:
        return {
            "symbol": sym, "last": None, "prev_close": None,
            "change": None, "change_pct": None, "session_label": "--",
            "timestamp_et": "", "source": "unavailable", "is_proxy": False,
        }
    reg_last = _f(raw.get("last"), 4)
    prev_close = _f(raw.get("prev_close"), 4)
    last = reg_last
    base = prev_close
    sess_label = "常规时段"
    ts_iso = raw.get("timestamp") or ""
    is_proxy = False

    ext_px, ext_lab, ext_dt = CK._extract_ext_quote(raw, phase)
    if ext_px is not None and phase != "rth" and sym != "VIX":
        last = _f(ext_px, 4)
        base = reg_last or prev_close
        sess_label = ext_lab or "盘外"
        if ext_dt is not None:
            ts_iso = ext_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif sym == "SPX" and phase != "rth" and spy_ext_ratio is not None and reg_last:
        last = round(reg_last * spy_ext_ratio, 2)
        base = reg_last
        sess_label = "盘外(SPY换算)"
        is_proxy = True

    chg = (last - base) if (last is not None and base not in (None, 0)) else None
    chg_pct = (chg / base * 100.0) if (chg is not None and base) else None

    ts_et = ""
    if ts_iso:
        try:
            dt = datetime.fromisoformat(str(ts_iso).replace("Z", "+00:00")).astimezone(ET)
            ts_et = dt.strftime("%m-%d %H:%M")
        except Exception:
            ts_et = ""

    return {
        "symbol": sym,
        "last": _f(last, 2),
        "prev_close": _f(base, 2),
        "reg_last": _f(reg_last, 2),
        "open": _f(raw.get("open"), 2),
        "high": _f(raw.get("high"), 2),
        "low": _f(raw.get("low"), 2),
        "change": _f(chg, 2),
        "change_pct": _f(chg_pct, 2),
        "session_label": sess_label,
        "timestamp_et": ts_et,
        "source": raw.get("source") or "Longbridge",
        "is_proxy": is_proxy,
    }


def _fetch_core_quotes(now_et: datetime) -> dict:
    phase, _, _ = CK._market_phase(now_et)

    def _run():
        raw = CK._batch_quotes(LB_MAP)
        spy_raw = raw.get("SPY")
        spy_ext_ratio = None
        if phase != "rth" and spy_raw and spy_raw.get("last"):
            ext_px, _, _ = CK._extract_ext_quote(spy_raw, phase)
            if ext_px is not None:
                try:
                    spy_ext_ratio = float(ext_px) / float(spy_raw["last"])
                except Exception:
                    spy_ext_ratio = None
        return {
            s: _format_quote(s, raw.get(s), phase, spy_ext_ratio if s == "SPX" else None)
            for s in ("QQQ", "SPY", "SPX", "VIX")
        }

    return _cached(("quant_quotes", phase), _ttl(8, 30), _run, stale_ok=True)


# ── K-line + Volume + MA5/MA10/MA20 ─────────────────────────────────────────

def _sma(vals: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        out.append(round(s / n, 3) if i >= n - 1 else None)
    return out


def _yahoo_kline(sym: str, tf: str) -> list[dict]:
    ysym = YF_MAP.get(sym, sym)
    iv_map = {
        "1m": ("1m", "2d"),
        "5m": ("5m", "5d"),
        "15m": ("15m", "10d"),
        "30m": ("30m", "15d"),
        "1h": ("60m", "1mo"),
        "1D": ("1d", "1y"),
    }
    iv, rng = iv_map.get(tf, ("5m", "5d"))
    inc_pre = "false" if tf == "1D" else "true"
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{_urlparse.quote(ysym)}"
        f"?interval={iv}&range={rng}&includePrePost={inc_pre}"
    )
    req = _urlreq.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with _urlreq.urlopen(req, timeout=6.0) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    res = ((data.get("chart") or {}).get("result") or [None])[0]
    if not res:
        return []
    ts_list = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []
    out = []
    for i, ts in enumerate(ts_list):
        try:
            o, h, l, c = opens[i], highs[i], lows[i], closes[i]
            if None in (o, h, l, c):
                continue
            v = vols[i] if i < len(vols) and vols[i] is not None else 0
            dt_et = datetime.fromtimestamp(float(ts), timezone.utc).astimezone(ET)
            out.append({
                "t": int(ts),
                "o": round(float(o), 3),
                "h": round(float(h), 3),
                "l": round(float(l), 3),
                "c": round(float(c), 3),
                "v": int(float(v or 0)),
                "sess": "Intraday" if tf == "1D" else CK._et_session_of(dt_et),
            })
        except Exception:
            continue
    return out


def _lb_kline(sym: str, tf: str) -> list[dict]:
    lb = LB_MAP[sym]
    period_map = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1h", "1D": "day"}
    count_map = {"1m": 240, "5m": 220, "15m": 200, "30m": 180, "1h": 180, "1D": 180}
    period = period_map[tf]
    count = count_map[tf]
    # Request more history in the same call for ETFs, whose recent candles are
    # mostly extended-hours bars. Only the latest 180 remain in the main chart.
    expanded = {"1m": 1000, "5m": 1000, "15m": 600, "30m": 450, "1h": 400}
    requested = expanded.get(tf, count) if sym in ("QQQ", "SPY") else count

    def _args(n):
        a = ["kline", lb, "--period", period, "--count", str(n)]
        if tf != "1D":
            a += ["--session", "all"]
        return a

    try:
        raw = R5._cli_json(_args(requested), 10) or []
    except Exception:
        if requested == count:
            raise
        raw = []
    if not raw and requested != count:
        raw = R5._cli_json(_args(count), 10) or []
    out = []
    for b in raw:
        try:
            ts_s = str(b.get("time") or b.get("timestamp") or "")
            dt = datetime.fromisoformat(ts_s.replace("Z", "+00:00"))
            out.append({
                "t": int(dt.timestamp()),
                "o": round(float(b["open"]), 3),
                "h": round(float(b["high"]), 3),
                "l": round(float(b["low"]), 3),
                "c": round(float(b["close"]), 3),
                "v": int(float(b.get("volume") or 0)),
                "sess": str(b.get("session") or "Intraday"),
            })
        except Exception:
            continue
    out.sort(key=lambda x: x["t"])
    return out


def _fetch_kline(sym: str, tf: str) -> dict:
    def _run():
        bars = []
        source = "Longbridge"
        note = None
        try:
            bars = _lb_kline(sym, tf)
        except Exception:
            bars = []
        if len(bars) < 10:
            try:
                ybars = _yahoo_kline(sym, tf)
                if len(ybars) > len(bars):
                    bars = ybars
                    source = "Yahoo Finance"
                    if sym == "SPX":
                        note = "SPX K线使用 Yahoo Finance (^GSPC) 备源"
            except Exception:
                pass
        # Deduplicate by timestamp (Lightweight Charts requires strictly ascending times)
        dedup = {}
        for b in bars:
            dedup[b["t"]] = b
        ordered = [dedup[k] for k in sorted(dedup)]
        import squeeze
        # Preserve the original moving-average window of the main chart.
        original_count = {"1m": 240, "5m": 220, "15m": 200, "30m": 180, "1h": 180, "1D": 180}.get(tf, 180)
        offset = max(0, len(ordered) - original_count) if source == "Longbridge" and sym in ("QQQ", "SPY") else 0
        closes = [b["c"] for b in ordered[offset:]]
        ma5 = [None] * offset + _sma(closes, 5)
        ma10 = [None] * offset + _sma(closes, 10)
        ma20 = [None] * offset + _sma(closes, 20)
        for i, b in enumerate(ordered):
            b["ma5"] = ma5[i]
            b["ma10"] = ma10[i]
            b["ma20"] = ma20[i]
        # Keep most recent 180 bars for crisp rendering while MAs were computed on full history
        view = ordered[-180:]
        history = [dict((k, b[k]) for k in ("t", "o", "h", "l", "c", "sess")) for b in ordered]
        return {"source": source, "tf": tf, "bars": view, "count": len(view), "note": note,
                "_squeeze_history": history, "_fetched_at": int(time.time())}

    key = ("quant_kline", sym, tf)
    result = _cached(key, _ttl(12, 60), _run, stale_ok=True)
    return result


# ── Options Chain: GEX, Call/Put Wall, Zero Gamma, Unusual Flow, IV Smile ──

def _compute_walls(by: dict, spot: float) -> tuple[float | None, int, float | None, int]:
    """Compute Call Wall (highest Call OI at/above spot) and Put Wall (highest Put OI at/below spot)."""
    if not by:
        return None, 0, None, 0
    above = [(v["oi_c"], k) for k, v in by.items() if k >= spot and v.get("oi_c", 0) > 0]
    below = [(v["oi_p"], k) for k, v in by.items() if k <= spot and v.get("oi_p", 0) > 0]
    if not above:
        above = [(v["oi_c"], k) for k, v in by.items() if v.get("oi_c", 0) > 0]
    if not below:
        below = [(v["oi_p"], k) for k, v in by.items() if v.get("oi_p", 0) > 0]
    cw, cw_oi = (max(above)[1], int(max(above)[0])) if above else (None, 0)
    pw, pw_oi = (max(below)[1], int(max(below)[0])) if below else (None, 0)
    return _f(cw, 2), cw_oi, _f(pw, 2), pw_oi


def _build_unusual_flow(rows: list[dict], expiry: str, scale: float = 1.0) -> dict:
    today_et = datetime.now(ET).date()
    try:
        dte = max((datetime.fromisoformat(expiry[:10]).date() - today_et).days, 0)
    except Exception:
        dte = None

    total_c_vol = 0
    total_p_vol = 0
    total_c_oi = 0
    total_p_oi = 0
    items = []
    seen_cons = set()

    for x in rows or []:
        try:
            raw_k = float(x["strike_price"])
            cp = (x.get("direction") or "C")[0].upper()
            vol = int(float(x.get("volume") or 0))
            oi = int(float(x.get("open_interest") or 0))
            iv = _f(x.get("implied_volatility"), 4)
            last = _f(ST._mid_px(x), 2)
        except (TypeError, ValueError, KeyError):
            continue
        ckey = (expiry, round(raw_k, 4), cp)
        if ckey in seen_cons:
            continue
        seen_cons.add(ckey)
        if cp == "C":
            total_c_vol += vol
            total_c_oi += oi
        else:
            total_p_vol += vol
            total_p_oi += oi

        vol_oi = round(vol / oi, 2) if (oi > 0 and vol > 0) else None
        notional = round(vol * (last or 0.0) * 100.0, 0) if (vol > 0 and last) else 0.0
        items.append({
            "strike": round(raw_k * scale, 2),
            "raw_strike": round(raw_k, 2),
            "expiry": expiry,
            "dte": dte,
            "cp": cp,
            "last": last,
            "volume": vol,
            "oi": oi,
            "vol_oi": vol_oi,
            "iv": iv,
            "notional": notional,
        })

    has_vol = any(it["volume"] > 0 for it in items)
    if has_vol:
        active = [it for it in items if it["volume"] > 0]
        active.sort(key=lambda r: (r["volume"], r["notional"]), reverse=True)
        basis = "volume"
    else:
        active = [it for it in items if it["oi"] > 0]
        active.sort(key=lambda r: r["oi"], reverse=True)
        basis = "open_interest"

    pc_vol = round(total_p_vol / total_c_vol, 2) if total_c_vol > 0 else None
    pc_oi = round(total_p_oi / total_c_oi, 2) if total_c_oi > 0 else None

    return {
        "label": "基于实时期权链 · 按成交量/Vol-OI 排序" if has_vol else "盘前/休市期权链 · 按未平仓量(OI)排序",
        "basis": basis,
        "total_call_vol": total_c_vol,
        "total_put_vol": total_p_vol,
        "total_call_oi": total_c_oi,
        "total_put_oi": total_p_oi,
        "pc_vol_ratio": pc_vol,
        "pc_oi_ratio": pc_oi,
        "n_contracts": len(items),
        "rows": active[:50],
    }


def _build_gex_heatmap(by: dict, spot: float, max_strikes: int = 38) -> dict:
    if not by:
        return {"bars": [], "max_abs_oi": 0.0, "max_abs_vol": 0.0, "max_abs_dex": 0.0}
    ks = sorted(by.keys())
    # Pick strikes centered around spot (up to max_strikes)
    if len(ks) > max_strikes:
        idx = min(range(len(ks)), key=lambda i: abs(ks[i] - spot))
        half = max_strikes // 2
        lo = max(0, idx - half)
        hi = min(len(ks), lo + max_strikes)
        lo = max(0, hi - max_strikes)
        ks = ks[lo:hi]
    bars = []
    for k in ks:
        rec = by[k]
        bars.append({
            "k": round(k, 2),
            "gex_oi": round(float(rec.get("gex_oi") or 0.0), 2),
            "gex_vol": round(float(rec.get("gex_vol") or 0.0), 2),
            "dex": round(float(rec.get("dex") or 0.0), 2),
            "oi_c": int(rec.get("oi_c") or 0),
            "oi_p": int(rec.get("oi_p") or 0),
            "vol_c": int(rec.get("vol_c") or 0),
            "vol_p": int(rec.get("vol_p") or 0),
            "iv_c": _f(rec.get("iv_c"), 4),
            "iv_p": _f(rec.get("iv_p"), 4),
        })
    max_abs_oi = max((abs(b["gex_oi"]) for b in bars), default=0.0)
    max_abs_vol = max((abs(b["gex_vol"]) for b in bars), default=0.0)
    max_abs_dex = max((abs(b["dex"]) for b in bars), default=0.0)
    return {
        "bars": bars,
        "max_abs_oi": round(max_abs_oi, 2),
        "max_abs_vol": round(max_abs_vol, 2),
        "max_abs_dex": round(max_abs_dex, 2),
    }


def _fetch_options_bundle(sym: str, spot: float, spy_spot: float | None, expiry_req: str | None = None) -> dict:
    spec = ST.resolve(sym)

    def _run():
        use_spot = spot
        spot_opt = spy_spot if (spec["scale"] == "spy" and spy_spot) else use_spot
        scale = (use_spot / spot_opt) if (spec["scale"] == "spy" and spot_opt) else 1.0

        exps = E._cached(("st-exps", spec["opt"]), _ttl(60, 1800), lambda: ST._exps(spec["opt"]))
        if not exps:
            return {"ok": False, "error": "暂无未到期期权链", "chain_source": "unavailable"}
        now_et = datetime.now(ET)
        today_iso = now_et.date().isoformat()
        if now_et.hour >= 16:
            fut_exps = [e for e in exps if e > today_iso]
            if fut_exps:
                exps = fut_exps
        expiry = expiry_req if (expiry_req and expiry_req in exps) else exps[0]

        def _chain():
            return ST._option_quotes(spec["opt"], expiry, spot_opt, window=0.05)

        rows, _ = E._cached(("quant-opt", spec["id"], expiry), _ttl(60, 600), _chain)
        if not rows:
            return {"ok": False, "error": "期权报价拉取为空", "chain_source": "unavailable", "exps": exps[:8]}

        by, nused, _ = ST._greeks(rows, spot_opt, expiry, scale)
        mp = ST._max_pain(rows, scale)
        levels = ST._levels_from(by, use_spot, {}, mp)
        cw, cw_oi, pw, pw_oi = _compute_walls(by, use_spot)
        atm_iv = ST._atm_iv(by, use_spot)
        em_1d = round(use_spot * atm_iv * math.sqrt(1.0 / 252.0), 2) if (atm_iv and use_spot) else None

        levels_out = {
            "spot": _f(use_spot, 2),
            "call_wall": cw,
            "call_wall_oi": cw_oi,
            "put_wall": pw,
            "put_wall_oi": pw_oi,
            "zero_gamma": _f(levels.get("zero_gamma"), 2),
            "max_gamma": _f(levels.get("gamma_peak"), 2),
            "core_magnet": _f(levels.get("core_magnet"), 2),
            "major_pos": _f(levels.get("major_pos"), 2),
            "major_neg": _f(levels.get("major_neg"), 2),
            "max_pain": _f(levels.get("max_pain"), 2),
            "support": _f(levels.get("support"), 2),
            "resist": _f(levels.get("resist"), 2),
            "gex_oi_total": _f(levels.get("gex_oi_total"), 2),
            "gex_vol_total": _f(levels.get("gex_vol_total"), 2),
            "dex_total": _f(levels.get("dex_total"), 2),
            "em_1d": em_1d,
        }

        today_et = datetime.now(ET).date()
        try:
            dte = max((datetime.fromisoformat(expiry[:10]).date() - today_et).days, 0)
        except Exception:
            dte = None

        is_proxy = spec["scale"] == "spy"
        return {
            "ok": True,
            "chain_source": "spy-proxy" if is_proxy else "longbridge",
            "source": "Longbridge OPRA (SPY代理换算)" if is_proxy else "Longbridge OPRA 实时期权链",
            "approx": f"SPX 期权由 SPY 期权按 SPX/SPY={scale:.4f} 换算" if is_proxy else None,
            "expiry": expiry,
            "exps": exps[:8],
            "dte": dte,
            "n_contracts": nused,
            "spot_used": _f(use_spot, 2),
            "scale": round(scale, 6),
            "levels": levels_out,
            "gex_heatmap": _build_gex_heatmap(by, use_spot),
            "unusual_flow": _build_unusual_flow(rows, expiry, scale),
            "atm_iv": _f(atm_iv, 4),
            "em_1d": em_1d,
            "smile": ST._smile(by),
        }

    return _cached(("quant_opt_bundle", sym, expiry_req or "near"), _ttl(45, 300), _run, stale_ok=True)



# ── SPX: Futu SPX/SPXW chain pushed from the box (same snapshot as /strategy) ──

FUTU_LABEL = "富途 SPXW 期权链 + 长桥现货"


def _futu_snapshot_state() -> tuple[dict | None, dict]:
    """Return (snapshot_or_None, dict status). Snapshot is None when missing or stale."""
    try:
        import spx_snapshot as S
        snap = S.get_snap()
        st = S.status()
    except Exception as e:
        return None, {"present": False, "fresh": False, "error": type(e).__name__}
    if not snap or not st.get("fresh"):
        return None, st
    return snap, st


def _futu_unavailable(st: dict, reason: str) -> dict:
    pushed = st.get("pushed_bj")
    msg = reason + (f"（最近一次富途推送 {pushed} 北京时间）" if pushed else "")
    return {
        "ok": False,
        "chain_source": "futu-stale" if st.get("present") else "futu-unavailable",
        "source": "富途 SPXW 期权链不可用",
        "approx": msg + "；SPX 期权指标暂不显示，不用 SPY 代理替代",
        "futu_pushed_bj": pushed,
        "futu_asof_bj": st.get("asof_bj"),
        "error": msg,
        "levels": {},
    }


def _fetch_spx_futu_bundle(spot: float | None, expiry_req: str | None = None) -> dict:
    """SPX option panels from the pushed Futu snapshot. Never falls back to SPY."""
    snap, st = _futu_snapshot_state()
    if not snap:
        if st.get("present"):
            return _futu_unavailable(st, "富途 SPXW 数据已过期")
        return _futu_unavailable(st, "富途 SPXW 数据缺失")
    pushed = snap.get("pushed_bj")
    qb = snap.get("quant") if isinstance(snap.get("quant"), dict) else None
    pl = snap.get("payload") if isinstance(snap.get("payload"), dict) else None
    if pl and pl.get("chain_source") not in (None, "futu"):
        pl = None
    if not qb and not pl:
        return _futu_unavailable(st, "富途 SPXW 快照里没有期权链明细")

    src = qb or pl or {}
    expiry = src.get("expiry") or snap.get("expiry")
    used = list((qb or {}).get("expiries_used") or [])
    if expiry_req and expiry and str(expiry_req)[:10] != str(expiry)[:10] and str(expiry_req)[:10] not in used:
        out = _futu_unavailable(st, f"富途 SPXW 推送快照只有到期日 {expiry}，没有 {expiry_req}")
        out["expiry"] = expiry
        out["exps"] = [expiry] if expiry else []
        return out

    levels_src = (qb or {}).get("levels") or (pl or {}).get("levels") or {}
    strikes = (qb or {}).get("strikes") or []

    def _oi_at(strike, field):
        if strike is None:
            return None
        for r in strikes:
            try:
                if abs(float(r["k"]) - float(strike)) < 0.01:
                    return int(r.get(field) or 0)
            except (TypeError, ValueError, KeyError):
                continue
        return None

    cw = levels_src.get("call_wall")
    pw = levels_src.get("put_wall")
    cw_oi = (qb or {}).get("call_wall_oi")
    pw_oi = (qb or {}).get("put_wall_oi")
    if cw_oi is None:
        cw_oi = _oi_at(cw, "oi_c")
    if pw_oi is None:
        pw_oi = _oi_at(pw, "oi_p")

    atm_iv = (qb or {}).get("atm_iv")
    if atm_iv is None:
        atm_iv = (pl or {}).get("atm_iv")
    if atm_iv is None:
        atm_iv = snap.get("atm_iv")
    use_spot = float(spot) if spot else None
    # Same formula as the Longbridge path: spot x ATM IV x sqrt(1/252).
    em_1d = round(use_spot * atm_iv * math.sqrt(1.0 / 252.0), 2) if (atm_iv and use_spot) else None

    levels_out = {
        "spot": _f(use_spot, 2),
        "call_wall": _f(cw, 2),
        "call_wall_oi": cw_oi,
        "put_wall": _f(pw, 2),
        "put_wall_oi": pw_oi,
        "zero_gamma": _f(levels_src.get("zero_gamma"), 2),
        "max_gamma": _f(levels_src.get("gamma_peak"), 2),
        "core_magnet": _f(levels_src.get("core_magnet"), 2),
        "major_pos": _f(levels_src.get("major_pos"), 2),
        "major_neg": _f(levels_src.get("major_neg"), 2),
        "max_pain": _f(levels_src.get("max_pain"), 2),
        "support": _f(levels_src.get("support"), 2),
        "resist": _f(levels_src.get("resist"), 2),
        "gex_oi_total": _f(levels_src.get("gex_oi_total"), 2),
        "gex_vol_total": _f(levels_src.get("gex_vol_total"), 2),
        "dex_total": _f(levels_src.get("dex_total"), 2),
        "em_1d": em_1d,
    }

    if strikes:
        by = {}
        for r in strikes:
            try:
                by[float(r["k"])] = r
            except (TypeError, ValueError, KeyError):
                continue
        heatmap = _build_gex_heatmap(by, use_spot or float(src.get("spot") or 0) or 0.0)
    else:
        bars = []
        for b in (pl or {}).get("gex_bars") or []:
            bars.append({
                "k": b.get("k"), "gex_oi": round(float(b.get("gex_oi") or 0.0), 2),
                "gex_vol": round(float(b.get("gex_vol") or 0.0), 2),
                "dex": round(float(b.get("dex") or 0.0), 2),
                "oi_c": None, "oi_p": None, "vol_c": None, "vol_p": None,
                "iv_c": None, "iv_p": None,
            })
        heatmap = {
            "bars": bars,
            "max_abs_oi": round(max((abs(b["gex_oi"]) for b in bars), default=0.0), 2),
            "max_abs_vol": round(max((abs(b["gex_vol"]) for b in bars), default=0.0), 2),
            "max_abs_dex": round(max((abs(b["dex"]) for b in bars), default=0.0), 2),
        }

    quotes = (qb or {}).get("quotes") or []
    near = (qb or {}).get("nearest_expiry") or expiry
    flow_rows = [{
        "strike_price": q.get("strike"),
        "direction": q.get("cp") or "C",
        "volume": q.get("volume") or 0,
        "open_interest": q.get("oi") or 0,
        "implied_volatility": q.get("iv"),
        "last": q.get("last"),
    } for q in quotes if q.get("strike") is not None and (not near or q.get("expiry") == near)]
    if flow_rows:
        flow = _build_unusual_flow(flow_rows, str(near or ""), 1.0)
        flow["label"] = "富途 SPXW 期权链 · " + str(flow.get("label") or "").split(" · ", 1)[-1]
    else:
        flow = {
            "label": "富途 SPXW 逐合约明细暂不可用", "basis": "none",
            "total_call_vol": 0, "total_put_vol": 0, "total_call_oi": 0, "total_put_oi": 0,
            "pc_vol_ratio": None, "pc_oi_ratio": None, "n_contracts": 0, "rows": [],
        }

    smile = (qb or {}).get("smile") or (pl or {}).get("smile") or []
    today_et = datetime.now(ET).date()
    try:
        dte = max((datetime.fromisoformat(str(expiry)[:10]).date() - today_et).days, 0)
    except Exception:
        dte = None
    asof = snap.get("asof_bj") or st.get("asof_bj")
    label = FUTU_LABEL
    carried = bool((qb or {}).get("carried_forward"))
    data_bj = (qb or {}).get("data_bj") or (qb or {}).get("fetched_bj")
    if carried:
        tag = (qb or {}).get("carried_label") or "上一次数据"
        label += f" · {tag}（富途数据时间 {data_bj} 北京）" if data_bj else f" · {tag}"
        if pushed:
            label += f" · 本次推送 {pushed} 北京"
    elif pushed:
        label += f" · 富途推送 {pushed} 北京"
    return {
        "ok": True,
        "chain_source": "futu",
        "source": label,
        "approx": FUTU_LABEL + (f" · 富途推送 {pushed} 北京时间" if pushed else "")
                   + (f" · 数据截至 {asof} 北京时间" if asof else "")
                   + (f" · 到期 {expiry}" if expiry else "")
                   + (("（GEX 含 " + "、".join(used) + "）") if len(used) > 1 else ""),
        "futu_pushed_bj": pushed,
        "futu_asof_bj": asof,
        "futu_detail": bool(qb),
        "futu_carried_forward": carried,
        "futu_data_bj": data_bj,
        "futu_carried_label": ((qb or {}).get("carried_label") if carried else None),
        "expiry": expiry,
        "exps": [expiry] if expiry else [],
        "expiries_used": used,
        "dte": dte,
        "n_contracts": (qb or {}).get("n_contracts") or (pl or {}).get("n_contracts") or 0,
        "spot_used": _f(use_spot, 2),
        "scale": 1.0,
        "levels": levels_out,
        "gex_heatmap": heatmap,
        "unusual_flow": flow,
        "atm_iv": _f(atm_iv, 4),
        "em_1d": em_1d,
        "smile": smile,
    }


# ── Volatility, HV20, VIX sparkline, IV Radar ───────────────────────────────

def _hv20_from_closes(closes: list[float]) -> float | None:
    if len(closes) < 21:
        return None
    tail = closes[-21:]
    rets = []
    for i in range(1, len(tail)):
        if tail[i - 1] > 0 and tail[i] > 0:
            rets.append(math.log(tail[i] / tail[i - 1]))
    if len(rets) < 15:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1)
    return round(math.sqrt(var * 252.0), 4)


def _fetch_hv20(sym: str) -> float | None:
    def _run():
        bars = _yahoo_kline(sym, "1D")
        return _hv20_from_closes([b["c"] for b in bars])
    try:
        return _cached(("quant_hv20", sym), 6 * 3600, _run, stale_ok=True)
    except Exception:
        return None


def _fetch_vix_extra() -> dict:
    def _run():
        bars = _yahoo_kline("VIX", "1D")
        closes = [b["c"] for b in bars]
        pctl = None
        if len(closes) >= 20:
            cur = closes[-1]
            pctl = round(sum(1 for c in closes if c <= cur) / len(closes) * 100.0, 1)
        return {"pctl_52w": pctl, "spark": [round(c, 2) for c in closes[-30:]]}
    try:
        return _cached("quant_vix_extra", 1800, _run, stale_ok=True)
    except Exception:
        return {"pctl_52w": None, "spark": []}


def _load_vollive_series(sym: str) -> list[dict]:
    """Read cached intraday ATM IV series from vollive / vol_data without making extra API calls."""
    lb = LB_MAP.get(sym, f"{sym}.US")
    try:
        import vollive as VL
        with VL._lk:
            ser = list(VL.SER.get(lb) or [])
        if ser:
            return ser[-120:]
    except Exception:
        pass
    vol_dir = os.path.join(D, "vol_data")
    if not os.path.isdir(vol_dir):
        return []
    pref = lb.replace(".", "_") + "_"
    files = sorted(f for f in os.listdir(vol_dir) if f.startswith(pref) and f.endswith(".json"))
    if not files:
        return []
    try:
        data = json.load(open(os.path.join(vol_dir, files[-1])))
        if isinstance(data, list):
            return data[-120:]
    except Exception:
        pass
    return []


def _load_vol_data_iv(sym: str) -> tuple[float | None, float | None]:
    """Return (latest_iv, iv_rank_or_none) from local vol_data/vollive if available."""
    lb = f"{sym}.US"
    try:
        import vollive as VL
        with VL._lk:
            last = VL.LAST.get(lb)
        if last and (last.get("d30") or last.get("near")):
            iv = (last.get("d30") or last.get("near") or {}).get("iv")
            if iv:
                return _f(iv, 4), None
    except Exception:
        pass
    vol_dir = os.path.join(D, "vol_data")
    fp = os.path.join(vol_dir, f"ivd_{sym}_US.json")
    if os.path.exists(fp):
        try:
            h = json.load(open(fp))
            if isinstance(h, dict) and h:
                vals = [float(v) for v in h.values() if v]
                latest = float(h[sorted(h.keys())[-1]])
                rank = None
                if len(vals) >= 5 and max(vals) > min(vals):
                    rank = round((latest - min(vals)) / (max(vals) - min(vals)) * 100.0, 1)
                return _f(latest, 4), rank
        except Exception:
            pass
    return None, None


def _fetch_iv_radar(core_quotes: dict, active_sym: str, active_atm_iv: float | None, vix_extra: dict) -> dict:
    def _run():
        # Batch quote all tracked stocks in ONE Longbridge call (cached)
        stock_lbs = {s: f"{s}.US" for s in RADAR_STOCKS}
        stock_raw = {}
        try:
            rows = R5._cli_json(["quote"] + list(stock_lbs.values()), 10) or []
            for r in rows:
                if isinstance(r, dict) and r.get("symbol"):
                    stock_raw[r["symbol"]] = r
        except Exception:
            pass

        indices = []
        for s in RADAR_INDICES:
            q = core_quotes.get(s) or {}
            atm_iv = None
            iv_rank = None
            hv20 = None
            iv_src = None
            if s == "VIX":
                iv_rank = vix_extra.get("pctl_52w")
                iv_src = "52W百分位"
            else:
                if s == active_sym and active_atm_iv is not None:
                    atm_iv = active_atm_iv
                    iv_src = "期权链"
                elif s == "SPX":
                    # SPX IV comes from the pushed Futu SPX/SPXW snapshot, never the SPY proxy.
                    fb = _fetch_spx_futu_bundle(None)
                    if fb.get("ok") and fb.get("atm_iv") is not None:
                        atm_iv = fb.get("atm_iv")
                        iv_src = "富途 SPXW"
                else:
                    # Check if we already cached this symbol's options bundle
                    with _CACHE_LK:
                        ent = _CACHE.get(("quant_opt_bundle", s, "near"))
                    if ent and isinstance(ent[1], dict) and ent[1].get("atm_iv"):
                        atm_iv = ent[1]["atm_iv"]
                        iv_src = "期权链缓存"
                    else:
                        atm_iv, iv_rank = _load_vol_data_iv(s)
                        if atm_iv:
                            iv_src = "vol_data"
                hv20 = _fetch_hv20(s)
            indices.append({
                "symbol": s,
                "last": q.get("last"),
                "change_pct": q.get("change_pct"),
                "atm_iv": atm_iv,
                "hv20": hv20,
                "iv_hv": round(atm_iv - hv20, 4) if (atm_iv is not None and hv20 is not None) else None,
                "iv_rank": iv_rank,
                "iv_source": iv_src,
                "selectable": s in SYMS,
            })

        stocks = []
        for s in RADAR_STOCKS:
            r = stock_raw.get(f"{s}.US") or {}
            last = _f(r.get("last"), 2)
            prev = _f(r.get("prev_close"), 2)
            chg_pct = _f(((last / prev) - 1) * 100.0, 2) if (last and prev) else None
            iv_val, iv_rank = _load_vol_data_iv(s)
            # Check local hist file for HV20 if present (zero network cost)
            hv20 = None
            hist_fp = os.path.join(D, "hist", f"{s}.US.json")
            if os.path.exists(hist_fp):
                try:
                    hdata = json.load(open(hist_fp))
                    closes = [float(b.get("c") or b.get("close")) for b in (hdata if isinstance(hdata, list) else []) if (b.get("c") or b.get("close"))]
                    hv20 = _hv20_from_closes(closes)
                except Exception:
                    pass
            stocks.append({
                "symbol": s,
                "last": last,
                "change_pct": chg_pct,
                "atm_iv": iv_val,
                "hv20": hv20,
                "iv_hv": round(iv_val - hv20, 4) if (iv_val is not None and hv20 is not None) else None,
                "iv_rank": iv_rank,
                "iv_source": "vol_data" if iv_val else None,
                "selectable": False,
            })

        return {
            "updated_bj": datetime.now(BJ).strftime("%H:%M:%S"),
            "indices": indices,
            "stocks": stocks,
        }

    return _cached(("quant_iv_radar", active_sym), _ttl(60, 300), _run, stale_ok=True)


# ── Main Payload ────────────────────────────────────────────────────────────


def _build_quant_chart(sym: str, spot: float | None, opt_bundle: dict, levels: dict, gex_heatmap: dict) -> dict:
    """Build the Quant Chart data block (GEX dots, multi-expiry & 0DTE strike bars, tags, honest flow estimates).

    Prefers the box-recorded Futu OPRA history (quant_history) for SPX, QQQ, and SPY.
    Never backfills or interpolates missing intraday intervals. Never uses SPY proxy for SPX.
    """
    import quant_history as QH

    doc = QH.get_symbol(sym)
    if doc:
        fresh, stale_reason = QH.is_fresh(doc)
        series = QH.build_chart_series(doc)
        latest = doc.get("latest") or {}
        l_lvls = latest.get("levels") or {}
        raw_strikes = latest.get("strikes") or []
        use_spot = float(spot) if spot else (float(latest.get("spot")) if latest.get("spot") else None)

        # Center around spot (up to 44 strikes)
        strikes = []
        for r in raw_strikes:
            try:
                strikes.append({
                    "k": round(float(r["k"]), 2),
                    "gex_multi": round(float(r.get("gex_multi") or 0.0), 2),
                    "gex_0dte": round(float(r.get("gex_0dte") or 0.0), 2),
                    "oi_c": int(r.get("oi_c") or 0),
                    "oi_p": int(r.get("oi_p") or 0),
                    "vol_c": int(r.get("vol_c") or 0),
                    "vol_p": int(r.get("vol_p") or 0),
                })
            except (TypeError, ValueError, KeyError):
                continue
        strikes.sort(key=lambda x: x["k"])
        if len(strikes) > 44 and use_spot:
            idx = min(range(len(strikes)), key=lambda i: abs(strikes[i]["k"] - use_spot))
            lo = max(0, idx - 22)
            hi = min(len(strikes), lo + 44)
            lo = max(0, hi - 44)
            strikes = strikes[lo:hi]

        exps_used = list(doc.get("expiries_used") or latest.get("expiries_used") or [])
        exp_0dte = doc.get("expiry_0dte") or latest.get("expiry_0dte")
        rth_count = series["rth_count"]
        started_bj = series["started_bj"]
        if rth_count > 0:
            note = f"盘中逐5分钟记录始于 {started_bj} 北京时间（已记录 {rth_count} 个时段" + (f"，缺失 {series['gaps_count']} 处已留空" if series["gaps_count"] else "") + "）"
        else:
            note = "盘中逐5分钟记录将于美股开盘 (22:30 北京时间 / 09:30 ET) 自动开始；未记录时段留空，不补造数据"

        return {
            "ok": True,
            "symbol": sym,
            "trading_day": doc.get("trading_day"),
            "source": doc.get("source") or f"富途 OPRA 期权链 ({sym}) + 长桥现货",
            "chain_source": "futu-history",
            "expiries_used": exps_used,
            "expiry_0dte": exp_0dte,
            "pushed_bj": doc.get("pushed_bj"),
            "asof_bj": latest.get("asof_bj") or doc.get("pushed_bj"),
            "stale": not fresh,
            "stale_reason": stale_reason,
            "started_bj": started_bj,
            "rth_count": rth_count,
            "gaps_count": series["gaps_count"],
            "recording_note": note,
            "strikes": strikes,
            "max_abs_multi": round(max((abs(s["gex_multi"]) for s in strikes), default=0.0), 2),
            "max_abs_0dte": round(max((abs(s["gex_0dte"]) for s in strikes), default=0.0), 2),
            "tags": {
                "last": _f(use_spot, 2),
                "cw": _f(l_lvls.get("call_wall"), 2),
                "pw": _f(l_lvls.get("put_wall"), 2),
                "zg": _f(l_lvls.get("zero_gamma"), 2),
                "max_vol": _f(l_lvls.get("max_vol"), 2),
                "max_vol_qty": l_lvls.get("max_vol_qty"),
                "max_pain": _f(l_lvls.get("max_pain"), 2),
            },
            "dots": series["dots"],
            "drift_est": series["drift_est"],
            "flow_est": series["flow_est"],
            "definitions": {
                "cw": "Call Wall：现货上方 Call 未平仓量最大行权价",
                "pw": "Put Wall：现货下方 Put 未平仓量最大行权价",
                "zg": "Zero Gamma：累计净 GEX 过零插值价位",
                "max_vol": "最大成交(MVC定义)：所含到期日内 Call+Put 成交量最大行权价",
                "drift_est": "按5分钟快照累计成交权利金（Call/Put 成交额，无逐笔买卖方向，非机构净流）",
                "flow_est": "按5分钟快照增量成交张数（Call vs Put，无逐笔方向）",
            },
        }

    # Fallback when quant_history has not been pushed yet (never SPY proxy for SPX)
    bars = (gex_heatmap or {}).get("bars") or []
    exps_used = list(opt_bundle.get("expiries_used") or ([opt_bundle["expiry"]] if opt_bundle.get("expiry") else []))
    exp_0dte = opt_bundle.get("expiry")
    single_exp = len(exps_used) <= 1
    strikes = []
    max_vol_k = None
    max_vol_q = 0
    for b in bars:
        try:
            k = round(float(b["k"]), 2)
            gm = round(float(b.get("gex_oi") or 0.0), 2)
            vc = int(b.get("vol_c") or 0)
            vp = int(b.get("vol_p") or 0)
            if vc + vp > max_vol_q:
                max_vol_q = vc + vp
                max_vol_k = k
            strikes.append({
                "k": k,
                "gex_multi": gm,
                "gex_0dte": gm if single_exp else None,
                "oi_c": b.get("oi_c"),
                "oi_p": b.get("oi_p"),
                "vol_c": b.get("vol_c"),
                "vol_p": b.get("vol_p"),
            })
        except (TypeError, ValueError, KeyError):
            continue
    return {
        "ok": bool(opt_bundle.get("ok") and strikes),
        "symbol": sym,
        "trading_day": QH.trading_day_et(),
        "source": opt_bundle.get("source") or "暂不可用",
        "chain_source": opt_bundle.get("chain_source") or "unavailable",
        "expiries_used": exps_used,
        "expiry_0dte": exp_0dte,
        "pushed_bj": opt_bundle.get("futu_pushed_bj"),
        "asof_bj": opt_bundle.get("futu_asof_bj") or opt_bundle.get("futu_pushed_bj"),
        "stale": not bool(opt_bundle.get("ok")),
        "stale_reason": opt_bundle.get("error") if not opt_bundle.get("ok") else None,
        "started_bj": None,
        "rth_count": 0,
        "gaps_count": 0,
        "recording_note": "盘中逐5分钟记录将于美股开盘 (22:30 北京时间 / 09:30 ET) 自动开始；未记录时段留空，不补造数据",
        "strikes": strikes,
        "max_abs_multi": round(max((abs(s["gex_multi"]) for s in strikes), default=0.0), 2),
        "max_abs_0dte": round(max((abs(s["gex_0dte"]) for s in strikes if s["gex_0dte"] is not None), default=0.0), 2),
        "tags": {
            "last": _f(spot, 2),
            "cw": _f((levels or {}).get("call_wall"), 2),
            "pw": _f((levels or {}).get("put_wall"), 2),
            "zg": _f((levels or {}).get("zero_gamma"), 2),
            "max_vol": _f(max_vol_k, 2),
            "max_vol_qty": max_vol_q if max_vol_q > 0 else None,
            "max_pain": _f((levels or {}).get("max_pain"), 2),
        },
        "dots": [],
        "drift_est": [],
        "flow_est": [],
        "definitions": {
            "cw": "Call Wall：现货上方 Call 未平仓量最大行权价",
            "pw": "Put Wall：现货下方 Put 未平仓量最大行权价",
            "zg": "Zero Gamma：累计净 GEX 过零插值价位",
            "max_vol": "最大成交(MVC定义)：所含到期日内 Call+Put 成交量最大行权价",
            "drift_est": "按5分钟快照累计成交权利金（Call/Put 成交额，无逐笔买卖方向，非机构净流）",
            "flow_est": "按5分钟快照增量成交张数（Call vs Put，无逐笔方向）",
        },
    }


def payload(symbol: str = "QQQ", tf: str = "5m", expiry: str | None = None) -> dict:
    t0 = time.time()
    sym = _norm_sym(symbol)
    tf_n = _norm_tf(tf)
    now_et = datetime.now(ET)
    now_bj = datetime.now(BJ)
    phase, phase_label, is_active = CK._market_phase(now_et)
    errors: dict[str, str] = {}

    # Step 1: Core quotes + K-line + VIX extra in parallel
    f_quotes = _POOL.submit(_fetch_core_quotes, now_et)
    f_kline = _POOL.submit(_fetch_kline, sym, tf_n)
    f_vix = _POOL.submit(_fetch_vix_extra)

    try:
        quotes = f_quotes.result(timeout=15)
    except Exception as e:
        errors["quotes"] = str(e)[:120]
        quotes = {}

    try:
        kline = f_kline.result(timeout=15)
    except Exception as e:
        errors["kline"] = str(e)[:120]
        kline = {"source": "unavailable", "tf": tf_n, "bars": [], "count": 0, "note": str(e)[:120]}

    try:
        vix_extra = f_vix.result(timeout=10)
    except Exception:
        vix_extra = {"pctl_52w": None, "spark": []}

    active_q = quotes.get(sym) or {}
    spot = active_q.get("last")
    if spot is None and kline.get("bars"):
        spot = kline["bars"][-1]["c"]
    spy_spot = (quotes.get("SPY") or {}).get("last")

    # Step 2: Options bundle + HV20 in parallel
    opt_bundle: dict = {"ok": False, "error": "缺少现价", "chain_source": "unavailable"}
    hv20 = None
    if spot:
        if sym == "SPX":
            # SPX options come only from the pushed Futu SPX/SPXW snapshot (same as /strategy).
            f_opt = _POOL.submit(_fetch_spx_futu_bundle, float(spot), expiry)
        else:
            f_opt = _POOL.submit(_fetch_options_bundle, sym, float(spot), float(spy_spot) if spy_spot else None, expiry)
        f_hv = _POOL.submit(_fetch_hv20, sym)
        try:
            opt_bundle = f_opt.result(timeout=22)
        except Exception as e:
            errors["options"] = str(e)[:160]
            opt_bundle = {"ok": False, "error": str(e)[:160], "chain_source": "unavailable"}
        try:
            hv20 = f_hv.result(timeout=10)
        except Exception:
            hv20 = None

    atm_iv = opt_bundle.get("atm_iv")
    levels = opt_bundle.get("levels") or {"spot": _f(spot, 2)}
    gex_heatmap = opt_bundle.get("gex_heatmap") or {"bars": [], "max_abs_oi": 0.0, "max_abs_vol": 0.0, "max_abs_dex": 0.0}
    unusual_flow = opt_bundle.get("unusual_flow") or {
        "label": "期权链暂不可用", "basis": "none",
        "total_call_vol": 0, "total_put_vol": 0, "total_call_oi": 0, "total_put_oi": 0,
        "pc_vol_ratio": None, "pc_oi_ratio": None, "n_contracts": 0, "rows": [],
    }

    # Step 3: IV Radar (fast, cached)
    try:
        iv_radar = _fetch_iv_radar(quotes, sym, atm_iv, vix_extra)
    except Exception as e:
        errors["iv_radar"] = str(e)[:120]
        iv_radar = {"updated_bj": now_bj.strftime("%H:%M:%S"), "indices": [], "stocks": []}

    vix_q = quotes.get("VIX") or {}
    spot_spark = [b["c"] for b in (kline.get("bars") or [])[-36:]]

    import squeeze as _squeeze
    public_kline, squeeze_data = _squeeze.attach(kline, tf_n)

    return {
        "ok": True,
        "symbol": sym,
        "tf": tf_n,
        "squeeze": squeeze_data,
        "updated_bj": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_et": now_et.strftime("%m-%d %H:%M"),
        "elapsed_ms": round((time.time() - t0) * 1000),
        "market_phase": {"phase": phase, "label": phase_label, "is_active": is_active},
        "quotes": quotes,
        "kline": public_kline,
        "options": {
            "ok": bool(opt_bundle.get("ok")),
            "source": opt_bundle.get("source") or "unavailable",
            "chain_source": opt_bundle.get("chain_source") or "unavailable",
            "approx": opt_bundle.get("approx"),
            "futu_pushed_bj": opt_bundle.get("futu_pushed_bj"),
            "futu_asof_bj": opt_bundle.get("futu_asof_bj"),
            "expiries_used": opt_bundle.get("expiries_used") or [],
            "expiry": opt_bundle.get("expiry"),
            "exps": opt_bundle.get("exps") or [],
            "dte": opt_bundle.get("dte"),
            "n_contracts": opt_bundle.get("n_contracts") or 0,
            "error": opt_bundle.get("error"),
        },
        "quant_chart": _build_quant_chart(sym, spot, opt_bundle, levels, gex_heatmap),
        "levels": levels,
        "gex_heatmap": gex_heatmap,
        "unusual_flow": unusual_flow,
        "volatility": {
            "vix": {
                "last": vix_q.get("last"),
                "prev_close": vix_q.get("prev_close"),
                "change": vix_q.get("change"),
                "change_pct": vix_q.get("change_pct"),
                "pctl_52w": vix_extra.get("pctl_52w"),
                "spark": vix_extra.get("spark") or [],
            },
            "atm_iv": atm_iv,
            "hv20": hv20,
            "iv_hv_spread": round(atm_iv - hv20, 4) if (atm_iv is not None and hv20 is not None) else None,
            "em_1d": opt_bundle.get("em_1d"),
            "expiry": opt_bundle.get("expiry"),
            "smile": opt_bundle.get("smile") or [],
            "intraday_iv": _load_vollive_series(sym),
            "spot_spark": spot_spark,
        },
        "iv_radar": iv_radar,
        "errors": errors,
    }
