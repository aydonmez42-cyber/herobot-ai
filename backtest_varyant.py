#!/usr/bin/env python3
"""
VARYANT TARAMALI BACKTEST: kar kilidi / stop / sinyal filtresi / es zamanli pozisyon ayarlarini ayni veri uzerinde karsilastirir.

Amac: ortalama KAZANCI buyutmek, ortalama KAYBI kucultmek (isabet oranindan cok kazanc/kayip tutari).
Robotun GERCEK motorunu (backtest_sistem.run: sts.check_exit, entry_allowed, position_notional) mum mum tekrar oynatir;
her varyant yalniz ilgili ayari degistirir. Pozisyon boyutu DINAMIK (risk bazli: ST_RISK_PCT, ST_MAX_RISK_USD) - canli ayarinizla ayni.

Her varyant iki yariya ve dort ceyrege bolunerek dogrulanir: bir ayar ancak BASE'den iki yarida da iyiyse guvenilir sayilir.
En iyi tek sonuca bakmayin: "iki yarida da BASE'i gecen" ve islem sayisi yeterli (>=%70 BASE) olanlari secin.

Kullanim (proje klasorunde: supertrend_signal.py, indicators.py, backtest_sistem.py yan yana):
    python3 backtest_varyant.py --quick                  # 10 sembol, 180 gun (daha hizli)
    python3 backtest_varyant.py                          # 20 yuksek hacimli sembol, 365 gun
    python3 backtest_varyant.py --jobs 6 --fee 0.08      # 6 islemci, daha kotumser maliyet
    python3 backtest_varyant.py --combine                # tekli sonuclardan birlesik varyantlari da dener
    python3 backtest_varyant.py --selftest --days 40 --symbols BTCUSDT,ETHUSDT   # internetsiz kontrol
Ilk calistirma sinyalleri hesaplar ve 'bt_cache/' klasorune kaydeder (uzun surer); sonraki calistirmalar cok daha hizlidir.
Cikti: varyant_sonuc.txt (okunur ozet), varyant_sonuc.csv (tum metrikler), --save-trades ile varyant_islemler.csv.
Veri varsayilan olarak data.binance.vision'dan iner (API limiti/418 yok); --source api ile eski yol. Veri bir kez indirilip bt_cache/'e kaydedilir.
Not: Hacim/fiyat/tick filtreleri (LOW_24H_VOLUME vb.) burada yok; sembol listesi zaten yuksek hacimlidir. BTC rejim kapisi yok.
Gecmis performans gelecegi garanti etmez.
"""
import argparse, hashlib, os, pickle, sys, time
import numpy as np
import pandas as pd
import supertrend_signal as sts
import backtest_sistem as bs
import sra_indicator as sra
from multiprocessing import Pool, freeze_support

DEFAULT_SYMBOLS = ("BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,DOGEUSDT,BNBUSDT,ADAUSDT,LINKUSDT,AVAXUSDT,SUIUSDT,"
                   "LTCUSDT,DOTUSDT,TRXUSDT,NEARUSDT,AAVEUSDT,UNIUSDT,APTUSDT,ARBUSDT,OPUSDT,INJUSDT")
QUICK_SYMBOLS = "BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,DOGEUSDT,BNBUSDT,ADAUSDT,LINKUSDT,AVAXUSDT,SUIUSDT"
CACHE = "bt_cache"
WINDOW = bs.WINDOW

# ---------------------------------------------------------------- ayar uygulama
STS_KEYS = ["LOCK_TIERS", "TRAIL_ARM_PCT", "TRAIL_FLOOR_PCT", "TRAIL_GAPS", "ATR_TRAIL_ON", "ATR_TRAIL_ARM_PCT",
            "ATR_TRAIL_MULT", "ATR_TRAIL_MIN_LOCK", "MAX_STOP_DIST_PCT", "EMERGENCY_STOP_PCT", "TP_PCT"]
_SNAP = {k: getattr(sts, k) for k in STS_KEYS}


def _tiers(txt):
    if not txt:
        return []
    return sts._parse_tiers(txt)


