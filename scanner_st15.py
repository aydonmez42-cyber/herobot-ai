"""
Supertrend taramasi - 1 SAATLIK grafik, her SAAT BASI otomatik (Supertrend ATR 10, carpan 4.7, kaynak OHLC4; her coin cizginin ustundaysa LONG, altindaysa SHORT listelenir).

Sinyal mantigi supertrend_signal.py icindedir (TradingView "ST Sinyal" Pine kodunun birebir karsiligi):
  LONG  = Supertrend'i yukari kirip ustunde mum kapatti (veya stop sonrasi yeniden giris),
  SHORT = Supertrend'i asagi kirip altinda mum kapatti.
Her saat basinda (hh:00) o ana kadar KAPANMIS son mum kullanilir. Listelenen/islem acan sinyal: SON kapanmis mumdaki LONG/SHORT donusudur (yas 0).
Olusmakta olan mum taramada atilir; mum-ici SHORT girisi paper_trading.st_intrabar_short_check ile canli fiyattan yapilir.

Dashboard: /api/scanner_st rotalari bu modulu kullanir (scanner_st.py 4s/1g/1h taramasi DEGISMEDEN kalir; grafik ve hisse taramalari onu kullanir).
Evren: en likit SCAN_ST_TOP_N (varsayilan 100) USDT-M surekli kontrat.
"""
import os
import threading
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests

import binance_live as blive
import supertrend_signal as sts
from indicators import supertrend as _st_df

PERIOD = sts.ST_PERIOD
FACTOR = sts.ST_MULT
INTERVAL = (os.environ.get('ST_INTERVAL', '15m').strip() or '15m')    # sinyal mumu; tarama her saat basi (SCANNER_EVERY_MIN) son kapanmis mumlara bakar
TIMEFRAMES = (INTERVAL,)
TOP_N = int(os.environ.get('SCAN_ST_TOP_N', '100'))
_EXCLUDE = {x.strip().upper() for x in os.environ.get('ST_EXCLUDE_SYMBOLS', 'PAXGUSDT,XAUTUSDT,XAUUSDT,XAGUSDT').split(',') if x.strip()}
PACE_S = float(os.environ.get('SCAN_ST_PACE_S', '0.15'))
MIN_GAP_S = float(os.environ.get('SCAN_ST_MIN_GAP_S', '120'))
SCAN_EVERY_MIN = max(5, int(os.environ.get('SCANNER_EVERY_MIN', '60')))
KLINE_LIMIT = 499                      # Binance agirligi 2 (500+ olursa 5)
MIN_CANDLES = 60
FAPI = os.environ.get('BINANCE_FAPI_URL', 'https://fapi.binance.com')

# ---- Evrenler: LIQ100 (varsayilan, robotun otomatik taramasi) / TOP10 (piyasa degeri) / VOL20 (24s hacim) / ALL (tum USDT-M) ----
UNIVERSES = ('LIQ100', 'TOP10', 'VOL20', 'ALL')
PACE_ALL_S = float(os.environ.get('SCAN_ST_PACE_ALL_S', '0.5'))
MIN_GAP_ALL_S = float(os.environ.get('SCAN_ST_MIN_GAP_ALL_S', '900'))   # 'Binance tumu' taramasi en sik 15 dk'da bir
COINGECKO_URL = os.environ.get('COINGECKO_MARKETS_URL', 'https://api.coingecko.com/api/v3/coins/markets')
TOP10_FALLBACK = [x.strip().upper() for x in os.environ.get(
    'ST_TOP10_FALLBACK', 'BTC,ETH,BNB,XRP,SOL,DOGE,TRX,ADA,LINK,AVAX').split(',') if x.strip()]
_NOT_COINS = {'USDT', 'USDC', 'USDE', 'DAI', 'FDUSD', 'USDS', 'TUSD', 'BUSD', 'PYUSD', 'USDD', 'USD1', 'USDG', 'USDT0',
              'STETH', 'WSTETH', 'WETH', 'WBTC', 'WEETH', 'WBETH', 'CBBTC', 'RETH', 'BSC-USD', 'SUSDE', 'BUIDL', 'USDTB'}

_lock = threading.Lock()
_state = {'status': 'IDLE', 'results': [], 'started_at': None, 'finished_at': None, 'progress': 0, 'total': 0,
          'last_error': None, 'partial': False, 'asof': None, 'interval': INTERVAL,
          'every_min': SCAN_EVERY_MIN}
_LAST_FILE = os.path.join(os.environ.get('PAPER_DATA_DIR', '') or '.', 'scan_last_ok.json')


