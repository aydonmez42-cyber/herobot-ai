#!/usr/bin/env python3
"""
MEVCUT ROBOT SISTEMININ (canli paper kurallariyla) BTC / ETH uzerinde geriye donuk testi.

backtest_tf.py yalniz Supertrend donusunu test eder. Bu betik robotun GERCEK motorunu mum mum tekrar oynatir:
  - Sinyal kaynaklari ve sirasi: ST+UT birlesik (CONF) -> Supertrend (ST/RE) -> UT Bot ikinci sans (UT)   (supertrend_signal.py)
  - Saat basi tarama (15 dk kapanmis mumlar, son 4 mum penceresi), son 300 kapanmis mum gecmisi
  - Giris filtreleri: entry_allowed (son mum cizginin dogru tarafi, STOP_TOO_FAR, ATR_TOO_HIGH, OVEREXTENDED, LATE_ENTRY/PULLBACK ...)
    + goreli hacim filtresi (ST_MIN_REL_VOL) + risk tavanli boyut (position_notional)
  - Cikis: sts.check_exit (acil stop, kilit basamaklari + ATR izleyen kilit, Supertrend ters donus stopu)
  - Ayni anda tek pozisyon / sembol, ortak bakiye (bilesik), her islemde komisyon+kayma (--fee, yon basina %)
Not: BTC rejim kapisi atlanir (yalniz BTC ve ETH testinde 2 pozisyon siniri zaten hic devreye girmez). Yeni listeleme kontrolu yok.
Giris: sinyal taramasi yapilan saat basinda, bir sonraki 15 dk mumun ACILIS fiyatindan. Mum ici: once aleyhe hareket sayilir (temkinli).

Kullanim (proje klasorunde, supertrend_signal.py ve indicators.py yan yana):
    python3 backtest_sistem.py                       # BTCUSDT,ETHUSDT, 365 gun
    python3 backtest_sistem.py --days 730 --fee 0.06
    python3 backtest_sistem.py --symbols BTCUSDT --days 180 --csv islemler.csv
    python3 backtest_sistem.py --selftest            # internetsiz hizli kontrol (sentetik veri)
Ortam degiskenleri (ST_MULT, ST_LOCK_TIERS, ST_MAX_ATR_PCT ...) robottaki gibi calisir; denemek icin onlari degistirin.
"""
import argparse, json, sys, time, urllib.request, urllib.parse
import numpy as np
import pandas as pd
import supertrend_signal as sts

def _fast_supertrend(high, low, close, period=10, multiplier=3.0, src=None, atr_method="rma"):
    """indicators.supertrend ile AYNI mantik (sonuclar ozdes), numpy ile ~100x hizli; yalniz backtest icin."""
    h = high.to_numpy(float); l = low.to_numpy(float); c = close.to_numpy(float); n = len(c)
    pc = np.r_[np.nan, c[:-1]]
    tr = np.fmax(np.fmax(h - l, np.abs(h - pc)), np.abs(l - pc))
    tr[0] = h[0] - l[0]
    if str(atr_method).lower() == "sma":                        # TradingView: "Change ATR Calculation Method?" isaretsiz = TR'nin basit ortalamasi
        atr = pd.Series(tr).rolling(period, min_periods=period).mean().to_numpy()
    else:
        atr = pd.Series(tr).ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean().to_numpy()
    mid = (h + l) / 2.0 if src is None else src.to_numpy(float)
    bu = mid + multiplier * atr; bl = mid - multiplier * atr
    fu = bu.copy(); fl = bl.copy()
    for i in range(1, n):
        if np.isnan(atr[i]):
            continue
        pfu, pfl, pcl = fu[i - 1], fl[i - 1], c[i - 1]
        fu[i] = bu[i] if (np.isnan(pfu) or bu[i] < pfu or pcl > pfu) else pfu
        fl[i] = bl[i] if (np.isnan(pfl) or bl[i] > pfl or pcl < pfl) else pfl
    d = np.full(n, np.nan); st = np.full(n, np.nan)
    ok = np.where(~np.isnan(atr))[0]
    if len(ok):
        k0 = ok[0]
        d[k0] = 1 if c[k0] >= fl[k0] else -1
        st[k0] = fl[k0] if d[k0] == 1 else fu[k0]
        for i in range(k0 + 1, n):
            if np.isnan(atr[i]):
                continue
            if d[i - 1] == 1:
                if c[i] < fl[i]: d[i] = -1; st[i] = fu[i]
                else: d[i] = 1; st[i] = fl[i]
            else:
                if c[i] > fu[i]: d[i] = 1; st[i] = fl[i]
                else: d[i] = -1; st[i] = fu[i]
    return pd.DataFrame({"supertrend": st, "supertrend_direction": d}, index=close.index)