def apply_overrides(ov):
    for k, v in _SNAP.items():
        setattr(sts, k, v)
    for k, v in (ov or {}).items():
        if k == "LOCK_TIERS":
            v = _tiers(v)
        elif k == "TRAIL_GAPS":
            v = sts._parse_gaps(v) if v else []
        setattr(sts, k, v)
    if sts.LOCK_TIERS:
        sts.TRAIL_ARM_PCT, sts.TRAIL_FLOOR_PCT = sts.LOCK_TIERS[0]


def build_variants(base_stop, base_emerg):
    base = {"MAX_STOP_DIST_PCT": base_stop, "EMERGENCY_STOP_PCT": base_emerg}

    def V(name, group, sts_ov=None, run_ov=None):
        d = dict(base); d.update(sts_ov or {})
        return {"name": name, "group": group, "sts": d, "run": run_ov or {}}

    return [
        V("BASE", "base"),
        # --- kar kilidi: ATR izleyen kilit genisligi / basamaklar
        V("ATR_x2.0 (daha siki)", "lock", {"ATR_TRAIL_MULT": 2.0}),
        V("ATR_x3.0", "lock", {"ATR_TRAIL_MULT": 3.0}),
        V("ATR_x3.5", "lock", {"ATR_TRAIL_MULT": 3.5}),
        V("ATR_x4.5", "lock", {"ATR_TRAIL_MULT": 4.5}),
        V("ATR_arm3_x3.0", "lock", {"ATR_TRAIL_ARM_PCT": 3.0, "ATR_TRAIL_MULT": 3.0}),
        V("ATR_min1.0", "lock", {"ATR_TRAIL_MIN_LOCK": 1.0}),
        V("sadeceATR_x3.0 (basamaksiz)", "lock", {"LOCK_TIERS": "", "ATR_TRAIL_MULT": 3.0}),
        V("sadeceATR_x4.0 (basamaksiz)", "lock", {"LOCK_TIERS": "", "ATR_TRAIL_MULT": 4.0}),
        V("basamak4:3,6:4.5 + ATR_x3.0", "lock", {"LOCK_TIERS": "4:3,6:4.5", "ATR_TRAIL_MULT": 3.0}),
        V("basamak5:3.5,8:6 + ATR_x3.5", "lock", {"LOCK_TIERS": "5:3.5,8:6", "ATR_TRAIL_MULT": 3.5}),
        V("bosluk 6:2.5,10:3.0", "lock", {"TRAIL_GAPS": "6:2.5,10:3.0"}),
        # --- giriste stop mesafesi siniri
        V("maxStop8", "stop", {"MAX_STOP_DIST_PCT": 8.0}),
        V("maxStop10", "stop", {"MAX_STOP_DIST_PCT": 10.0}),
        V("maxStop15", "stop", {"MAX_STOP_DIST_PCT": 15.0}),
        # --- acil stop
        V("acil7", "emerg", {"EMERGENCY_STOP_PCT": 7.0}),
        V("acil8", "emerg", {"EMERGENCY_STOP_PCT": 8.0}),
        V("acil12", "emerg", {"EMERGENCY_STOP_PCT": 12.0}),
        # --- sinyal turu / yon
        V("UT_yok", "kind", None, {"skip": ("UT",)}),
        V("SHORT_yok (yalniz LONG)", "kind", None, {"skip": ("SHORT",)}),
        # --- es zamanli pozisyon sinirlari
        V("ayni_yon_max5", "conc", None, {"max_dir": 5}),
        V("ayni_yon_max3", "conc", None, {"max_dir": 3}),
        V("toplam_max6", "conc", None, {"max_pos": 6}),
    ]