def _save_last_ok(results, finished_at, asof):
    try:
        import json as _j
        with open(_LAST_FILE, 'w') as fh:
            _j.dump({'results': results, 'finished_at': finished_at, 'asof': str(asof)}, fh)
    except Exception:
        pass


def _load_last_ok():
    try:
        import json as _j
        with open(_LAST_FILE) as fh:
            d = _j.load(fh)
        if d.get('results'):
            return d
    except Exception:
        pass
    return None


_last_finish_ts = 0.0
_states = {'LIQ100': _state}                 # robotun okudugu durum = LIQ100 (degismeden kalir)
for _u in UNIVERSES[1:]:
    _states[_u] = {'status': 'IDLE', 'results': [], 'started_at': None, 'finished_at': None, 'progress': 0, 'total': 0,
                   'last_error': None, 'partial': False, 'asof': None, 'interval': INTERVAL, 'every_min': SCAN_EVERY_MIN}
_CG = {'t': 0.0, 'syms': None}
_lk = _load_last_ok()
if _lk:
    _state.update({'results': _lk['results'], 'finished_at': _lk.get('finished_at'), 'stale_asof': _lk.get('asof')})   # yalniz gosterim: status IDLE oldugu icin robot bunu islemez


def _u(universe):
    u = str(universe or 'LIQ100').upper()
    return u if u in UNIVERSES else 'LIQ100'


def _top_by_market_cap(n=10):
    """Piyasa degerine gore ilk n coin (CoinGecko, 6 saat onbellek); alinamazsa kayitli liste. Doner: (semboller, approx)."""
    if _CG['syms'] and time.time() - _CG['t'] < 6 * 3600:
        return _CG['syms'][:n], False
    try:
        r = requests.get(COINGECKO_URL, params={'vs_currency': 'usd', 'order': 'market_cap_desc', 'per_page': 60, 'page': 1},
                         timeout=15, headers={'Accept': 'application/json', 'User-Agent': 'Mozilla/5.0'})
        r.raise_for_status()
        syms = []
        for c in r.json():
            s = str(c.get('symbol') or '').upper()
            if s and s not in _NOT_COINS and 'USD' not in s and s not in syms:
                syms.append(s)
        if len(syms) < 10:
            raise RuntimeError('CoinGecko listesi kisa')
        _CG.update({'t': time.time(), 'syms': syms})
        return syms[:n], False
    except Exception as e:
        print(f'SCAN | piyasa degeri listesi alinamadi ({type(e).__name__}); kayitli liste kullaniliyor', flush=True)
        return list(TOP10_FALLBACK), True


def _get(url, params=None, timeout=15):
    r = requests.get(url, params=params, timeout=timeout)
    blive._note_rate_limit(r)
    r.raise_for_status()
    return r.json()


MIN_LISTING_DAYS = float(os.environ.get('ST_MIN_LISTING_DAYS', '14'))   # bundan yeni listelenen kontratlar taranmaz / islem acilmaz (0 = kapali)
_ONB = {'t': 0.0, 'm': {}}


def _onboard_map():
    """sembol -> Binance'te listelenme zamani (ms). 6 saatte bir tazelenir."""
    if not _ONB['m'] or time.time() - _ONB['t'] > 6 * 3600:
        try:
            data = _get(f'{FAPI}/fapi/v1/exchangeInfo', timeout=25)
            _ONB['m'] = {s['symbol']: s.get('onboardDate') for s in (data.get('symbols') or []) if s.get('onboardDate')}
            _ONB['t'] = time.time()
        except Exception as e:
            print(f'SCAN | listeleme tarihi alinamadi: {type(e).__name__}: {e}', flush=True)
    return _ONB['m']


def listing_age_days(symbol):
    ms = _onboard_map().get(symbol)
    return (time.time() * 1000.0 - float(ms)) / 86400000.0 if ms else None     # bilinmiyorsa None (engelleme)


def is_new_listing(symbol):
    if MIN_LISTING_DAYS <= 0:
        return False
    age = listing_age_days(symbol)
    return age is not None and age < MIN_LISTING_DAYS


_UNI_CACHE = {}   # top_n -> (zaman, satirlar): Binance 418/429 verirse son basarili evren kullanilir