if not getattr(sts, '_bt_fast', False):
    sts.supertrend = _fast_supertrend; sts._bt_fast = True
FAPI = "https://fapi.binance.com"
BAR_MIN = 15
WINDOW = 300                    # robotun gecmis mum sayisi (fetch_cached(..., 300))


def _get(path, params):
    url = FAPI + path + "?" + urllib.parse.urlencode(params)
    for k in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "bt"}), timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            code = getattr(e, "code", None)
            if code == 418:
                print(">>> Binance IP yasagi (418). Yasak bitmeden tekrar calistirmayin.", file=sys.stderr); sys.exit(2)
            time.sleep(30 * (k + 1) if code == 429 else 1.5)
    raise RuntimeError("istek basarisiz: " + url)


def fetch(symbol, days):
    need = int(days * 1440 / BAR_MIN) + WINDOW + 5
    end = int(time.time() * 1000); rows = []
    while len(rows) < need:
        chunk = _get("/fapi/v1/klines", {"symbol": symbol, "interval": "15m", "limit": 1000, "endTime": end})
        if not chunk:
            break
        rows = chunk + rows; end = chunk[0][0] - 1; time.sleep(0.15)
        if len(chunk) < 1000:
            break
    rows = rows[-need:][:-1]                                   # kapanmamis son mumu at
    df = pd.DataFrame(rows).iloc[:, :7]
    df.columns = ["t", "open", "high", "low", "close", "volume", "close_time"]
    df.index = pd.to_datetime(df["close_time"], unit="ms", utc=True)          # robot gibi: index = close_time
    return df[["open", "high", "low", "close", "volume"]].astype(float)


VISION = "https://data.binance.vision/data/futures/um"


def _vision_get(url):
    """data.binance.vision statik dosya sunucusu: API agirlik limiti / IP yasagi (418) yok. 404 -> None."""
    for k in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "bt"}), timeout=60) as r:
                return r.read()
        except Exception as e:
            if getattr(e, "code", None) == 404:
                return None
            time.sleep(2 * (k + 1))
    return None


def _vision_parse(raw):
    import io, zipfile
    z = zipfile.ZipFile(io.BytesIO(raw))
    df = pd.read_csv(z.open(z.namelist()[0]), header=None)
    if not str(df.iloc[0, 0]).strip().isdigit():                 # bazi dosyalarda baslik satiri var
        df = df.iloc[1:]
    df = df.iloc[:, :7].apply(pd.to_numeric, errors="coerce").dropna()
    df.columns = ["t", "open", "high", "low", "close", "volume", "close_time"]
    ct = df["close_time"].astype("int64")
    if ct.iloc[0] > 10 ** 14:                                    # mikrosaniye -> milisaniye
        ct = ct // 1000
    df["close_time"] = ct
    return df


