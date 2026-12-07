"""
PHASE 2 — real-money order execution supervisor.

This module never decides WHEN to trade — that is still entirely the
existing strategy/signal logic in paper_trading.py (the ETH 4H engine and
the shared watchlist). It only decides, once the strategy has already
opened or closed a PAPER position, whether to mirror that exact same
entry/exit as a REAL Binance Futures order for each user who has
explicitly turned on live trading for their own account.

Every call in here is wrapped by the caller (paper_trading.py) in a
try/except, so a bug or a Binance outage here can never break the paper
engine or the dashboard for anyone.

Safety rules enforced here, per the architecture the user chose:
  - Position size: each user's own fixed USD amount (auth.py:
    live_position_usd), never a % of balance and never a shared default.
  - Daily max-loss limit: once a user's estimated realized loss for the
    current UTC day reaches their configured limit, new entries are paused
    for that user until the next UTC day. Existing open positions are still
    actively managed/closed by the bot's own SL/TP/trailing logic — pausing
    "new entries" does not mean abandoning a position already open with
    real money on it.
  - Max leverage: capped per-user, and additionally hard-capped in this
    module (HARD_MAX_LEVERAGE) regardless of what a user configures.
  - Max open positions: per-user cap on how many symbols can be live at once.
  - Global emergency stop: an admin-controlled kill switch (auth.py) blocks
    ALL new entries for ALL users the instant it's turned on. It does NOT
    block exits — halting new trades but leaving already-open real
    positions completely unmanaged would be more dangerous than letting the
    bot keep closing them on its own stop-loss/take-profit/trailing logic.
"""
import csv
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import auth
import binance_live as blive
import telegram_notifier as tg

DATA_DIR = os.environ.get('PAPER_DATA_DIR', '')
LIVE_RUNTIME_FILE = os.environ.get(
    'LIVE_RUNTIME_FILE',
    os.path.join(DATA_DIR, 'live_runtime.json') if DATA_DIR else 'live_runtime.json'
)
LIVE_TRADES_FILE = os.environ.get(
    'LIVE_TRADES_FILE',
    os.path.join(DATA_DIR, 'live_trades.csv') if DATA_DIR else 'live_trades.csv'
)
LIVE_TRADES_FIELDS = ['username', 'side', 'symbol', 'qty', 'entry_price', 'exit_price',
                       'pnl', 'reason', 'entry_time', 'exit_time', 'source']

HARD_MAX_LEVERAGE = 10  # absolute ceiling regardless of any per-user setting


# ---------------------------------------------------------------------------
# PER-MEMBER ENTRY GUARDS (live only). The demo/paper account trades every
# signal; before a signal is copied to a member's real Binance account these
# checks run FOR THAT MEMBER:
#   BTC lock      - no new LONG copies while Bitcoin is falling (state computed
#                   by paper_trading.update_btc_lock, passed in guard_ctx)
#   loss brake    - N of THIS member's own live stop-outs inside a short window
#                   pause THIS member's new copies for a few hours
#   direction cap - at most LIVE_MAX_SAME_DIRECTION open live positions in the
#                   same direction (0 = off), counted on THIS member's account
#   late entry    - skip when price already ran away from / against the signal
# Same environment variables (Railway -> Variables) as before; each mode is
# 'on' | 'log' | 'off'.
# ---------------------------------------------------------------------------
def _env_float(name, default):
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return float(default)


def _env_mode(name, default='on'):
    v = os.environ.get(name, default).strip().lower()
    return v if v in ('on', 'log', 'off') else default


BTC_LOCK_MODE = 'off'   # kaldirildi: hem long hem short aciliyor
import binance_algo
EMERGENCY_STOP_PCT = _env_float('ST_EMERGENCY_STOP_PCT', 10.0)      # giristen % ters hareket
EMERGENCY_STOP_MODE = _env_mode('LIVE_EMERGENCY_STOP', 'on')
LOSS_BRAKE_MODE = 'off'   # kaldirildi (Supertrend-only sistem)
LOSS_BRAKE_STOP_COUNT = int(_env_float('LOSS_BRAKE_STOP_COUNT', 3))
LOSS_BRAKE_WINDOW_MIN = _env_float('LOSS_BRAKE_WINDOW_MIN', 60)
LOSS_BRAKE_PAUSE_HOURS = _env_float('LOSS_BRAKE_PAUSE_HOURS', 12)
LIVE_MAX_SAME_DIRECTION = int(_env_float('LIVE_MAX_SAME_DIRECTION', _env_float('MAX_SAME_DIRECTION', 10)))
LATE_ENTRY_MODE = _env_mode('LATE_ENTRY_MODE', 'on')
LATE_ENTRY_CHASE_ATR = _env_float('LATE_ENTRY_CHASE_ATR', 1.5)
LATE_ENTRY_ADVERSE_ATR = _env_float('LATE_ENTRY_ADVERSE_ATR', 1.0)
MAX_RECENT_SKIPS = 20


def _arm_emergency_stop(username, api_key, api_secret, symbol, side, entry_price, leverage):
    """Girisin hemen ardindan Binance'e acil stop (STOP_MARKET, closePosition) koyar. Basarisizlik islemi bozmaz,
    uyeye bildirilir. Tetik, likidasyondan once olsun diye min(pct, 80/kaldirac) kullanilir.
    Doner: pozisyon kaydina eklenecek dict."""
    if EMERGENCY_STOP_MODE != 'on' or EMERGENCY_STOP_PCT <= 0:
        return {}
    pct = min(EMERGENCY_STOP_PCT, 80.0 / max(1, int(leverage or 1)))
    trigger = entry_price * (1 - pct / 100.0) if side == 'LONG' else entry_price * (1 + pct / 100.0)
    try:
        ok, res = binance_algo.place_emergency_stop(api_key, api_secret, symbol, side, trigger)
    except Exception as e:
        ok, res = False, f'{type(e).__name__}: {e}'
    if ok:
        print(f'LIVE | {username} | ACIL STOP KONDU | {side} {symbol} | tetik={trigger:.6g} (%{pct:.2f}) | id={res}', flush=True)
        return {'algo_id': res, 'emergency_stop': trigger, 'emergency_stop_pct': pct}
    print(f'LIVE | {username} | ACIL STOP KONAMADI | {side} {symbol} | {res}', flush=True)
    _notify_user(username, lambda s=symbol, sd=side, r=res: tg.live_risk_alert(
        f'{s} {sd} pozisyonu icin Binance ACIL STOP emri konamadi:\n{r}\n\nPozisyon acik ve yalnizca bot tarafindan yonetiliyor; '
        f'istersen Binance uygulamasindan kendi stop emrini ekleyebilirsin.'))
    return {'emergency_stop_error': str(res)[:160]}


def _disarm_emergency_stop(api_key, api_secret, symbol, pos):
    """Pozisyon kapandiktan sonra artakalan acil stop emrini iptal eder (aksi halde ayni sembolde sonradan acilan
    bir pozisyonu kapatabilir)."""
    if not pos or not (pos.get('algo_id') or pos.get('emergency_stop')):
        return
    try:
        ok, msg = binance_algo.cancel_emergency_stop(api_key, api_secret, symbol, pos.get('algo_id'))
        print(f'LIVE | ACIL STOP IPTAL | {symbol} | {msg}', flush=True)
    except Exception as e:
        print(f'LIVE | ACIL STOP IPTAL HATASI | {symbol} | {type(e).__name__}: {e}', flush=True)


