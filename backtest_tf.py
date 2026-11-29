#!/usr/bin/env python3
"""
15 dk, 1 saat ve 4 saatlik zaman dilimlerini AYNI kurallarla karsilastiran geriye donuk test.

Robotun kendi motorunu kullanir (supertrend_signal.py: Supertrend 10 / 4.1, dinamik Supertrend stopu,
basamakli kar kilidi, %15 acil stop). Proje klasorunde calistirin (indicators.py ve supertrend_signal.py yan yana olmali):

    python3 backtest_tf.py                      # 40 coin, 90 gun, komisyon %0.05/yon
    python3 backtest_tf.py --coins 80 --days 120
    python3 backtest_tf.py --tfs 15m,1h,4h      # baska zaman dilimlerini de ekleyin

Varsayimlar (gercekten yakin ama birebir degil):
  - Sinyal mumu kapaninca sinyal gorulur, giris BIR SONRAKI mumun acilisindan yapilir.
  - Supertrend stopu: ters yonde trend donusu olan mumun KAPANISINDAN cikilir (robot da mum kapanisinda bakar).
  - Acil stop ve kar kilidi mum ici fiyatla (low/high) tetiklenir; ayni mumda once aleyhe hareket sayilir (temkinli).
  - Her iki yonde komisyon + kayma toplam --fee yuzde (varsayilan 0.05) kabul edilir. Kaldirac yok: sonuclar FIYAT uzerinden %'dir.
  - Ayni coinde ayni anda tek pozisyon. Portfoy limiti / bakiye simulasyonu yok: her islem esit agirlikli sayilir.
Sonuclar gecmisi gosterir, gelecegi garanti etmez; veri secimine (coin, donem) duyarlidir.
"""
import argparse, json, sys, time, urllib.request, urllib.parse
import numpy as np
import pandas as pd
import supertrend_signal as sts
from indicators import adx as _adx, atr as _atr

_FILT = {}


def filt_arrays(sym, df):
    """Giris filtreleri icin: ADX(14) ve ATR(14)/kapanis*100 dizileri (sinyal muminde okunur; sembol basina onbellek)."""
    if sym not in _FILT:
        a = _adx(df["high"], df["low"], df["close"], 14)["adx"].to_numpy()
        p = (_atr(df["high"], df["low"], df["close"], 14) / df["close"] * 100.0).to_numpy()
        _FILT[sym] = (a, p)
    return _FILT[sym]

_VOLC = {}


def vol_arrays(sym, df, vwma_p):
    """Hacim filtreleri: goreli hacim (mum hacmi / onceki 20 mumun ortalamasi) ve VWMA(p) (sembol basina onbellek)."""
    if (sym, "rv") not in _VOLC:
        v = df["volume"]
        _VOLC[(sym, "rv")] = (v / v.shift(1).rolling(20).mean()).to_numpy()
    rv = _VOLC[(sym, "rv")]
    vw = None
    if vwma_p and vwma_p > 0:
        if (sym, vwma_p) not in _VOLC:
            pv = (df["close"] * df["volume"]).rolling(int(vwma_p)).sum() / df["volume"].rolling(int(vwma_p)).sum()
            _VOLC[(sym, vwma_p)] = pv.to_numpy()
        vw = _VOLC[(sym, vwma_p)]
    return rv, vw


FAPI = "https://fapi.binance.com"
TF_MIN = {"15m": 15, "1h": 60, "4h": 240}


def _get(path, params=None, retries=4):
    url = FAPI + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for k in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "bt"}), timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            code = getattr(e, "code", None)
            if code == 418:                       # IP yasagi: beklerken istek atmak yasagi uzatir -> hemen dur
                import re as _re, datetime as _dt
                try: body = e.read().decode()
                except Exception: body = ""
                m = _re.search(r"banned until (\d{10,13})", body)
                until = ""
                if m:
                    ts = int(m.group(1)); ts = ts / 1000 if ts > 1e11 else ts
                    until = " Yasak bitisi (UTC): " + _dt.datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
                print("\n>>> Binance IP yasagi (418)." + until + " Yasak bitmeden tekrar calistirma; script durduruldu.", file=sys.stderr); sys.exit(2)
            if code == 429:
                wait = 30 * (k + 1)
                print(f"  istek siniri ({code}), {wait} sn bekleniyor...", file=sys.stderr); time.sleep(wait)
            else:
                time.sleep(1.5)
    raise RuntimeError("istek basarisiz: " + url)