def _universe_n(top_n):
    try:
        rows = _universe_n_live(top_n)
        if rows:
            _UNI_CACHE[top_n] = (time.time(), rows)
        return rows
    except Exception as e:
        c = _UNI_CACHE.get(top_n)
        if c and time.time() - c[0] < 24 * 3600:
            print(f'SCAN-ST | evren alinamadi ({type(e).__name__}); onbellekteki liste kullaniliyor ({int((time.time() - c[0]) / 60)} dk once)', flush=True)
            return c[1]
        raise


def _universe_n_live(top_n):
    info = blive.get_exchange_info() or {}
    ok = {s for s, i in info.items()
          if i.get('quoteAsset') == 'USDT' and i.get('contractType') == 'PERPETUAL' and i.get('status') == 'TRADING'}
    rows = []
    for t in _get(f'{FAPI}/fapi/v1/ticker/24hr', timeout=20):
        sym = t.get('symbol')
        if sym in ok and sym.upper() not in _EXCLUDE and not is_new_listing(sym):
            try:
                rows.append((sym, float(t.get('quoteVolume') or 0), float(t.get('priceChangePercent') or 0)))
            except Exception:
                continue
    rows.sort(key=lambda r: r[1], reverse=True)
    return rows[:top_n]


def _universe_for(universe):
    """Doner: (satirlar [(sembol, hacim, degisim%)], approx, kaynak)."""
    u = _u(universe)
    if u == 'LIQ100':
        return _universe_n(TOP_N), False, f'24s hacme gore en likit {TOP_N}'
    if u == 'VOL20':
        return _universe_n(20), False, '24s hacme gore ilk 20'
    if u == 'ALL':
        return _universe_n(10000), False, 'tum USDT-M surekli kontratlar'
    allrows = {r[0]: r for r in _universe_n(10000)}
    caps, approx = _top_by_market_cap(10 + 6)
    out = []
    for base in caps:
        for cand in (base + 'USDT', '1000' + base + 'USDT'):
            if cand in allrows:
                out.append(allrows[cand]); break
        if len(out) >= 10:
            break
    return out, approx, 'piyasa degerine gore ilk 10' if not approx else 'kayitli liste (piyasa degeri alinamadi)'


def _klines(symbol):
    data = _get(f'{FAPI}/fapi/v1/klines', {'symbol': symbol, 'interval': INTERVAL, 'limit': KLINE_LIMIT})
    cols = ['open_time', 'open', 'high', 'low', 'close', 'volume', 'close_time', 'quote_volume',
            'trades', 'tb', 'tq', 'ignore']
    df = pd.DataFrame(data, columns=cols)
    for c in ['open', 'high', 'low', 'close', 'volume']:
        df[c] = pd.to_numeric(df[c], errors='coerce')
    df['close_time'] = pd.to_datetime(df['close_time'], unit='ms', utc=True)
    return df


def _wilder_atr(df, n=14):
    pc = df['close'].shift(1)
    tr = pd.concat([df['high'] - df['low'], (df['high'] - pc).abs(), (df['low'] - pc).abs()], axis=1).max(axis=1)
    return float(tr.ewm(alpha=1.0 / n, adjust=False).mean().iloc[-1])