def build_btcshort_variants(base_stop, base_emerg):
    """Senaryo: yalniz SHORT + BTC 15 dk Supertrend DUSEN trendde (kapanis cizginin altinda). Acik pozisyonlar BTC yukari donse de kapanmaz;
    cikis normal kurallarla (acil stop, kar kilidi, ATR izleyen kilit, coinin kendi Supertrend donus stopu) olur."""
    base = {"MAX_STOP_DIST_PCT": base_stop, "EMERGENCY_STOP_PCT": base_emerg}

    def V(name, run, **ov):
        d = dict(base); d.update(ov)
        return {"name": name, "group": "btc", "sts": d, "run": run}
    return [V("BASE", {}),
            V("SADECE_SHORT (BTC kapisi yok)", {"skip": ("LONG",)}),
            V("SHORT + BTC15 dusen (SENARYO)", {"skip": ("LONG",), "btc_gate": "short_down"}),
            V("SHORT + BTC15 dusen + TP %5", {"skip": ("LONG",), "btc_gate": "short_down"}, TP_PCT=5.0),
            V("SHORT + BTC15 dusen + TP %10", {"skip": ("LONG",), "btc_gate": "short_down"}, TP_PCT=10.0),
            V("SHORT + BTC15 dusen, ayni_yon_max5", {"skip": ("LONG",), "btc_gate": "short_down", "max_dir": 5}),
            V("BTC yonuyle ayni (LONG yukari/SHORT asagi)", {"btc_gate": "same"})]


def build_sra_variants(base_stop, base_emerg):
    """Stoch&RSI&ADX (yeniden kurulmus) ek giris filtreleri. Mevcut girisler (ST/UT/CONF) aynen kalir, yalnizca filtreyi gecenler acilir."""
    base = {"MAX_STOP_DIST_PCT": base_stop, "EMERGENCY_STOP_PCT": base_emerg}

    def V(name, comps):
        return {"name": name, "group": "sra", "sts": dict(base), "run": {"sra": tuple(comps)}}
    return [V("BASE", ()), V("SRA_trend (EMA15>50 + MACD)", ("trend",)), V("SRA_adx (ADX>20 + DI yonu)", ("adx",)),
            V("SRA_asiri_degil (Stoch/RSI)", ("asiri",)), V("SRA_trend+adx", ("trend", "adx")), V("SRA_hepsi", ("trend", "adx", "asiri")),
            # --- kullanici kurali: ST yonunde Stoch (mavi/kirmizi) kesisimi (20 alti LONG / 80 ustu SHORT)
            {"name": "SRA_geri_cekilme_EK (mevcut girisler + yeni)", "group": "sra", "sts": dict(base), "run": {"sra_pb": True}},
            {"name": "SRA_geri_cekilme_TEK (yalniz yeni)", "group": "sra", "sts": dict(base), "run": {"sra_pb": True, "skip": ("ST", "UT", "CONF")}},
            # --- gostergenin kendi cikisi (karsi Stoch bolgesi) ile; yalniz yeni giris. 'korumali' = acil stop/ST/kilit de aktif, 'kilitsiz' = yalniz acil stop + ST_STOP + gosterge cikisi
            {"name": "SRA_TEK+cikis bolge (korumali)", "group": "sra", "sts": dict(base), "run": {"sra_pb": True, "skip": ("ST", "UT", "CONF"), "sra_exit": "zone"}},
            {"name": "SRA_TEK+cikis kesisim (korumali)", "group": "sra", "sts": dict(base), "run": {"sra_pb": True, "skip": ("ST", "UT", "CONF"), "sra_exit": "cross"}},
            {"name": "SRA_TEK+cikis bolge (kilitsiz)", "group": "sra", "sts": dict(base, LOCK_TIERS="", ATR_TRAIL_ARM_PCT=999.0), "run": {"sra_pb": True, "skip": ("ST", "UT", "CONF"), "sra_exit": "zone"}},
            {"name": "SRA_TEK+cikis kesisim (kilitsiz)", "group": "sra", "sts": dict(base, LOCK_TIERS="", ATR_TRAIL_ARM_PCT=999.0), "run": {"sra_pb": True, "skip": ("ST", "UT", "CONF"), "sra_exit": "cross"}}]


# ---------------------------------------------------------------- veri / onhesap
def sig_hash():
    h = hashlib.md5()
    for fn in ("supertrend_signal.py", "indicators.py"):
        try:
            h.update(open(fn, "rb").read())
        except Exception:
            pass
    h.update(repr((sts.ST_MULT, getattr(sts, "ST_SOURCE", None), getattr(sts, "ST_ATR_METHOD", None), sts.UT_WINDOW_BARS)).encode())
    return h.hexdigest()[:10]