def top_symbols(n):
    info = _get("/fapi/v1/exchangeInfo")
    ok = {s["symbol"] for s in info["symbols"] if s["quoteAsset"] == "USDT" and s["contractType"] == "PERPETUAL" and s["status"] == "TRADING"}
    t = [x for x in _get("/fapi/v1/ticker/24hr") if x["symbol"] in ok]
    t.sort(key=lambda x: float(x["quoteVolume"]), reverse=True)
    return [x["symbol"] for x in t[:n]]


def fetch(symbol, tf, days):
    need = int(days * 1440 / TF_MIN[tf]) + sts.ST_WARMUP_BARS
    end = int(time.time() * 1000); rows = []
    while len(rows) < need:
        chunk = _get("/fapi/v1/klines", {"symbol": symbol, "interval": tf, "limit": 1000, "endTime": end})
        if not chunk: break
        rows = chunk + rows
        end = chunk[0][0] - 1
        time.sleep(0.12)
        if len(chunk) < 1000: break
    rows = rows[-need:][:-1]                                   # son (kapanmamis) mumu at
    df = pd.DataFrame(rows).iloc[:, :6]
    df.columns = ["t", "open", "high", "low", "close", "volume"]
    df.index = pd.to_datetime(df["t"], unit="ms")
    return df[["open", "high", "low", "close", "volume"]].astype(float)