def _analyse(symbol, vol, chg, asof):
    df = _klines(symbol)
    closed = df[df['close_time'] <= asof].reset_index(drop=True)          # yalnizca kapanmis mumlar
    if len(closed) < MIN_CANDLES:
        return None
    ind = closed.set_index('close_time')
    st = sts.st_calc(ind, PERIOD, FACTOR)
    last = len(ind) - 1
    line = float(st['supertrend'].iloc[last])
    if np.isnan(line):
        return None
    up = int(st['supertrend_direction'].iloc[last]) == 1
    d = st['supertrend_direction'].to_numpy()
    j = last
    while j > 0 and d[j - 1] == d[last]:
        j -= 1
    price = float(df.iloc[-1]['close'])
    sig = sts.latest_entry_signal(ind)              # islem sinyali: SON kapanmis mumda cizgi kirilip mum kapandi (yas 0)
    lst = sts.state_entry_signal(ind)               # liste: cizgi ustu = LONG, alti = SHORT
    conf = sts.confluence_signal(ind)               # Supertrend kirilimi + UT Bot ayni yonde (ayni mum ya da 1 mum arayla)
    ut = sts.ut_entry_signal(ind)                   # UT Bot ikinci sans sinyali (Supertrend trendiyle uyumlu, kapanmis mum)
    row = {
        'symbol': symbol, 'price': price, 'change_pct': chg, 'volume': vol,
        'trend': 'UP' if up else 'DOWN', 'st': line,
        'dist_pct': (price - line) / price * 100.0 if price else None,
        'flip_bars': int(last - j), 'flip_time': ind.index[j].isoformat(),
        'atr': _wilder_atr(closed), 'candle_time': ind.index[last].isoformat(),
        'signal': None, 'signal_kind': None, 'signal_age': None, 'level': None, 'signal_close': None, 'entry': False,
        'ut_side': None, 'ut_age': None, 'ut_time': None, 'ut_close': None,
        'conf_side': None,
    }
    if lst:                                         # her coin listelenir; yas = trendin basladigi mumdan beri gecen mum (0 = bu mumda kirildi)
        row.update({'signal': lst['side'], 'signal_kind': lst['kind'], 'signal_age': int(last - j), 'level': lst['level'], 'signal_st': lst['st'],
                    'signal_close': lst['signal_close'], 'signal_time': pd.Timestamp(lst['signal_time']).isoformat()})
    if sig:
        row.update({'entry': True, 'signal': sig['side'], 'signal_kind': sig['kind'], 'signal_age': int(sig['age_bars']),
                    'level': sig['level'], 'signal_st': sig.get('st'),       # = guncel Supertrend cizgisi (onay beklerken hareket eder)
                     'signal_close': sig['signal_close'],
                    'signal_time': pd.Timestamp(sig['signal_time']).isoformat()})
    if ut:
        row.update({'ut_side': ut['side'], 'ut_age': int(ut['age_bars']), 'ut_time': pd.Timestamp(ut['signal_time']).isoformat(),
                    'ut_close': ut['signal_close'], 'ut_st': ut['st'], 'ut_ext_level': ut.get('ext_level')})
    if conf:
        row.update({'conf_side': conf['side'], 'conf_age': int(conf['age_bars']), 'conf_time': pd.Timestamp(conf['signal_time']).isoformat(),
                    'conf_close': conf['signal_close'], 'conf_level': conf['level'], 'conf_st': conf['st'],
                    'conf_st_time': pd.Timestamp(conf['st_time']).isoformat(), 'conf_ut_time': pd.Timestamp(conf['ut_time']).isoformat()})
    return row


def snapshot(tf=None, universe=None):
    u = _u(universe)
    with _lock:
        out = dict(_states[u])
        out['results'] = list(_states[u]['results'])
    out.update({'interval': INTERVAL, 'min_gap_s': MIN_GAP_S, 'universe': u})
    wait = MIN_GAP_S - (time.time() - _last_finish_ts) if _last_finish_ts else 0
    out['next_allowed_in_s'] = max(0, int(wait))
    return out


def _run(asof, universe_name='LIQ100'):
    global _last_finish_ts
    st = _states[universe_name]
    pace = PACE_ALL_S if universe_name == 'ALL' else PACE_S
    results, partial, err, approx, source = [], False, None, False, None
    n_fail, first_fail = 0, None
    try:
        universe, approx, source = _universe_for(universe_name)
        with _lock:
            st['total'] = len(universe)
        for n, (sym, vol, chg) in enumerate(universe, 1):
            if blive.in_rate_limit_cooldown():
                partial, err = True, 'Binance istek siniri: tarama yarida durduruldu, birkac dakika sonra tekrar denenecek.'
                break
            try:
                row = _analyse(sym, vol, chg, asof)
                if row:
                    results.append(row)
            except requests.HTTPError as e:
                if getattr(e.response, 'status_code', None) in (418, 429):
                    partial, err = True, f'Binance istek siniri (HTTP {e.response.status_code}): tarama yarida durduruldu.'
                    break
                n_fail += 1
                if first_fail is None:
                    first_fail = f'{sym}: HTTP {getattr(e.response, "status_code", "?")} {str(e)[:100]}'
                    print(f'SCAN-ST | satir hatasi (ilk) {first_fail}', flush=True)
            except Exception as e:
                n_fail += 1
                if first_fail is None:
                    first_fail = f'{sym}: {type(e).__name__}: {str(e)[:120]}'
                    print(f'SCAN-ST | satir hatasi (ilk) {first_fail}', flush=True)
            with _lock:
                st['progress'] = n
            time.sleep(pace)
    except Exception as e:
        err = f'{type(e).__name__}: {str(e)[:160]}'
    if not results and not err and not partial:
        err = f'Hic coin analiz edilemedi (denenen: {n_fail} hata, ilk hata: {first_fail}) - arayuz 15 dk verisi alamiyor olabilir'
    if n_fail and not err:
        err = f'{n_fail} coin analiz edilemedi (ilk hata: {first_fail})' if n_fail >= max(3, len(results)) else None
    fresh = list(results)
    failed = bool(err and not fresh)
    if not fresh:
        results = list(st.get('results') or [])           # basarisiz taramada onceki sonuclari silme (yalniz gosterim)
    with _lock:
        st.update({'results': results, 'partial': partial, 'last_error': err,
                   'status': 'ERROR' if failed else 'READY',
                   'finished_at': datetime.now(timezone.utc).isoformat(),
                   'asof': asof.isoformat() if not failed else st.get('asof'),   # basarisiz tarama saat sayilmaz: ban bitince tekrar denenir
                   'approx': approx, 'source': source})
    if fresh and universe_name == 'LIQ100':
        _save_last_ok(fresh, st.get('finished_at'), asof)
    _last_finish_ts = time.time()
    n_l = sum(1 for r in results if r['signal'] == 'LONG'); n_s = sum(1 for r in results if r['signal'] == 'SHORT')
    print(f'SCAN-ST-{INTERVAL.upper()} | {universe_name} | bitti | {len(results)} coin | sinyal: LONG={n_l} SHORT={n_s} | asof={asof} | partial={partial} | err={err}', flush=True)