def load_data(syms, days, selftest, refresh, source='vision'):
    os.makedirs(CACHE, exist_ok=True)
    data = {}
    for s in syms:
        f = os.path.join(CACHE, f"veri_{s}_{days}{'_synt' if selftest else ''}.pkl")
        if os.path.exists(f) and not refresh:
            data[s] = pickle.load(open(f, "rb")); print(f"{s}: veri onbellekten", flush=True); continue
        print(f"{s}: veri {'uretiliyor' if selftest else 'indiriliyor'}...", flush=True)
        data[s] = bs.synth(s, days) if selftest else (bs.fetch_vision(s, days) if source == 'vision' else bs.fetch(s, days))
        pickle.dump(data[s], open(f, "wb"))
    n = min(len(d) for d in data.values())
    return {s: d.iloc[-n:].copy() for s, d in data.items()}


def prep_symbol(args):
    """Varyanttan bagimsiz kisim: her mum icin aday sinyaller + Supertrend cizgisi/yonu (pencere=300). Diske kaydedilir."""
    s, df, key = args
    f = os.path.join(CACHE, f"onhesap_{s}_{len(df)}_{df.index[-1].strftime('%Y%m%d%H%M')}_{key}.pkl")
    if os.path.exists(f):
        return s, f
    n = len(df)
    cands = {}
    line = np.full(n, np.nan); dire = np.zeros(n)
    for k in range(WINDOW - 1, n - 1):
        w = df.iloc[k - WINDOW + 1: k + 1]
        st = sts.st_calc(w, sts.ST_PERIOD, sts.ST_MULT)
        line[k] = float(st["supertrend"].iloc[-1]); dire[k] = float(st["supertrend_direction"].iloc[-1])
        if k >= WINDOW:
            c = bs.candidates(w)
            if c:
                cands[k] = c
    pickle.dump({"cands": cands, "line": line, "dir": dire}, open(f, "wb"))
    return s, f


# ---------------------------------------------------------------- calisan surec
_G = {}


class _One:
    def __init__(self, v): self.iloc = [v]


class _Row:
    def __init__(self, l, d): self._d = {"supertrend": _One(l), "supertrend_direction": _One(d)}
    def __getitem__(self, k): return self._d[k]


def _init_worker(data, files, equity0, fee, scan_min):
    _G["data"] = data; _G["equity0"] = equity0; _G["fee"] = fee; _G["scan_min"] = scan_min
    _G["cc"] = {}; _G["line"] = {}; _G["dir"] = {}; _G["idx"] = {}; _G["cur"] = [None]
    for s, f in files.items():
        z = pickle.load(open(f, "rb"))
        _G["cc"][s] = z["cands"]; _G["line"][s] = z["line"]; _G["dir"][s] = z["dir"]
        _G["idx"][s] = {t: k for k, t in enumerate(data[s].index)}
    orig = sts.st_calc

    def fast(df, period, mult):
        # yalniz check_exit'ten gelen cagrilar: onceden hesaplanmis son satir (pencere ayni -> sonuc ozdes)
        if sys._getframe(1).f_code.co_name == "check_exit" and _G["cur"][0] is not None:
            s = _G["cur"][0]
            k = _G["idx"][s].get(df.index[-1])
            if k is not None and len(df) == WINDOW and _G["dir"][s][k] != 0:
                return _Row(_G["line"][s][k], _G["dir"][s][k])
        return orig(df, period, mult)
    sts.st_calc = fast


def _hook(s):
    _G["cur"][0] = s