# ---- Stratejik tutar: paper hesapla ayni risk bazli boyutlandirma (gercek Binance bakiyesine gore) ----
def _envf(name, default):
    try:
        return float(os.environ.get(name, default))
    except Exception:
        return float(default)

STRAT_RISK_PCT = _envf('LIVE_STRAT_RISK_PCT', _envf('ST_RISK_PCT', 0.25))          # stop olursa kaybedilecek bakiye %'si
STRAT_MAX_NOTIONAL_PCT = _envf('LIVE_STRAT_MAX_NOTIONAL_PCT', 25.0)                # tek pozisyon nominal ust siniri (bakiye %)
STRAT_MAX_EXPOSURE_X = _envf('LIVE_STRAT_MAX_EXPOSURE_X', _envf('ST_MAX_EXPOSURE_X', 3.0))   # toplam acik nominal <= bakiye x bu
STRAT_MIN_NOTIONAL_USD = _envf('LIVE_STRAT_MIN_USD', 10.0)                         # bundan kucuk pozisyon acilmaz
STRAT_DEFAULT_DIST = 0.06                                                          # stop seviyesi bilinmiyorsa varsayilan mesafe
STRAT_MIN_DIST = 0.005                                                             # cok yakin stopta boyut sismesin


def _strategic_position_usd(rec, api_key, api_secret, urec, price, stop_level):
    """Stratejik tutar: nominal = bakiye x risk% / stop mesafesi; tek pozisyon ust sinir, toplam maruziyet siniri ve
    kullanilabilir marj (kaldirac dahil) ile sinirlanir. Doner: (usd, hata_metni_veya_None)."""
    ov, err = blive.get_account_overview(api_key, api_secret)
    if not ov:
        return 0.0, f'Stratejik tutar için bakiye okunamadı: {err}'
    equity = float(ov.get('margin_balance') or ov.get('wallet_balance') or 0.0)
    if equity <= 0:
        return 0.0, 'Stratejik tutar için Binance vadeli işlem bakiyesi bulunamadı.'
    dist = abs(price - stop_level) / price if (stop_level and price) else STRAT_DEFAULT_DIST
    dist = max(dist, STRAT_MIN_DIST)
    n = min(equity * STRAT_RISK_PCT / 100.0 / dist, equity * STRAT_MAX_NOTIONAL_PCT / 100.0)
    open_notional = sum(float(p.get('qty') or 0) * float(p.get('entry_price') or 0) for p in (urec.get('positions') or {}).values())
    room = equity * STRAT_MAX_EXPOSURE_X - open_notional
    n = min(n, room)
    lev = max(1, min(int(rec.get('live_max_leverage') or 1), HARD_MAX_LEVERAGE))
    avail = float(ov.get('available_balance') or 0.0)
    n = min(n, avail * lev * 0.95)                  # marj yetmezse kucult
    if n < STRAT_MIN_NOTIONAL_USD:
        return 0.0, ('Stratejik tutar: toplam maruziyet sınırı doldu veya kullanılabilir marj yetersiz.' if room < STRAT_MIN_NOTIONAL_USD or avail * lev * 0.95 < STRAT_MIN_NOTIONAL_USD
                     else 'Stratejik tutar: hesaplanan pozisyon çok küçük, işlem açılmadı.')
    return float(n), None


def _resolve_position_usd(rec, api_key, api_secret, urec, price, stop_level=None):
    if (rec.get('live_sizing_mode') or 'fixed') == 'strategic':
        return _strategic_position_usd(rec, api_key, api_secret, urec, price, stop_level)
    usd = float(rec.get('live_position_usd') or 0)
    return (usd, None) if usd > 0 else (0.0, 'Canlı işlem tutarınız ayarlanmamış.')


def _parse_iso_utc(v):
    d = datetime.fromisoformat(str(v).replace('Z', '+00:00'))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _brake_until(urec, now):
    """Active loss-brake end time for this member, or None."""
    try:
        u = urec.get('brake_until')
        if u and _parse_iso_utc(u) > now:
            return _parse_iso_utc(u)
    except Exception:
        pass
    return None


def _entry_guard_for_user(urec, symbol, side, ctx, now):
    """Returns a list of blocking guard codes for this member (empty = allowed).
    Fails OPEN on any error so a bug here can never stop live copying."""
    try:
        codes = []
        if LOSS_BRAKE_MODE == 'on' and _brake_until(urec, now):
            codes.append('LOSS_BRAKE')
        if side == 'LONG' and BTC_LOCK_MODE == 'on' and ctx and ctx.get('btc_lock_active'):
            codes.append('BTC_LOCK')
        if LIVE_MAX_SAME_DIRECTION > 0:
            same = sum(1 for p in urec['positions'].values() if p.get('side') == side)
            if same >= LIVE_MAX_SAME_DIRECTION:
                codes.append('DIRECTION_LIMIT')
        if LATE_ENTRY_MODE == 'on' and ctx and ctx.get('signal_close') and ctx.get('atr') and ctx.get('price'):
            sc, atr, px = float(ctx['signal_close']), float(ctx['atr']), float(ctx['price'])
            move = (px - sc) / atr if side == 'LONG' else (sc - px) / atr
            if move > LATE_ENTRY_CHASE_ATR or move < -LATE_ENTRY_ADVERSE_ATR:
                codes.append('LATE_ENTRY')
        return codes
    except Exception as e:
        print(f'LIVE GUARD | ERROR (fail-open) | {type(e).__name__}: {e}', flush=True)
        return []


def _record_skip(urec, symbol, side, codes, now):
    skips = urec.setdefault('skips', [])
    skips.append({'symbol': symbol, 'side': side, 'codes': codes, 'at': now.isoformat()})
    del skips[:-MAX_RECENT_SKIPS]


def _record_user_stop(username, urec, now):
    """A live position of THIS member just closed at a loss via a stop. N such
    stops inside the window pause this member's new live copies."""
    if LOSS_BRAKE_MODE == 'off':
        return
    cutoff = now - timedelta(hours=24)
    stops = [t for t in urec.get('recent_stops', []) if _parse_iso_utc(t) >= cutoff]
    stops.append(now.isoformat())
    urec['recent_stops'] = stops
    window_start = now - timedelta(minutes=LOSS_BRAKE_WINDOW_MIN)
    n = sum(1 for t in stops if _parse_iso_utc(t) >= window_start)
    if n >= LOSS_BRAKE_STOP_COUNT and not _brake_until(urec, now):
        until = now + timedelta(hours=LOSS_BRAKE_PAUSE_HOURS)
        print(f'LIVE | {username} | LOSS BRAKE TRIGGERED ({LOSS_BRAKE_MODE}) | {n} stops in {LOSS_BRAKE_WINDOW_MIN:.0f} min | new live entries paused until {until.isoformat()}', flush=True)
        if LOSS_BRAKE_MODE == 'on':
            urec['brake_until'] = until.isoformat()
            _notify_user(username, lambda n=n: tg.live_risk_alert(
                f'⛔ Zarar freni devrede: {LOSS_BRAKE_WINDOW_MIN:.0f} dakika içinde {n} stop oldu.\n'
                f'Hesabınızda yeni canlı girişler {LOSS_BRAKE_PAUSE_HOURS:g} saat durduruldu. Açık pozisyonlar yönetilmeye devam eder.'))

