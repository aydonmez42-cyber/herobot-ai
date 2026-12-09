# -*- coding: utf-8 -*-
"""Stoch & RSI & ADX gostergesinin YENIDEN KURULMUS sureti (TradingView kodu gorulmedi; girdi degerleri ayar ekranindan alindi).
Yalnizca hesaplama: EMA 15/50/75, RSI 14 (70/30), MACD 12/26/9, Stoch 14/3/3 (EMA), ADX DI 14 / smoothing 14 / MA 14 (EMA), esik 20, bantlar 80/50/20.
Sinyal mantigi (trend/ADX/asiri bolge) orijinalle birebir ayni OLMAYABILIR; filtre olarak backtest'te denenir."""
import numpy as np
import pandas as pd

P = dict(ma1=15, ma2=50, ma3=75, rsi=14, macd_f=12, macd_s=26, macd_sig=9, st_k=14, st_d=3, st_slow=3,
         di=14, adx_sm=14, adx_ma=14, adx_thr=20.0, upper=80.0, center=50.0, lower=20.0)


def _rma(x, n):
    return x.ewm(alpha=1.0 / n, adjust=False).mean()


def compute(df, p=None):
    p = {**P, **(p or {})}
    c, h, l = df["close"].astype(float), df["high"].astype(float), df["low"].astype(float)
    ema = lambda x, n: x.ewm(span=n, adjust=False).mean()
    out = {}
    out["ema1"], out["ema2"], out["ema3"] = ema(c, p["ma1"]), ema(c, p["ma2"]), ema(c, p["ma3"])
    macd = ema(c, p["macd_f"]) - ema(c, p["macd_s"]); sig = ema(macd, p["macd_sig"])
    out["macd"], out["macd_sig"] = macd, sig
    d = c.diff(); up = d.clip(lower=0); dn = (-d).clip(lower=0)
    rs = _rma(up, p["rsi"]) / _rma(dn, p["rsi"]).replace(0, np.nan)
    out["rsi"] = (100 - 100 / (1 + rs)).fillna(50.0)
    ll, hh = l.rolling(p["st_k"]).min(), h.rolling(p["st_k"]).max()
    k = 100 * (c - ll) / (hh - ll).replace(0, np.nan)
    dd = ema(k, p["st_d"]); out["stoch_k"], out["stoch_d"], out["stoch_slow"] = k, dd, ema(dd, p["st_slow"])
    up_m = h.diff(); dn_m = -l.diff()
    plus = np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0); minus = np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    atr = _rma(tr, p["di"])
    pdi = 100 * _rma(pd.Series(plus, index=df.index), p["di"]) / atr
    mdi = 100 * _rma(pd.Series(minus, index=df.index), p["di"]) / atr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    adx = _rma(dx.fillna(0.0), p["adx_sm"])
    out["pdi"], out["mdi"], out["adx"], out["adx_ma"] = pdi, mdi, adx, ema(adx, p["adx_ma"])
    return {k2: v.to_numpy(dtype=float) for k2, v in out.items()}


def gates(a, p=None):
    """Her mum icin LONG/SHORT izin dizileri (bool). Filtre bilesenleri ayri ayri."""
    p = {**P, **(p or {})}
    t_up = (a["ema1"] > a["ema2"]) & (a["macd"] > a["macd_sig"])
    t_dn = (a["ema1"] < a["ema2"]) & (a["macd"] < a["macd_sig"])
    adx_ok = a["adx"] > p["adx_thr"]
    adx_l = adx_ok & (a["pdi"] > a["mdi"]); adx_s = adx_ok & (a["mdi"] > a["pdi"])
    ex_l = (a["stoch_slow"] < p["upper"]) & (a["rsi"] < 70.0)       # long: asiri alimda kovalama yok
    ex_s = (a["stoch_slow"] > p["lower"]) & (a["rsi"] > 30.0)       # short: asiri satimda kovalama yok
    return {"trend": (t_up, t_dn), "adx": (adx_l, adx_s), "asiri": (ex_l, ex_s)}


def pullback_signals(df, st_dir, st_line, p=None, lower=None, upper=None):
    """Kullanici kurali (Supertrend yonunde geri cekilme girisi):
    LONG : Supertrend yukari (yesil) + Stoch %D (mavi) Slow%D'yi (kirmizi) YUKARI keser + kesisimde Slow%D < alt cizgi (20)
    SHORT: Supertrend asagi (kirmizi) + Stoch %D (mavi) Slow%D'yi ASAGI keser + kesisimde Slow%D > ust cizgi (80)
    Sinyal, kesisimin oldugu KAPANMIS mumda uretilir; giris sonraki mumun acilisinda. Stop seviyesi = o mumdaki Supertrend cizgisi.
    Doner: {mum_indeksi: [("SRA", sig)]}"""
    p = {**P, **(p or {})}
    lo = p["lower"] if lower is None else lower
    up = p["upper"] if upper is None else upper
    a = compute(df, p)
    d, sl = a["stoch_d"], a["stoch_slow"]
    out = {}
    idx = df.index; close = df["close"].to_numpy(dtype=float)
    for j in range(1, len(df) - 1):
        if not (np.isfinite(d[j]) and np.isfinite(sl[j]) and np.isfinite(d[j - 1]) and np.isfinite(sl[j - 1])):
            continue
        dr = st_dir[j]; ln = st_line[j]
        if dr == 0 or not np.isfinite(ln):
            continue
        side = None
        if dr == 1 and d[j - 1] <= sl[j - 1] and d[j] > sl[j] and sl[j] < lo:
            side = "LONG"
        elif dr == -1 and d[j - 1] >= sl[j - 1] and d[j] < sl[j] and sl[j] > up:
            side = "SHORT"
        if side:
            out[j] = [("SRA", {"side": side, "signal_time": idx[j], "signal_close": float(close[j]), "age_bars": 0,
                               "st": float(ln), "kind": "SRA_" + side})]
    return out


def exit_rules(df, p=None, lower=None, upper=None):
    """Gostergenin 'close sign' (daire) mantiginin yeniden kurulumu: pozisyon KARSI Stochastic bolgesinde kapanir.
    'bolge' : LONG -> Slow%D >= ust cizgi (80); SHORT -> Slow%D <= alt cizgi (20)
    'kesisim': giris kuralinin aynasi: LONG -> %D, Slow%D'yi asagi keser ve Slow%D > 80; SHORT -> %D yukari keser ve Slow%D < 20
    Doner: {kural: (long_exit_bool[n], short_exit_bool[n])} (kapanmis mum indeksiyle)"""
    p = {**P, **(p or {})}
    lo = p["lower"] if lower is None else lower
    up = p["upper"] if upper is None else upper
    a = compute(df, p)
    d, sl = a["stoch_d"], a["stoch_slow"]
    dp, sp = np.roll(d, 1), np.roll(sl, 1)
    zone = (sl >= up, sl <= lo)
    cross = ((dp >= sp) & (d < sl) & (sl > up), (dp <= sp) & (d > sl) & (sl < lo))
    return {"zone": zone, "cross": cross}
