"""Intraday per-strike GEX & volume/turnover history store for /quant (SPX, QQQ, SPY).

Runs on both sides:
- On the local box (recorder): appends 5-minute RTH snapshots to persistent JSONL files
  under /workspace/quant-history/ and builds full-day resend payloads after Railway deploys.
- On Railway (web server): ingests pushed full-day payloads via POST /api/quant/history,
  persists them to qqq/data/quant_history_<SYM>.json, and builds gap-aware series for /api/quant.

Never backfills, interpolates, or fabricates data for unrecorded periods.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
BJ = timezone(timedelta(hours=8))
D = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(D, "data")

VALID_SYMS = ("SPX", "QQQ", "SPY")
RTH_STALE_SEC = 900          # 15 min during US RTH
OFFHOURS_STALE_SEC = 72 * 3600  # 72 hours over weekends/closed market
DEFAULT_MAX_GAP_SEC = 660    # >11 min between 5m snapshots => visible gap

_LOCK = threading.Lock()
_STORE: dict[str, dict] = {}
_LOADED = False


def now_bj_str(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), BJ)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def in_rth(now: datetime | None = None) -> bool:
    dt = now.astimezone(ET) if now is not None else datetime.now(ET)
    if dt.weekday() >= 5:
        return False
    hm = dt.hour * 60 + dt.minute
    return (9 * 60 + 30) <= hm < (16 * 60)


def trading_day_et(now: datetime | None = None) -> str:
    dt = now.astimezone(ET) if now is not None else datetime.now(ET)
    return dt.date().isoformat()


def _fnum(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    return x


def _persist_path(sym: str) -> str:
    return os.path.join(DATA_DIR, f"quant_history_{sym}.json")


def _local_jsonl_path(base_dir: str, sym: str, trading_day: str) -> str:
    return os.path.join(base_dir, f"{sym}_{trading_day}.jsonl")


# ── Local box JSONL persistence ──────────────────────────────────────────────

def normalize_snapshot(snap: dict) -> dict | None:
    if not isinstance(snap, dict):
        return None
    t = _fnum(snap.get("t"))
    spot = _fnum(snap.get("spot"))
    if t is None or t <= 0 or spot is None or spot <= 0:
        return None
    raw_strikes = snap.get("strikes") or []
    strikes = []
    for item in raw_strikes:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            k = _fnum(item[0])
            gm = _fnum(item[1]) or 0.0
            g0 = _fnum(item[2]) if len(item) >= 3 else 0.0
            g0 = g0 or 0.0
        elif isinstance(item, dict):
            k = _fnum(item.get("k"))
            gm = _fnum(item.get("gex_multi")) or 0.0
            g0 = _fnum(item.get("gex_0dte")) or 0.0
        else:
            continue
        if k is not None and k > 0:
            strikes.append([round(k, 2), round(gm, 2), round(g0, 2)])
    return {
        "t": int(t),
        "rth": bool(snap.get("rth", True)),
        "spot": round(spot, 4),
        "call_turn": round(_fnum(snap.get("call_turn")) or 0.0, 2),
        "put_turn": round(_fnum(snap.get("put_turn")) or 0.0, 2),
        "call_vol": int(_fnum(snap.get("call_vol")) or 0),
        "put_vol": int(_fnum(snap.get("put_vol")) or 0),
        "strikes": strikes,
    }


def append_local_snapshot(base_dir: str, sym: str, trading_day: str, snap: dict) -> dict | None:
    sym = str(sym or "").upper()
    if sym not in VALID_SYMS:
        raise ValueError(f"unsupported symbol: {sym}")
    clean = normalize_snapshot(snap)
    if clean is None:
        return None
    os.makedirs(base_dir, exist_ok=True)
    path = _local_jsonl_path(base_dir, sym, trading_day)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(clean, ensure_ascii=False, separators=(",", ":")) + "\n")
    return clean


def load_local_day(base_dir: str, sym: str, trading_day: str, bucket_sec: int = 300) -> list[dict]:
    """Load all snapshots for a trading day, sorted by time, deduplicated by bucket."""
    sym = str(sym or "").upper()
    path = _local_jsonl_path(base_dir, sym, trading_day)
    if not os.path.isfile(path):
        return []
    by_bucket: dict[int, dict] = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except Exception:
                continue
            clean = normalize_snapshot(raw)
            if clean is None:
                continue
            b = clean["t"] // max(1, int(bucket_sec))
            prev = by_bucket.get(b)
            if prev is None or clean["t"] >= prev["t"]:
                by_bucket[b] = clean
    return [by_bucket[k] for k in sorted(by_bucket)]


def build_push_payload(
    sym: str,
    trading_day: str,
    source: str,
    expiries_used: list[str],
    expiry_0dte: str | None,
    latest: dict,
    snapshots: list[dict],
    pushed_ts: float | None = None,
) -> dict:
    sym = str(sym or "").upper()
    ts = pushed_ts if pushed_ts is not None else time.time()
    clean_snaps = []
    for s in snapshots or []:
        c = normalize_snapshot(s)
        if c is not None:
            clean_snaps.append(c)
    clean_snaps.sort(key=lambda x: x["t"])
    rth_snaps = [s for s in clean_snaps if s.get("rth")]
    started_bj = now_bj_str(rth_snaps[0]["t"]) if rth_snaps else None
    return {
        "symbol": sym,
        "trading_day": str(trading_day),
        "source": str(source or "富途 OPRA 期权链"),
        "expiries_used": [str(e) for e in (expiries_used or [])],
        "expiry_0dte": str(expiry_0dte) if expiry_0dte else None,
        "pushed_ts": round(float(ts), 3),
        "pushed_bj": now_bj_str(ts),
        "started_bj": started_bj,
        "latest": latest if isinstance(latest, dict) else {},
        "snapshots": clean_snaps,
    }


# ── Railway server-side ingest, persistence & freshness ─────────────────────

def validate(doc: dict) -> tuple[bool, str | None, dict | None]:
    if not isinstance(doc, dict):
        return False, "payload must be a JSON object", None
    sym = str(doc.get("symbol") or "").upper()
    if sym not in VALID_SYMS:
        return False, f"invalid symbol: {sym!r}", None
    trading_day = str(doc.get("trading_day") or "")
    if len(trading_day) != 10:
        return False, "missing or invalid trading_day (YYYY-MM-DD)", None
    latest = doc.get("latest")
    if not isinstance(latest, dict):
        return False, "missing latest object", None
    snaps = []
    for raw in doc.get("snapshots") or []:
        c = normalize_snapshot(raw)
        if c is not None:
            snaps.append(c)
    # Deduplicate by 5m bucket, keeping latest entry in each bucket
    by_b: dict[int, dict] = {}
    for s in snaps:
        b = s["t"] // 300
        if b not in by_b or s["t"] >= by_b[b]["t"]:
            by_b[b] = s
    snaps = [by_b[k] for k in sorted(by_b)]
    rth_snaps = [s for s in snaps if s.get("rth")]
    clean = {
        "symbol": sym,
        "trading_day": trading_day,
        "source": str(doc.get("source") or "富途 OPRA 期权链"),
        "expiries_used": [str(e) for e in (doc.get("expiries_used") or [])],
        "expiry_0dte": str(doc.get("expiry_0dte")) if doc.get("expiry_0dte") else None,
        "pushed_ts": _fnum(doc.get("pushed_ts")) or time.time(),
        "pushed_bj": str(doc.get("pushed_bj") or now_bj_str()),
        "started_bj": str(doc.get("started_bj")) if doc.get("started_bj") else (now_bj_str(rth_snaps[0]["t"]) if rth_snaps else None),
        "latest": latest,
        "snapshots": snaps,
    }
    return True, None, clean


def _ensure_loaded():
    global _LOADED
    if _LOADED:
        return
    with _LOCK:
        if _LOADED:
            return
        for sym in VALID_SYMS:
            p = _persist_path(sym)
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    ok, _, clean = validate(raw)
                    if ok and clean:
                        _STORE[sym] = clean
                except Exception:
                    pass
        _LOADED = True


def _save(clean: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    p = _persist_path(clean["symbol"])
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, p)


def ingest(doc: dict, received_ts: float | None = None, persist: bool = True) -> dict:
    _ensure_loaded()
    ok, err, clean = validate(doc)
    if not ok or clean is None:
        return {"ok": False, "error": err or "invalid payload"}
    ts = received_ts if received_ts is not None else time.time()
    clean["received_ts"] = round(float(ts), 3)
    clean["received_bj"] = now_bj_str(ts)
    with _LOCK:
        prev = _STORE.get(clean["symbol"])
        # Merge snapshots if same trading_day so an incremental push never drops earlier points,
        # while a full-day resend cleanly replaces/unions everything.
        if prev and prev.get("trading_day") == clean["trading_day"]:
            merged: dict[int, dict] = {}
            for s in prev.get("snapshots") or []:
                merged[s["t"] // 300] = s
            for s in clean.get("snapshots") or []:
                b = s["t"] // 300
                if b not in merged or s["t"] >= merged[b]["t"]:
                    merged[b] = s
            clean["snapshots"] = [merged[k] for k in sorted(merged)]
            rth_snaps = [s for s in clean["snapshots"] if s.get("rth")]
            if rth_snaps:
                clean["started_bj"] = now_bj_str(rth_snaps[0]["t"])
        _STORE[clean["symbol"]] = clean
    if persist:
        try:
            _save(clean)
        except Exception:
            pass
    return {
        "ok": True,
        "symbol": clean["symbol"],
        "trading_day": clean["trading_day"],
        "count": len(clean["snapshots"]),
        "rth_count": sum(1 for s in clean["snapshots"] if s.get("rth")),
        "pushed_bj": clean["pushed_bj"],
        "started_bj": clean["started_bj"],
    }


def clear():
    global _LOADED
    with _LOCK:
        _STORE.clear()
        _LOADED = True


def is_fresh(doc: dict | None, now: datetime | None = None, now_ts: float | None = None) -> tuple[bool, str | None]:
    if not doc:
        return False, "尚无推送数据"
    ts_now = now_ts if now_ts is not None else time.time()
    ref_ts = _fnum(doc.get("pushed_ts")) or _fnum(doc.get("received_ts")) or 0.0
    age = max(0.0, ts_now - ref_ts)
    rth = in_rth(now)
    limit = RTH_STALE_SEC if rth else OFFHOURS_STALE_SEC
    if age > limit:
        mins = int(age // 60)
        return False, f"数据已过期（距上次推送 {mins} 分钟）"
    return True, None


def get_symbol(sym: str) -> dict | None:
    _ensure_loaded()
    with _LOCK:
        doc = _STORE.get(str(sym or "").upper())
        return json.loads(json.dumps(doc)) if doc else None


def status(sym: str | None = None, now: datetime | None = None, now_ts: float | None = None) -> dict:
    _ensure_loaded()
    syms = [str(sym).upper()] if sym else list(VALID_SYMS)
    out = {}
    for s in syms:
        doc = get_symbol(s)
        if not doc:
            out[s] = {"present": False, "fresh": False, "count": 0, "rth_count": 0}
        else:
            fresh, reason = is_fresh(doc, now=now, now_ts=now_ts)
            snaps = doc.get("snapshots") or []
            out[s] = {
                "present": True,
                "fresh": fresh,
                "stale_reason": reason,
                "trading_day": doc.get("trading_day"),
                "count": len(snaps),
                "rth_count": sum(1 for x in snaps if x.get("rth")),
                "pushed_bj": doc.get("pushed_bj"),
                "started_bj": doc.get("started_bj"),
                "expiries_used": doc.get("expiries_used") or [],
                "expiry_0dte": doc.get("expiry_0dte"),
            }
    return out[syms[0]] if sym else out


# ── Gap-aware chart series builder ───────────────────────────────────────────

def build_chart_series(doc: dict | None, max_gap_sec: int = DEFAULT_MAX_GAP_SEC) -> dict:
    """Build dots, cumulative turnover drift estimate, and 5m volume estimate from RTH snapshots.

    Strict anti-fabrication rules:
    - Only RTH snapshots are plotted on the intraday time series.
    - Missing intervals (> max_gap_sec) are flagged with gap=True so lines break visibly.
    - 5m volume deltas are None on the first point and immediately after any gap.
    """
    if not doc:
        return {
            "dots": [],
            "drift_est": [],
            "flow_est": [],
            "rth_count": 0,
            "gaps_count": 0,
            "started_bj": None,
        }
    snaps = [s for s in (doc.get("snapshots") or []) if s.get("rth")]
    snaps.sort(key=lambda x: x["t"])
    dots = []
    drift_est = []
    flow_est = []
    gaps_count = 0
    prev = None
    for s in snaps:
        t = int(s["t"])
        is_gap = prev is not None and (t - int(prev["t"])) > max_gap_sec
        if is_gap:
            gaps_count += 1
        for st in s.get("strikes") or []:
            if len(st) >= 2 and st[1]:
                dots.append({"t": t, "k": st[0], "gex": st[1]})
        ct = float(s.get("call_turn") or 0.0)
        pt = float(s.get("put_turn") or 0.0)
        drift_est.append({
            "t": t,
            "call_turn": round(ct, 2),
            "put_turn": round(pt, 2),
            "net_turn": round(ct - pt, 2),
            "gap": is_gap,
        })
        if prev is None or is_gap:
            flow_est.append({
                "t": t,
                "d_call_vol": None,
                "d_put_vol": None,
                "d_net_vol": None,
                "gap": is_gap,
            })
        else:
            dc = max(0, int(s.get("call_vol") or 0) - int(prev.get("call_vol") or 0))
            dp = max(0, int(s.get("put_vol") or 0) - int(prev.get("put_vol") or 0))
            flow_est.append({
                "t": t,
                "d_call_vol": dc,
                "d_put_vol": dp,
                "d_net_vol": dc - dp,
                "gap": False,
            })
        prev = s
    started_bj = now_bj_str(snaps[0]["t"]) if snaps else None
    return {
        "dots": dots,
        "drift_est": drift_est,
        "flow_est": flow_est,
        "rth_count": len(snaps),
        "gaps_count": gaps_count,
        "started_bj": started_bj,
    }