_lock = threading.Lock()


def _notify_user(username, text):
    """Best-effort personal Telegram message — never allowed to raise, since
    this is called from inside the order-placement path.

    `text` may be a plain string OR a zero-argument callable that builds the
    string. Passing a callable means a bug while BUILDING the message (bad
    number format, missing field...) is caught and logged here too, instead
    of escaping and silently skipping the notification. Every skip/failure
    path prints a log line so a missing Telegram message can be diagnosed."""
    try:
        chat_id = auth.get_telegram_chat_id(username)
        if not chat_id:
            print(f'LIVE | TELEGRAM SKIP | {username} | Telegram bağlı değil (chat_id kayıtlı değil)', flush=True)
            return
        message = text() if callable(text) else text
        if tg.send_to(chat_id, message):
            print(f'LIVE | TELEGRAM SENT | {username} | chat_id={chat_id}', flush=True)
        else:
            print(f'LIVE | TELEGRAM SEND FAILED | {username} | chat_id={chat_id} | ayrıntı için yukarıdaki TELEGRAM | send satırlarına bakın', flush=True)
    except Exception as e:
        print(f'LIVE | TELEGRAM NOTIFY ERROR | {username} | {type(e).__name__}: {e}', flush=True)


def _log_live_trade(row):
    try:
        exists = os.path.exists(LIVE_TRADES_FILE)
        with open(LIVE_TRADES_FILE, 'a', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=LIVE_TRADES_FIELDS)
            if not exists:
                writer.writeheader()
            writer.writerow(row)
    except Exception as e:
        print(f'LIVE | TRADE LOG ERROR | {type(e).__name__}: {e}', flush=True)


def _read_live_trades():
    if not os.path.exists(LIVE_TRADES_FILE):
        return []
    try:
        with open(LIVE_TRADES_FILE, 'r', encoding='utf-8', newline='') as f:
            return list(csv.DictReader(f))
    except Exception:
        return []


def _read_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _today():
    return datetime.now(timezone.utc).date().isoformat()


def _load_runtime():
    return _read_json(LIVE_RUNTIME_FILE, {})


def _save_runtime(data):
    _write_json(LIVE_RUNTIME_FILE, data)


def _get_user_runtime(runtime, username):
    rec = runtime.setdefault(username, {
        'day': _today(), 'realized_loss_usd': 0.0, 'realized_pnl_usd': 0.0,
        'positions': {}, 'paused_today': False, 'last_error': None,
        'last_error_notified': None, 'last_daily_report_date': None,
    })
    if rec.get('day') != _today():
        rec['day'] = _today()
        rec['realized_loss_usd'] = 0.0
        rec['paused_today'] = False
    rec.setdefault('positions', {})
    rec.setdefault('realized_pnl_usd', 0.0)
    rec.setdefault('last_error_notified', None)
    rec.setdefault('last_daily_report_date', None)
    return rec


def get_runtime_status(username):
    """Read-only snapshot for the dashboard's account panel."""
    with _lock:
        runtime = _load_runtime()
        rec = _get_user_runtime(runtime, username)
        _save_runtime(runtime)
    return {
        'paused_today': bool(rec.get('paused_today')),
        'realized_loss_usd': round(rec.get('realized_loss_usd', 0.0), 2),
        'realized_pnl_usd': round(rec.get('realized_pnl_usd', 0.0), 2),
        'open_positions': rec.get('positions', {}),
        'open_position_count': len(rec.get('positions', {})),
        'last_error': rec.get('last_error'),
    }


def clear_last_error(username):
    """Canlı işlem açılıp/kapatıldığında eski hata yazısını temizler.
    Yalnızca last_error alanlarına dokunur; pozisyon ve P&L kayıtları korunur."""
    with _lock:
        runtime = _load_runtime()
        rec = _get_user_runtime(runtime, username)
        rec['last_error'] = None
        rec['last_error_notified'] = None
        _save_runtime(runtime)


# ---------------------------------------------------------------------------
# Per-user read-only views for the dashboard's "Canlı İşlemlerim" panel.
# Deliberately separate from get_runtime_status()'s small account-panel
# summary: this returns full position/trade detail, scoped to ONE user's
# own data only — never another user's, and never the shared paper engine.
# ---------------------------------------------------------------------------

_price_fallback = None   # callable(symbol) -> float | None, registered by the dashboard


def set_price_fallback(fn):
    """The dashboard registers a function that returns the latest price the
    BOT itself already has (shared state written by the bot loop), used when
    the direct Binance price lookup is unavailable."""
    global _price_fallback
    _price_fallback = fn


def get_user_open_positions_detailed(username):
    with _lock:
        runtime = _load_runtime()
        rec = _get_user_runtime(runtime, username)
        positions = dict(rec.get('positions', {}))
        _save_runtime(runtime)
    out = []
    for symbol, p in positions.items():
        entry = float(p.get('entry_price') or 0)
        qty = float(p.get('qty') or 0)
        side = p.get('side')
        src = 'binance'
        current = blive.get_mark_price(symbol)
        if current is None and _price_fallback:
            try:
                current = _price_fallback(symbol)
                src = 'bot'
            except Exception:
                current = None
        if current is None or current <= 0:
            current = entry  # no price source worked — show entry rather than a wrong number
            src = 'entry'
        unreal = (current - entry) * qty if side == 'LONG' else (entry - current) * qty
        out.append({
            'symbol': symbol, 'side': side, 'qty': qty, 'entry_price': entry,
            'current_price': current, 'unrealized_pnl': unreal, 'price_src': src,
            'leverage': p.get('leverage'), 'entry_time': p.get('entry_time'),
        })
    out.sort(key=lambda x: x.get('entry_time') or '', reverse=True)
    return out


def get_user_closed_trades(username, limit=20):
    if not os.path.exists(LIVE_TRADES_FILE):
        return []
    rows = []
    try:
        with open(LIVE_TRADES_FILE, 'r', encoding='utf-8', newline='') as f:
            for row in csv.DictReader(f):
                if row.get('username') == username:
                    rows.append(row)
    except Exception:
        return []
    rows.sort(key=lambda r: r.get('exit_time') or '', reverse=True)
    return rows[:limit]


_account_cache = {}  # username -> {'ts': float, 'data': dict}
_account_cache_lock = threading.Lock()
ACCOUNT_CACHE_SECONDS = 45
ACCOUNT_LASTGOOD_FILE = os.environ.get('LIVE_ACCOUNT_LASTGOOD_FILE', os.path.join(DATA_DIR, 'live_account_lastgood.json') if DATA_DIR else 'live_account_lastgood.json')


def _lastgood_load(username):
    try:
        return (_read_json(ACCOUNT_LASTGOOD_FILE, {}) or {}).get(username)
    except Exception:
        return None


def _lastgood_save(username, data):
    try:
        allv = _read_json(ACCOUNT_LASTGOOD_FILE, {}) or {}
        allv[username] = {k: v for k, v in data.items() if k not in ('error', 'stale_error')}
        _write_json(ACCOUNT_LASTGOOD_FILE, allv)
    except Exception:
        pass