def start_scan(tf=None, aligned=False, universe=None):
    """(started, message). aligned=True: saat basi mumuna gore; False: manuel (son kapanmis 1 saatlik mum).
    Yalnizca LIQ100 evreni robotun otomatik taramasidir; diger evrenler yalniz manuel ve gosterim amaclidir."""
    u = _u(universe)
    if aligned:
        u = 'LIQ100'
    with _lock:
        if any(s['status'] == 'SCANNING' for s in _states.values()):
            return False, 'Tarama zaten calisiyor.'
    if blive.in_rate_limit_cooldown():
        return False, 'Binance istek siniri bekleme suresi aktif; birkac dakika sonra deneyin.'
    gap = MIN_GAP_ALL_S if u == 'ALL' else MIN_GAP_S
    wait = gap - (time.time() - _last_finish_ts) if _last_finish_ts else 0
    if wait > 0:
        return False, f'Son taramanin uzerinden cok az zaman gecti; {int(wait)} sn sonra tekrar deneyin.'
    now = pd.Timestamp.now(tz='UTC')
    asof = now.floor(f'{SCAN_EVERY_MIN}min') if aligned else now.floor(INTERVAL.replace('m', 'min'))
    with _lock:
        _states[u].update({'status': 'SCANNING', 'progress': 0, 'total': 0, 'last_error': None, 'partial': False,
                           'started_at': datetime.now(timezone.utc).isoformat()})
    threading.Thread(target=_run, args=(asof, u), daemon=True).start()
    return True, 'Tarama baslatildi.'


def scan_due(now=None):
    """Saat basi sinirini gecti ve son tarama bu sinirdan ONCEki mumla yapildiysa True."""
    with _lock:
        busy = any(s['status'] == 'SCANNING' for s in _states.values())
        last = _state.get('asof')
    if busy:
        return False
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz='UTC')
    cur = now.floor(f'{SCAN_EVERY_MIN}min')
    if last is not None and pd.Timestamp(last) >= cur:
        return False
    return now >= cur + pd.Timedelta(seconds=int(os.environ.get('SCANNER_CANDLE_DELAY_S', '5')))


_diag = {'t': 0.0}


def background_loop():
    """Her 20 sn'de saat basini kontrol eder; saat basi gecince otomatik tarar (hata olursa 10 dk sonra tekrar)."""
    last_try = 0.0
    while True:
        try:
            if scan_due() and time.time() - last_try > 30:
                last_try = time.time()
                ok_s, msg_s = start_scan(aligned=True)
                if not ok_s:                                   # baslatilamadi: nedeni hem loga hem panele yaz (10 dk'da bir)
                    with _lock:
                        if _state['status'] != 'SCANNING':
                            _state['start_note'] = msg_s          # gercek tarama hatasini (last_error) EZME; yalniz not olarak sakla
                    if time.time() - _diag['t'] > 600:
                        _diag['t'] = time.time(); print(f'SCAN-ST | otomatik tarama baslatilamadi: {msg_s}', flush=True)
            else:
                with _lock:
                    errored = _state['status'] == 'READY' and _state['partial'] and _state['finished_at']
                if errored and time.time() - _last_finish_ts > 600 and time.time() - last_try > 600:
                    last_try = time.time()
                    start_scan(aligned=True)
        except Exception as e:
            with _lock:
                _state['status'], _state['last_error'] = 'ERROR', str(e)
        time.sleep(20)