def simulate(df, fee_pct, warm, emerg=None, events=None, d=None, adx_arr=None, atrp_arr=None, adx_min=0.0, atr_min=0.0, relvol=None, vol_min=0.0, vwma=None, maxstop=0.0, whipsaw=0, confirm=0, short_intrabar=False, state_mode=None):
    """Tek coin: tum islemleri doner (liste of dict). whipsaw=N: sinyalden onceki N mum icinde ters yonlu ST donusu varsa girme (0=kapali)."""
    if events is None:
        events, _ = sts.run_state_machine(df)
        d = sts.st_calc(df, sts.ST_PERIOD, sts.ST_MULT)["supertrend_direction"].to_numpy()
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    n = len(df); trades = []; busy_until = -1
    _pc = np.r_[c[0], c[:-1]]                                # ATR izleyen kilit icin ATR% (14 mum Wilder; onceki kapanmis mum degeri kullanilir)
    _trr = np.maximum(h - l, np.maximum(np.abs(h - _pc), np.abs(l - _pc)))
    _atrp_trail = pd.Series(_trr).ewm(alpha=1.0 / sts.EXT_ATR_PERIOD, adjust=False).mean().to_numpy() / np.where(c > 0, c, np.nan) * 100.0
    emerg = sts.EMERGENCY_STOP_PCT if emerg is None else emerg
    last_flip = {"LONG": -10**9, "SHORT": -10**9}
    if confirm > 0:                                          # onay kurali: sinyalden `confirm` mum sonra, arada ters donus/stop yoksa gir
        import bisect
        _stops = {s: [x["i"] for x in events if x["type"] == "STOP_" + s] for s in ("LONG", "SHORT")}
        _line = sts.st_calc(df, sts.ST_PERIOD, sts.ST_MULT)["supertrend"].to_numpy()
    state_mode = (sts.ENTRY_MODE == "state") if state_mode is None else state_mode
    if state_mode:                                           # durum bazli giris: her trend icin bir aday; mum cizginin dogru tarafinda kapandiysa gir
        _ln = sts.st_calc(df, sts.ST_PERIOD, sts.ST_MULT)["supertrend"].to_numpy()
        events = []; _s0 = None
        for _k in range(n):
            if d[_k] != d[_k] or _ln[_k] != _ln[_k]:
                continue
            if _s0 is None:
                _s0 = _k
            elif d[_k] != d[_k - 1]:
                events.append({"i": _s0, "end": _k - 1, "type": "LONG" if d[_k - 1] == 1 else "SHORT"}); _s0 = _k
        if _s0 is not None:
            events.append({"i": _s0, "end": n - 1, "type": "LONG" if d[n - 1] == 1 else "SHORT"})
    for e in events:
        if e["type"] not in ("LONG", "SHORT", "RE_LONG", "RE_SHORT"): continue
        i = e["i"]
        if state_mode:
            if i < warm:
                i = warm
            _lastr = trades[-1]["reason"] if trades else None
            if i < busy_until or (i == busy_until and _lastr != "ST_STOP"):
                i = busy_until + 1
            if i > e["end"]: continue
            e = dict(e); e["st"] = float(_ln[i]); e["level"] = e["st"]
        _opp = "SHORT" if e["type"] in ("LONG", "RE_LONG") else "LONG"
        _whip = whipsaw > 0 and 0 < i - last_flip[_opp] < whipsaw                                 # ters yonlu donus son N mum icinde
        if e["type"] in ("LONG", "SHORT"): last_flip[e["type"]] = i
        if _whip: continue
        if i < warm or i + 1 + confirm >= n or (i <= busy_until and not state_mode): continue
        if confirm > 0:
            _sd = "LONG" if e["type"] in ("LONG", "RE_LONG") else "SHORT"
            _k = bisect.bisect_right(_stops[_sd], i)
            if _k < len(_stops[_sd]) and _stops[_sd][_k] <= i + confirm: continue     # onay suresinde ters donus: reddet
        if adx_min > 0 and adx_arr is not None and not (adx_arr[i] >= adx_min): continue        # trend zayif (NaN de elenir)
        if atr_min > 0 and atrp_arr is not None and not (atrp_arr[i] >= atr_min): continue      # oynaklik cok dusuk
        side = 1 if e["type"] in ("LONG", "RE_LONG") else -1
        if vol_min > 0 and relvol is not None and not (relvol[i] >= vol_min): continue          # sinyal muminde hacim zayif
        if vwma is not None:                                                                    # VWMA teyidi: fiyat VWMA'nin dogru tarafinda + egim yonde
            if not (vwma[i] == vwma[i] and vwma[i - 1] == vwma[i - 1]): continue
            if side == 1 and not (c[i] > vwma[i] and vwma[i] > vwma[i - 1]): continue
            if side == -1 and not (c[i] < vwma[i] and vwma[i] < vwma[i - 1]): continue
        i0 = i + confirm                                     # son onay mumu; giris bir sonraki mumun acilisinda
        entry = o[i0 + 1]; peak = 0.0; exit_pct = None; reason = None; j = i0 + 1
        _ibs = short_intrabar and e["type"] in ("SHORT", "RE_SHORT")        # mum-ici SHORT: kirilan cizgide (aciliş bosluklu ise acilista) gir, kapanisi bekleme
        if _ibs:
            entry = min(o[i], float(e["level"])) if e.get("level") is not None else o[i]; j = i + 1
        _stl = float(_line[i0]) if confirm > 0 else float(e.get("st", entry))
        sd = abs(entry - _stl) / entry * 100.0                             # giriste stop mesafesi (%)
        if maxstop > 0 and sd > maxstop: continue                                               # stop cok uzak: robot da girmez (STOP_TOO_FAR)
        while j < n:
            adverse = (l[j] if side == 1 else h[j]); fav = (h[j] if side == 1 else l[j])
            adv_pct = side * (adverse - entry) / entry * 100
            fl = sts.lock_floor(peak, float(_atrp_trail[j - 1]) if j > 0 else None)
            if emerg > 0 and adv_pct <= -emerg:                    # emerg=0: acil stop kapali
                exit_pct, reason = -emerg, "EMERGENCY_STOP"; break
            if fl is not None and adv_pct <= fl:
                exit_pct, reason = fl, "TRAIL_LOCK"; break
            peak = max(peak, side * (fav - entry) / entry * 100)
            if sts.TP_PCT > 0 and peak >= sts.TP_PCT:
                exit_pct, reason = sts.TP_PCT, "TP"; break
            close_pct = side * (c[j] - entry) / entry * 100
            if (side == 1 and d[j] == -1) or (side == -1 and d[j] == 1):
                exit_pct, reason = close_pct, "ST_STOP"; break
            j += 1
        if exit_pct is None:                                   # veri bitti: son kapanisla say
            exit_pct, reason, j = side * (c[-1] - entry) / entry * 100, "OPEN_END", n - 1
        busy_until = j
        trades.append({"side": "LONG" if side == 1 else "SHORT", "kind": e["type"], "bars": j - i,
                       "gross": exit_pct, "net": exit_pct - fee_pct * 2, "reason": reason, "t": df.index[i if _ibs else i0 + 1], "t_exit": df.index[j], "sd": sd})
    return trades