def get_binance_account_summary(username):
    """The user's real Binance Futures wallet numbers (balance, unrealized
    P&L, realized P&L today/7d/30d, fees). Read-only and cached for a few
    seconds per user so a dashboard that refreshes often does not hammer
    Binance (which is already rate limited). Always returns a dict; on any
    problem it carries an 'error' string instead of numbers."""
    now = time.time()
    with _account_cache_lock:
        c = _account_cache.get(username)
        if c and now - c['ts'] < ACCOUNT_CACHE_SECONDS:
            return c['data']
    try:
        api_key, api_secret = auth.get_decrypted_binance_credentials(username)
    except Exception:
        api_key = api_secret = None
    if not api_key or not api_secret:
        data = {'error': 'Binance API anahtarı bağlı değil.'}
    else:
        try:
            result, err = blive.get_account_overview(api_key, api_secret)
        except Exception as e:
            result, err = None, f'{type(e).__name__}'
        data = result if result else {'error': err or 'Bilinmeyen hata'}
        data['fetched_at'] = datetime.now(timezone.utc).isoformat()
        if result:
            _lastgood_save(username, data)
    with _account_cache_lock:
        old = _account_cache.get(username)
        # keep the last good numbers visible if a refresh fails (e.g. 429)
        if 'error' in data and old and 'error' not in old['data']:
            stale = dict(old['data']); stale['stale_error'] = data['error']
            data = stale
        elif 'error' in data:
            # yeniden baslatma sonrasi bellek bos: diskteki son bilinen bakiyeyi 'guncel degil' notuyla goster
            lg = _lastgood_load(username)
            if lg:
                stale = dict(lg); stale['stale_error'] = data['error']
                data = stale
        _account_cache[username] = {'ts': now, 'data': data}
    return data


def get_open_live_holders():
    """Every REAL open position across all members, grouped by symbol:
    {symbol: [{'username','side','entry_price','qty','entry_time'}, ...]}.
    Used to (a) refuse removing a watchlist coin somebody is still live in and
    (b) re-create the demo position that carries SL/TP/trailing for it."""
    with _lock:
        runtime = _load_runtime()
    out = {}
    for username, rec in runtime.items():
        if not isinstance(rec, dict):
            continue
        for symbol, p in (rec.get('positions') or {}).items():
            out.setdefault(symbol, []).append({
                'username': username, 'side': p.get('side'),
                'entry_price': float(p.get('entry_price') or 0),
                'qty': float(p.get('qty') or 0), 'entry_time': p.get('entry_time'),
            })
    return out


def get_my_pnl_series(username, max_points=1000):
    """Cumulative realized P&L of THIS member's closed live trades, oldest to
    newest, as [[exit_time_iso, cumulative_pnl, trade_pnl], ...] for the
    dashboard's line chart (only this member's own rows, never anyone else's)."""
    rows = []
    for r in _read_live_trades():
        if r.get('username') != username:
            continue
        try:
            rows.append((r.get('exit_time') or '', float(r.get('pnl') or 0)))
        except ValueError:
            continue
    rows.sort(key=lambda x: x[0])
    out, cum = [], 0.0
    for t, pnl in rows:
        cum += pnl
        out.append([t, round(cum, 4), round(pnl, 4)])
    return out[-max_points:]


def get_my_guard_status(username):
    """This member's own guard state for the dashboard: active loss brake and
    the most recent skipped copies. (BTC lock is global and added by the
    dashboard.)"""
    now = datetime.now(timezone.utc)
    with _lock:
        runtime = _load_runtime()
        urec = _get_user_runtime(runtime, username)
        until = _brake_until(urec, now)
        skips = list(urec.get('skips', []))[-8:]
    return {
        'brake_until': until.isoformat() if until else None,
        'skips': list(reversed(skips)),
        'max_same_direction': LIVE_MAX_SAME_DIRECTION,
    }


def _already_flat_on_binance(api_key, api_secret, symbol, result):
    """A close order was rejected. If Binance says the REAL position is gone
    (the member closed it by hand on Binance), return True so the bot's own
    record can be cleaned up instead of failing forever. Verified with a
    separate positions lookup — a rejection alone is never trusted."""
    if not blive.is_reduce_only_rejection(result):
        return False
    amounts, err = blive.get_open_position_amounts(api_key, api_secret)
    return amounts is not None and symbol not in amounts


def reconcile_user_positions(username, min_age_s=45):
    """Drop bot records of positions the member already closed by hand on
    Binance (one positions call, only when the member has local positions).
    The trade is logged with reason 'closed_on_binance'; its P&L is an
    ESTIMATE from the current price (Binance's own history has the exact
    number). Returns the list of symbols that were cleaned up."""
    with _lock:
        runtime = _load_runtime()
        urec = _get_user_runtime(runtime, username)
        local = dict(urec.get('positions', {}))
    if not local:
        return []
    rec = auth.get_user(username)
    if not rec:
        return []
    api_key, api_secret = auth.get_decrypted_binance_credentials(username)
    if not api_key or not api_secret:
        return []
    amounts, err = blive.get_open_position_amounts(api_key, api_secret)
    if amounts is None:
        return []
    now = datetime.now(timezone.utc)
    gone = []
    for symbol, pos in local.items():
        if symbol in amounts:
            continue
        opened = _parse_iso_utc(pos.get('entry_time'))
        if opened and (now - opened).total_seconds() < min_age_s:
            continue   # just opened: give Binance time to show it
        gone.append(symbol)
    cleaned = []
    for symbol in gone:
        with _lock:
            runtime = _load_runtime()
            urec = _get_user_runtime(runtime, username)
            pos = urec['positions'].get(symbol)
            if not pos:
                continue
            side, qty, entry = pos['side'], pos['qty'], pos['entry_price']
            _disarm_emergency_stop(api_key, api_secret, symbol, pos)
            px = blive.get_mark_price(symbol) or entry
            gross = (px - entry) * qty if side == 'LONG' else (entry - px) * qty
            urec['realized_pnl_usd'] += gross
            if gross < 0:
                urec['realized_loss_usd'] += gross
            urec['positions'].pop(symbol, None)
            _log_live_trade({
                'username': username, 'side': side, 'symbol': symbol, 'qty': qty,
                'entry_price': entry, 'exit_price': px, 'pnl': gross,
                'reason': ('EMERGENCY_STOP' if pos.get('algo_id') else 'closed_on_binance'), 'entry_time': pos.get('entry_time'),
                'exit_time': now.isoformat(), 'source': 'reconcile',
            })
            _save_runtime(runtime)
        print(f'LIVE RECONCILE | {username} | {side} {symbol} Binance\'te kapalı, kayıt temizlendi | tahmini pnl={gross:.2f}', flush=True)
        cleaned.append(symbol)
    return cleaned


_reconcile_last = {}


def _maybe_reconcile(username, every_s=60):
    t = time.time()
    if t - _reconcile_last.get(username, 0) < every_s:
        return
    _reconcile_last[username] = t
    try:
        reconcile_user_positions(username)
    except Exception as e:
        print(f'LIVE RECONCILE | ERROR | {username} | {type(e).__name__}: {e}', flush=True)


