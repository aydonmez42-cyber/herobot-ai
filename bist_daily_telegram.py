"""
BIST gunluk Supertrend ALIM taramasi -> Telegram.

Her is gunu 18:30'da (Istanbul saati) bir kez:
  * Borsa Istanbul hisselerini GUNLUK grafikte tarar (bugunun kapanmis mumu dahil),
  * Supertrend cizgisini bugun yukari kiran ve cizginin USTUNDE kapatan (trend DOWN -> UP, flip_bars=0) hisseleri bulur,
  * "bugun alim veren hisseler" listesini Telegram'a gonderir.

Veri TradingView'dan gelir (Binance'e dokunmaz). Ayni Supertrend hesabi paneldeki Borsa Istanbul taramasiyla birebir aynidir.

Ortam degiskenleri (hepsi istege bagli):
  BIST_TG_ENABLED      varsayilan on   (off = kapat)
  BIST_TG_TIME         varsayilan 18:30 (HH:MM, Istanbul)
  BIST_TG_UNIVERSE     varsayilan XUTUM (XU030 / XU100 / XUTUM)
  BIST_TG_RUN_NOW=1    TEST: sunucu acilinca bir kez hemen calistirir (saat/gun kontrolu yok). Testten sonra degiskeni silin.
Telegram: mevcut TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID (yonetici bildirim kanali) kullanilir.
"""
import json
import os
import threading
import time

import numpy as np
import pandas as pd

import scanner_st_stocks as sss
import telegram_notifier as tg
import tv_guard  # noqa: F401  (sss ile ayni istek sinirlayici)

TZ = 'Europe/Istanbul'
ENABLED = os.environ.get('BIST_TG_ENABLED', 'on').strip().lower() not in ('off', '0', 'false', 'no')
UNIVERSE = (os.environ.get('BIST_TG_UNIVERSE') or sss.DEFAULT_BIST_UNIVERSE).strip().upper()
RUN_NOW = os.environ.get('BIST_TG_RUN_NOW', '').strip().lower() in ('1', 'true', 'yes', 'on')
MAX_ATTEMPTS = 3
RETRY_WAIT_S = 300
FAIL_TOLERANCE = 0.03          # hisselerin %3'unden fazlasi icin veri alinamazsa tarama tekrarlanir
SESSION_DONE_HOUR_MIN = (18, 15)   # BIST kapanis + kapanis seansi bittikten sonra bugunun mumu "kapanmis" sayilir
MSG_LIMIT = 3800               # Telegram siniri 4096 karakter

_STATE_FILE = os.path.join(os.environ.get('PAPER_DATA_DIR', '') or '.', 'bist_tg_last.json')


def _parse_time(txt):
    try:
        h, m = str(txt).strip().split(':')
        h, m = int(h), int(m)
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except Exception:
        pass
    return 18, 30


RUN_AT = max(_parse_time(os.environ.get('BIST_TG_TIME', '18:30')), SESSION_DONE_HOUR_MIN)   # kapanis seansi bitmeden (18:15 oncesi) taranmaz


def _load_last():
    try:
        with open(_STATE_FILE) as fh:
            return json.load(fh).get('date')
    except Exception:
        return None


def _save_last(day):
    try:
        with open(_STATE_FILE, 'w') as fh:
            json.dump({'date': day}, fh)
    except Exception:
        pass


class _DailyScan(sss._Scan):
    """Panel taramasindan tek farki: seans bittiyse BUGUNUN gunluk mumunu da kapanmis sayar."""

    def __init__(self, universe, include_today):
        super().__init__('bist', '1D', universe)
        self.include_today = include_today

    def _closed(self, df):
        today = self._today()
        local_date = df['timestamp'].dt.tz_convert(self.tz).dt.date
        if self.include_today:
            return df.loc[local_date <= today].reset_index(drop=True)
        return df.loc[local_date < today].reset_index(drop=True)

    def analyse(self, symbol):
        try:
            df, _ex = self._bars(symbol)
            df = df.sort_values('timestamp').drop_duplicates('timestamp').reset_index(drop=True)
            closed = self._closed(df)
            if len(closed) < sss.PERIOD + 30:
                return None
            up, line = sss.supertrend(closed)
            last = len(closed) - 1
            if last < 1 or np.isnan(line[last]) or np.isnan(line[last - 1]):
                return None
            price = float(closed.iloc[last]['close'])
            prev = float(closed.iloc[last - 1]['close'])
            bar_date = closed.iloc[last]['timestamp'].tz_convert(self.tz).date()
            return {
                'symbol': symbol, 'price': price,
                'change_pct': (price / prev - 1) * 100 if prev else 0.0,
                'st': float(line[last]),
                'dist_pct': (price - float(line[last])) / price * 100.0 if price else 0.0,
                'flip_up_today': bool(up[last]) and not bool(up[last - 1]),
                'bar_date': bar_date,
            }
        except Exception:
            with self.lock:
                self.failed += 1
            return None


def _scan_once(include_today):
    sc = _DailyScan(UNIVERSE, include_today)
    symbols = sc._symbols()
    results = []
    sc.failed = 0
    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=sss.WORKERS) as ex:
        futs = [ex.submit(sc.analyse, s) for s in symbols]
        for f in as_completed(futs):
            r = f.result()
            if r:
                results.append(r)
    return results, len(symbols), sc.failed