def stats(tr):
    if not tr: return None
    net = np.array([t["net"] for t in tr]); gross = np.array([t["gross"] for t in tr])
    win = net[net > 0]; los = net[net <= 0]
    pf = (win.sum() / -los.sum()) if los.sum() < 0 else float("inf")
    cum = np.cumsum(net); dd = float((cum - np.maximum.accumulate(cum)).min())
    return {"n": len(net), "win%": 100 * len(win) / len(net), "avg%": net.mean(), "med%": float(np.median(net)),
            "avg_win": win.mean() if len(win) else 0, "avg_loss": los.mean() if len(los) else 0,
            "pf": pf, "sum%": net.sum(), "gross_sum%": gross.sum(), "maxdd%": dd, "worst%": net.min(), "best%": net.max()}


def fmt(name, s):
    if not s: return f"{name:<14} islem yok"
    return (f"{name:<14} n={s['n']:<5} kazanma={s['win%']:5.1f}%  ort={s['avg%']:+6.2f}%  medyan={s['med%']:+6.2f}%  "
            f"ort.kazanc={s['avg_win']:+6.2f}%  ort.kayip={s['avg_loss']:+6.2f}%  PF={s['pf']:5.2f}  "
            f"toplam={s['sum%']:+8.1f}%  maxDD={s['maxdd%']:7.1f}%  en kotu={s['worst%']:+6.1f}%")


def prep(df):
    ev, _ = sts.run_state_machine(df)
    d = sts.st_calc(df, sts.ST_PERIOD, sts.ST_MULT)["supertrend_direction"].to_numpy()
    return ev, d


def row(label, tr):
    s = stats(tr)
    if not s: return f"{label:<26} islem yok"
    net = sorted(t["net"] for t in tr)
    ex5 = sum(net[:-5]) if len(net) > 5 else float("nan")
    L = stats([t for t in tr if t["side"] == "LONG"]); S = stats([t for t in tr if t["side"] == "SHORT"])
    tt = sorted(tr, key=lambda t: t["t"]); h = len(tt) // 2
    h1 = sum(t["net"] for t in tt[:h]); h2 = sum(t["net"] for t in tt[h:])
    pf = lambda x: f"{x['pf']:.2f}" if x else "  - "
    return (f"{label:<26} n={s['n']:<5} kaz={s['win%']:4.1f}% ort={s['avg%']:+5.2f}% PF={s['pf']:4.2f} toplam={s['sum%']:+7.1f}% "
            f"en5'siz={ex5:+7.1f}% yarı1/2={h1:+6.0f}/{h2:+5.0f} PF(L/S)={pf(L)}/{pf(S)} en kotu={s['worst%']:+5.1f}%")