def fetch_vision(symbol, days):
    """Gecmis mumlari data.binance.vision'dan indirir (aylik + gunluk zip). Binance API'sine istek atmaz."""
    need = int(days * 1440 / BAR_MIN) + WINDOW + 5
    today = pd.Timestamp.now(tz="UTC").normalize()
    start = today - pd.Timedelta(days=days + 6)
    parts = []; m = start.replace(day=1)
    while m < today.replace(day=1):                             # tamamlanmis aylar
        ym = m.strftime("%Y-%m")
        raw = _vision_get(f"{VISION}/monthly/klines/{symbol}/15m/{symbol}-15m-{ym}.zip")
        if raw:
            parts.append(_vision_parse(raw))
        else:                                                    # aylik yoksa gunluk dene
            for d in pd.date_range(m, m + pd.offsets.MonthEnd(0), freq="D"):
                if d >= today: break
                raw = _vision_get(f"{VISION}/daily/klines/{symbol}/15m/{symbol}-15m-{d.strftime('%Y-%m-%d')}.zip")
                if raw: parts.append(_vision_parse(raw))
        m = (m + pd.offsets.MonthBegin(1))
    for d in pd.date_range(today.replace(day=1), today - pd.Timedelta(days=1), freq="D"):   # icinde bulunulan ay: dunun dosyasina kadar
        raw = _vision_get(f"{VISION}/daily/klines/{symbol}/15m/{symbol}-15m-{d.strftime('%Y-%m-%d')}.zip")
        if raw: parts.append(_vision_parse(raw))
    if not parts:
        raise RuntimeError(f"{symbol}: data.binance.vision'dan veri alinamadi (sembol adi/erisim kontrol edin)")
    df = pd.concat(parts).drop_duplicates("close_time").sort_values("close_time")
    df = df.iloc[-need:]
    df.index = pd.to_datetime(df["close_time"], unit="ms", utc=True)
    return df[["open", "high", "low", "close", "volume"]].astype(float)


def synth(symbol, days):
    rng = np.random.RandomState(abs(hash(symbol)) % 1000)
    n = int(days * 96) + WINDOW + 5
    r = rng.randn(n) * 0.004 + np.sin(np.arange(n) / 700.0) * 0.0006
    c = 100 * np.exp(np.cumsum(r)); o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) * (1 + np.abs(rng.randn(n)) * 0.002); l = np.minimum(o, c) * (1 - np.abs(rng.randn(n)) * 0.002)
    v = np.abs(rng.randn(n)) * 100 + 50
    idx = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC") + pd.Timedelta(minutes=14, seconds=59, milliseconds=999)
    return pd.DataFrame({"open": o, "high": h, "low": l, "close": c, "volume": v}, index=idx)


def candidates(ind):
    """Robot sirasiyla aday sinyaller: CONF, ST, UT."""
    out = []
    try:
        cf = sts.confluence_signal(ind)
        if cf:
            cf = dict(cf); cf["conf"] = True; out.append(("CONF", cf))
    except Exception:
        pass
    try:
        s = sts.latest_entry_signal(ind)
        if s:
            out.append(("ST", s))
    except Exception:
        pass
    try:
        u = sts.ut_entry_signal(ind)
        if u:
            u = dict(u); u["ut"] = True; out.append(("UT", u))
    except Exception:
        pass
    return out