def _fmt_price(v):
    return f'{v:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')


def _fmt_pct(v, sign=True):
    s = f'{v:+.1f}' if sign else f'{v:.1f}'
    return s.replace('.', ',') + '%'


def _build_messages(day, buys, scanned, failed, test_note=''):
    head = f'📈 BIST Supertrend · Bugün alım veren hisseler\n📅 {day.strftime("%d.%m.%Y")} · günlük kapanış{test_note}\n'
    foot = f'\n🔎 {scanned - failed} hisse tarandı'
    if failed:
        foot += f' · ⚠️ {failed} hisse için veri alınamadı'
    foot += '\nSinyal: günlük mumda Supertrend yukarı kırıldı ve destek seviyesinin üzerinde kapandı. Yatırım tavsiyesi değildir.'
    if not buys:
        return [head + '\nBugün yeni alım sinyali veren hisse yok.' + foot]
    buys = sorted(buys, key=lambda r: r['dist_pct'])        # cizgiye en yakin (en az uzamis) once
    lines = []
    for i, r in enumerate(buys, 1):
        lines.append(f'{i}. {r["symbol"]} · ₺{_fmt_price(r["price"])} ({_fmt_pct(r["change_pct"])}) · destek seviyesi ₺{_fmt_price(r["st"])} · desteğe uzaklık {_fmt_pct(r["dist_pct"], sign=False)}')
    title = f'\n🟢 Alım sinyali: {len(buys)} hisse (desteğe yakın olan önce)\n'
    msgs, cur = [], head + title
    for ln in lines:
        if len(cur) + len(ln) + 1 > MSG_LIMIT:
            msgs.append(cur.rstrip())
            cur = f'📈 BIST Supertrend (devam)\n'
        cur += ln + '\n'
    cur += foot
    msgs.append(cur)
    return msgs


def run_report(force=False):
    """Taramayi yapar, Telegram'a gonderir. Gonderildiyse True doner."""
    now = pd.Timestamp.now(tz=TZ)
    weekday = now.weekday() < 5
    after_close = (now.hour, now.minute) >= SESSION_DONE_HOUR_MIN
    include_today = weekday and after_close
    if not include_today and not force:
        return False
    results, scanned, failed = [], 0, 0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            results, scanned, failed = _scan_once(include_today)
        except Exception as e:
            print(f'BIST TG | tarama hatasi (deneme {attempt}): {type(e).__name__}: {str(e)[:160]}', flush=True)
            results, scanned, failed = [], 0, 0
        if results and failed <= max(5, FAIL_TOLERANCE * max(scanned, 1)):
            break
        if attempt < MAX_ATTEMPTS:
            print(f'BIST TG | eksik veri ({failed}/{scanned}), {RETRY_WAIT_S} sn sonra tekrar denenecek', flush=True)
            time.sleep(RETRY_WAIT_S)
    if not results:
        tg.send_message('⚠️ BIST Supertrend günlük tarama yapılamadı (veri alınamadı). Panelden manuel tarama yapabilirsiniz.')
        return False
    last_day = max(r['bar_date'] for r in results)
    if include_today and not force and last_day != now.date():
        print(f'BIST TG | bugun ({now.date()}) icin gunluk mum yok (tatil/seans yok), mesaj gonderilmedi | son mum={last_day}', flush=True)
        return True                                       # bugun icin is tamam: tekrar denenmesin
    note = '' if (include_today and last_day == now.date()) else f' · (TEST: son kapanan gün {last_day.strftime("%d.%m.%Y")})'
    buys = [r for r in results if r['flip_up_today'] and r['bar_date'] == last_day]
    for m in _build_messages(last_day, buys, scanned, failed, note):
        tg.send_message(m)
        time.sleep(1)
    print(f'BIST TG | gonderildi | {len(buys)} alim sinyali | {scanned} hisse | veri alinamayan={failed} | gun={last_day}', flush=True)
    return True


def loop():
    if not ENABLED:
        print('BIST TG | kapali (BIST_TG_ENABLED=off)', flush=True)
        return
    print(f'BIST TG | aktif | her is gunu {RUN_AT[0]:02d}:{RUN_AT[1]:02d} (Istanbul) | evren={UNIVERSE} | Telegram: yonetici kanali', flush=True)
    if RUN_NOW:
        time.sleep(20)
        try:
            print('BIST TG | TEST: hemen calistiriliyor (BIST_TG_RUN_NOW)', flush=True)
            run_report(force=True)
        except Exception as e:
            print(f'BIST TG | TEST hatasi: {type(e).__name__}: {e}', flush=True)
    while True:
        try:
            now = pd.Timestamp.now(tz=TZ)
            today = now.date().isoformat()
            due = now.weekday() < 5 and (now.hour, now.minute) >= RUN_AT and now.hour < 23
            if due and _load_last() != today:
                _save_last(today)                          # tekrar tekrar denenip mesaj yagmasin
                run_report()
        except Exception as e:
            print(f'BIST TG | HATA: {type(e).__name__}: {str(e)[:200]}', flush=True)
        time.sleep(30)
