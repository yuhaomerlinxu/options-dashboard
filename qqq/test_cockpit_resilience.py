"""Regression tests for /cockpit resilience: singleflight, sibling TF warm, Yahoo fallback, and fast cold build."""
import os
os.environ["COCKPIT_NO_BG"] = "1"
os.environ["COCKPIT_SNAP_DIR"] = "/tmp/cockpit_snap_resilience_test"
import sys, time, shutil, threading
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cockpitapi as C
import recap5api as R5

ET = ZoneInfo("America/New_York")


def _reset():
    shutil.rmtree(C.SNAP_DIR, ignore_errors=True)
    with C._snap_lk:
        C._snap.clear()
        C._refreshing.clear()
        C._cold_inflight.clear()


def test_singleflight_cold_build():
    _reset()
    calls = {"n": 0}
    orig = C._build_payload

    def slow_build(sym, tf):
        calls["n"] += 1
        time.sleep(0.25)
        return {"ok": True, "symbol": sym, "tf": tf, "is_active": True, "bars": [{"n": 1}]}

    C._build_payload = slow_build
    try:
        results = [None, None, None]
        def worker(i):
            results[i] = C.payload("QQQ", "5m")
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
        for t in threads: t.start()
        for t in threads: t.join(timeout=5)
        assert calls["n"] == 1, f"expected 1 cold build, got {calls['n']}"
        assert all(r and r.get("ok") for r in results), f"unexpected results: {results}"
        print("OK  test_singleflight_cold_build (3 concurrent callers -> 1 build)")
    finally:
        C._build_payload = orig


def test_longbridge_failure_falls_back_to_yahoo():
    _reset()
    orig_r5 = R5.payload
    orig_cli = R5._cli_json
    orig_qf = R5._quote_full
    orig_q = R5._quote
    orig_htf = C._fetch_higher_tf

    def boom(*a, **k):
        raise RuntimeError("OpenApiException: connections limitation is hit, limit = 10, online = 10")

    R5.payload = boom
    R5._cli_json = boom
    R5._quote_full = boom
    R5._quote = boom
    C._fetch_higher_tf = lambda *a, **k: []
    try:
        t0 = time.time()
        pl = C.payload("QQQ", "5m")
        dt = time.time() - t0
        assert pl.get("ok"), f"fallback failed: {pl.get('error')}"
        assert len(pl.get("bars") or []) >= 50, f"too few fallback bars: {len(pl.get('bars') or [])}"
        assert dt < 10.0, f"fallback too slow: {dt:.2f}s"
        # Sibling TFs should also be populated
        with C._snap_lk:
            assert ("QQQ", "15m") in C._snap and ("QQQ", "1h") in C._snap, "sibling TFs not populated"
        print(f"OK  test_longbridge_failure_falls_back_to_yahoo ({dt:.2f}s, bars={len(pl['bars'])}, proxy_note={pl.get('proxy_note','')[:30]})")
    finally:
        R5.payload = orig_r5
        R5._cli_json = orig_cli
        R5._quote_full = orig_qf
        R5._quote = orig_q
        C._fetch_higher_tf = orig_htf


if __name__ == "__main__":
    test_singleflight_cold_build()
    test_longbridge_failure_falls_back_to_yahoo()
    print("ALL RESILIENCE TESTS PASSED")