def get_my_live_summary(username):
    """Everything the dashboard's per-user live panel needs in one call."""
    _maybe_reconcile(username)
    return {
        'open': get_user_open_positions_detailed(username),
        'closed': get_user_closed_trades(username),
        'binance': get_binance_account_summary(username),
        'guards': get_my_guard_status(username),
        'pnl_series': get_my_pnl_series(username),
        'price_status': blive.get_price_status(),
    }


def get_my_open_symbols(username):
    """Symbols this member currently holds a REAL position in (light call for
    the Paper Trades page buttons) plus whether live trading is switched on."""
    with _lock:
        runtime = _load_runtime()
        rec = (runtime.get(username) or {})
        symbols = sorted((rec.get('positions') or {}).keys())
    live_on = any(u['username'] == username for u in auth.list_live_enabled_users())
    return {'symbols': symbols, 'live_enabled': live_on}


def open_position_now(username, symbol, side, demo_price=None):
    """Member-initiated 'Open live' for a coin whose DEMO position is already
    open: copies that demo position onto THIS member's own Binance account at
    the current market price. From then on it is managed exactly like any
    other live copy (the demo position's SL / TP / trailing / exit signal close
    it, because exits match on symbol + side).

    This is an explicit decision by the member, so the market guards (BTC lock,
    loss brake, late-entry) are skipped; the hard risk limits are NOT: global
    emergency stop, live switch + verified key + active subscription, daily
    loss limit pause, max open positions, same-direction cap and position size
    all still apply. Returns (ok, message_or_error)."""
    kill = auth.get_global_kill_switch()
    if kill.get('active'):
        return False, 'Yönetici tüm canlı işlemleri acil olarak durdurdu.'
    rec = next((u for u in auth.list_live_enabled_users() if u['username'] == username), None)
    if not rec:
        return False, 'Canlı işlem sizin için kapalı. Hesabım → Canlı İşlem bölümünden açın (Binance bağlı ve doğrulanmış olmalı).'
    if side not in ('LONG', 'SHORT'):
        return False, 'Geçersiz yön.'
    with _lock:
        runtime = _load_runtime()
        urec = _get_user_runtime(runtime, username)
        if urec.get('paused_today'):
            return False, 'Günlük maksimum kayıp limitine ulaşıldığı için canlı işlem bugün durduruldu.'
        if symbol in urec['positions']:
            return False, f'{symbol} için zaten açık bir canlı pozisyonunuz var.'
        max_positions = int(rec.get('live_max_open_positions') or 1)
        if len(urec['positions']) >= max_positions:
            return False, f'Maksimum açık pozisyon sayınıza ulaştınız ({max_positions}).'
        if LIVE_MAX_SAME_DIRECTION > 0 and sum(1 for p in urec['positions'].values() if p.get('side') == side) >= LIVE_MAX_SAME_DIRECTION:
            return False, f'Aynı yönde en fazla {LIVE_MAX_SAME_DIRECTION} canlı pozisyon açılabilir.'
        api_key, api_secret = auth.get_decrypted_binance_credentials(username)
        if not api_key or not api_secret:
            return False, 'Binance anahtarınız okunamadı — Binance bağlantınızı kontrol edin.'
        price = blive.get_mark_price(symbol) or demo_price
        position_usd, perr = _resolve_position_usd(rec, api_key, api_secret, urec, price)
        if perr:
            return False, perr
        qty, err = blive.compute_quantity(symbol, position_usd, price)
        if err:
            return False, err
        leverage = max(1, min(int(rec.get('live_max_leverage') or 1), HARD_MAX_LEVERAGE))
        blive.set_leverage(api_key, api_secret, symbol, leverage)
        ok, result = blive.place_market_order(api_key, api_secret, symbol, 'BUY' if side == 'LONG' else 'SELL', qty, reduce_only=False)
        if not ok:
            urec['last_error'] = result
            _save_runtime(runtime)
            print(f'LIVE | {username} | MANUAL OPEN FAILED | {symbol} {side} | {result}', flush=True)
            return False, f'Emir başarısız oldu: {result}'
        fill_price = blive.resolve_fill_price(api_key, api_secret, symbol, result, price)
        urec['positions'][symbol] = {
            'side': side, 'qty': qty, 'entry_price': fill_price,
            'entry_time': datetime.now(timezone.utc).isoformat(), 'source': 'manual_join',
            'leverage': leverage,
        }
        urec['positions'][symbol].update(_arm_emergency_stop(username, api_key, api_secret, symbol, side, fill_price, leverage))
        urec['last_error'] = None
        urec['last_error_notified'] = None
        _save_runtime(runtime)
        print(f'LIVE ENTRY | {username} | {side} {symbol} | qty={qty} | price~{fill_price} | leverage={leverage}x | manual_join', flush=True)
        _notify_user(username, lambda: tg.live_entry_message(side, symbol, qty, fill_price, leverage, position_usd))
    return True, f'{symbol} {side} canlı pozisyonu açıldı (~{fill_price}).'


def close_position_now(username, symbol):
    """User-initiated manual close (the dashboard's 'Pozisyonu Şimdi Kapat'
    button) — the one case where an open real position is closed WITHOUT
    waiting for the shared strategy's own exit signal. Mirrors
    on_exit_signal()'s bookkeeping exactly (same trade log, same realized
    P&L / daily-loss-limit accounting, same Telegram message), but scoped to
    one user's one symbol and called synchronously so the dashboard can show
    success/failure immediately instead of finding out later. Deliberately
    NOT gated by live_trading_enabled or the global kill switch, for the
    same reason on_exit_signal isn't — closing a position down is always
    allowed, only opening new ones is ever blocked."""
    with _lock:
        runtime = _load_runtime()
        urec = _get_user_runtime(runtime, username)
        pos = urec['positions'].get(symbol)
        if not pos:
            return False, 'Bu sembolde açık canlı pozisyonunuz yok.'
        rec = auth.get_user(username)
        if not rec:
            return False, 'Hesap bulunamadı.'
        api_key, api_secret = auth.get_decrypted_binance_credentials(username)
        if not api_key or not api_secret:
            return False, 'Binance anahtarınız okunamadı — lütfen Binance bağlantınızı kontrol edin.'

        side = pos['side']
        qty = pos['qty']
        order_side = 'SELL' if side == 'LONG' else 'BUY'
        ok, result = blive.place_market_order(api_key, api_secret, symbol, order_side, qty, reduce_only=True)
        external = False
        if not ok and _already_flat_on_binance(api_key, api_secret, symbol, result):
            ok, result, external = True, {}, True   # member already closed it on Binance
        if not ok:
            urec['last_error'] = result
            _save_runtime(runtime)
            print(f'LIVE | {username} | MANUAL CLOSE FAILED | {symbol} {side} | {result}', flush=True)
            return False, f'Kapatma emri başarısız oldu: {result}'

        _disarm_emergency_stop(api_key, api_secret, symbol, pos)
        fallback_price = blive.get_mark_price(symbol) or pos['entry_price']
        fill_price = blive.resolve_fill_price(api_key, api_secret, symbol, result, fallback_price)
        entry_price = pos['entry_price']
        gross = (fill_price - entry_price) * qty if side == 'LONG' else (entry_price - fill_price) * qty
        urec['realized_pnl_usd'] += gross
        if gross < 0:
            urec['realized_loss_usd'] += gross
        urec['positions'].pop(symbol, None)
        _log_live_trade({
            'username': username, 'side': side, 'symbol': symbol, 'qty': qty,
            'entry_price': entry_price, 'exit_price': fill_price, 'pnl': gross,
            'reason': ('closed_on_binance' if external else 'manual_close_by_user'), 'entry_time': pos.get('entry_time'),
            'exit_time': datetime.now(timezone.utc).isoformat(), 'source': 'dashboard_manual',
        })
        daily_limit = float(rec.get('live_daily_loss_limit_usd') or 0)
        just_paused = False
        if daily_limit > 0 and urec['realized_loss_usd'] <= -abs(daily_limit) and not urec.get('paused_today'):
            urec['paused_today'] = True
            just_paused = True
        urec['last_error'] = None
        urec['last_error_notified'] = None
        _save_runtime(runtime)

    print(f'LIVE EXIT | {username} | {side} {symbol} | reason=manual_close_by_user | qty={qty} | price~{fill_price} | pnl~{gross:.2f}', flush=True)
    _notify_user(username, lambda: tg.live_exit_message(side, symbol, qty, entry_price, fill_price, gross, 'Binance\'te zaten kapatılmıştı (kayıt temizlendi, K/Z tahmini)' if external else 'Kullanıcı panelden manuel kapattı'))
    if just_paused:
        _notify_user(username, lambda: tg.live_risk_alert(
            f'Günlük maksimum kayıp limitinize ulaşıldı (bugünkü tahmini kayıp: {urec["realized_loss_usd"]:.2f} USD, limit: {daily_limit:.2f} USD).\n'
            f'Yeni canlı işlem bugün (UTC) için durduruldu; yarın otomatik olarak tekrar açılacak.'
        ))
    return True, None