def run_variant(v):
    t0 = time.time()
    apply_overrides(v["sts"])
    data = dict(_G["data"])
    kw = dict(v["run"])
    if kw.pop("sra_pb", False):
        if "sra_pb" not in _G:
            _G["sra_pb"] = {s: sra.pullback_signals(_G["data"][s], _G["dir"][s], _G["line"][s]) for s in _G["data"]}
        kw["extra_cands"] = _G["sra_pb"]
    bg = kw.pop("btc_gate", None)
    if bg:
        D = _G["dir"].get("BTCUSDT")
        if D is None:
            raise RuntimeError("btc_gate icin BTCUSDT sembol listesinde olmali")
        if bg == "short_down":
            kw["entry_filter"] = lambda s, side, j: side == "SHORT" and D[j] == -1
        else:
            kw["entry_filter"] = lambda s, side, j: (D[j] == -1 and side == "SHORT") or (D[j] == 1 and side == "LONG")
    xr = kw.pop("sra_exit", None)
    if xr:
        if "sra_x" not in _G:
            _G["sra_x"] = {s: sra.exit_rules(_G["data"][s]) for s in _G["data"]}
        X = _G["sra_x"]
        kw["exit_rule"] = lambda s, side, j: bool(X[s][xr][0 if side == "LONG" else 1][j])
    comps = kw.pop("sra", ())
    if comps:
        if "sra" not in _G:
            _G["sra"] = {s: sra.gates(sra.compute(_G["data"][s])) for s in _G["data"]}
        G = _G["sra"]
        kw["entry_filter"] = lambda s, side, j: all(bool(G[s][c][0 if side == "LONG" else 1][j]) for c in comps)
    tr, rej, eq, mdd = bs.run(data, _G["equity0"], _G["fee"], scan_min=_G["scan_min"], cand_cache=_G["cc"], exit_hook=_hook, **kw)
    _G["cur"][0] = None
    return v["name"], v, tr, rej, eq, mdd, time.time() - t0


# ---------------------------------------------------------------- metrikler
def metrics(tr, eq0, eq, mdd, t_mid, t_edges):
    m = {"n": len(tr)}
    if tr.empty:
        return m
    net = tr["net_pct"].to_numpy(); usd = tr["pnl_usd"].to_numpy()
    win = usd > 0
    m["win%"] = 100 * win.mean()
    m["avgWin$"] = usd[win].mean() if win.any() else 0.0
    m["avgLoss$"] = usd[~win].mean() if (~win).any() else 0.0
    m["payoff"] = abs(m["avgWin$"] / m["avgLoss$"]) if m["avgLoss$"] else float("inf")
    m["avgWin%"] = net[net > 0].mean() if (net > 0).any() else 0.0
    m["avgLoss%"] = net[net <= 0].mean() if (net <= 0).any() else 0.0
    m["PF"] = usd[win].sum() / -usd[~win].sum() if usd[~win].sum() < 0 else float("inf")
    m["net$"] = usd.sum(); m["end_eq"] = eq; m["maxDD$"] = mdd
    m["worst%"] = net.min(); m["best%"] = net.max()
    et = pd.to_datetime(tr["exit_time"])
    m["H1$"] = usd[(et < t_mid).to_numpy()].sum(); m["H2$"] = usd[(et >= t_mid).to_numpy()].sum()
    qs = []
    for a, b in zip(t_edges[:-1], t_edges[1:]):
        qs.append(usd[((et >= a) & (et < b)).to_numpy()].sum())
    m["Q"] = qs; m["Q+"] = int(sum(1 for q in qs if q > 0))
    m["hold_h"] = tr["bars"].mean() * 0.25
    m["top5share"] = (np.sort(usd)[-5:].sum() / usd.sum() * 100) if usd.sum() > 0 else float("nan")
    return m


def reliable(m, base):
    """BASE'i iki yarida da ANLAMLI bicimde gecmeli (esitlik/gurultu sayilmaz): her yari +$25, toplam fark >= max($100, BASE |net|'in %5'i), islem sayisi >= BASE'in %50'si."""
    if m.get("n", 0) == 0:
        return False
    return (m["H1$"] >= base["H1$"] + 25 and m["H2$"] >= base["H2$"] + 25
            and m["net$"] - base["net$"] >= max(100.0, 0.05 * abs(base["net$"])) and m["n"] >= 0.5 * base["n"])