def summ(tf, tset, sd, em, tr):
    st = stats(tr) or {}
    L = stats([t for t in tr if t["side"] == "LONG"]) or {}; S = stats([t for t in tr if t["side"] == "SHORT"]) or {}
    net = sorted(t["net"] for t in tr); tt = sorted(tr, key=lambda t: t["t"]); h = len(tt) // 2
    return {"tf": tf, "kilit": tset, "yon": sd, "acil_stop": em, "islem": st.get("n"), "kazanma_%": round(st.get("win%", 0), 1),
            "ort_%": round(st.get("avg%", 0), 3), "PF": round(st.get("pf", 0), 3), "toplam_%": round(st.get("sum%", 0), 1),
            "en5siz_%": round(sum(net[:-5]), 1) if len(net) > 5 else None,
            "yari1_%": round(sum(t["net"] for t in tt[:h]), 1), "yari2_%": round(sum(t["net"] for t in tt[h:]), 1),
            "PF_long": round(L.get("pf", 0), 3) if L else None, "PF_short": round(S.get("pf", 0), 3) if S else None,
            "en_kotu_%": round(st.get("worst%", 0), 2)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--coins", type=int, default=20); ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--fee", type=float, default=0.05, help="yon basina komisyon+kayma %%")
    ap.add_argument("--tfs", default="15m"); ap.add_argument("--symbols", default="")
    ap.add_argument("--emerg", default="4", help="denenecek acil stop %% degerleri (virgullu)")
    ap.add_argument("--sides", default="both", help="both=LONG+SHORT, long=yalniz LONG, short=yalniz SHORT")
    ap.add_argument("--tiers", default="2.5:1,4:2.5,6:4,8:6;1.5:0.5,3:1.5,5:3,8:6;2:1,4:2.5,6:4,8:6;3:1.5,5:3,8:5;1:0.2,2.5:1,4:2.5,6:4,8:6;none",
                    help="denenecek kar kilidi basamaklari; ';' ile ayirin. Her biri 'tetik:kilit,...' ; none = kilit yok")
    ap.add_argument("--out", default="sonuc", help="ozet sonuc dosyalarinin adi (.txt ve .csv otomatik yazilir)")
    ap.add_argument("--gaps", default="", help="izleyen kilit bosluklari 'esik:bosluk,...' (ornek 8:2,10:1.5); none = kapali; bos = kodun varsayilani")
    ap.add_argument("--mults", default="", help="denenecek Supertrend carpanlari (virgullu, ornek 4.1,4.7); bos = kodun carpani")
    ap.add_argument("--adx", default="0", help="giriste en az ADX(14) degerleri (virgullu, ornek 0,20,25,30); 0 = filtre yok")
    ap.add_argument("--minatr", default="0", help="giriste en az ATR(14)/fiyat %% degerleri (virgullu, ornek 0,0.3,0.5); 0 = filtre yok")
    ap.add_argument("--volmult", default="0", help="sinyal muminde en az goreli hacim (mum hacmi / onceki 20 mum ort.), virgullu, ornek 0,1,1.2,1.5; 0 = filtre yok")
    ap.add_argument("--vwma", default="0", help="VWMA periyotlari (virgullu, ornek 0,20,50); LONG: kapanis>VWMA ve VWMA yukari egimli, SHORT tersi; 0 = filtre yok")
    ap.add_argument("--persym", action="store_true", help="her coin icin ayri satir da yaz")
    ap.add_argument("--period", type=int, default=0, help="Supertrend ATR periyodu (0 = kodun degeri)")
    ap.add_argument("--csv", default="", help="ilk senaryonun islemlerini CSV'ye yaz")
    a = ap.parse_args()
    if a.period > 0:
        sts.ST_PERIOD = a.period
    adx_list = [float(x) for x in a.adx.split(",") if x.strip()] or [0.0]
    atr_list = [float(x) for x in a.minatr.split(",") if x.strip()] or [0.0]
    vol_list = [float(x) for x in a.volmult.split(",") if x.strip()] or [0.0]
    vw_list = [int(float(x)) for x in a.vwma.split(",") if x.strip()] or [0]
    mult_list = [float(x) for x in a.mults.split(",") if x.strip()] or [sts.ST_MULT]
    syms = [s.strip().upper() for s in a.symbols.split(",") if s.strip()] or top_symbols(a.coins)
    emerg_list = [float(x) for x in a.emerg.split(",")]; sides = [x.strip() for x in a.sides.split(",")]
    print(f"{len(syms)} coin, {a.days} gun, komisyon+kayma {a.fee}%/yon, kilit={sts.lock_tiers_text()}\n")
    data = {}
    for tf in a.tfs.split(","):
        data[tf] = []
        for k, s in enumerate(syms, 1):
            try:
                df = fetch(s, tf, a.days)
            except Exception as ex:
                print(f"  {s} {tf}: {ex}", file=sys.stderr, flush=True); continue
            warm = max(0, len(df) - int(a.days * 1440 / TF_MIN[tf]))
            data[tf].append((s, df, warm, None, None))
            if k % 5 == 0: print(f"  {tf}: {k}/{len(syms)} coin cekildi", file=sys.stderr, flush=True)
    print("=" * 170)
    first = None
    if a.gaps:
        sts.TRAIL_GAPS = [] if a.gaps.lower() == "none" else sts._parse_gaps(a.gaps)
    summary, lines = [], []
    tier_sets = [x.strip() for x in a.tiers.split(";") if x.strip()]
    for tf, items0 in data.items():
      for mult in mult_list:
        sts.ST_MULT = mult
        items = [(s, df, warm) + prep(df) for s, df, warm, _e, _d in items0]
        for tset in tier_sets:
            sts.LOCK_TIERS = [] if tset.lower() == "none" else sts._parse_tiers(tset)
            for sd in sides:
                for em in emerg_list:
                  for adx_min in adx_list:
                   for atr_min in atr_list:
                    for vol_min in vol_list:
                     for vw_p in vw_list:
                      tr_all = []
                      for s, df, warm, ev, d in items:
                        fa, fp = filt_arrays(s, df)
                        rv, vw = vol_arrays(s, df, vw_p)
                        for t in simulate(df, a.fee, warm, emerg=em, events=ev, d=d, adx_arr=fa, atrp_arr=fp, adx_min=adx_min, atr_min=atr_min, relvol=rv, vol_min=vol_min, vwma=vw):
                            t.update(symbol=s, tf=tf); tr_all.append(t)
                      if sd == "long": tr_all = [t for t in tr_all if t["side"] == "LONG"]
                      if sd == "short": tr_all = [t for t in tr_all if t["side"] == "SHORT"]
                      if first is None: first = tr_all
                      head = f"ATR {sts.ST_PERIOD} carpan {mult:g} | kilit [{tset}] {sd} acil %{em:g} | ADX>={adx_min:g} ATR%>={atr_min:g} | goreli hacim>={vol_min:g} VWMA={vw_p}"
                      print(head, flush=True)
                      print("   " + row(f"{tf}", tr_all), flush=True)
                      if a.persym:
                          for sy in syms:
                              sub = [t for t in tr_all if t["symbol"] == sy]
                              if sub:
                                  print("     " + row(sy, sub), flush=True); lines.append(("   " + sy, row(sy, sub)))
                      sm = summ(tf, tset, sd, em, tr_all); sm["adx_min"] = adx_min; sm["atr_min"] = atr_min; sm["vol_min"] = vol_min; sm["vwma"] = vw_p; sm["carpan"] = mult; sm["atr"] = sts.ST_PERIOD
                      summary.append(sm); lines.append((head, row(tf, tr_all)))
        print("-" * 170)
    print("en5'siz = en kazancli 5 islem cikarilinca toplam (tek islemlere bagimlilik testi). yarı1/2 = donemin ilk/ikinci yarisinin toplami.")
    print("Not: toplam, islem basina fiyat % toplamidir (kaldiracsiz, esit agirlik); coin listesi bugunun en likitleri (iyimser egilim olabilir).")
    base = a.out
    with open(base + ".txt", "w", encoding="utf-8") as f:
        f.write(f"{len(syms)} coin, {a.days} gun, komisyon+kayma {a.fee}%/yon\n\n")
        for h, r in lines: f.write(h + "\n   " + r + "\n")
    pd.DataFrame(summary).to_csv(base + ".csv", index=False)
    print(f"\nSonuclar kaydedildi: {base}.txt  ve  {base}.csv  (su an bulundugunuz klasorde)")
    if a.csv and first: pd.DataFrame(first).to_csv(a.csv, index=False); print("islemler yazildi:", a.csv)


if __name__ == "__main__":
    main()