def on_entry_signal(symbol, side, price, source='eth_bot', guard_ctx=None, stop_level=None):
    """side: 'LONG' or 'SHORT'. Called right after the shared strategy opens
    a paper position, at that same signal price, so live orders mirror the
    exact signal the paper account is trading."""
    kill = auth.get_global_kill_switch()
    if kill.get('active'):
        print(f'LIVE | ENTRY SKIPPED | global emergency stop active | {symbol} {side}', flush=True)
        return
    users = auth.list_live_enabled_users()
    if not users:
        return
    with _lock:
        runtime = _load_runtime()
        for rec in users:
            username = rec['username']
            urec = _get_user_runtime(runtime, username)
            if urec.get('paused_today'):
                continue
            if symbol in urec['positions']:
                continue  # already have a live position open on this symbol
            max_positions = int(rec.get('live_max_open_positions') or 1)
            if len(urec['positions']) >= max_positions:
                continue
            now_utc = datetime.now(timezone.utc)
            codes = _entry_guard_for_user(urec, symbol, side, guard_ctx, now_utc)
            if codes:
                _record_skip(urec, symbol, side, codes, now_utc)
                print(f'LIVE | {username} | ENTRY SKIPPED BY GUARD | {side} {symbol} | {",".join(codes)}', flush=True)
                continue
            api_key, api_secret = auth.get_decrypted_binance_credentials(username)
            if not api_key or not api_secret:
                urec['last_error'] = 'Binance anahtarı okunamadı'
                continue
            position_usd, perr = _resolve_position_usd(rec, api_key, api_secret, urec, price, stop_level)
            if perr:
                if (rec.get('live_sizing_mode') or 'fixed') == 'strategic':
                    urec['last_error'] = perr
                    print(f'LIVE | {username} | ENTRY SKIPPED | {symbol} | {perr}', flush=True)
                continue
            qty, err = blive.compute_quantity(symbol, position_usd, price)
            if err:
                urec['last_error'] = err
                print(f'LIVE | {username} | ENTRY SKIPPED | {symbol} | {err}', flush=True)
                continue
            leverage = max(1, min(int(rec.get('live_max_leverage') or 1), HARD_MAX_LEVERAGE))
            blive.set_leverage(api_key, api_secret, symbol, leverage)
            order_side = 'BUY' if side == 'LONG' else 'SELL'
            ok, result = blive.place_market_order(api_key, api_secret, symbol, order_side, qty, reduce_only=False)
            if not ok:
                urec['last_error'] = result
                print(f'LIVE | {username} | ENTRY FAILED | {symbol} {side} | {result}', flush=True)
                if urec.get('last_error_notified') != str(result):
                    urec['last_error_notified'] = str(result)
                    _notify_user(username, lambda s=symbol, sd=side, r=result: tg.live_risk_alert(f'{s} {sd} canlı emri başarısız oldu:\n{r}\n\nBakiye/marj yetersizliği, API izin sorunu vb. olabilir — Binance hesabınızı kontrol edin.'))
                continue
            fill_price = blive.resolve_fill_price(api_key, api_secret, symbol, result, price)
            urec['positions'][symbol] = {
                'side': side, 'qty': qty, 'entry_price': fill_price,
                'entry_time': datetime.now(timezone.utc).isoformat(), 'source': source,
                'leverage': leverage, 'sizing': rec.get('live_sizing_mode') or 'fixed', 'notional_usd': round(position_usd, 2),
            }
            urec['positions'][symbol].update(_arm_emergency_stop(username, api_key, api_secret, symbol, side, fill_price, leverage))
            urec['last_error'] = None
            urec['last_error_notified'] = None
            print(f'LIVE ENTRY | {username} | {side} {symbol} | qty={qty} | price~{fill_price} | leverage={leverage}x', flush=True)
            _notify_user(username, lambda sd=side, s=symbol, q=qty, fp=fill_price, lv=leverage, pu=position_usd: tg.live_entry_message(sd, s, q, fp, lv, pu))
        _save_runtime(runtime)


