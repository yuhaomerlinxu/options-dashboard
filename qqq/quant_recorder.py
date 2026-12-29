"""5-minute Futu OPRA recorder & full-day Railway pusher for /quant (SPX, QQQ, SPY).

Quote-only on Futu OpenD (127.0.0.1:11111). Never places orders or opens a trade context.
Persists intraday RTH 5-minute snapshots to /workspace/quant-history/<SYM>_<YYYY-MM-DD>.jsonl
and pushes the full day's snapshots + latest strike table to Railway POST /api/quant/history
so any Railway deploy is automatically healed on the next cycle.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import futu_spx as F
import quant_history as QH

ET = ZoneInfo("America/New_York")
BJ = ZoneInfo("Asia/Shanghai")

DEFAULT_STORE_DIR = os.environ.get("QUANT_HISTORY_DIR", "/workspace/quant-history")
FUTU_CODES = {
    "SPX": "US..SPX",
    "QQQ": "US.QQQ",
    "SPY": "US.SPY",
}
STRIKE_WINDOW = {
    "SPX": 0.045,
    "QQQ": 0.06,
    "SPY": 0.06,
}

# Cache contract code lists per (symbol, trading_day) so intraday 5m cycles
# only call get_market_snapshot (never hitting get_option_chain rate limits).
_CHAIN_CACHE: dict[tuple[str, str], dict] = {}


def _log(msg: str):
    print(datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S") + " BJ quant-recorder " + msg, flush=True)


def _fetch_spx_spot_lbsafe() -> float | None:
    """Get SPX spot via lbsafe (.SPX.US), or fallback to local persisted snapshot."""
    lbsafe = os.environ.get("LBSAFE") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lbsafe"
    )
    if os.path.isfile(lbsafe):
        try:
            p = subprocess.run(
                [lbsafe, "quote", ".SPX.US"],
                capture_output=True, text=True, timeout=12, check=False
            )
            if p.returncode == 0 and p.stdout.strip():
                data = json.loads(p.stdout)
                items = data if isinstance(data, list) else [data]
                for it in items:
                    v = F._fnum(it.get("last_done") or it.get("last") or it.get("prev_close"))
                    if v and 1000 < v < 20000:
                        return v
        except Exception:
            pass
    # Fallback: Yahoo ^GSPC
    try:
        req = urllib.request.Request(
            "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?interval=5m&range=1d",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read())
        meta = (((d.get("chart") or {}).get("result") or [{}])[0]).get("meta") or {}
        v = F._fnum(meta.get("regularMarketPrice") or meta.get("previousClose"))
        if v and 1000 < v < 20000:
            return v
    except Exception:
        pass
    return None


def _max_pain_from_by(by: dict) -> float | None:
    if not by:
        return None
    ks = sorted(by.keys())
    best_k = None
    best_pain = None
    for P in ks:
        pain = 0.0
        for k, rec in by.items():
            oc = int(rec.get("oi_c") or 0)
            op = int(rec.get("oi_p") or 0)
            if oc:
                pain += oc * max(0.0, P - k)
            if op:
                pain += op * max(0.0, k - P)
        if best_pain is None or pain < best_pain:
            best_pain = pain
            best_k = P
    return round(float(best_k), 2) if best_k is not None else None


def compute_symbol_metrics(
    sym: str,
    spot: float,
    quotes: list[dict],
    expiries_used: list[str],
    expiry_0dte: str | None,
    now_ts: float | None = None,
    rth: bool | None = None,
) -> tuple[dict, dict]:
    """Compute both the compact 5m snapshot and the rich latest strike/level dict."""
    ts = int(now_ts if now_ts is not None else time.time())
    is_rth = QH.in_rth() if rth is None else bool(rth)

    by_multi, n_used = F.aggregate_by_strike(quotes, spot)
    quotes_0dte = [q for q in quotes if expiry_0dte and str(q.get("expiry") or "")[:10] == str(expiry_0dte)[:10]]
    by_0dte, _ = F.aggregate_by_strike(quotes_0dte, spot) if quotes_0dte else ({}, 0)

    # Call/Put cumulative turnover & volume across loaded expiries
    call_turn = 0.0
    put_turn = 0.0
    call_vol = 0
    put_vol = 0
    for q in quotes:
        cp = str(q.get("cp") or "C")[0].upper()
        vol = int(F._fnum(q.get("volume")) or 0)
        turn = F._fnum(q.get("turnover"))
        if turn is None or turn <= 0:
            px = F.mid_px(q.get("bid"), q.get("ask"), q.get("last")) or 0.0
            turn = vol * px * 100.0
        if cp == "C":
            call_turn += float(turn)
            call_vol += vol
        else:
            put_turn += float(turn)
            put_vol += vol

    # Levels using exact futu_spx formulas
    band = 300.0 if sym == "SPX" else max(15.0, round(0.045 * spot, 2))
    cw, pw, _, _ = F.call_put_walls(by_multi, spot, band=band)
    cw_oi = int((by_multi.get(cw) or {}).get("oi_c") or 0) if cw is not None else None
    pw_oi = int((by_multi.get(pw) or {}).get("oi_p") or 0) if pw is not None else None
    zg = F.gamma_flip(by_multi, spot)
    atm_iv = F.atm_iv(by_0dte or by_multi, spot)
    em_1d = round(spot * atm_iv * math.sqrt(1.0 / 252.0), 2) if (atm_iv and spot) else None
    mp = _max_pain_from_by(by_0dte or by_multi)

    # Max volume strike (explicitly defined as max Call+Put volume in loaded chain)
    max_vol_k = None
    max_vol_qty = 0
    for k, rec in by_multi.items():
        vq = int(rec.get("vol_c") or 0) + int(rec.get("vol_p") or 0)
        if vq > max_vol_qty:
            max_vol_qty = vq
            max_vol_k = round(float(k), 2)

    # Build strike list centered around spot (keep up to 60 strikes in latest, 44 in compact snap)
    all_ks = sorted(set(by_multi.keys()) | set(by_0dte.keys()))
    if len(all_ks) > 60:
        idx = min(range(len(all_ks)), key=lambda i: abs(all_ks[i] - spot))
        lo = max(0, idx - 30)
        hi = min(len(all_ks), lo + 60)
        lo = max(0, hi - 60)
        all_ks = all_ks[lo:hi]

    strikes_full = []
    strikes_compact = []
    gex_oi_total = 0.0
    gex_0dte_total = 0.0
    for k in all_ks:
        rm = by_multi.get(k) or {}
        r0 = by_0dte.get(k) or {}
        gm = round(float(rm.get("gex_oi") or 0.0), 2)
        g0 = round(float(r0.get("gex_oi") or 0.0), 2)
        gex_oi_total += gm
        gex_0dte_total += g0
        strikes_full.append({
            "k": round(float(k), 2),
            "gex_multi": gm,
            "gex_0dte": g0,
            "oi_c": int(rm.get("oi_c") or 0),
            "oi_p": int(rm.get("oi_p") or 0),
            "vol_c": int(rm.get("vol_c") or 0),
            "vol_p": int(rm.get("vol_p") or 0),
            "iv_c": round(float(rm["iv_c"]), 4) if rm.get("iv_c") else None,
            "iv_p": round(float(rm["iv_p"]), 4) if rm.get("iv_p") else None,
        })
        if abs(gm) > 0 or abs(g0) > 0:
            strikes_compact.append([round(float(k), 2), gm, g0])

    # Trim compact strikes to 44 nearest spot
    if len(strikes_compact) > 44:
        strikes_compact.sort(key=lambda x: abs(x[0] - spot))
        strikes_compact = sorted(strikes_compact[:44], key=lambda x: x[0])

    snap = {
        "t": ts,
        "rth": is_rth,
        "spot": round(float(spot), 4),
        "call_turn": round(call_turn, 2),
        "put_turn": round(put_turn, 2),
        "call_vol": call_vol,
        "put_vol": put_vol,
        "strikes": strikes_compact,
    }
    latest = {
        "t": ts,
        "asof_bj": QH.now_bj_str(ts),
        "spot": round(float(spot), 4),
        "expiries_used": list(expiries_used),
        "expiry_0dte": expiry_0dte,
        "n_contracts": n_used,
        "atm_iv": round(float(atm_iv), 4) if atm_iv else None,
        "em_1d": em_1d,
        "levels": {
            "call_wall": round(float(cw), 2) if cw is not None else None,
            "call_wall_oi": int(cw_oi) if cw_oi is not None else None,
            "put_wall": round(float(pw), 2) if pw is not None else None,
            "put_wall_oi": int(pw_oi) if pw_oi is not None else None,
            "zero_gamma": round(float(zg), 2) if zg is not None else None,
            "max_vol": max_vol_k,
            "max_vol_qty": max_vol_qty if max_vol_qty > 0 else None,
            "max_pain": mp,
            "gex_oi_total": round(gex_oi_total, 2),
            "gex_0dte_total": round(gex_0dte_total, 2),
        },
        "strikes": strikes_full,
    }
    return snap, latest


def _normalize_futu_with_turnover(row: dict, expiry_map: dict[str, str]) -> dict | None:
    q = F.normalize_futu_row(row)
    if not q:
        return None
    code = str(row.get("code") or "")
    if not q.get("expiry") and code in expiry_map:
        q["expiry"] = expiry_map[code]
    q["turnover"] = F._fnum(row.get("turnover")) or 0.0
    return q


def fetch_all_symbols_futu(host: str = F.HOST, port: int = F.PORT) -> dict[str, dict]:
    """Fetch SPX, QQQ, SPY option chains & metrics from local Futu OpenD (quote-only)."""
    import futu as ft
    today_et = QH.trading_day_et()
    now_ts = time.time()
    is_rth = QH.in_rth()

    results: dict[str, dict] = {}
    ctx = ft.OpenQuoteContext(host=host, port=port)
    try:
        # 1. Spots for QQQ & SPY from Futu; SPX from lbsafe/Yahoo (Futu has no US index spot)
        spots: dict[str, float | None] = {"SPX": _fetch_spx_spot_lbsafe(), "QQQ": None, "SPY": None}
        ret, sp_df = ctx.get_market_snapshot(["US.QQQ", "US.SPY"])
        if ret == ft.RET_OK and sp_df is not None and len(sp_df) > 0:
            for _, row in sp_df.iterrows():
                c = str(row.get("code") or "")
                px = F._fnum(row.get("last_price")) or F._fnum(row.get("prev_close_price"))
                if c == "US.QQQ" and px:
                    spots["QQQ"] = px
                elif c == "US.SPY" and px:
                    spots["SPY"] = px

        for sym in ("SPX", "QQQ", "SPY"):
            spot = spots.get(sym)
            if not spot or spot <= 0:
                results[sym] = {"ok": False, "error": f"{sym} spot unavailable"}
                continue

            fcode = FUTU_CODES[sym]
            cache_key = (sym, today_et)
            cached = _CHAIN_CACHE.get(cache_key)
            # Refresh contract list if not cached today or spot drifted > 2% from cached anchor
            if cached is None or abs(spot - cached["anchor_spot"]) / max(spot, 1.0) > 0.02:
                ret_e, exp_df = ctx.get_option_expiration_date(code=fcode)
                if ret_e != ft.RET_OK or exp_df is None or len(exp_df) == 0:
                    results[sym] = {"ok": False, "error": f"expiration fetch failed: {exp_df}"}
                    continue
                dates = sorted({str(d)[:10] for d in exp_df["strike_time"] if str(d)[:10] >= today_et})
                if not dates:
                    results[sym] = {"ok": False, "error": "no future expiries"}
                    continue
                # Pick nearest 4 expiries + nearest monthly within 30 calendar days (1 chain call!)
                picked = F.pick_expiries(dates, today_et, max_expiries=5, near_days=7, monthly_horizon=30)
                if not picked:
                    picked = dates[:4]
                # Ensure start..end span <= 30 calendar days for a single get_option_chain call
                d0 = datetime.fromisoformat(picked[0]).date()
                picked = [d for d in picked if (datetime.fromisoformat(d).date() - d0).days <= 29]
                if not picked:
                    picked = dates[:1]

                ret_c, ch_df = ctx.get_option_chain(code=fcode, start=picked[0], end=picked[-1])
                if ret_c != ft.RET_OK or ch_df is None or len(ch_df) == 0:
                    results[sym] = {"ok": False, "error": f"option_chain failed: {ch_df}"}
                    continue
                win = STRIKE_WINDOW[sym]
                lo, hi = spot * (1.0 - win), spot * (1.0 + win)
                picked_set = set(picked)
                sub = ch_df[
                    (ch_df["strike_price"] >= lo)
                    & (ch_df["strike_price"] <= hi)
                    & (ch_df["strike_time"].astype(str).str[:10].isin(picked_set))
                ]
                # For SPX, prefer SPXW when both exist on same expiry, keep all within picked
                codes = list(sub["code"])
                exp_map = {str(r["code"]): str(r["strike_time"])[:10] for _, r in sub.iterrows()}
                cached = {
                    "anchor_spot": spot,
                    "picked": picked,
                    "codes": codes,
                    "exp_map": exp_map,
                }
                _CHAIN_CACHE[cache_key] = cached

            codes = cached["codes"]
            picked = cached["picked"]
            exp_map = cached["exp_map"]
            raw_rows = []
            for i in range(0, len(codes), 400):
                r_sn, df_sn = ctx.get_market_snapshot(codes[i:i + 400])
                if r_sn == ft.RET_OK and df_sn is not None and len(df_sn) > 0:
                    raw_rows.extend(df_sn.to_dict("records"))
            quotes = []
            for r in raw_rows:
                q = _normalize_futu_with_turnover(r, exp_map)
                if q:
                    quotes.append(q)
            if not quotes:
                results[sym] = {"ok": False, "error": "empty snapshot quotes"}
                continue

            snap, latest = compute_symbol_metrics(
                sym=sym,
                spot=spot,
                quotes=quotes,
                expiries_used=picked,
                expiry_0dte=picked[0],
                now_ts=now_ts,
                rth=is_rth,
            )
            results[sym] = {
                "ok": True,
                "symbol": sym,
                "trading_day": today_et,
                "source": f"富途 OPRA 期权链 ({fcode}) + {'长桥现货' if sym == 'SPX' else '富途/长桥现货'}",
                "expiries_used": picked,
                "expiry_0dte": picked[0],
                "snap": snap,
                "latest": latest,
            }
    finally:
        try:
            ctx.close()
        except Exception:
            pass
    return results


def post_history(base_url: str, token: str, payload: dict, timeout: float = 25.0) -> dict:
    url = base_url.rstrip("/") + "/api/quant/history"
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            err_body = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            err_body = ""
        return {"ok": False, "error": f"HTTP {e.code}: {err_body}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}


def run_cycle(
    base_url: str,
    token: str,
    store_dir: str = DEFAULT_STORE_DIR,
    host: str = F.HOST,
    port: int = F.PORT,
) -> dict:
    """One full capture + persist + full-day resend cycle for SPX, QQQ, SPY."""
    fetched = fetch_all_symbols_futu(host=host, port=port)
    summary = {}
    for sym in ("SPX", "QQQ", "SPY"):
        item = fetched.get(sym) or {"ok": False, "error": "missing"}
        if not item.get("ok"):
            summary[sym] = {"ok": False, "error": item.get("error")}
            _log(f"{sym} fetch failed: {item.get('error')}")
            continue
        tday = item["trading_day"]
        snap = item["snap"]
        # Persist locally ONLY when in RTH so off-hours snapshots never pollute intraday dots/drift/flow
        if snap.get("rth"):
            QH.append_local_snapshot(store_dir, sym, tday, snap)
        day_snaps = QH.load_local_day(store_dir, sym, tday)
        push_doc = QH.build_push_payload(
            sym=sym,
            trading_day=tday,
            source=item["source"],
            expiries_used=item["expiries_used"],
            expiry_0dte=item["expiry_0dte"],
            latest=item["latest"],
            snapshots=day_snaps,
        )
        res = post_history(base_url, token, push_doc)
        summary[sym] = {
            "ok": bool(res.get("ok")),
            "error": res.get("error"),
            "rth": bool(snap.get("rth")),
            "local_count": len(day_snaps),
            "remote_count": res.get("count"),
            "expiries": len(item["expiries_used"]),
            "spot": snap.get("spot"),
        }
        _log(
            f"{sym} push ok={res.get('ok')} spot={snap.get('spot')} rth={snap.get('rth')} "
            f"snaps={len(day_snaps)} exps={len(item['expiries_used'])} {res.get('error') or ''}"
        )
    return summary
