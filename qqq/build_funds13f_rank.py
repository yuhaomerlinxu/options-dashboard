#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build qqq/funds13f_rank.json: hedge-fund 13F ranking + 13F-replication 3-year return.

Sources
- 13F holdings: SEC Form 13F-HR information tables, read through the public parser 13f.info
  (https://13f.info/manager/<CIK>, holdings JSON https://13f.info/data/13f/<accession>).
  SEC EDGAR itself answered this box with 403 "undeclared automated tool"; no bypass was attempted.
- Prices: Yahoo Finance daily closes adjusted for splits and dividends (yfinance, auto_adjust=True).

Method (13F replication, NOT the fund's real return)
- Long positions only: rows with a Put/Call flag, debt principal rows, warrants and rights are excluded.
- Positions are aggregated by CUSIP (share classes stay separate).
- Quarter q's portfolio is held from the close of its filing date to the close of the next quarter's
  filing date; the last quarter (2026-Q3) is held from its filing date to the latest close.
- Weights = reported 13F market values at quarter end (not drifted).
- A position counts as covered when it has a price on/before the entry date and a price afterwards;
  if it stops trading inside the interval its last close is used as the exit price.
- Interval return = covered-value-weighted average of position returns (uncovered value excluded,
  weights renormalised). Intervals are chained. Coverage = covered value / long value.
- If any interval has coverage < 80%, or value-weighted coverage < 90%, the return is shown as —.

Usage: python3 qqq/build_funds13f_rank.py [--cache DIR] [--refresh]
Raw downloads are cached in DIR (default /workspace/funds13f) so reruns only fetch missing files.
"""
from __future__ import annotations
import argparse, collections, datetime as dt, json, os, re, sys, time, urllib.request

UA = "Mozilla/5.0 (compatible; OptionsDashboard research; contact via github yuhaomerlinxu/options-dashboard)"
BASE = "https://13f.info"

# id, display name, manager, CIK(s). CIKs were taken from 13f.info manager search results.
FUNDS = [
    ("duquesne", "Duquesne Family Office", "Stanley Druckenmiller", ["0001536411"]),
    ("whalerock", "Whale Rock", "Alex Sacerdote", ["0001387322"]),
    ("paulson", "Paulson & Co", "John Paulson", ["0001035674"]),
    ("elliott", "Elliott Management", "Paul Singer", ["0001791786"]),
    ("d1", "D1 Capital", "Daniel Sundheim", ["0001747057"]),
    ("maverick", "Maverick Capital", "Lee Ainslie", ["0000934639"]),
    ("glenview", "Glenview Capital", "Larry Robbins", ["0001138995"]),
    ("semper", "Semper Augustus", "Chris Bloomstran", ["0001115373"]),
    ("sachem", "Sachem Head", "Scott Ferguson", ["0001582090"]),
    ("appaloosa", "Appaloosa", "David Tepper", ["0001656456"]),
    ("coatue", "Coatue", "Philippe Laffont", ["0001135730"]),
    ("himalaya", "Himalaya Capital", "Li Lu", ["0001709323"]),
    ("tci", "TCI Fund Management", "Chris Hohn", ["0001647251"]),
    # Pershing Square Capital Management (0001336528) filed 13F-NT from 2026-Q2: holdings are reported by
    # Pershing Square Inc. (0002026053) since then.
    ("pershing", "Pershing Square", "Bill Ackman", ["0001336528", "0002026053"]),
    ("berkshire", "Berkshire Hathaway", "Warren Buffett", ["0001067983"]),
    ("thirdpoint", "Third Point", "Daniel Loeb", ["0001040273"]),
    ("tiger", "Tiger Global", "Chase Coleman", ["0001167483"]),
    ("lonepine", "Lone Pine", "Steve Mandel", ["0001061165"]),
    ("viking", "Viking Global", "Andreas Halvorsen", ["0001103804"]),
    ("baupost", "Baupost", "Seth Klarman", ["0001061768"]),
    ("bridgewater", "Bridgewater", "Ray Dalio", ["0001350694"]),
    ("renaissance", "Renaissance Technologies", "Renaissance Technologies", ["0001037389"]),
    ("citadel", "Citadel Advisors", "Ken Griffin", ["0001423053"]),
    ("millennium", "Millennium", "Israel Englander", ["0001273087"]),
    ("point72", "Point72", "Steve Cohen", ["0001603466"]),
    ("deshaw", "D.E. Shaw", "David Shaw", ["0001009207"]),
]
DROPPED = [
    ("Greenlight Capital", "0001079114", "13f.info 上最后一份 13F 是 2023-Q4（2024-02-14 提交），没有 2026-09-30 的报告"),
    ("Scion Asset Management", "0001649339", "13f.info 上最后一份 13F 是 2025-Q3（2025-11-03 提交），之后没有申报"),
]
NO_RETURN = {k: "持仓数千个，且期权和套保仓位占比高，按 13F 多头复制的收益容易失真，因此不计算"
             for k in ("citadel", "millennium", "renaissance", "bridgewater", "point72", "deshaw")}
# Restatement rows carry the amendment date. For the rebalance date use the original filing date when
# the original is still listed; otherwise use the filing date most of the tracked funds used for that
# quarter (the 13F deadline), and record that on the page.
QUARTERS = ["2023-Q3","2023-Q4","2024-Q1","2024-Q2","2024-Q3","2024-Q4","2025-Q1","2025-Q2","2025-Q3","2025-Q4","2026-Q1","2026-Q2","2026-Q3"]
PREV_OF_LATEST = "2026-Q2"
LATEST = "2026-Q3"

def get(url, binary=False):
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:
            if i == 2: raise
            time.sleep(2 + 3 * i)

def qkey(cell):
    m = re.match(r"Q(\d) (\d{4})", cell or "")
    return "%s-Q%s" % (m.group(2), m.group(1)) if m else None

def mdy(s):
    m, d, y = s.split("/")
    return "%04d-%02d-%02d" % (int(y), int(m), int(d))

def manager_rows(cache, cik, refresh):
    import html as H
    p = os.path.join(cache, "raw", "mgr_%s.html" % cik)
    if refresh or not os.path.exists(p):
        open(p, "wb").write(get(BASE + "/manager/" + cik)); time.sleep(0.5)
    h = open(p, encoding="utf-8").read()
    out = []
    for m in re.finditer(r"<tr[^>]*>(.*?)</tr>", h, flags=re.S):
        row = m.group(1)
        links = re.findall(r'href="(/13f/[^"]+)"', row)
        if not links: continue
        cells = [H.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c))).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S)]
        if len(cells) < 7: continue
        q = qkey(cells[0])
        if not q: continue
        link = links[0]
        kind = "new" if "new-holdings" in link else ("restatement" if "restatement" in link else "original")
        out.append({"q": q, "kind": kind, "form": cells[4], "filed": mdy(cells[5]) if "/" in cells[5] else None,
                    "acc": link.split("/")[2].split("-")[0], "link": link, "cik": cik,
                    "n_listed": cells[1], "value_listed_k": cells[2]})
    return out

def holdings(cache, acc, refresh):
    p = os.path.join(cache, "raw", "filings", "%s.json" % acc)
    if refresh or not os.path.exists(p):
        b = get(BASE + "/data/13f/" + acc); json.loads(b)
        open(p, "wb").write(b); time.sleep(0.4)
    return json.load(open(p))["data"]

def is_warrant(cls):
    c = (cls or "").upper()
    return c.startswith("*W") or c.startswith("RIGHT") or " W EXP" in c

def long_positions(rows):
    """Aggregate long (non-option, non-debt, non-warrant) rows by CUSIP."""
    pos = {}
    opt_val = 0.0; opt_rows = 0
    for sym, name, cls, cusip, val, pct, sh, prin, opt in rows:
        val = float(val or 0) * 1000.0  # 13f.info values are in $000
        if opt:
            opt_rows += 1; opt_val += val; continue
        if prin:
            continue
        if is_warrant(cls):
            continue
        k = cusip
        p = pos.setdefault(k, {"sym": sym or "", "name": name or "", "cls": cls or "", "cusip": cusip, "value": 0.0, "shares": 0.0})
        p["value"] += val
        p["shares"] += float(sh or 0)
        if not p["sym"] and sym: p["sym"] = sym
    return pos, opt_rows, opt_val

def build_quarters(cache, ciks, refresh):
    rows = []
    for c in ciks:
        rows += manager_rows(cache, c, refresh)
    byq = collections.defaultdict(list)
    for r in rows:
        # 13f.info shows a restatement in place of the original; its form cell reads "RESTATEMENT".
        if r["form"].startswith("13F-HR") or r["kind"] in ("restatement", "new"):
            byq[r["q"]].append(r)
    res = {}
    for q, L in byq.items():
        if len(ciks) > 1:
            # Pershing: old filer through 2026-Q1, Pershing Square Inc. from 2026-Q2
            if q >= "2026-Q2":
                L = [r for r in L if r["cik"] == ciks[1]]
            else:
                L = [r for r in L if r["cik"] == ciks[0]]
        if not L: continue
        rest = [r for r in L if r["kind"] == "restatement"]
        orig = [r for r in L if r["kind"] == "original"]
        base = sorted(rest or orig, key=lambda r: r["filed"])[-1] if (rest or orig) else None
        if base is None: continue
        first_filed = min(r["filed"] for r in (orig or [base]))
        parts = [holdings(cache, base["acc"], refresh)]
        adds = [r for r in L if r["kind"] == "new"]
        for a in adds:
            parts.append(holdings(cache, a["acc"], refresh))
        allrows = [x for p in parts for x in p]
        pos, opt_rows, opt_val = long_positions(allrows)
        res[q] = {"q": q, "acc": base["acc"], "filed": first_filed, "base_filed": base["filed"],
                  "form": "13F-HR/A（重述）" if base["kind"] == "restatement" else base["form"],
                  "rebalance_note": None,
                  "amendments": [{"acc": a["acc"], "kind": a["kind"], "filed": a["filed"]} for a in adds] +
                                ([{"acc": base["acc"], "kind": "restatement", "filed": base["filed"]}] if base["kind"] == "restatement" else []),
                  "cik": base["cik"], "link": BASE + base["link"],
                  "sec_url": "https://www.sec.gov/Archives/edgar/data/%d/%s/%s-index.html" % (int(base["cik"]), base["acc"], base["acc"][:10] + "-" + base["acc"][10:12] + "-" + base["acc"][12:]),
                  "pos": pos, "opt_rows": opt_rows, "opt_val": opt_val, "rows": len(allrows)}
    return res

def load_prices(cache, syms, refresh):
    import pandas as pd, yfinance as yf
    pdir = os.path.join(cache, "prices"); os.makedirs(pdir, exist_ok=True)
    syms = sorted(set(syms))
    frames = []
    have = set()
    if not refresh:
        for f in sorted(os.listdir(pdir)):
            if f.endswith(".pkl"):
                df = pd.read_pickle(os.path.join(pdir, f)); frames.append(df); have |= set(map(str, df.columns))
    missing = [s for s in syms if s not in have]
    B = 250
    n = len([f for f in os.listdir(pdir) if f.endswith(".pkl")])
    for i in range(0, len(missing), B):
        batch = missing[i:i+B]
        d = yf.download(batch, start="2023-10-01", end=(dt.date.today() + dt.timedelta(days=1)).isoformat(),
                        auto_adjust=True, progress=False, threads=True)
        close = d["Close"] if hasattr(d.columns, "levels") else d[["Close"]].rename(columns={"Close": batch[0]})
        close.to_pickle(os.path.join(pdir, "r%03d_%d.pkl" % (n, i))); frames.append(close)
        time.sleep(1)
    # Symbols missed by the bulk download (e.g. Yahoo rate limits) are filled from the
    # Yahoo chart endpoint cache <cache>/chart/series.pkl (same adjusted closes).
    cp = os.path.join(cache, "chart", "series.pkl")
    if os.path.exists(cp):
        extra = pd.read_pickle(cp)
        if extra:
            frames.append(pd.DataFrame(extra))
    # Gaps are filled from Longbridge read-only daily history (forward-adjusted, matches Yahoo
    # adjusted closes) cached in <cache>/lb/series.pkl.
    lp = os.path.join(cache, "lb", "series.pkl")
    if os.path.exists(lp):
        lb = pd.read_pickle(lp)
        if lb:
            frames.append(pd.DataFrame(lb))
    frames = [f.dropna(axis=1, how="all") for f in frames]
    merged = {}
    for f in frames:
        for c in f.columns:
            s_ = f[c].dropna()
            # keep the longest series when a symbol appears in more than one cache
            if str(c) not in merged or len(s_) > len(merged[str(c)]):
                merged[str(c)] = s_
    px = pd.DataFrame(merged)
    px.index = pd.to_datetime(px.index).tz_localize(None) if getattr(px.index, "tz", None) is not None else pd.to_datetime(px.index)
    return px.sort_index()

def price_at(px, sym, day, stale_days=7):
    """Last close on or before day; None if missing or older than stale_days."""
    import pandas as pd
    if sym not in px.columns: return None, None
    s = px[sym].loc[:pd.Timestamp(day)].dropna()
    if s.empty: return None, None
    last = s.index[-1]
    if (pd.Timestamp(day) - last).days > stale_days: return None, last
    return float(s.iloc[-1]), last

def last_price_between(px, sym, start, end):
    import pandas as pd
    s = px[sym].loc[:pd.Timestamp(end)].dropna()
    s = s[s.index > pd.Timestamp(start)]
    if s.empty: return None
    return float(s.iloc[-1])

def replicate(qs, px, end_day):
    import pandas as pd
    idx = 1.0; curve = []; cover_w = 0.0; cover_tot = 0.0; min_cov = 1.0; legs = []
    start_day = qs[0]["filed"]
    curve.append([start_day, 1.0])
    for i, Q in enumerate(qs):
        d0 = Q["filed"]
        d1 = qs[i+1]["filed"] if i + 1 < len(qs) else end_day
        tot = sum(p["value"] for p in Q["pos"].values())
        cov = 0.0; acc = 0.0; stopped = 0
        for p in Q["pos"].values():
            if p["value"] <= 0: continue
            sym = p["sym"].replace(".", "-")
            p0, _ = price_at(px, sym, d0)
            if p0 is None or p0 <= 0: continue
            p1, _ = price_at(px, sym, d1)
            if p1 is None:
                p1 = last_price_between(px, sym, d0, d1)
                if p1 is None: continue
                stopped += 1
            cov += p["value"]; acc += p["value"] * (p1 / p0 - 1.0)
        c = cov / tot if tot else 0.0
        r = acc / cov if cov else 0.0
        idx *= (1.0 + r)
        days = (dt.date.fromisoformat(d1) - dt.date.fromisoformat(d0)).days
        cover_w += c * max(days, 1); cover_tot += max(days, 1)
        min_cov = min(min_cov, c)
        legs.append({"q": Q["q"], "from": d0, "to": d1, "ret": round(r, 6), "coverage": round(c, 4), "stopped": stopped})
        curve.append([d1, round(idx, 6)])
    total = idx - 1.0
    days = (dt.date.fromisoformat(end_day) - dt.date.fromisoformat(start_day)).days
    ann = (idx ** (365.25 / days) - 1.0) if days > 0 and idx > 0 else None
    wcov = cover_w / cover_tot if cover_tot else 0.0
    ok = min_cov >= 0.80 and wcov >= 0.90
    return {"total": total, "ann": ann, "days": days, "start": start_day, "end": end_day,
            "coverage": wcov, "min_coverage": min_cov, "ok": ok, "curve": curve, "legs": legs}

def fmt_period(q):
    y, qq = q.split("-Q")
    return {"1": "%s-03-31", "2": "%s-06-30", "3": "%s-09-30", "4": "%s-12-31"}[qq] % y

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", default="/workspace/funds13f")
    ap.add_argument("--refresh", action="store_true", help="re-download manager pages and filings")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "funds13f_rank.json"))
    a = ap.parse_args()
    os.makedirs(os.path.join(a.cache, "raw", "filings"), exist_ok=True)
    funds = {}
    for fid, name, mgr, ciks in FUNDS:
        funds[fid] = build_quarters(a.cache, ciks, a.refresh)
        print(fid, sorted(funds[fid])[-1], len(funds[fid]), flush=True)
    # Rebalance dates for quarters whose only listed filing is a later restatement.
    modal = {}
    for q in QUARTERS:
        c = collections.Counter(Q[q]["filed"] for Q in funds.values() if q in Q and not Q[q]["form"].startswith("13F-HR/A"))
        if c: modal[q] = c.most_common(1)[0][0]
    for fid, Q in funds.items():
        for q, d in Q.items():
            if d["form"].startswith("13F-HR/A") and q in modal and d["filed"] > modal[q]:
                d["rebalance_note"] = "该季只有重述申报（%s 提交），调仓日按同期多数基金的提交日 %s 计算" % (d["filed"], modal[q])
                d["filed"] = modal[q]
    syms = set()
    for fid, Q in funds.items():
        for q, d in Q.items():
            if q < "2023-Q3": continue
            for p in d["pos"].values():
                if p["sym"]: syms.add(p["sym"].replace(".", "-"))
    px = load_prices(a.cache, syms | {"SPY"}, False)
    end_day = px.dropna(how="all").index[-1].date().isoformat()
    out_funds = []
    for fid, name, mgr, ciks in FUNDS:
        Q = funds[fid]
        if LATEST not in Q:
            print("skip", fid, "no", LATEST); continue
        L = Q[LATEST]; P = Q.get(PREV_OF_LATEST)
        tot = sum(p["value"] for p in L["pos"].values())
        srt = sorted(L["pos"].values(), key=lambda p: -p["value"])
        prev = P["pos"] if P else {}
        ptot = sum(p["value"] for p in prev.values()) if P else 0
        def hold(p, rank):
            pv = prev.get(p["cusip"])
            if pv is None:
                ch = "新建仓" if P else "—"
                psh = None
            else:
                psh = pv["shares"]
                if psh:
                    d = p["shares"] / psh - 1
                    ch = "不变" if abs(d) < 0.0005 else ("%+.1f%%" % (d * 100))
                else:
                    ch = "—"
            return {"rank": rank, "sym": p["sym"], "name": p["name"], "cls": p["cls"], "value": round(p["value"]),
                    "weight": round(p["value"] / tot * 100, 2) if tot else None, "shares": int(p["shares"]),
                    "prev_shares": int(psh) if psh is not None else None,
                    "prev_weight": round(pv["value"] / ptot * 100, 2) if (pv and ptot) else None,
                    "chg": ch}
        top20 = [hold(p, i + 1) for i, p in enumerate(srt[:20])]
        exited = []
        if P:
            for c, pv in prev.items():
                if c not in L["pos"]:
                    exited.append({"sym": pv["sym"], "name": pv["name"], "prev_weight": round(pv["value"] / ptot * 100, 2) if ptot else None})
            exited.sort(key=lambda x: -(x["prev_weight"] or 0))
        seq = [Q[q] for q in QUARTERS if q in Q]
        rep = None
        skip = fid in NO_RETURN
        if not skip and len(seq) == len(QUARTERS):
            rep = replicate(seq, px, end_day)
        top20w = sum(p["value"] for p in srt[:20]) / tot * 100 if tot else None
        out_funds.append({
            "id": fid, "name": name, "manager": mgr, "cik": L["cik"],
            "initials": "".join(w[0] for w in re.findall(r"[A-Za-z0-9]+", name)[:2]).upper(),
            "period": fmt_period(LATEST), "quarter": LATEST, "filed": L["filed"], "form": L["form"],
            "accession": L["acc"], "source_url": L["link"], "sec_url": L["sec_url"],
            "amendments": L["amendments"],
            "rebalance_notes": [Q[q]["rebalance_note"] for q in QUARTERS if q in Q and Q[q].get("rebalance_note")],
            "value": round(tot), "holdings": len(L["pos"]),
            "opt_rows": L["opt_rows"], "opt_value": round(L["opt_val"]),
            "top20_weight": round(top20w, 1) if top20w is not None else None,
            "top5": [{"sym": h["sym"], "weight": h["weight"]} for h in top20[:5]],
            "top20": top20, "exited": exited[:10],
            "prev_period": fmt_period(PREV_OF_LATEST) if P else None,
            "prev_filed": P["filed"] if P else None,
            "tickers": sorted({p["sym"] for p in L["pos"].values() if p["sym"]}),
            "ret": None if rep is None else {
                "total": round(rep["total"] * 100, 1), "ann": round(rep["ann"] * 100, 1) if rep["ann"] is not None else None,
                "start": rep["start"], "end": rep["end"], "days": rep["days"],
                "coverage": round(rep["coverage"] * 100, 1), "min_coverage": round(rep["min_coverage"] * 100, 1),
                "ok": rep["ok"], "curve": rep["curve"],
                "legs": rep["legs"],
            },
            "quarters_used": [q["q"] for q in seq],
            "ret_skip_reason": NO_RETURN.get(fid),
        })
    spy = None
    try:
        st = next(f["ret"]["start"] for f in out_funds if f["ret"])
        p0, _ = price_at(px, "SPY", st); p1, _ = price_at(px, "SPY", end_day)
        spy = round((p1 / p0 - 1) * 100, 1)
    except Exception:
        pass
    bj = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    doc = {
        "built_bj": bj,
        "period": fmt_period(LATEST),
        "price_end": end_day,
        "source": "SEC Form 13F（经 13f.info 公开解析）；价格：Yahoo Finance 复权收盘价，缺口用长桥前复权日线补齐",
        "spy_same_window": spy,
        "funds": out_funds,
        "dropped": [{"name": n, "cik": c, "reason": r} for n, c, r in DROPPED],
    }
    json.dump(doc, open(a.out, "w"), ensure_ascii=False, separators=(",", ":"))
    print("wrote", a.out, os.path.getsize(a.out))

if __name__ == "__main__":
    main()