def on_exit_signal(symbol, side, price, reason, source='eth_bot'):
    """side: the position side being closed (LONG/SHORT), matching
    paper_trading.py's own exit_position()/exit_symbol_position(). Deliberately
    NOT gated by the global kill switch or a user's live_trading_enabled flag
    — see module docstring: an already-open real position keeps being
    managed/closed until it's flat, regardless of those switches."""
    with _lock:
        runtime = _load_runtime()
        changed = False
        for username in list(runtime.keys()):
            urec = _get_user_runtime(runtime, username)
            pos = urec['positions'].get(symbol)
            if not pos or pos.get('side') != side:
                continue
            rec = auth.get_user(username)
            if not rec:
                continue
            api_key, api_secret = auth.get_decrypted_binance_credentials(username)
            if not api_key or not api_secret:
                urec['last_error'] = 'Binance anahtarı okunamadı — pozisyon Binance hesabında AÇIK kalmış olabilir, lütfen manuel kontrol edin.'
                print(f'LIVE | {username} | EXIT FAILED (no credentials) | {symbol} {side}', flush=True)
                continue
            qty = pos['qty']
            order_side = 'SELL' if side == 'LONG' else 'BUY'
            ok, result = blive.place_market_order(api_key, api_secret, symbol, order_side, qty, reduce_only=True)
            exit_reason = reason
            if not ok and _already_flat_on_binance(api_key, api_secret, symbol, result):
                ok, result, exit_reason = True, {}, 'closed_on_binance'   # member closed it by hand
            if not ok:
                urec['last_error'] = result
                print(f'LIVE | {username} | EXIT FAILED | {symbol} {side} | {result} | pozisyon Binance hesabında AÇIK kalmış olabilir, lütfen manuel kontrol edin.', flush=True)
                if urec.get('last_error_notified') != str(result):
                    urec['last_error_notified'] = str(result)
                    _notify_user(username, lambda s=symbol, sd=side, r=result: tg.live_risk_alert(f'{s} {sd} pozisyonunu kapatma emri BAŞARISIZ OLDU:\n{r}\n\nPozisyon Binance hesabınızda AÇIK kalmış olabilir — lütfen hemen manuel kontrol edin.'))
                changed = True
                continue
            _disarm_emergency_stop(api_key, api_secret, symbol, pos)
            fill_price = blive.resolve_fill_price(api_key, api_secret, symbol, result, price)
            entry_price = pos['entry_price']
            gross = (fill_price - entry_price) * qty if side == 'LONG' else (entry_price - fill_price) * qty
            urec['realized_pnl_usd'] += gross
            if gross < 0:
                urec['realized_loss_usd'] += gross
            urec['positions'].pop(symbol, None)
            _log_live_trade({
                'username': username, 'side': side, 'symbol': symbol, 'qty': qty,
                'entry_price': entry_price, 'exit_price': fill_price, 'pnl': gross,
                'reason': exit_reason, 'entry_time': pos.get('entry_time'),
                'exit_time': datetime.now(timezone.utc).isoformat(), 'source': source,
            })
            if gross < 0 and exit_reason in ('ATR_SL', 'ATR_TRAILING_SL'):
                try:
                    _record_user_stop(username, urec, datetime.now(timezone.utc))
                except Exception as e:
                    print(f'LIVE | {username} | LOSS BRAKE ERROR | {type(e).__name__}: {e}', flush=True)
            daily_limit = float(rec.get('live_daily_loss_limit_usd') or 0)
            just_paused = False
            if daily_limit > 0 and urec['realized_loss_usd'] <= -abs(daily_limit) and not urec.get('paused_today'):
                urec['paused_today'] = True
                just_paused = True
                print(f'LIVE | {username} | GÜNLÜK MAKSİMUM KAYIP LİMİTİNE ULAŞILDI ({urec["realized_loss_usd"]:.2f} USD) | canlı işlem bugün için durduruldu', flush=True)
            urec['last_error'] = None
            urec['last_error_notified'] = None
            changed = True
            print(f'LIVE EXIT | {username} | {side} {symbol} | reason={reason} | qty={qty} | price~{fill_price} | pnl~{gross:.2f}', flush=True)
            _notify_user(username, lambda sd=side, s=symbol, q=qty, ep=entry_price, fp=fill_price, g=gross, rs=exit_reason: tg.live_exit_message(sd, s, q, ep, fp, g, rs))
            if just_paused:
                _notify_user(username, lambda rl=urec["realized_loss_usd"], dl=daily_limit: tg.live_risk_alert(
                    f'Günlük maksimum kayıp limitinize ulaşıldı (bugünkü tahmini kayıp: {rl:.2f} USD, limit: {dl:.2f} USD).\n'
                    f'Yeni canlı işlem bugün (UTC) için durduruldu; yarın otomatik olarak tekrar açılacak. Ayarları hesap panelinizden istediğiniz an değiştirebilirsiniz.'
                ))
        if changed:
            _save_runtime(runtime)


def admin_clear_stale_position(symbol, username=None, apply=False, by_admin=None):
    """Yonetici araci: Binance'te artik acik olmayan (ya da elle kapatilmis) ama bot kaydinda 'acik' kalmis
    canli pozisyon kaydini temizler. Binance'e HICBIR emir gondermez, canli islem gecmisine (live trades CSV)
    dokunmaz; sadece runtime'daki acik-pozisyon kaydini siler ve silinen kaydi urec['cleared_positions'] icinde saklar.
    apply=False: yalnizca eslesen kayitlari dondurur."""
    symbol = (symbol or '').strip().upper()
    found = []
    with _lock:
        runtime = _load_runtime()
        for uname, urec in runtime.items():
            if not isinstance(urec, dict) or (username and uname != username):
                continue
            pos = (urec.get('positions') or {}).get(symbol)
            if not pos:
                continue
            found.append({'username': uname, 'symbol': symbol, 'side': pos.get('side'), 'qty': pos.get('qty'),
                          'entry_price': pos.get('entry_price'), 'entry_time': pos.get('entry_time')})
            if apply:
                urec.setdefault('cleared_positions', []).append({
                    'cleared_at': datetime.now(timezone.utc).isoformat(), 'by': by_admin, 'symbol': symbol, 'record': dict(pos)})
                urec['cleared_positions'] = urec['cleared_positions'][-50:]
                urec['positions'].pop(symbol, None)
                urec['last_error'] = None
                urec['last_error_notified'] = None
                print(f'LIVE | ADMIN CLEAR STALE POSITION | {uname} | {symbol} {pos.get("side")} | by={by_admin} | Binance emri gonderilmedi', flush=True)
        if apply and found:
            _save_runtime(runtime)
    return found


def notify_kill_switch_change(active, by_username):
    """Called by dashboard.py right after an admin flips the global
    emergency stop. Best-effort — wrapped by the caller."""
    if not tg.TELEGRAM_BOT_ENABLED:
        return
    linked = {u['username']: u['chat_id'] for u in auth.list_telegram_linked_users()}
    if not linked:
        return
    interested = {rec['username'] for rec in auth.list_live_enabled_users()}
    with _lock:
        runtime = _load_runtime()
    for username, urec in runtime.items():
        if urec.get('positions'):
            interested.add(username)
    text = tg.live_risk_alert(
        f'Yönetici ({by_username}) tüm kullanıcılar için canlı işlemi '
        + ('DURDURDU 🛑 (yeni pozisyon açılmayacak, açık pozisyonlar bot tarafından yönetilmeye devam eder).' if active
           else 'TEKRAR AÇTI ✅.')
    )
    for username in interested:
        chat_id = linked.get(username)
        if chat_id:
            try:
                tg.send_to(chat_id, text)
            except Exception:
                pass