def run(data, equity0, fee, warm_scan=True, scan_min=15, max_pos=10, max_dir=0, skip=(), cand_cache=None, exit_hook=None, entry_filter=None, extra_cands=None, exit_rule=None):
    syms = list(data)
    n = min(len(d) for d in data.values())
    for s in syms:
        data[s] = data[s].iloc[-n:]
    idx = data[syms[0]].index
    A = {s: {k: data[s][k].to_numpy() for k in ("open", "high", "low", "close")} for s in syms}
    equity = equity0; pos = {}; traded = {s: {"st": None, "ut": None, "sra": None} for s in syms}
    trades = []; rejects = {}; peak_eq = equity0; mdd = 0.0

    def rej(why):
        k = why.split("(")[0]; rejects[k] = rejects.get(k, 0) + 1

    for j in range(WINDOW, n - 1):
        # 1) acik pozisyonlari j. mumda yonet
        for s in list(pos):
            p = pos[s]
            if j < p["bar"]:
                continue
            df = data[s]; side = p["side"]; sign = 1.0 if side == "LONG" else -1.0
            o, h, l, c = A[s]["open"][j], A[s]["high"][j], A[s]["low"][j], A[s]["close"][j]
            adverse = l if side == "LONG" else h; fav = h if side == "LONG" else l
            prev = df.iloc[max(0, j - WINDOW): j]                  # j'ye kadar KAPANMIS mumlar (j haric)
            if exit_hook: exit_hook(s)
            reason = sts.check_exit(p["pos"], prev, adverse) if len(prev) else None
            fill = None
            if reason is None:
                p["pos"]["peak_pct"] = max(float(p["pos"].get("peak_pct") or 0.0), sign * (fav - p["entry"]) / p["entry"] * 100.0)
                reason = sts.check_exit(p["pos"], df.iloc[max(0, j - WINDOW + 1): j + 1], c)
                if reason == "ST_STOP":
                    fill = sign * (c - p["entry"]) / p["entry"] * 100.0
            if reason is None and exit_rule is not None and str(p["kind"]).startswith("SRA") and exit_rule(s, side, j):
                reason = "SRA_EXIT"                                # gostergenin kendi cikis isareti (karsi Stoch bolgesi): kapanis fiyatindan
                fill = sign * (c - p["entry"]) / p["entry"] * 100.0
            if reason is not None:
                if fill is None:
                    if reason == "EMERGENCY_STOP":
                        fill = -sts.EMERGENCY_STOP_PCT
                    elif reason == "TRAIL_LOCK":
                        fill = float((p["pos"].get("exit_info") or {}).get("floor", 0.0))
                    elif reason == "TP":
                        fill = sts.TP_PCT
                    else:
                        fill = sign * (c - p["entry"]) / p["entry"] * 100.0
                net = fill - fee * 2.0
                usd = p["notional"] * net / 100.0
                equity += usd
                trades.append({"symbol": s, "side": side, "kind": p["kind"], "entry_time": p["t_in"], "exit_time": df.index[j],
                               "entry": p["entry"], "exit_pct": fill, "net_pct": net, "notional": p["notional"], "pnl_usd": usd,
                               "reason": reason, "bars": j - p["bar"], "sd_pct": p["sd"]})
                peak_eq = max(peak_eq, equity); mdd = min(mdd, equity - peak_eq)
                del pos[s]
        # 2) saat basi tarama (j mumu saat sinirinda kapanir)
        if (idx[j] + pd.Timedelta(milliseconds=1)).minute % scan_min != 0:
            continue
        for s in syms:
            if s in pos:
                continue
            if len(pos) >= max_pos:
                rej("MAX_POS"); continue
            if cand_cache is not None:
                cl = cand_cache[s].get(j)                          # onceden hesaplanmis aday sinyaller (varyanttan bagimsiz)
                ex = extra_cands.get(s, {}).get(j) if extra_cands else None
                if ex:
                    cl = list(cl or []) + ex                       # ek aday turu (SRA geri cekilme); mevcut adaylar once denenir
                if not cl:
                    continue
            else:
                cl = None
            ind = data[s].iloc[j - WINDOW + 1: j + 1]
            price = float(A[s]["open"][j + 1])                     # tarama aninda canli fiyat ~ yeni mumun acilisi
            for src, sig in (cl if cl is not None else candidates(ind)):
                if skip and (src in skip or sig["side"] in skip or f"{src}:{sig['side']}" in skip):
                    continue
                if max_dir and sum(1 for x in pos.values() if x["side"] == sig["side"]) >= max_dir:
                    rej("DIR_LIMIT"); continue
                key = "ut" if src == "UT" else ("sra" if src == "SRA" else "st")
                if src == "CONF":
                    if traded[s]["st"] == sig.get("st_time") or traded[s]["ut"] == sig.get("ut_time"):
                        continue
                elif traded[s][key] == sig["signal_time"]:
                    continue
                ok, why = sts.entry_allowed(sig, price, ind, symbol=s)
                if ok and entry_filter is not None and not entry_filter(s, sig["side"], j):
                    ok, why = False, "EK_FILTRE"
                if ok and sts.MIN_REL_VOL > 0 and sig.get("signal_time") is not None:
                    rv = sts.signal_rel_volume(ind, sig["signal_time"])
                    if rv is not None and rv < sts.MIN_REL_VOL:
                        ok, why = False, "LOW_VOLUME"
                lvl = sig.get("st") if sig.get("st") is not None else sig.get("level")
                notional = 0.0
                if ok:
                    open_nt = sum(x["notional"] for x in pos.values())
                    notional, w2 = sts.position_notional(equity, open_nt, price, lvl, 1000.0)
                    if notional <= 0:
                        ok, why = False, w2 or "SIZE"
                if not ok:
                    rej(why); continue
                sd = abs(price - float(lvl)) / price * 100.0 if lvl else float("nan")
                t_in = ind.index[-1] + pd.Timedelta(milliseconds=1)
                pos[s] = {"side": sig["side"], "entry": price, "notional": notional, "kind": sig.get("kind") or src, "t_in": t_in,
                          "bar": j + 1, "sd": sd,
                          "pos": {"side": sig["side"], "entry_price": price, "entry_time": t_in, "st_level": lvl, "peak_pct": 0.0}}
                if src == "CONF":
                    traded[s]["st"] = sig.get("st_time"); traded[s]["ut"] = sig.get("ut_time")
                else:
                    traded[s][key] = sig["signal_time"]
                break
    for s, p in pos.items():                                       # veri bitti: son kapanisla say
        c = A[s]["close"][n - 1]; sign = 1.0 if p["side"] == "LONG" else -1.0
        fill = sign * (c - p["entry"]) / p["entry"] * 100.0; net = fill - fee * 2.0; usd = p["notional"] * net / 100.0
        equity += usd
        trades.append({"symbol": s, "side": p["side"], "kind": p["kind"], "entry_time": p["t_in"], "exit_time": data[s].index[n - 1],
                       "entry": p["entry"], "exit_pct": fill, "net_pct": net, "notional": p["notional"], "pnl_usd": usd,
                       "reason": "OPEN_END", "bars": n - 1 - p["bar"], "sd_pct": p["sd"]})
    return pd.DataFrame(trades), rejects, equity, mdd