def fmt_table(rows, base):
    hdr = (f"{'varyant':<32}{'n':>5}{'kaz%':>6}{'ortKaz$':>8}{'ortKayip$':>10}{'payoff':>7}{'PF':>5}{'net$':>8}{'d$':>7}"
           f"{'H1$':>7}{'H2$':>7}{'Q+':>3}{'maxDD$':>8}{'enKotu%':>8}  guvenilir")
    out = [hdr, "-" * len(hdr)]
    for name, m in rows:
        if m.get("n", 0) == 0:
            out.append(f"{name:<32} islem yok"); continue
        d = m["net$"] - base["net$"]
        ok = reliable(m, base) and name != "BASE"
        flag = "EVET" if ok else ("-" if name != "BASE" else "(referans)")
        out.append(f"{name:<32}{m['n']:>5}{m['win%']:>6.1f}{m['avgWin$']:>8.1f}{m['avgLoss$']:>10.1f}{m['payoff']:>7.2f}{min(m['PF'],99):>5.2f}"
                   f"{m['net$']:>8.0f}{d:>+7.0f}{m['H1$']:>7.0f}{m['H2$']:>7.0f}{m['Q+']:>3}{m['maxDD$']:>8.0f}{m['worst%']:>8.1f}  {flag}")
    return out