def maybe_send_daily_reports(now):
    """Sends each Telegram-linked user their own previous-day live-trading
    summary, once per Istanbul calendar day, at/after 09:00 Europe/Istanbul
    — the same trigger time as the shared paper-trading daily report.
    Wrapped by the caller (paper_trading.py) so a failure here never
    affects the trading loop."""
    if not tg.TELEGRAM_BOT_ENABLED:
        return
    from zoneinfo import ZoneInfo
    tr_now = now.astimezone(ZoneInfo('Europe/Istanbul'))
    if tr_now.hour < 9:
        return
    report_date = tr_now.date().isoformat()
    previous_date = (tr_now.date() - timedelta(days=1)).isoformat()
    linked = auth.list_telegram_linked_users()
    if not linked:
        return
    all_trades = _read_live_trades()

    def _in_previous_istanbul_day(exit_time_str):
        try:
            dt = datetime.fromisoformat(str(exit_time_str).replace('Z', '+00:00'))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(ZoneInfo('Europe/Istanbul')).date().isoformat() == previous_date
        except Exception:
            return False

    with _lock:
        runtime = _load_runtime()
        changed = False
        for u in linked:
            username, chat_id = u['username'], u['chat_id']
            try:
                urec = _get_user_runtime(runtime, username)
                if urec.get('last_daily_report_date') == report_date:
                    continue
                day_trades = [t for t in all_trades if t.get('username') == username and _in_previous_istanbul_day(t.get('exit_time'))]
                if not day_trades and not urec.get('positions') and not (auth.get_user(username) or {}).get('live_trading_enabled'):
                    # Never enabled live trading and nothing to report — skip silently, don't spam.
                    urec['last_daily_report_date'] = report_date
                    changed = True
                    continue
                text = tg.live_daily_report(username, previous_date, day_trades, urec.get('realized_pnl_usd', 0.0), urec.get('positions', {}))
                ok = tg.send_to(chat_id, text)
                if ok:
                    urec['last_daily_report_date'] = report_date
                    changed = True
                    print(f'LIVE | DAILY REPORT SENT | {username} | {previous_date}', flush=True)
                else:
                    print(f'LIVE | DAILY REPORT FAILED | {username} | chat_id={chat_id}', flush=True)
            except Exception as e:
                # One user's problem must not stop the report for everyone else.
                print(f'LIVE | DAILY REPORT ERROR | {username} | {type(e).__name__}: {e}', flush=True)
        if changed:
            _save_runtime(runtime)


# ---------------------------------------------------------------------------
# One-time corrections of closed-trade records that were written with a wrong
# exit price (before resolve_fill_price existed, a position closed seconds after
# entry was booked at the demo STOP price instead of its real market fill:
# SIRENUSDT showed -90/-92 USD where Binance shows -1.98/-1.78).
# Each fix runs once per server (marker file next to the runtime file) and:
#   * rewrites exit price + P&L of the matching rows in live_trades.csv
#     (P&L = price difference x qty minus ~0.05% taker fee per side, which is
#      how Binance's own "Realized PNL" is reported),
#   * repairs the member's realized P&L / daily-loss counters, the loss-brake
#     stop list and a daily-limit pause those phantom losses may have caused.
# 'overrides' pins the exact Binance numbers for the known account.
# ---------------------------------------------------------------------------
_KNOWN_FIXES = [
    {'id': 'siren-20261017-0644', 'symbol': 'SIRENUSDT', 'exit_prefix': '2026-10-17T06:44:38', 'exit_price': 0.03821,
     'overrides': [{'qty': 26118.0, 'entry': 0.0382473, 'exit': 0.03821, 'pnl': -1.98}]},
    {'id': 'siren-20261017-0618', 'symbol': 'SIRENUSDT', 'exit_prefix': '2026-10-17T06:18:48', 'exit_price': 0.0375183,
     'overrides': [{'qty': 26647.0, 'entry': 0.0375474, 'exit': 0.0375183, 'pnl': -1.78}]},
]
_FIX_FEE_RATE = 0.0005


def apply_known_corrections():
    marker_path = LIVE_RUNTIME_FILE + '.fixes'
    with _lock:
        done = set(_read_json(marker_path, []))
        todo = [f for f in _KNOWN_FIXES if f['id'] not in done]
        if not todo or not os.path.exists(LIVE_TRADES_FILE):
            return 0
        try:
            with open(LIVE_TRADES_FILE, 'r', encoding='utf-8', newline='') as fh:
                reader = csv.DictReader(fh)
                fields = reader.fieldnames or LIVE_TRADES_FIELDS
                rows = list(reader)
        except Exception as e:
            print(f'LIVE FIX | read error {type(e).__name__}: {e}', flush=True)
            return 0
        runtime = _load_runtime()
        changed_rows = changed_rt = 0
        fixed_ids = set()
        for fx in todo:
            for row in rows:
                if row.get('symbol') != fx['symbol'] or not str(row.get('exit_time', '')).startswith(fx['exit_prefix']):
                    continue
                try:
                    qty, entry = float(row['qty']), float(row['entry_price'])
                    old = float(row['pnl'])
                    exit_p = fx['exit_price']
                    new = None
                    for o in fx.get('overrides', []):
                        if abs(qty - o['qty']) < 1:
                            entry, exit_p, new = o['entry'], o['exit'], o['pnl']
                    if new is None:
                        gross = (exit_p - entry) * qty if row.get('side') == 'LONG' else (entry - exit_p) * qty
                        new = round(gross - _FIX_FEE_RATE * (entry + exit_p) * qty, 2)
                    if abs(old - new) < 0.005 and abs(float(row['exit_price']) - exit_p) < 1e-12:
                        continue
                    row['entry_price'], row['exit_price'], row['pnl'] = entry, exit_p, new
                    changed_rows += 1
                    fixed_ids.add(fx['id'])
                    urec = runtime.get(row.get('username'))
                    if not isinstance(urec, dict):
                        continue
                    urec['realized_pnl_usd'] = float(urec.get('realized_pnl_usd') or 0) + (new - old)
                    exit_dt = _parse_iso_utc(row['exit_time'])
                    if exit_dt.date().isoformat() == urec.get('day'):
                        urec['realized_loss_usd'] = min(0.0, float(urec.get('realized_loss_usd') or 0) + (min(new, 0) - min(old, 0)))
                        rec = auth.get_user(row.get('username')) or {}
                        lim = float(rec.get('live_daily_loss_limit_usd') or 0)
                        if urec.get('paused_today') and (lim <= 0 or urec['realized_loss_usd'] > -abs(lim)):
                            urec['paused_today'] = False
                    # the phantom stop must not count towards the loss brake
                    urec['recent_stops'] = [t for t in urec.get('recent_stops', [])
                                            if abs((_parse_iso_utc(t) - exit_dt).total_seconds()) > 120]
                    bu = urec.get('brake_until')
                    if bu:
                        trig = _parse_iso_utc(bu) - timedelta(hours=LOSS_BRAKE_PAUSE_HOURS)
                        if abs((trig - exit_dt).total_seconds()) < 300:
                            urec.pop('brake_until', None)
                    changed_rt += 1
                except Exception as e:
                    print(f'LIVE FIX | row error {type(e).__name__}: {e}', flush=True)
        if changed_rows:
            tmp = LIVE_TRADES_FILE + '.tmp'
            with open(tmp, 'w', encoding='utf-8', newline='') as fh:
                w = csv.DictWriter(fh, fieldnames=fields)
                w.writeheader()
                w.writerows(rows)
            os.replace(tmp, LIVE_TRADES_FILE)
            if changed_rt:
                _save_runtime(runtime)
            print(f'LIVE FIX | {changed_rows} kapanan işlem kaydı düzeltildi, {changed_rt} üye sayacı güncellendi', flush=True)
        if fixed_ids:
            _write_json(marker_path, sorted(done | fixed_ids))
        return changed_rows


try:
    apply_known_corrections()
except Exception as _e:
    print(f'LIVE FIX | ERROR {type(_e).__name__}: {_e}', flush=True)