def summarize(tr, name):
    if tr.empty:
        return f"{name:<10} islem yok"
    net = tr["net_pct"].to_numpy(); win = net[net > 0]; los = net[net <= 0]
    pf = win.sum() / -los.sum() if los.sum() < 0 else float("inf")
    return (f"{name:<10} n={len(tr):<4} kazanma={100*len(win)/len(net):5.1f}%  ort={net.mean():+6.2f}%  medyan={np.median(net):+6.2f}%  "
            f"ort.kazanc={win.mean() if len(win) else 0:+6.2f}%  ort.kayip={los.mean() if len(los) else 0:+6.2f}%  PF={pf:5.2f}  "
            f"fiyat toplami={net.sum():+8.1f}%  USD={tr['pnl_usd'].sum():+10.0f}  en kotu={net.min():+6.1f}%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT"); ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--equity", type=float, default=10000.0, help="baslangic bakiyesi (USD)")
    ap.add_argument("--fee", type=float, default=0.05, help="yon basina komisyon+kayma %%")
    ap.add_argument("--csv", default="", help="islemleri CSV'ye yaz"); ap.add_argument("--out", default="sistem_sonuc")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--source", choices=["api", "vision"], default="api", help="vision: data.binance.vision (418/limit sorunu yok)")
    ap.add_argument("--scan-min", type=int, default=15, help="tarama araligi (dk): robot artik her 15 dk tarar")
    ap.add_argument("--max-pos", type=int, default=10); ap.add_argument("--max-dir", type=int, default=0, help="ayni yonde en fazla pozisyon (0=sinirsiz)")
    ap.add_argument("--skip", default="", help="atlanacak sinyaller: UT, CONF, ST, SHORT, LONG, CONF:SHORT, UT:SHORT ... (virgullu)")
    a = ap.parse_args()
    syms = [x.strip().upper() for x in a.symbols.split(",") if x.strip()]
    data = {}
    for s in syms:
        print(f"{s}: veri {'uretiliyor' if a.selftest else 'indiriliyor'}...", flush=True)
        data[s] = synth(s, a.days) if a.selftest else (fetch_vision(s, a.days) if a.source == 'vision' else fetch(s, a.days))
    bh = {s: (d["close"].iloc[-1] / d["close"].iloc[WINDOW] - 1) * 100 for s, d in data.items()}
    t0 = time.time()
    tr, rejects, eq, mdd = run(data, a.equity, a.fee, scan_min=a.scan_min, max_pos=a.max_pos, max_dir=a.max_dir, skip=tuple(x.strip() for x in a.skip.split(',') if x.strip()))
    lines = [f"MEVCUT SISTEM BACKTEST | {', '.join(syms)} | {a.days} gun | 15 dk mum, her {a.scan_min} dk tarama | komisyon+kayma %{a.fee}/yon | baslangic ${a.equity:,.0f}",
             f"Donem: {data[syms[0]].index[WINDOW].strftime('%Y-%m-%d')} -> {data[syms[0]].index[-1].strftime('%Y-%m-%d')}  (hesap suresi {time.time()-t0:.0f} sn)", ""]
    lines.append(summarize(tr, "TOPLAM"))
    for s in syms:
        lines.append(summarize(tr[tr.symbol == s] if not tr.empty else tr, s))
    if not tr.empty:
        lines += ["", f"Bitis bakiyesi: ${eq:,.0f}  ({(eq/a.equity-1)*100:+.1f}%)   en buyuk dusus (USD): ${mdd:,.0f}   al-tut: " + "  ".join(f"{s} {v:+.1f}%" for s, v in bh.items()), "", "Yone gore:"]
        for sd in ("LONG", "SHORT"):
            lines.append(summarize(tr[tr.side == sd], sd))
        lines += ["", "Cikis nedenine gore:"]
        for r, g in tr.groupby("reason"):
            lines.append(summarize(g, r[:10]) + f"  [{r}]")
        lines += ["", "Sinyal turune gore:"]
        for k, g in tr.groupby(tr["kind"].str.replace("RE_", "")):
            lines.append(summarize(g, str(k)[:10]))
        tr["ay"] = pd.to_datetime(tr["exit_time"]).dt.strftime("%Y-%m")
        lines += ["", "Aylik (cikis ayina gore):"]
        for m, g in tr.groupby("ay"):
            lines.append(f"  {m}: n={len(g):<3} fiyat%={g['net_pct'].sum():+7.1f}  USD={g['pnl_usd'].sum():+9.0f}")
    lines += ["", "Reddedilen sinyaller (neden: adet):"] + [f"  {k}: {v}" for k, v in sorted(rejects.items(), key=lambda x: -x[1])]
    lines += ["", "Gecmis performans gelecegi garanti etmez; sonuclar donem ve komisyon/kayma varsayimina duyarlidir."]
    txt = "\n".join(lines)
    print("\n" + txt)
    open(a.out + ".txt", "w", encoding="utf-8").write(txt)
    if a.csv and not tr.empty:
        tr.to_csv(a.csv, index=False); print("islemler:", a.csv)


if __name__ == "__main__":
    main()