def main():
    ap = argparse.ArgumentParser(description="Varyant taramali backtest")
    ap.add_argument("--symbols", default=""); ap.add_argument("--days", type=int, default=0)
    ap.add_argument("--quick", action="store_true", help="10 sembol, 180 gun")
    ap.add_argument("--equity", type=float, default=10000.0)
    ap.add_argument("--fee", type=float, default=0.05, help="yon basina komisyon+kayma %%")
    ap.add_argument("--scan-min", type=int, default=15)
    ap.add_argument("--stop-limit", type=float, default=12.0, help="BASE: giriste max stop mesafesi %% (canli: 12)")
    ap.add_argument("--emergency", type=float, default=10.0, help="BASE: acil stop %% (canli: 10)")
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--combine", action="store_true", help="tekli sonuclardan en iyi birlesimleri de dene")
    ap.add_argument("--source", choices=["vision", "api"], default="vision", help="veri kaynagi: vision=data.binance.vision (varsayilan, 418 yok) | api=fapi")
    ap.add_argument("--sra", action="store_true", help="yalniz BASE + Stoch&RSI&ADX ek filtre varyantlarini calistir")
    ap.add_argument("--btcshort", action="store_true", help="yalniz SHORT + BTC 15 dk dusen trend kapisi senaryosu (BTCUSDT dahil 10 coin, 365 gun)")
    ap.add_argument("--save-trades", action="store_true"); ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--selftest", action="store_true"); ap.add_argument("--out", default="varyant_sonuc")
    a = ap.parse_args()
    syms = [x.strip().upper() for x in (a.symbols or (QUICK_SYMBOLS if (a.quick or a.btcshort) else DEFAULT_SYMBOLS)).split(",") if x.strip()]
    if a.btcshort and "BTCUSDT" not in syms:
        syms.insert(0, "BTCUSDT")
    days = a.days or (180 if a.quick else 365)

    t0 = time.time()
    data = load_data(syms, days, a.selftest, a.refresh, a.source)
    n = len(next(iter(data.values())))
    idx = next(iter(data.values())).index
    key = sig_hash()
    print(f"\nVeri hazir: {len(syms)} sembol, {n} mum ({idx[WINDOW].strftime('%Y-%m-%d')} -> {idx[-1].strftime('%Y-%m-%d')}). Onhesap (varyanttan bagimsiz) basliyor, ilk seferde uzun surebilir...", flush=True)
    jobs = max(1, a.jobs)
    files = {}
    if jobs > 1 and len(syms) > 1:
        with Pool(min(jobs, len(syms))) as pool:
            for s, f in pool.imap_unordered(prep_symbol, [(s, data[s], key) for s in syms]):
                files[s] = f; print(f"  onhesap tamam: {s} ({len(files)}/{len(syms)})", flush=True)
    else:
        for s in syms:
            _, files[s] = prep_symbol((s, data[s], key)); print(f"  onhesap tamam: {s}", flush=True)
    print(f"Onhesap suresi {time.time()-t0:.0f} sn", flush=True)

    t_mid = idx[WINDOW + (n - WINDOW) // 2]
    t_edges = [idx[WINDOW + (n - WINDOW) * q // 4] for q in range(4)] + [idx[-1] + pd.Timedelta(days=1)]
    variants = (build_btcshort_variants(a.stop_limit, a.emergency) if a.btcshort else
                build_sra_variants(a.stop_limit, a.emergency) if a.sra else build_variants(a.stop_limit, a.emergency))
    if a.btcshort:
        _bd = pickle.load(open(files["BTCUSDT"], "rb"))["dir"][WINDOW:n - 1]
        print(f"BTC 15 dk Supertrend: dusen trend orani %{100 * (_bd == -1).mean():.1f}, yukselen %{100 * (_bd == 1).mean():.1f}", flush=True)

    def run_all(vs):
        res = []
        if jobs > 1 and len(vs) > 1:
            with Pool(min(jobs, len(vs)), initializer=_init_worker, initargs=(data, files, a.equity, a.fee, a.scan_min)) as pool:
                for r in pool.imap_unordered(run_variant, vs):
                    res.append(r); print(f"  [{len(res)}/{len(vs)}] {r[0]}  ({r[6]:.0f} sn)", flush=True)
        else:
            _init_worker(data, files, a.equity, a.fee, a.scan_min)
            for v in vs:
                r = run_variant(v); res.append(r); print(f"  [{len(res)}/{len(vs)}] {r[0]}  ({r[6]:.0f} sn)", flush=True)
        return res

    res = run_all(variants)
    allm, alltr = {}, []
    for name, v, tr, rej, eq, mdd, sec in res:
        allm[name] = (v, metrics(tr, a.equity, eq, mdd, t_mid, t_edges))
        if a.save_trades and not tr.empty:
            t = tr.copy(); t.insert(0, "varyant", name); alltr.append(t)
    base = allm["BASE"][1]
    if base.get("n", 0) == 0:
        print("BASE hic islem uretmedi; veri/sembol sayisini artirin."); return

    if a.combine:
        best = {}
        for name, (v, m) in allm.items():
            g = v["group"]
            if g == "base" or m.get("n", 0) == 0:
                continue
            ok = reliable(m, base)
            if ok and (g not in best or m["net$"] > best[g][1]["net$"]):
                best[g] = (v, m)
        if best:
            def merged(groups, nm):
                d = {"name": nm, "group": "combo", "sts": dict(allm["BASE"][0]["sts"]), "run": {}}
                for g in groups:
                    d["sts"].update(best[g][0]["sts"]); d["run"].update(best[g][0]["run"])
                return d
            combos = [merged(list(best), "BIRLESIK_hepsi (" + "+".join(best) + ")")]
            lk = [g for g in best if g in ("lock", "stop", "emerg")]
            if lk and len(lk) < len(best):
                combos.append(merged(lk, "BIRLESIK_kilit+stop (" + "+".join(lk) + ")"))
            print("\nBirlesik varyantlar calistiriliyor:", ", ".join(c["name"] for c in combos), flush=True)
            for name, v, tr, rej, eq, mdd, sec in run_all(combos):
                allm[name] = (v, metrics(tr, a.equity, eq, mdd, t_mid, t_edges))
                if a.save_trades and not tr.empty:
                    t = tr.copy(); t.insert(0, "varyant", name); alltr.append(t)
        else:
            print("\nBASE'i iki yarida da gecen tekli varyant yok; birlesik deneme yapilmadi.")

    rows = sorted(((nm, m) for nm, (v, m) in allm.items()), key=lambda x: -x[1].get("net$", -1e18))
    lines = [f"VARYANT TARAMASI | {len(syms)} sembol: {', '.join(x.replace('USDT','') for x in syms)}",
             f"Donem {idx[WINDOW].strftime('%Y-%m-%d')} -> {idx[-1].strftime('%Y-%m-%d')} ({days} gun istendi) | 15 dk mum, her {a.scan_min} dk tarama | maliyet %{a.fee}/yon | baslangic ${a.equity:,.0f} | dinamik (risk bazli) boyut",
             f"BASE = canli ayar: kilit basamaklari {sts._parse_tiers('3:2,4:3')} + ATR izleyen (arm 2.0, x2.5, min 0.5), max stop %{a.stop_limit:g}, acil stop %{a.emergency:g}, ST_STOP flip, max 10 pozisyon",
             f"Yariyi bolen tarih: {t_mid.strftime('%Y-%m-%d')} | ceyrekler: " + ", ".join(t.strftime('%m-%d') for t in t_edges[:-1]),
             "Sutunlar: kaz%=isabet, ortKaz$/ortKayip$=islem basina ortalama USD, payoff=ortKaz/|ortKayip|, d$=BASE'e gore net fark, H1/H2=ilk/ikinci yari net USD, Q+=karli ceyrek sayisi (4 uzerinden), guvenilir=BASE'i iki yarida da en az +$25 ile, toplamda en az max($100, BASE'in %5'i) farkla gecti ve islem sayisi BASE'in >=%50'si (esitlik/gurultu EVET sayilmaz)", ""]
    lines += fmt_table(rows, base)
    b = base
    if a.btcshort:
        lines += ["", f"BTC 15 dk Supertrend (donem boyunca): dusen trend %{100 * (_bd == -1).mean():.1f} | yukselen %{100 * (_bd == 1).mean():.1f}. Kapi yalniz dusen trendde SHORT girisine izin verir; acik pozisyonlar BTC donse de kapanmaz."]
    lines += ["", f"BASE ayrintisi: n={b['n']}, isabet %{b['win%']:.1f}, ort. kazanc ${b['avgWin$']:.1f} ({b['avgWin%']:+.2f}%), ort. kayip ${b['avgLoss$']:.1f} ({b['avgLoss%']:+.2f}%), "
              f"payoff {b['payoff']:.2f}, bitis bakiyesi ${b['end_eq']:,.0f}, ort. tutma {b['hold_h']:.1f} saat, en iyi 5 islemin payi %{b['top5share']:.0f}"]
    lines += ["", "NASIL OKUNUR:",
              " - Hedefiniz payoff'u (ortKaz/ortKayip) yukseltmek: ortKaz$ artarken ortKayip$ kuculuyorsa iyi. Isabet % dusebilir; net$ ve PF birlikte artmali.",
              " - 'guvenilir=EVET' olmayan bir varyanti uygulamayin: tek bir doneme uymus olabilir. Q+ yuksek, maxDD$ kucuk olan tercih edilir.",
              " - 'en iyi 5 islemin payi' cok yuksekse (>%100) sonuc birkac sansli islemden geliyor demektir.",
              " - SHORT_yok / UT_yok gibi filtreler islem sayisini keser: net$ artsa bile ornek kucuk kalir.",
              " - Maliyeti artirip (--fee 0.08) tekrar calistirin: sonuc korunuyorsa daha saglamdir. Sonra tek tek canli ortam degiskeniyle uygulayin (ST_ATR_TRAIL_MULT, ST_LOCK_TIERS, ST_MAX_STOP_DIST_PCT ...).",
              "", "Gecmis performans gelecegi garanti etmez; sonuclar donem, sembol listesi ve komisyon/kayma varsayimina duyarlidir."]
    txt = "\n".join(lines)
    print("\n" + txt)
    open(a.out + ".txt", "w", encoding="utf-8").write(txt)
    flat = []
    for nm, (v, m) in allm.items():
        r = {"varyant": nm, "grup": v["group"], "ayarlar": str({k: v2 for k, v2 in v["sts"].items()}), "run": str(v["run"])}
        r.update({k: (round(x, 4) if isinstance(x, float) else x) for k, x in m.items() if k != "Q"})
        for i, q in enumerate(m.get("Q", [])):
            r[f"Q{i+1}$"] = round(q, 2)
        flat.append(r)
    pd.DataFrame(flat).to_csv(a.out + ".csv", index=False)
    if alltr:
        pd.concat(alltr).to_csv("varyant_islemler.csv", index=False)
    print(f"\nToplam sure {time.time()-t0:.0f} sn | {a.out}.txt, {a.out}.csv" + (", varyant_islemler.csv" if alltr else ""))


if __name__ == "__main__":
    freeze_support()
    main()
